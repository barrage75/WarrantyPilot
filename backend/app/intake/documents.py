import hashlib
import logging
import os
import re
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote
from uuid import UUID

from lxml import etree
from PIL import Image
from pypdf import PdfReader
from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from app.contracts.enums import DocumentKind, DocumentSource, EventType, FactField
from app.contracts.models import Document, Fact
from app.core.journal import append_event
from app.core.tables import (
    documents,
    equipment,
    equipment_documents,
    equipment_suppliers,
    facts,
    suppliers,
)
from app.ingestion.controls.duplicates import find_duplicates, normalize
from app.ingestion.controls.suspicious import (
    SuspicionReport,
    detect_suspicious,
    scan_text,
    security_fact,
)
from app.ingestion.local_ocr import OcrUnavailableError
from app.ingestion.pdf_executor import run_pdf_task
from app.ingestion.registry import ExtractorRegistry

MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
type PreparedDocument = tuple[str, str, Document, SuspicionReport, list[Fact], str, str]
IMAGE_MIMES = {"image/jpeg", "image/png"}
logger = logging.getLogger(__name__)


class InvalidDocument(ValueError):
    def __init__(self, detail: str, status_code: int = 415) -> None:
        super().__init__(detail)
        self.status_code = status_code


def safe_filename(filename: str) -> str:
    decoded = unquote(filename)
    if (
        not filename
        or any(c in decoded for c in ("/", "\\", "\x00", ":"))
        or decoded in {".", ".."}
        or any(ord(c) < 32 for c in decoded)
    ):
        raise InvalidDocument("Nom de fichier interdit", 400)
    cleaned = re.sub(r"[^\w. -]", "_", filename, flags=re.ASCII).strip(" .")
    if not cleaned or len(cleaned) > 180:
        raise InvalidDocument("Nom de fichier invalide", 400)
    return cleaned


def inspect_document(filename: str, content: bytes) -> tuple[str, str, bool]:
    name = safe_filename(filename)
    if len(content) > MAX_DOCUMENT_BYTES:
        raise InvalidDocument("Document supérieur à 10 Mo", 413)
    suffix = Path(name).suffix.lower()
    if content.startswith(b"%PDF-") and suffix == ".pdf":
        try:
            reader = PdfReader(BytesIO(content))
            structured = any(
                name.lower() in {"factur-x.xml", "zugferd-invoice.xml"}
                for name in reader.attachments
            )
            if not reader.pages:
                raise ValueError("PDF vide")
        except Exception as exc:
            raise InvalidDocument("PDF invalide") from exc
        return name, "application/pdf", structured
    if suffix == ".xml" and content.lstrip(b"\xef\xbb\xbf \r\n\t").startswith(b"<"):
        try:
            root = etree.fromstring(
                content,
                etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False),
            )
            if root.getroottree().docinfo.doctype:
                raise ValueError("DTD interdite")
            if etree.QName(root).localname not in {"Invoice", "CrossIndustryInvoice"}:
                raise ValueError("Facture UBL ou CII attendue")
        except (ValueError, etree.XMLSyntaxError) as exc:
            raise InvalidDocument("Facture XML invalide") from exc
        return name, "application/xml", True
    if suffix in {".jpg", ".jpeg"} and content.startswith(b"\xff\xd8\xff"):
        try:
            with Image.open(BytesIO(content)) as img:
                img.verify()
        except Exception as exc:
            raise InvalidDocument("Image JPEG invalide") from exc
        return name, "image/jpeg", False
    if suffix == ".png" and content.startswith(b"\x89PNG\r\n\x1a\n"):
        try:
            with Image.open(BytesIO(content)) as img:
                img.verify()
        except Exception as exc:
            raise InvalidDocument("Image PNG invalide") from exc
        return name, "image/png", False
    raise InvalidDocument("Seuls les PDF, factures XML et images JPG/PNG sont acceptés")


def _pdf_has_embedded_text(content: bytes) -> bool:
    try:
        reader = PdfReader(BytesIO(content))
        extracted = "".join((page.extract_text() or "") for page in reader.pages).strip()
        return len(extracted) >= 20
    except Exception:
        return False


def _parse_iso_date(value: object) -> date | None:
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


async def inspect_document_async(filename: str, content: bytes) -> tuple[str, str, bool]:
    return await run_pdf_task(inspect_document, filename, content)


class DocumentIntake:
    def __init__(self, root: Path, registry: ExtractorRegistry | None = None) -> None:
        self.root = root
        self.registry = registry or ExtractorRegistry()

    def ingest(
        self,
        session: Session,
        filename: str,
        content: bytes,
        *,
        source: DocumentSource = DocumentSource.UPLOAD,
    ) -> dict[str, object]:
        name, mime, structured = inspect_document(filename, content)
        sha = hashlib.sha256(content).hexdigest()
        duplicate = self._duplicate_sha(session, sha)
        if duplicate is not None:
            return duplicate
        document = self._new_document(name, sha, mime, structured, source)
        report, extracted, state, ocr_engine = self._extract_content(
            document, content, mime, structured
        )
        return self._store_document(
            session, name, source, sha, document, report, extracted, state, content, ocr_engine
        )

    async def ingest_async(
        self,
        session: Session,
        filename: str,
        content: bytes,
        *,
        source: DocumentSource = DocumentSource.UPLOAD,
        inspection: tuple[str, str, bool] | None = None,
    ) -> dict[str, object]:
        prepared = await self.prepare(filename, content, source=source, inspection=inspection)
        return self.store_prepared(session, content, source, prepared)

    async def prepare(
        self,
        filename: str,
        content: bytes,
        *,
        source: DocumentSource,
        inspection: tuple[str, str, bool] | None = None,
    ) -> PreparedDocument:
        def extract() -> PreparedDocument:
            name, mime, structured = inspection or inspect_document(filename, content)
            sha = hashlib.sha256(content).hexdigest()
            document = self._new_document(name, sha, mime, structured, source)
            report, extracted, state, ocr_engine = self._extract_content(
                document, content, mime, structured
            )
            return name, sha, document, report, extracted, state, ocr_engine

        return await run_pdf_task(extract)

    def store_prepared(
        self,
        session: Session,
        content: bytes,
        source: DocumentSource,
        prepared: PreparedDocument,
    ) -> dict[str, object]:
        name, sha, document, report, extracted, state, ocr_engine = prepared
        duplicate = self._duplicate_sha(session, sha)
        if duplicate is not None:
            return duplicate
        return self._store_document(
            session, name, source, sha, document, report, extracted, state, content, ocr_engine
        )

    @staticmethod
    def _duplicate_sha(session: Session, sha: str) -> dict[str, object] | None:
        previous = session.execute(select(documents.c.id).where(documents.c.sha256 == sha)).first()
        if previous is None:
            return None
        return {"document_id": str(previous.id), "duplicate": True, "reason": "sha256"}

    @staticmethod
    def _new_document(
        name: str,
        sha: str,
        mime: str,
        structured: bool,
        source: DocumentSource,
    ) -> Document:
        return Document(
            kind=DocumentKind.INVOICE,
            filename=name,
            sha256=sha,
            mime=mime,
            source=DocumentSource.FACTURX if structured else source,
        )

    def _extract_content(
        self,
        document: Document,
        content: bytes,
        mime: str,
        structured: bool,
    ) -> tuple[SuspicionReport, list[Fact], str, str]:
        report = (
            detect_suspicious(content)
            if mime == "application/pdf"
            else SuspicionReport(False, [])
            if mime in IMAGE_MIMES
            else scan_text(content.decode("utf-8", errors="replace"))
        )
        extracted = security_fact(document, report)
        state = "quarantined" if report.suspicious else "extracted"
        ocr_engine = "none"
        # Never give suspicious documents to an LLM. Structured XML is data only.
        if structured:
            ocr_engine = "structured"
            try:
                extracted = self.registry.extract(document, content)
            except Exception as exc:
                logger.warning("Intake structured extraction failed: %s", type(exc).__name__)
                state = "quarantined" if report.suspicious else "pending_extraction"
            if report.suspicious and not any(f.field == "security.suspicious" for f in extracted):
                extracted.extend(security_fact(document, report))
        elif not report.suspicious and os.getenv("MISTRAL_API_KEY"):
            ocr_engine = "mistral"
            try:
                extracted = self.registry.extract(document, content)
            except Exception as exc:
                logger.warning("Intake Mistral extraction failed: %s", type(exc).__name__)
                state = "pending_extraction"
        elif not report.suspicious and (
            mime in IMAGE_MIMES
            or (mime == "application/pdf" and not _pdf_has_embedded_text(content))
        ):
            try:
                extracted = self.registry.extract_local_ocr(document, content)
                ocr_engine = "tesseract"
                non_security = [f for f in extracted if f.field != "security.suspicious"]
                if not non_security:
                    state = "pending_extraction"
            except OcrUnavailableError:
                logger.info("Local OCR unavailable for %s", document.filename)
                state = "pending_extraction"
                ocr_engine = "none"
            except Exception as exc:
                logger.warning("Local OCR extraction failed: %s", type(exc).__name__)
                state = "pending_extraction"
                ocr_engine = "none"
        elif not report.suspicious and mime == "application/pdf":
            try:
                text_facts = self.registry.extract_text_invoice(document, content)
                non_security = [f for f in text_facts if f.field != "security.suspicious"]
                if non_security:
                    extracted = text_facts
                    ocr_engine = "text"
                else:
                    state = "pending_extraction"
            except Exception as exc:
                logger.warning("Local text extraction failed: %s", type(exc).__name__)
                state = "pending_extraction"
        elif not report.suspicious:
            state = "pending_extraction"
        if any(f.field == "security.suspicious" for f in extracted):
            state = "quarantined"
        return report, extracted, state, ocr_engine

    def _store_document(
        self,
        session: Session,
        name: str,
        source: DocumentSource,
        sha: str,
        document: Document,
        report: SuspicionReport,
        extracted: list[Fact],
        state: str,
        content: bytes,
        ocr_engine: str = "none",
    ) -> dict[str, object]:
        known: list[tuple[Document, list[Fact]]] = []
        for row in session.execute(select(documents)).mappings():
            known_document = Document.model_validate(dict(row))
            known_facts = [
                Fact.model_validate(dict(fact))
                for fact in session.execute(
                    select(facts).where(facts.c.document_id == row["id"])
                ).mappings()
            ]
            known.append((known_document, known_facts))
        duplicates = find_duplicates([*known, (document, extracted)]).duplicates
        duplicate = next((d for d in duplicates if d.document_id == document.id), None)
        if duplicate is not None:
            return {
                "document_id": str(duplicate.kept_document_id),
                "duplicate": True,
                "reason": duplicate.reason,
            }
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / f"{sha}{Path(name).suffix.lower()}"
        # Content addressing prevents client filenames from becoming filesystem paths.
        path.write_bytes(content)
        document.filename = str(path)
        equipment_id, link_reason, candidate_ids = self._match_equipment_with_candidates(
            session, extracted
        )
        linkage: dict[str, object] = {
            "equipment_id": str(equipment_id) if equipment_id is not None else None,
            "link_status": "linked" if equipment_id is not None else "unlinked",
            "link_reason": link_reason,
            "candidate_equipment_ids": candidate_ids,
        }
        session.execute(insert(documents).values(**document.model_dump(mode="json")))
        if equipment_id is not None:
            session.execute(
                insert(equipment_documents).values(
                    equipment_id=str(equipment_id), document_id=str(document.id)
                )
            )
        for fact in extracted:
            fact = fact.model_copy(
                update={
                    "equipment_id": equipment_id,
                    "document_id": document.id,
                    "incident_id": None,
                    "provenance": fact.provenance.model_copy(update={"document_id": document.id}),
                }
            )
            session.execute(insert(facts).values(**fact.model_dump(mode="json")))
            append_event(
                session,
                EventType.FACT_EXTRACTED,
                actor="system",
                payload={"fact_id": str(fact.id), "document_id": str(document.id)},
            )
        append_event(
            session,
            EventType.INTAKE_DOCUMENT_RECEIVED,
            actor="system",
            payload={
                "intake_kind": "document",
                "document_id": str(document.id),
                "original_filename": name,
                "source": source.value,
                "state": state,
                "ocr_engine": ocr_engine,
                "untrusted": True,
                **linkage,
            },
        )
        return {
            "document_id": str(document.id),
            "duplicate": False,
            "state": state,
            "ocr_engine": ocr_engine,
            "suspicious": report.suspicious
            or any(f.field == "security.suspicious" for f in extracted),
            "facts": len(extracted),
            **linkage,
        }

    @staticmethod
    def _match_equipment(session: Session, extracted: list[Fact]) -> tuple[UUID | None, str]:
        equipment_id, reason, _candidates = DocumentIntake._match_equipment_with_candidates(
            session, extracted
        )
        return equipment_id, reason

    @staticmethod
    def _match_equipment_with_candidates(
        session: Session, extracted: list[Fact]
    ) -> tuple[UUID | None, str, list[str]]:
        serials: set[str] = set()
        supplier_names: set[str] = set()
        models: set[str] = set()
        invoice_dates: list[date] = []
        for fact in extracted:
            if fact.confidence < 0.5 or fact.value is None:
                continue
            if fact.field in {"serial", FactField.SERIAL_NUMBER.value} or re.fullmatch(
                r"lines\[\d+\]\.serial", fact.field
            ):
                values = (
                    fact.value
                    if isinstance(fact.value, (list, tuple, set))
                    else re.split(r"[,;|\n]+", str(fact.value))
                )
                serials.update(normalize(str(value)) for value in values if value is not None)
            elif fact.field in {"supplier_name", FactField.RESELLER_NAME.value}:
                supplier_names.add(normalize(str(fact.value)))
            elif fact.field in {"model", FactField.MODEL_NUMBER.value} or re.fullmatch(
                r"lines\[\d+\]\.model", fact.field
            ):
                models.add(normalize(str(fact.value)))
            elif fact.field in {"invoice_date", "purchase_date"}:
                parsed = _parse_iso_date(fact.value)
                if parsed is not None:
                    invoice_dates.append(parsed)
        serials.discard("")
        supplier_names.discard("")
        models.discard("")

        all_equipment = list(
            session.execute(
                select(
                    equipment.c.id, equipment.c.serial, equipment.c.model, equipment.c.purchase_date
                )
            )
        )

        if len(serials) > 1:
            multi_candidates = sorted(
                {str(row.id) for row in all_equipment if normalize(row.serial) in serials}
            )
            return None, "ambiguous_serial", multi_candidates
        if len(supplier_names) > 1:
            return None, "ambiguous_supplier", []

        supplier_matches = {
            str(row.equipment_id)
            for row in session.execute(
                select(equipment_suppliers.c.equipment_id, suppliers.c.name).join(
                    suppliers, equipment_suppliers.c.supplier_id == suppliers.c.id
                )
            )
            if normalize(row.name) in supplier_names
        }
        if serials:
            candidates = {str(row.id) for row in all_equipment if normalize(row.serial) in serials}
            if not candidates:
                return None, "unknown_serial", []
            if supplier_matches:
                candidates &= supplier_matches
                if not candidates:
                    return None, "conflicting_supplier", []
            reason = "serial"
        else:
            model_matches = {
                str(row.id)
                for row in all_equipment
                if models
                and any(
                    model_val == normalize(row.model)
                    or (len(normalize(row.model)) >= 4 and normalize(row.model) in model_val)
                    for model_val in models
                )
            }
            if model_matches:
                candidates = model_matches & supplier_matches if supplier_matches else model_matches
                if not candidates:
                    candidates = model_matches
                reason = "model"
                if len(candidates) > 1 and invoice_dates:
                    date_narrowed = {
                        str(row.id)
                        for row in all_equipment
                        if str(row.id) in candidates
                        and row.purchase_date is not None
                        and any(abs((row.purchase_date - dt).days) <= 7 for dt in invoice_dates)
                    }
                    if date_narrowed:
                        candidates = date_narrowed
                        reason = "model_date"
            else:
                candidates = supplier_matches
                reason = "supplier"
        if len(candidates) == 1:
            matched_id = next(iter(candidates))
            return UUID(matched_id), reason, [matched_id]
        return None, (f"ambiguous_{reason}" if candidates else "unmatched"), sorted(candidates)
