import re
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import insert, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session

from app.contracts.enums import (
    CaseStatus,
    Channel,
    EventType,
    IncidentKind,
    IncidentReportedVia,
    RealityBadge,
)
from app.contracts.models import utc_now
from app.core.checklists import ensure_data_checklist
from app.core.journal import append_event
from app.core.tables import cases, equipment, incidents

SERIAL_QUESTION = "Quel est le numéro de série de l’équipement concerné ?"


@dataclass(frozen=True)
class SerialClarification:
    description: str
    candidate_ids: tuple[str, ...]


@dataclass(frozen=True)
class FailureReport:
    case_id: str | None
    incident_id: str | None
    equipment_id: str | None
    equipment_label: str | None
    questions: list[str]
    candidate_labels: tuple[str, ...] = ()
    serial_clarification: SerialClarification | None = None


def _equipment_category(text: str) -> str | None:
    folded = text.casefold()
    terms = (
        (("casque", "écouteur", "micro"), "headset"),
        (("ordinateur", "portable", "latitude", "pc"), "laptop"),
        (("écran", "moniteur"), "monitor"),
        (("imprimante", "laserjet"), "printer"),
    )
    for words, category in terms:
        if any(_contains_word(folded, word) for word in words):
            return category
    return None


def _contains_word(folded_text: str, word: str) -> bool:
    return re.search(_word_pattern(word.casefold()), folded_text) is not None


def _word_pattern(word: str) -> str:
    return rf"(?<!\w){re.escape(word)}(?!\w)"


def _named_models(folded_text: str, models: set[str]) -> set[str]:
    matches = [
        (match.start(), match.end(), model)
        for model in models
        if model
        for match in re.finditer(_word_pattern(model), folded_text)
    ]
    return {
        model
        for start, end, model in matches
        if not any(a <= start and end <= b and b - a > end - start for a, b, _ in matches)
    }


def _contains_service_tag(folded_text: str, serial: object) -> bool:
    normalized = str(serial or "").strip()
    return len(normalized) >= 6 and _contains_word(folded_text, normalized)


def _find_candidates(
    rows: list[RowMapping], reporter_id: UUID, text: str
) -> tuple[list[RowMapping], bool]:
    folded_text = text.casefold()
    reporter_rows = [row for row in rows if str(row["assigned_to"]) == str(reporter_id)]
    models = _named_models(folded_text, {str(row["model"]).casefold() for row in rows})
    model_matches = [row for row in rows if str(row["model"]).casefold() in models]
    serial_matches = [
        row for row in model_matches or rows if _contains_service_tag(folded_text, row["serial"])
    ]
    if model_matches:
        own_model_matches = [row for row in model_matches if row in reporter_rows]
        return serial_matches or (
            own_model_matches if len(models) == 1 else []
        ) or model_matches, True
    if serial_matches:
        return serial_matches, False
    category = _equipment_category(text)
    return [row for row in reporter_rows if category is None or row["category"] == category], False


def report_failure(
    session: Session,
    reporter_id: UUID,
    text: str,
    *,
    reported_via: IncidentReportedVia,
    create_unidentified: bool = False,
    badge: RealityBadge = RealityBadge.SIMULATED,
    pending_serial: SerialClarification | None = None,
) -> FailureReport:
    if reported_via not in {IncidentReportedVia.CHAT, IncidentReportedVia.EMAIL}:
        raise ValueError("Unsupported reporting channel")
    rows = (
        session.execute(
            select(
                equipment.c.id,
                equipment.c.brand,
                equipment.c.model,
                equipment.c.serial,
                equipment.c.category,
                equipment.c.assigned_to,
            ).order_by(equipment.c.model, equipment.c.serial)
        )
        .mappings()
        .all()
    )
    description = text.strip()
    if pending_serial is not None:
        candidates = [
            row
            for row in rows
            if row["id"] in pending_serial.candidate_ids
            and str(row["serial"] or "").strip().casefold() == description.casefold()
        ]
        description = pending_serial.description
        named_model = True
    else:
        candidates, named_model = _find_candidates(list(rows), reporter_id, text)
    questions: list[str] = []
    candidate_labels: tuple[str, ...] = ()
    serial_clarification = None
    identified = None
    incident_id: UUID | None = None
    case_id: str | None = None
    if len(candidates) != 1:
        if named_model:
            questions = [SERIAL_QUESTION]
            serial_clarification = pending_serial or SerialClarification(
                description=description, candidate_ids=tuple(row["id"] for row in candidates)
            )
        elif not candidates:
            questions = ["Quel équipement est concerné ?"]
        else:
            candidate_labels = tuple(f"{row['brand']} {row['model']}" for row in candidates)
            questions = [f"Quel équipement est concerné parmi {', '.join(candidate_labels)} ?"]
    if len(candidates) == 1 or create_unidentified:
        identified = candidates[0] if len(candidates) == 1 else None
        incident_id = uuid4()
        case_uuid = uuid4()
        created_at = utc_now()
        session.execute(
            insert(incidents).values(
                id=str(incident_id),
                kind=IncidentKind.FAILURE.value,
                reporter_id=str(reporter_id),
                equipment_id=identified["id"] if identified is not None else None,
                description=description,
                reported_via=reported_via.value,
                created_at=created_at.isoformat(),
            )
        )
        session.execute(
            insert(cases).values(
                id=str(case_uuid),
                incident_id=str(incident_id),
                equipment_id=identified["id"] if identified is not None else None,
                status=CaseStatus.PREPARED.value,
                channel=Channel.MANUAL.value,
                verdict_id=None,
                policy_id=None,
                badge=badge.value,
                created_at=created_at.isoformat(),
                updated_at=created_at.isoformat(),
            )
        )
        event_payload: dict[str, str | None] = {
            "incident_id": str(incident_id),
            "equipment_id": identified["id"] if identified is not None else None,
            "reported_via": reported_via.value,
        }
        if (
            identified is not None
            and identified["assigned_to"] is not None
            and str(identified["assigned_to"]) != str(reporter_id)
        ):
            event_payload["assigned_to"] = str(identified["assigned_to"])
        append_event(
            session,
            EventType.CASE_CREATED,
            case_id=str(case_uuid),
            payload=event_payload,
        )
        case_id = str(case_uuid)
        ensure_data_checklist(
            session, case_id, identified["id"] if identified is not None else None
        )

    equipment_label = (
        f"{identified['brand']} {identified['model']}" if identified is not None else None
    )
    return FailureReport(
        case_id=case_id,
        incident_id=str(incident_id) if incident_id is not None else None,
        equipment_id=str(identified["id"]) if identified is not None else None,
        equipment_label=equipment_label,
        questions=questions,
        candidate_labels=candidate_labels,
        serial_clarification=serial_clarification,
    )
