"""Import endpoints: CSV/Excel fleet & people, batch/ZIP invoices, manual linking, OCR status."""

from __future__ import annotations

import asyncio
import json
import logging
import zipfile
import zlib
from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, insert, select, update
from sqlalchemy.orm import Session

from app.api.dependencies import get_app_settings, get_session, require_admin, require_session
from app.api.routers.intake import get_intake
from app.contracts.enums import EventType, FactField, FactSource, VerdictValue
from app.core import tables
from app.core.auth import Operator
from app.core.journal import append_event
from app.core.settings import AppSettings
from app.core.warranty import inventory_verdict, rules_engine, stored_inventory
from app.core.workspace import Workspace, read_workspace
from app.ingestion.local_ocr import LOW_CONFIDENCE_THRESHOLD, get_ocr_status
from app.ingestion.tabular import (
    EQUIPMENT_FIELDS,
    EQUIPMENT_REQUIRED,
    MAX_TABULAR_BYTES,
    PEOPLE_FIELDS,
    PEOPLE_REQUIRED,
    ImportKind,
    TabularImportError,
    commit_equipment_import,
    commit_people_import,
    parse_tabular_file,
    preview_equipment_import,
    preview_people_import,
    render_csv_template,
    suggest_mapping,
)
from app.intake.documents import MAX_DOCUMENT_BYTES, InvalidDocument
from app.rules import DEFAULT_RULES_DIR, load_rules

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/import", tags=["import"])

MAX_BATCH_FILES = 100
MAX_BATCH_REQUEST_BYTES = 60 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 50 * 1024 * 1024
SUPPORTED_INVOICE_SUFFIXES = {".pdf", ".xml", ".jpg", ".jpeg", ".png"}


class OcrStatusResponse(BaseModel):
    tesseract_installed: bool
    tesseract_version: str | None
    tesseract_languages: list[str]
    fra_available: bool
    eng_available: bool
    mistral_configured: bool
    ocrmypdf_installed: bool
    active_engine: Literal["mistral", "tesseract", "none"]
    detail: str
    fix_hint: str | None = None


class ParseTabularResponse(BaseModel):
    filename: str
    kind: ImportKind
    headers: list[str]
    sample_rows: list[list[str]]
    total_rows: int
    suggested_mapping: dict[str, str]
    target_fields: list[str]
    required_fields: list[str]


class PreviewRowResponse(BaseModel):
    row_number: int
    status: Literal["valid", "duplicate", "error"]
    errors: list[str]
    warnings: list[str]
    data: dict[str, Any]


class ImportPreviewResponse(BaseModel):
    kind: ImportKind
    total_rows: int
    valid_count: int
    duplicate_count: int
    error_count: int
    rows: list[PreviewRowResponse]


class ImportReportResponse(BaseModel):
    kind: ImportKind
    total_rows: int
    created: int
    duplicates: int
    errors: int
    created_ids: list[str]
    rows: list[PreviewRowResponse]
    warranty_summary: dict[str, int] = Field(default_factory=dict)


class FactReviewItem(BaseModel):
    id: str
    field: str
    value: Any
    confidence: float
    source: str
    page: int | None = None
    excerpt: str = ""
    needs_confirmation: bool = False


class BatchItemResult(BaseModel):
    filename: str
    status: Literal[
        "queued",
        "processing",
        "extracted",
        "pending_extraction",
        "quarantined",
        "duplicate",
        "error",
    ]
    document_id: str | None = None
    duplicate: bool = False
    reason: str | None = None
    ocr_engine: str | None = None
    facts_count: int = 0
    link_status: str | None = None
    link_reason: str | None = None
    equipment_id: str | None = None
    candidate_equipment_ids: list[str] = Field(default_factory=list)
    low_confidence_facts: list[FactReviewItem] = Field(default_factory=list)
    error: str | None = None


class BatchStartResponse(BaseModel):
    batch_id: str
    total: int


class BatchStatusResponse(BaseModel):
    batch_id: str
    status: Literal["running", "completed", "failed"]
    total: int
    done: int
    progress: int
    items: list[BatchItemResult]


class LinkDocumentRequest(BaseModel):
    equipment_id: str


class LinkDocumentResponse(BaseModel):
    document_id: str
    equipment_id: str
    verdict: VerdictValue
    warranty_end: str | None = None
    days_left: int | None = None


class ConfirmFactRequest(BaseModel):
    value: Any | None = None


class ConfirmFactResponse(BaseModel):
    fact_id: str
    field: str
    value: Any
    confidence: float
    source: str


class DocumentReviewResponse(BaseModel):
    document_id: str
    equipment_id: str | None = None
    link_status: str
    candidate_equipment_ids: list[str] = Field(default_factory=list)
    ocr_engine: str = "none"
    facts: list[FactReviewItem]


async def _parse_multipart(
    request: Request, *, max_bytes: int
) -> tuple[dict[str, str], list[tuple[str, str, bytes]]]:
    content_type = request.headers.get("content-type", "")
    if not content_type.lower().startswith("multipart/form-data;"):
        raise HTTPException(status_code=415, detail="multipart/form-data requis")
    if "\r" in content_type or "\n" in content_type or len(content_type) > 1024:
        raise HTTPException(status_code=400, detail="En-tête multipart invalide")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > max_bytes + 65536:
            raise HTTPException(status_code=413, detail="Requête trop volumineuse")
    message = BytesParser(policy=policy.default).parsebytes(
        b"Content-Type: " + content_type.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
    )
    if not message.is_multipart() or message.defects:
        raise HTTPException(status_code=400, detail="Corps multipart invalide")

    fields: dict[str, str] = {}
    files: list[tuple[str, str, bytes]] = []
    for part in message.iter_parts():
        if part.is_multipart() or part.defects:
            raise HTTPException(status_code=400, detail="Partie multipart invalide")
        part_name = part.get_param("name", header="content-disposition")
        if not isinstance(part_name, str):
            continue
        payload = part.get_payload(decode=True)
        if not isinstance(payload, bytes):
            continue
        filename = part.get_filename()
        if filename is not None:
            files.append((part_name, filename, payload))
        else:
            fields[part_name] = payload.decode("utf-8", errors="replace").strip()
    return fields, files


def _parse_kind(raw: str | None) -> ImportKind:
    value = (raw or "equipment").strip().lower()
    if value == "equipment":
        return "equipment"
    if value == "people":
        return "people"
    raise HTTPException(status_code=400, detail="Type d'import invalide (equipment ou people)")


def _parse_mapping(raw: str | None) -> dict[str, str]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail="Correspondance de colonnes JSON invalide"
        ) from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail="La correspondance doit être un objet JSON")
    return {
        str(k): str(v)
        for k, v in parsed.items()
        if isinstance(k, str) and isinstance(v, str) and v.strip()
    }


def _extract_batch_files(files: list[tuple[str, str, bytes]]) -> list[tuple[str, bytes]]:
    extracted: list[tuple[str, bytes]] = []
    total_uncompressed = 0

    for _field_name, filename, content in files:
        if not filename:
            continue
        suffix = Path(filename).suffix.lower()
        if suffix == ".zip":
            try:
                with zipfile.ZipFile(BytesIO(content)) as archive:
                    for info in archive.infolist():
                        if info.is_dir():
                            continue
                        member_path = info.filename.replace("\\", "/")
                        if (
                            member_path.startswith("/")
                            or ".." in Path(member_path).parts
                            or "__MACOSX" in Path(member_path).parts
                        ):
                            continue
                        leaf_name = Path(member_path).name
                        if not leaf_name or leaf_name.startswith("."):
                            continue
                        if Path(leaf_name).suffix.lower() not in SUPPORTED_INVOICE_SUFFIXES:
                            continue
                        if info.file_size > MAX_DOCUMENT_BYTES:
                            raise HTTPException(
                                status_code=413,
                                detail=f"Fichier dans l'archive supérieur à 10 Mo : {leaf_name}",
                            )
                        total_uncompressed += info.file_size
                        if total_uncompressed > MAX_ZIP_TOTAL_BYTES:
                            raise HTTPException(
                                status_code=413,
                                detail=(
                                    "Archive ZIP trop volumineuse après décompression (max 50 Mo)"
                                ),
                            )
                        if len(extracted) >= MAX_BATCH_FILES:
                            raise HTTPException(
                                status_code=413,
                                detail=f"Trop de fichiers dans le lot (max {MAX_BATCH_FILES})",
                            )
                        extracted.append((leaf_name, archive.read(info)))
            except HTTPException:
                raise
            except (zipfile.BadZipFile, RuntimeError, EOFError, OSError, zlib.error) as exc:
                raise HTTPException(
                    status_code=400, detail=f"Archive ZIP invalide : {filename}"
                ) from exc
        else:
            if len(extracted) >= MAX_BATCH_FILES:
                raise HTTPException(
                    status_code=413,
                    detail=f"Trop de fichiers dans le lot (max {MAX_BATCH_FILES})",
                )
            extracted.append((Path(filename.replace("\\", "/")).name, content))

    if not extracted:
        raise HTTPException(
            status_code=400,
            detail="Aucun fichier valide trouvé (.pdf, .xml, .jpg, .png ou .zip)",
        )
    return extracted


def _load_document_review_facts(session: Session, document_id: str) -> list[FactReviewItem]:
    rows = (
        session.execute(
            select(tables.facts)
            .where(tables.facts.c.document_id == document_id)
            .order_by(tables.facts.c.id)
        )
        .mappings()
        .all()
    )
    items: list[FactReviewItem] = []
    for row in rows:
        prov = row["provenance"] if isinstance(row["provenance"], dict) else {}
        conf = float(row["confidence"])
        items.append(
            FactReviewItem(
                id=str(row["id"]),
                field=str(row["field"]),
                value=row["value"],
                confidence=conf,
                source=str(row["source"]),
                page=prov.get("page") if isinstance(prov.get("page"), int) else None,
                excerpt=str(prov.get("excerpt", "")),
                needs_confirmation=(
                    conf < LOW_CONFIDENCE_THRESHOLD
                    and str(row["source"]) != FactSource.HUMAN.value
                    and str(row["field"]) != "security.suspicious"
                ),
            )
        )
    return items


def _require_workspace_ready(session: Session, app_settings: AppSettings) -> Workspace | None:
    if not app_settings.is_production:
        return None
    configured = read_workspace(session)
    if configured is None:
        raise HTTPException(status_code=409, detail="Workspace setup required")
    return configured


@router.get("/ocr/status", response_model=OcrStatusResponse)
def ocr_status(_operator: Operator = Depends(require_session)) -> OcrStatusResponse:
    return OcrStatusResponse.model_validate(get_ocr_status().to_dict())


@router.get("/templates/{kind}")
def download_template(
    kind: ImportKind,
    session: Session = Depends(get_session),
    app_settings: AppSettings = Depends(get_app_settings),
    _operator: Operator = Depends(require_session),
) -> Response:
    configured = _require_workspace_ready(session, app_settings)
    email_domain = configured.email_domain if configured is not None else "entreprise.fr"
    content = render_csv_template(kind, email_domain=email_domain)
    filename = "modele_parc.csv" if kind == "equipment" else "modele_personnes.csv"
    return Response(
        content="\ufeff" + content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/parse", response_model=ParseTabularResponse)
async def parse_tabular(
    request: Request,
    session: Session = Depends(get_session),
    app_settings: AppSettings = Depends(get_app_settings),
    _operator: Operator = Depends(require_admin),
) -> ParseTabularResponse:
    fields, files = await _parse_multipart(request, max_bytes=MAX_TABULAR_BYTES)
    _require_workspace_ready(session, app_settings)
    if not files:
        raise HTTPException(status_code=400, detail="Fichier CSV ou Excel requis")
    kind = _parse_kind(fields.get("kind"))
    _part, filename, content = files[0]
    try:
        table = await asyncio.to_thread(parse_tabular_file, filename, content)
    except TabularImportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return ParseTabularResponse(
        filename=Path(filename.replace("\\", "/")).name,
        kind=kind,
        headers=table.headers,
        sample_rows=table.rows[:5],
        total_rows=table.total_rows,
        suggested_mapping=suggest_mapping(kind, table.headers),
        target_fields=list(EQUIPMENT_FIELDS if kind == "equipment" else PEOPLE_FIELDS),
        required_fields=sorted(EQUIPMENT_REQUIRED if kind == "equipment" else PEOPLE_REQUIRED),
    )


@router.post("/preview", response_model=ImportPreviewResponse)
async def preview_tabular(
    request: Request,
    session: Session = Depends(get_session),
    app_settings: AppSettings = Depends(get_app_settings),
    _operator: Operator = Depends(require_admin),
) -> ImportPreviewResponse:
    fields, files = await _parse_multipart(request, max_bytes=MAX_TABULAR_BYTES)
    _require_workspace_ready(session, app_settings)
    if not files:
        raise HTTPException(status_code=400, detail="Fichier CSV ou Excel requis")
    kind = _parse_kind(fields.get("kind"))
    mapping = _parse_mapping(fields.get("mapping"))
    _part, filename, content = files[0]
    try:
        table = await asyncio.to_thread(parse_tabular_file, filename, content)
    except TabularImportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    if not mapping:
        mapping = suggest_mapping(kind, table.headers)
    preview = (
        preview_equipment_import(session, table, mapping)
        if kind == "equipment"
        else preview_people_import(session, table, mapping)
    )
    return ImportPreviewResponse(
        kind=preview.kind,
        total_rows=preview.total_rows,
        valid_count=preview.valid_count,
        duplicate_count=preview.duplicate_count,
        error_count=preview.error_count,
        rows=[
            PreviewRowResponse(
                row_number=row.row_number,
                status=row.status,
                errors=row.errors,
                warnings=row.warnings,
                data=row.data,
            )
            for row in preview.rows
        ],
    )


@router.post("/commit", response_model=ImportReportResponse)
async def commit_tabular(
    request: Request,
    session: Session = Depends(get_session),
    app_settings: AppSettings = Depends(get_app_settings),
    _operator: Operator = Depends(require_admin),
) -> ImportReportResponse:
    fields, files = await _parse_multipart(request, max_bytes=MAX_TABULAR_BYTES)
    _require_workspace_ready(session, app_settings)
    if not files:
        raise HTTPException(status_code=400, detail="Fichier CSV ou Excel requis")
    kind = _parse_kind(fields.get("kind"))
    mapping = _parse_mapping(fields.get("mapping"))
    _part, filename, content = files[0]
    clean_name = Path(filename.replace("\\", "/")).name
    try:
        table = await asyncio.to_thread(parse_tabular_file, clean_name, content)
    except TabularImportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    if not mapping:
        mapping = suggest_mapping(kind, table.headers)
    try:
        if kind == "equipment":
            engine = rules_engine(request.app, session=session)
            rules = request.app.state.services.get("rules") or load_rules(DEFAULT_RULES_DIR)
            report = commit_equipment_import(
                session, clean_name, table, mapping, rules_engine=engine, rules=rules
            )
        else:
            report = commit_people_import(session, table, mapping)
        session.commit()
    except Exception:
        session.rollback()
        raise
    return ImportReportResponse(
        kind=report.kind,
        total_rows=report.total_rows,
        created=report.created,
        duplicates=report.duplicates,
        errors=report.errors,
        created_ids=report.created_ids,
        rows=[
            PreviewRowResponse(
                row_number=row.row_number,
                status=row.status,
                errors=row.errors,
                warnings=row.warnings,
                data=row.data,
            )
            for row in report.rows
        ],
        warranty_summary=report.warranty_summary,
    )


async def _process_invoice_batch(
    application: Any,
    batch_id: str,
    intake_service: Any,
    items: list[tuple[str, bytes]],
) -> None:
    batch: dict[str, Any] = application.state.import_batches[batch_id]
    try:
        for idx, (filename, content) in enumerate(items):
            batch["items"][idx]["status"] = "processing"
            with application.state.session_factory() as session:
                try:
                    result = await intake_service.documents.ingest_async(session, filename, content)
                    session.commit()
                    doc_id = str(result.get("document_id", ""))
                    duplicate = bool(result.get("duplicate", False))
                    state = str(result.get("state", "pending_extraction"))
                    review_facts = (
                        _load_document_review_facts(session, doc_id)
                        if doc_id and not duplicate
                        else []
                    )
                    low_conf = [f.model_dump() for f in review_facts if f.needs_confirmation]
                    batch["items"][idx].update(
                        {
                            "status": "duplicate" if duplicate else state,
                            "document_id": doc_id or None,
                            "duplicate": duplicate,
                            "reason": str(result["reason"]) if result.get("reason") else None,
                            "ocr_engine": str(result.get("ocr_engine", "none")),
                            "facts_count": int(result.get("facts", 0))
                            if isinstance(result.get("facts"), int)
                            else 0,
                            "link_status": str(result["link_status"])
                            if result.get("link_status")
                            else None,
                            "link_reason": str(result["link_reason"])
                            if result.get("link_reason")
                            else None,
                            "equipment_id": str(result["equipment_id"])
                            if result.get("equipment_id")
                            else None,
                            "candidate_equipment_ids": list(
                                cast(list[str], result.get("candidate_equipment_ids", []))
                            ),
                            "low_confidence_facts": low_conf,
                        }
                    )
                except InvalidDocument as exc:
                    session.rollback()
                    batch["items"][idx].update({"status": "error", "error": str(exc)})
                except Exception as exc:
                    session.rollback()
                    logger.warning("Batch item %s failed: %s", filename, type(exc).__name__)
                    batch["items"][idx].update(
                        {"status": "error", "error": f"Erreur d'extraction ({type(exc).__name__})"}
                    )
            batch["done"] = idx + 1
            batch["progress"] = round((idx + 1) * 100 / max(1, len(items)))
        batch["status"] = "completed"
    except Exception:
        logger.exception("Invoice batch %s failed", batch_id)
        batch["status"] = "failed"


@router.post("/invoices/batch", response_model=BatchStartResponse, status_code=202)
async def start_invoice_batch(
    request: Request,
    _operator: Operator = Depends(require_session),
) -> BatchStartResponse:
    _fields, files = await _parse_multipart(request, max_bytes=MAX_BATCH_REQUEST_BYTES)
    if not files:
        raise HTTPException(status_code=400, detail="Au moins un fichier ou une archive ZIP requis")
    extracted_items = _extract_batch_files(files)
    batch_id = str(uuid4())
    intake_service = get_intake(request)
    if not hasattr(request.app.state, "import_batches"):
        request.app.state.import_batches = {}
    if not hasattr(request.app.state, "import_tasks"):
        request.app.state.import_tasks = set()
    request.app.state.import_batches[batch_id] = {
        "batch_id": batch_id,
        "status": "running",
        "total": len(extracted_items),
        "done": 0,
        "progress": 0,
        "items": [
            BatchItemResult(filename=name, status="queued").model_dump()
            for name, _content in extracted_items
        ],
    }
    task = asyncio.create_task(
        _process_invoice_batch(request.app, batch_id, intake_service, extracted_items)
    )
    request.app.state.import_tasks.add(task)
    task.add_done_callback(request.app.state.import_tasks.discard)
    return BatchStartResponse(batch_id=batch_id, total=len(extracted_items))


@router.get("/invoices/batch/{batch_id}", response_model=BatchStatusResponse)
def get_invoice_batch(batch_id: str, request: Request) -> BatchStatusResponse:
    batches: dict[str, Any] = getattr(request.app.state, "import_batches", {})
    state = batches.get(batch_id)
    if state is None:
        raise HTTPException(status_code=404, detail="Lot d'import introuvable")
    return BatchStatusResponse.model_validate(state)


@router.post("/documents/{document_id}/link", response_model=LinkDocumentResponse)
def link_document_to_equipment(
    document_id: str,
    body: LinkDocumentRequest,
    request: Request,
    session: Session = Depends(get_session),
    _operator: Operator = Depends(require_session),
) -> LinkDocumentResponse:
    doc = session.execute(
        select(tables.documents.c.id).where(tables.documents.c.id == document_id)
    ).first()
    if doc is None:
        raise HTTPException(status_code=404, detail="Document introuvable")
    eq_row = session.execute(
        select(tables.equipment).where(tables.equipment.c.id == body.equipment_id)
    ).first()
    if eq_row is None:
        raise HTTPException(status_code=404, detail="Équipement introuvable")

    session.execute(
        delete(tables.equipment_documents).where(
            tables.equipment_documents.c.document_id == document_id
        )
    )
    session.execute(
        insert(tables.equipment_documents).values(
            equipment_id=body.equipment_id, document_id=document_id
        )
    )
    session.execute(
        update(tables.facts)
        .where(tables.facts.c.document_id == document_id)
        .values(equipment_id=body.equipment_id)
    )
    session.commit()

    all_equipment, facts_by_eq, rights = stored_inventory(session)
    target = next((item for item in all_equipment if str(item.id) == body.equipment_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Équipement introuvable")
    engine = rules_engine(request.app, session=session)
    rules = request.app.state.services.get("rules") or load_rules(DEFAULT_RULES_DIR)
    verdict, dates = inventory_verdict(
        engine, target, facts_by_eq.get(target.id, []), rules, rights
    )
    end = dates.get("warranty_end")
    days_left = (end - request.app.state.app_settings.today).days if end else None
    return LinkDocumentResponse(
        document_id=document_id,
        equipment_id=body.equipment_id,
        verdict=verdict.value,
        warranty_end=end.isoformat() if end else None,
        days_left=days_left,
    )


@router.post("/facts/{fact_id}/confirm", response_model=ConfirmFactResponse)
def confirm_fact(
    fact_id: str,
    body: ConfirmFactRequest,
    session: Session = Depends(get_session),
    operator: Operator = Depends(require_session),
) -> ConfirmFactResponse:
    row = (
        session.execute(select(tables.facts).where(tables.facts.c.id == fact_id)).mappings().first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Fait introuvable")
    document_id = row["document_id"]
    if row["field"] == FactField.SECURITY_SUSPICIOUS.value:
        raise HTTPException(
            status_code=409,
            detail=(
                "Les faits de sécurité ou d’un document en quarantaine ne peuvent pas être "
                "modifiés."
            ),
        )
    if document_id is not None:
        quarantine_state = session.execute(
            select(tables.events.c.payload["state"].as_string())
            .where(
                tables.events.c.type == EventType.INTAKE_DOCUMENT_RECEIVED.value,
                tables.events.c.payload["document_id"].as_string() == document_id,
            )
            .order_by(tables.events.c.seq.desc())
            .limit(1)
        ).scalar_one_or_none()
        security_fact = session.execute(
            select(tables.facts.c.id).where(
                tables.facts.c.document_id == document_id,
                tables.facts.c.field == FactField.SECURITY_SUSPICIOUS.value,
            )
        ).first()
        if quarantine_state == "quarantined" or security_fact is not None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Les faits de sécurité ou d’un document en quarantaine ne peuvent pas être "
                    "modifiés."
                ),
            )
    new_value = body.value if body.value is not None else row["value"]
    session.execute(
        update(tables.facts)
        .where(tables.facts.c.id == fact_id)
        .values(value=new_value, confidence=1.0, source=FactSource.HUMAN.value)
    )
    append_event(
        session,
        EventType.FACT_CORRECTED,
        actor=f"human:{operator.person_id}",
        payload={
            "fact_id": fact_id,
            "document_id": row["document_id"],
            "field": row["field"],
            "previous_value": row["value"],
            "value": new_value,
            "confirmed": True,
        },
    )
    session.commit()
    return ConfirmFactResponse(
        fact_id=fact_id,
        field=str(row["field"]),
        value=new_value,
        confidence=1.0,
        source=FactSource.HUMAN.value,
    )


@router.get("/documents/{document_id}/review", response_model=DocumentReviewResponse)
def get_document_review(
    document_id: str,
    session: Session = Depends(get_session),
) -> DocumentReviewResponse:
    doc = session.execute(
        select(tables.documents.c.id).where(tables.documents.c.id == document_id)
    ).first()
    if doc is None:
        raise HTTPException(status_code=404, detail="Document introuvable")
    link_row = session.execute(
        select(tables.equipment_documents.c.equipment_id).where(
            tables.equipment_documents.c.document_id == document_id
        )
    ).first()
    receipts: list[Any] = list(
        session.execute(
            select(tables.events.c.payload)
            .where(
                tables.events.c.type == EventType.INTAKE_DOCUMENT_RECEIVED.value,
                tables.events.c.payload["document_id"].as_string() == document_id,
            )
            .order_by(tables.events.c.seq.desc())
        )
        .scalars()
        .all()
    )
    latest_payload = receipts[0] if receipts and isinstance(receipts[0], dict) else {}
    raw_candidates = latest_payload.get("candidate_equipment_ids", [])
    candidates = [str(item) for item in raw_candidates] if isinstance(raw_candidates, list) else []
    equipment_id = str(link_row.equipment_id) if link_row is not None else None
    return DocumentReviewResponse(
        document_id=document_id,
        equipment_id=equipment_id,
        link_status="linked" if equipment_id else "unlinked",
        candidate_equipment_ids=candidates,
        ocr_engine=str(latest_payload.get("ocr_engine", "none")),
        facts=_load_document_review_facts(session, document_id),
    )
