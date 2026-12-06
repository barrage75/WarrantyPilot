import re
from collections.abc import Iterable
from email.errors import MessageError
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from typing import Any, Protocol

from lxml import etree, html

from app.actions.email.ledger import SentLedger
from app.actions.email.transports import MailTransport
from app.contracts.models import Case


def _body(message: EmailMessage) -> str:
    part = message.get_body(preferencelist=("plain", "html"))
    content = part.get_content() if part else ""
    if not isinstance(content, str):
        return ""
    if part is None or part.get_content_type() != "text/html" or not content.strip():
        return content
    root = html.document_fromstring(content, parser=html.HTMLParser(no_network=True))
    for element in root.xpath("//script | //style | //head | //template"):
        element.drop_tree()
    return " ".join(root.itertext())


class ReplyClassifier(Protocol):
    def classify(self, data: dict[str, str]) -> str: ...


class KeywordReplyClassifier:
    def classify(self, data: dict[str, str]) -> str:
        text = data["untrusted_text"].casefold()
        groups = {
            "rejected": (
                "refusé",
                "refusée",
                "rejeté",
                "rejetée",
                "hors garantie",
                "denied",
                "rejected",
                "not covered",
                "not accepted",
                "non accepté",
                "non acceptée",
                "pas accepté",
                "pas acceptée",
                "ne peut pas être accepté",
                "ne peut pas être acceptée",
                "cannot be accepted",
            ),
            "info_requested": (
                "merci de fournir",
                "pourriez-vous",
                "please provide",
                "additional information",
            ),
            "accepted": (
                "accepté",
                "acceptée",
                "approuvé",
                "approuvée",
                "numéro de retour",
                "rma",
                "approved",
                "accepted",
            ),
        }
        return next(
            (
                outcome
                for outcome, words in groups.items()
                if any(re.search(r"\b" + re.escape(word) + r"\b", text) for word in words)
            ),
            "unknown",
        )


class EmailReplyChecker:
    def __init__(
        self,
        transport: MailTransport,
        ledger: SentLedger,
        classifier: ReplyClassifier | None = None,
        sender: str = "garanties@appelia.example",
    ) -> None:
        self.transport, self.ledger = transport, ledger
        self.classifier = classifier or KeywordReplyClassifier()
        self.sender = parseaddr(sender)[1].casefold()

    def check(self, case: Case) -> list[dict[str, Any]]:
        return self.check_messages(case, self.transport.fetch_replies())

    def check_messages(
        self, case: Case, messages: Iterable[EmailMessage], *, require_reference: bool = False
    ) -> list[dict[str, Any]]:
        entries = self.ledger.for_case(str(case.id))
        ids = {entry["message_id"] for entry in entries}
        recipients = {
            entry["message_id"]: str((entry.get("proof") or {}).get("recipient") or "").casefold()
            for entry in entries
            if entry.get("state") == "sent"
        }
        results = []
        for msg in messages:
            if require_reference and (
                len(msg.get_all("Message-ID", [])) != 1
                or not str(msg.get("Message-ID", "")).strip()
            ):
                continue
            addresses = getaddresses([str(header) for header in msg.get_all("From", [])])
            sender = addresses[0][1].casefold() if len(addresses) == 1 else ""
            if str(msg.get("Message-ID", "")) in ids or (self.sender and sender == self.sender):
                continue
            matched = ""
            for header in ("In-Reply-To", "References"):
                references = ids.intersection(re.findall(r"<[^<>]+>", str(msg.get(header, ""))))
                domain = sender.rpartition("@")[2] if "@" in sender else ""
                if references and (
                    not require_reference
                    or (
                        domain
                        and any(
                            recipients.get(ref, "").rpartition("@")[2] == domain
                            for ref in references
                        )
                    )
                ):
                    matched = header
                    break
            if (
                not matched
                and not require_reference
                and str(msg.get("X-WarrantyPilot-Case", "")) == str(case.id)
            ):
                matched = "X-WarrantyPilot-Case"
            if not matched:
                continue
            try:
                text = _body(msg)
            except (LookupError, MessageError, ValueError, etree.ParserError):
                continue
            subject = str(msg.get("Subject", ""))
            data = subject + "\n" + text
            injection = bool(
                re.search(
                    r"ignore (previous|les instructions)|system:|you are now|send an email to|"
                    r"marque comme accepté|classify this as",
                    data,
                    re.I,
                )
            )
            try:
                outcome = self.classifier.classify({"untrusted_text": data})
            except Exception:
                outcome = "unknown"
            if injection or outcome not in {"accepted", "info_requested", "rejected", "unknown"}:
                outcome = "unknown"
            result = {
                "case_id": str(case.id),
                "message_id": str(msg.get("Message-ID", "")),
                "in_reply_to": str(msg.get("In-Reply-To", "")),
                "from": str(msg.get("From", "")),
                "received_at": str(msg.get("Date", "")),
                "subject": subject,
                "outcome": outcome,
                "matched_by": matched,
                "excerpt": text[:1000],
                "untrusted": True,
                "injection_suspected": injection,
            }
            rma = re.search(r"\bRMA\s*[:#-]?\s*([A-Z0-9][A-Z0-9-]*\d[A-Z0-9-]*)", data, re.I)
            if rma:
                result["rma_number"] = rma.group(1)
            results.append(result)
        return results
