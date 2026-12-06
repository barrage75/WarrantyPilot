import hashlib
from collections.abc import Iterable
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from sqlalchemy import ScalarResult, select
from sqlalchemy.orm import Session, sessionmaker

from app.actions.email.adapter import build_email_adapters
from app.actions.email.config import (
    MailConfig,
    MailConfigError,
    MailUpdate,
    MailView,
    environment,
    save_config,
    stored_config,
)
from app.actions.email.internet import InternetMail
from app.actions.email.ledger import ActionResultsLedger, JsonlSentLedger
from app.actions.email.replies import EmailReplyChecker
from app.actions.email.transports import GmailTransport, LocalSmtpTransport, refresh_token_provider
from app.contracts.enums import Channel, EventType, FactField
from app.contracts.interfaces import ActionAdapter
from app.contracts.models import Case, Settings
from app.core.settings import AppSettings
from app.core.settings_store import read_settings
from app.core.tables import documents, events, facts
from app.core.workspace import Workspace, read_workspace


class MailRuntime:
    def __init__(self, settings: AppSettings, sessions: sessionmaker[Session]) -> None:
        self.settings, self.sessions = settings, sessions
        self.ledger = JsonlSentLedger(
            settings.email_sent_ledger_path, ActionResultsLedger(sessions)
        )
        self.local = LocalSmtpTransport(settings.smtp_port, settings.maildir_path)
        self.gmail: GmailTransport | None = None
        if (
            settings.gmail_client_id
            and settings.gmail_client_secret
            and settings.gmail_refresh_token
            and settings.gmail_label_id
        ):
            self.gmail = GmailTransport(
                refresh_token_provider(
                    settings.gmail_client_id.get_secret_value(),
                    settings.gmail_client_secret.get_secret_value(),
                    settings.gmail_refresh_token.get_secret_value(),
                ),
                settings.gmail_label_id,
            )

    def workspace(self) -> Workspace | None:
        with self.sessions() as session:
            return read_workspace(session) if self.settings.is_production else None

    def sender(self, workspace: Workspace | None, configured: str = "") -> str:
        if not self.settings.is_production:
            return configured or self.settings.email_sender
        if workspace is None:
            return ""
        if configured and configured.rpartition("@")[2].casefold() != workspace.email_domain:
            raise MailConfigError("invalid_settings")
        return configured or workspace.contact_email or ""

    def resolve(self) -> tuple[InternetMail | None, MailView]:
        key = self.settings.mail_secret_key()
        view = MailView(
            mode="gmail" if self.gmail else "local",
            can_save=key is not None and len(key.get_secret_value()) >= 32,
            demo_mode=not self.settings.is_production,
        )
        try:
            with self.sessions() as session:
                persisted = stored_config(session, key)
                workspace = read_workspace(session) if self.settings.is_production else None
            env = environment() if persisted is None else None
            config = persisted if persisted is not None else (env.config if env else None)
            if config is None:
                return None, view
            view.source = "database" if persisted is not None else "environment"
            view.config = MailConfig.model_validate(
                config.model_dump(exclude={"smtp_password", "imap_password"})
            )
            if not view.can_save:
                raise MailConfigError("missing_secret_key")
            sender = self.sender(workspace, config.sender)
            if not sender:
                raise MailConfigError("invalid_settings")
            config = config.model_copy(update={"sender": sender})
            view.config = view.config.model_copy(update={"sender": sender})
            mail = InternetMail(config, env.microsoft if env else None)
        except MailConfigError as error:
            view.mode = "error"
            view.problem = str(error)
            return None, view
        view.mode = "smtp_imap"
        return mail, view

    def save(self, config: MailUpdate) -> None:
        with self.sessions() as session:
            workspace = read_workspace(session) if self.settings.is_production else None
            if not self.sender(workspace, config.sender):
                raise MailConfigError("invalid_settings")
            save_config(session, config, self.settings.mail_secret_key())

    def _policy(self) -> Settings:
        with self.sessions() as session:
            return read_settings(session)

    def adapters(self) -> dict[Channel, ActionAdapter]:
        mail, view = self.resolve()
        transport = mail or self.gmail or self.local
        disabled = None
        if view.mode == "error":
            disabled = view.problem
        elif mail is not None and not self.settings.is_production:
            disabled = "real_email_requires_demo_mode_off"
        live = self.settings.is_production
        sender = mail.config.sender if mail is not None else self.sender(self.workspace())
        if live and (disabled or transport is self.local or not sender):
            return {}
        return {
            channel: adapter
            for channel, adapter in build_email_adapters(
                transport,
                self._policy,
                sender,
                self.ledger,
                True if live else self.settings.email_ai_disclosure,
                recipient_policy=self.settings.mode,
                attachment_loader=self._attachment if live else None,
                disabled=disabled,
            ).items()
        }

    def _attachment(self, document_id: str, expected_sha: str, kind: str) -> tuple[str, bytes]:
        with self.sessions() as session:
            row = session.execute(
                select(documents.c.filename, documents.c.sha256).where(
                    documents.c.id == document_id, documents.c.kind == kind
                )
            ).one_or_none()
            if row is None or row.sha256 != expected_sha:
                raise ValueError("document changed")
            suspicious: ScalarResult[Any] = session.scalars(
                select(facts.c.value).where(
                    facts.c.document_id == document_id,
                    facts.c.field == FactField.SECURITY_SUSPICIOUS.value,
                )
            )
            if any(suspicious):
                raise ValueError("quarantined document")
            original = session.scalars(
                select(events.c.payload["original_filename"].as_string())
                .where(
                    events.c.type == EventType.INTAKE_DOCUMENT_RECEIVED.value,
                    events.c.payload["document_id"].as_string() == document_id,
                )
                .order_by(events.c.seq)
            ).first()
        path = Path(row.filename)
        with path.open("rb") as stream:
            content = stream.read(10 * 1024 * 1024 + 1)
        if len(content) > 10 * 1024 * 1024 or hashlib.sha256(content).hexdigest() != expected_sha:
            raise ValueError("invalid document")
        return original or path.name, content

    def check(self, case: Case) -> list[dict[str, Any]]:
        _, view = self.resolve()
        if view.mode == "gmail" and self.gmail is not None:
            sender = self.sender(self.workspace())
            if sender:
                return EmailReplyChecker(self.gmail, self.ledger, sender=sender).check(case)
        if view.mode == "local" and not self.settings.is_production:
            return EmailReplyChecker(
                self.local, self.ledger, sender=self.settings.email_sender
            ).check(case)
        return []

    def match_replies(
        self, mail: InternetMail, case: Case, batch: Iterable[EmailMessage]
    ) -> list[dict[str, Any]]:
        return EmailReplyChecker(mail, self.ledger, sender=mail.config.sender).check_messages(
            case, batch, require_reference=True
        )
