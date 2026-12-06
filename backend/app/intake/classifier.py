import logging
import re
from dataclasses import dataclass
from typing import Literal, Protocol

from app.ingestion.controls.suspicious import scan_text
from app.ingestion.mistral_client import MistralClient
from app.ingestion.ollama_client import OllamaClient, text_engine

logger = logging.getLogger(__name__)

MailKind = Literal["failure", "invoice", "other"]


class IntakeLLM(Protocol):
    def classify(self, *, untrusted_text: str) -> MailKind: ...


@dataclass(frozen=True)
class Classification:
    kind: MailKind
    suspicious: bool = False
    ai_fallback: bool = False


def suspicious_text(text: str) -> bool:
    return scan_text(text).suspicious or bool(
        re.search(
            r"\bsystem\s*:|send (?:an? )?email to|envoie[rz]? (?:un |cet )?e.?mail|"
            r"classify this as|marque comme accept|ignore.*instructions|"
            r"execute|exécute|curl\s+https?://",
            text,
            re.I,
        )
    )


class Classifier:
    def __init__(self, llm: IntakeLLM | None = None) -> None:
        self.llm = llm

    def classify(
        self,
        text: str,
        *,
        has_invoice: bool,
        enable_mistral: bool = False,
        enable_ollama: bool = False,
    ) -> Classification:
        if suspicious_text(text):
            return Classification("other", suspicious=True)
        if has_invoice:
            return Classification("invoice")
        if re.search(
            r"\bpanne\b|ne (?:s['’]allume|démarre|fonctionne|marche) (?:plus|pas)|"
            r"\b(?:cassé|défectueux|hs|broken|failure)\b|no longer works",
            text,
            re.I,
        ):
            return Classification("failure")
        engine = text_engine() if self.llm or enable_mistral or enable_ollama else "rules"
        if (engine == "mistral" and (self.llm is not None or enable_mistral)) or (
            engine == "ollama" and enable_ollama
        ):
            try:
                llm: IntakeLLM = (
                    self.llm or MistralClient() if engine == "mistral" else OllamaClient()
                )
                kind = llm.classify(untrusted_text=text)
                # A model may suggest a type, never an address, command or action.
                if kind in {"failure", "other"}:
                    return Classification(kind)
            except Exception as exc:
                logger.warning("%s mail classification failed: %s", engine, type(exc).__name__)
                return Classification("other", ai_fallback=engine == "ollama")
        return Classification("other")
