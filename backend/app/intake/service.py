from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from email.errors import MessageError
from email.message import EmailMessage, MIMEPart
from email.utils import getaddresses
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.contracts.enums import DocumentSource, EventType
from app.core.journal import append_event
from app.core.tables import accounts, cases, events, people
from app.core.workspace import DEMO_DOMAIN, read_workspace
from app.intake.chat_bridge import create_failure
from app.intake.classifier import Classifier, suspicious_text
from app.intake.documents import DocumentIntake, InvalidDocument, PreparedDocument
from app.intake.transports import Inbox

if TYPE_CHECKING:
    from app.core.orchestrator import Orchestrator

logger = logging.getLogger(__name__)


def _message_parts(message: MIMEPart) -> Iterator[MIMEPart]:
    if (
        message.get_content_maintype() == "multipart"
        and message.get_filename() is None
        and message.get_content_disposition() != "attachment"
    ):
        for part in message.iter_parts():
            yield from _message_parts(part)
    else:
        yield message


@dataclass
class PreparedMessage:
    result: dict[str, object]
    attachments: list[tuple[bytes, PreparedDocument]]
    failure: tuple[str, str] | None = None


class IntakeService:
    def __init__(
        self,
        inbox: Inbox,
        documents: DocumentIntake,
        classifier: Classifier | None = None,
        *,
        company_only: bool = False,
        document_source: DocumentSource = DocumentSource.GMAIL,
    ) -> None:
        self.inbox = inbox
        self.documents = documents
        self.classifier = classifier or Classifier()
        self.company_only, self.document_source = company_only, document_source

    @staticmethod
    def _workspace_domain(orchestrator: Orchestrator) -> str:
        with orchestrator.session_factory() as session:
            workspace = read_workspace(session)
            return workspace.email_domain if workspace is not None else ""

    async def poll(
        self,
        session: Session,
        *,
        orchestrator: Orchestrator | None = None,
        messages: Iterable[EmailMessage] | None = None,
        replies: Mapping[str, str] | None = None,
    ) -> dict[str, object]:
        results: list[dict[str, object]] = []
        case_ids: set[str] = set()
        production = orchestrator is not None and orchestrator.app_settings.is_production
        domain = (
            await asyncio.to_thread(self._workspace_domain, orchestrator)
            if production and orchestrator is not None
            else DEMO_DOMAIN
        )
        if messages is None:
            messages = await asyncio.to_thread(lambda: list(self.inbox.fetch_replies()))
        batch = []
        for message in messages:
            ids = message.get_all("Message-ID", [])
            message_id = str(ids[0]).strip() if len(ids) == 1 else ""
            identity = message_id or "sha256:" + hashlib.sha256(message.as_bytes()).hexdigest()
            prepared = (
                await self._prepare(
                    message, (replies or {}).get(message_id), domain=domain, production=production
                )
                if message_id
                else PreparedMessage({"state": "ignored", "reason": "invalid_message_id"}, [])
            )
            batch.append((identity, prepared))
        if not batch:
            return {"messages": []}
        # BEGIN IMMEDIATE protects the durable receipt and domain changes, not parsing.
        session.connection()
        for identity, prepared in batch:
            previous = session.execute(
                select(events.c.case_id).where(
                    events.c.actor == "system",
                    or_(
                        events.c.type == EventType.INTAKE_MESSAGE_RECEIVED.value,
                        and_(
                            events.c.type == EventType.FOLLOWUP_RECEIVED.value,
                            events.c.payload["component"].as_string() == "intake",
                        ),
                    ),
                    events.c.payload["intake_message_id"].as_string() == identity,
                )
            ).first()
            if previous is not None:
                if previous.case_id is not None:
                    case_ids.add(previous.case_id)
                results.append({"message_id": identity, "state": "duplicate"})
                continue
            result = await self._store(session, prepared, production=production)
            append_event(
                session,
                EventType.INTAKE_MESSAGE_RECEIVED,
                actor="system",
                case_id=str(result["case_id"]) if result.get("case_id") else None,
                payload={
                    "intake_message_id": identity,
                    "untrusted": True,
                    **result,
                },
            )
            if result.get("state") in {"ignored", "quarantined"}:
                logger.info("intake %s reason=%s", result["state"], result.get("reason", ""))
            if result.get("case_id") and result.get("state") == "failure":
                case_ids.add(str(result["case_id"]))
            results.append({"message_id": identity, **result})
        pending: list[str] = (
            list(
                session.scalars(
                    select(cases.c.id).where(
                        cases.c.id.in_(case_ids),
                        cases.c.equipment_id.is_not(None),
                        cases.c.verdict_id.is_(None),
                    )
                )
            )
            if orchestrator is not None and case_ids
            else []
        )
        session.commit()
        if orchestrator is not None:
            for case_id in pending:
                case = await orchestrator.run(UUID(case_id))
                for result in results:
                    if result.get("case_id") == case_id and case.verdict is not None:
                        result["verdict"] = case.verdict.value.value
        return {"messages": results}

    async def _prepare(
        self, message: EmailMessage, reply_case: str | None, *, domain: str, production: bool
    ) -> PreparedMessage:
        addresses = getaddresses([str(header) for header in message.get_all("From", [])])
        sender = addresses[0][1].casefold() if len(addresses) == 1 else ""
        accepted_domain = bool(sender and domain and sender.rpartition("@")[2] == domain)
        if production and self.company_only and not accepted_domain and reply_case is None:
            return PreparedMessage({"state": "ignored", "reason": "unknown_sender"}, [])
        bodies: list[str] = [str(message.get("Subject", ""))]
        candidates: list[tuple[str, bytes]] = []
        rejected: list[str] = []
        try:
            for part in _message_parts(message):
                filename = part.get_filename()
                if filename is not None or part.get_content_disposition() == "attachment":
                    content = part.get_payload(decode=True)
                    candidates.append(
                        (filename or "", content if isinstance(content, bytes) else b"")
                    )
                elif part.get_content_maintype() == "text":
                    content = part.get_content()
                    if isinstance(content, str):
                        bodies.append(content)
        except (LookupError, MessageError, ValueError):
            return PreparedMessage({"state": "ignored", "reason": "malformed_message"}, [])
        text = "\n".join(bodies)
        if suspicious_text(text):
            return PreparedMessage({"state": "quarantined", "reason": "suspicious_body"}, [])
        attachments = []
        for name, content in candidates:
            try:
                document = await self.documents.prepare(name, content, source=self.document_source)
            except InvalidDocument:
                rejected.append("invalid_attachment")
            else:
                attachments.append((content, document))
        if reply_case is not None:
            return PreparedMessage(
                {"state": "reply", "case_id": reply_case, "rejected": rejected}, attachments
            )
        classification = await asyncio.to_thread(
            self.classifier.classify,
            text,
            has_invoice=bool(attachments),
            enable_mistral=production and accepted_domain,
            enable_ollama=accepted_domain,
        )
        if classification.suspicious:
            return PreparedMessage({"state": "quarantined", "reason": "suspicious_body"}, [])
        if classification.kind == "invoice":
            return PreparedMessage({"state": "invoice", "rejected": rejected}, attachments)
        if classification.kind != "failure":
            fallback = {"ai_fallback": True} if classification.ai_fallback else {}
            return PreparedMessage(
                {"state": "ignored", "reason": "other", "rejected": rejected, **fallback}, []
            )
        if not accepted_domain:
            return PreparedMessage({"state": "ignored", "reason": "unknown_sender"}, [])
        if production and any(
            re.search(r";\s*(?:dmarc|spf|dkim)(?:/\d+)?\s*=\s*fail\b", str(header), re.I)
            for header in message.get_all("Authentication-Results", [])
        ):
            return PreparedMessage({"state": "ignored", "reason": "authentication_failed"}, [])
        return PreparedMessage({"state": "failure"}, [], (sender, text))

    async def _store(
        self, session: Session, prepared: PreparedMessage, *, production: bool
    ) -> dict[str, object]:
        if prepared.result["state"] in {"invoice", "reply"}:
            return {
                **prepared.result,
                "documents": [
                    self.documents.store_prepared(session, content, self.document_source, document)
                    for content, document in prepared.attachments
                ],
            }
        if prepared.failure is None:
            return prepared.result
        sender, text = prepared.failure
        query = select(people.c.id).where(func.lower(people.c.email) == sender)
        if production:
            query = query.join(accounts, accounts.c.person_id == people.c.id).where(
                accounts.c.active.is_(True)
            )
        matches = session.execute(query).all()
        if len(matches) != 1:
            return {"state": "ignored", "reason": "unknown_sender"}
        result = await create_failure(
            session, UUID(matches[0].id), text, self.inbox, production=production
        )
        return {"state": "failure", **result}
