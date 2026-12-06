import csv
import io
from datetime import datetime

from fastapi import APIRouter, Request
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import select

from app.contracts.enums import CaseStatus, Channel, PurchaseGuardState, enum_label
from app.contracts.models import utc_now
from app.core import tables
from app.core.journal import verify
from app.core.warranty import rules_engine, savings_totals
from app.core.workspace import company_identity

router = APIRouter(prefix="/reports", tags=["reports"])


class SavingsLine(BaseModel):
    case_id: str
    equipment_label: str
    manufacturer: str
    channel: Channel
    status: CaseStatus
    amount_eur: float
    realized: bool
    resolved_at: str | None
    reference: str | None


class PurchaseGuardSavingsLine(BaseModel):
    purchase_request_id: str
    equipment_label: str
    manufacturer: str
    state: PurchaseGuardState
    amount_eur: float
    realized: bool
    resolved_at: str | None


class SavingsReport(BaseModel):
    generated_at: datetime
    company: str
    covered_equipment_eur: float
    possible_savings_eur: float
    realized_savings_eur: float
    journal_ok: bool
    journal_head: str | None
    lines: list[SavingsLine]
    # Totals = case lines + purchase-guard lines (purchases with no case).
    purchase_guard_lines: list[PurchaseGuardSavingsLine] = []


@router.get("/savings", response_model=SavingsReport)
def savings(request: Request) -> SavingsReport:
    application = request.app
    with application.state.session_factory() as session:
        totals = savings_totals(
            session, rules_engine(application, session), application.state.services.get("rules", [])
        )
        company = company_identity(session, application.state.app_settings).name
        journal_ok = bool(verify(session, application.state.app_settings)["ok"])
        head = session.execute(
            select(tables.events.c.hash).order_by(tables.events.c.seq.desc()).limit(1)
        ).scalar_one_or_none()
        equipment = {row.id: row for row in session.execute(select(tables.equipment))}
        purchases: dict[str, list[tuple[float, bool, str | None]]] = {}
        unlinked = []
        for row in session.execute(
            select(tables.purchase_requests).order_by(tables.purchase_requests.c.id)
        ):
            if row.state == PurchaseGuardState.PURCHASE_KEPT.value:
                continue
            if row.case_id:
                purchases.setdefault(row.case_id, []).append(
                    (
                        float(row.amount),
                        row.state == PurchaseGuardState.SAVING_REALIZED.value,
                        row.resolved_at,
                    )
                )
            else:
                unlinked.append(row)
        references: dict[str, str] = {}
        for row in session.execute(select(tables.actions)):
            if row.payload.get("proof_type") == "case_number":
                reference = row.payload.get("reference")
                if isinstance(reference, str):
                    references[row.case_id] = reference
        channels = {row.id: row.channel for row in session.execute(select(tables.verdicts))}
        for row in session.execute(select(tables.events).order_by(tables.events.c.seq)):
            payload = row.payload
            proof = payload.get("proof")
            proof = proof if isinstance(proof, dict) else {}
            reference = (
                payload.get("case_number")
                or payload.get("rma")
                or proof.get("case_number")
                or proof.get("rma")
                or (
                    payload.get("reference") if payload.get("proof_type") == "case_number" else None
                )
            )
            if isinstance(reference, str) and row.case_id:
                references[row.case_id] = reference
        lines = []
        for row in session.execute(
            select(tables.cases).order_by(tables.cases.c.created_at, tables.cases.c.id)
        ):
            item = equipment.get(row.equipment_id)
            linked = purchases.get(row.id, [])
            groups = [
                [p for p in linked if p[1] is realized]
                for realized in (False, True)
                if any(p[1] is realized for p in linked)
            ] or [[]]
            for group in groups:
                realized = bool(group) and group[0][1]
                resolved = [p[2] for p in group if p[2]]
                lines.append(
                    SavingsLine(
                        case_id=row.id,
                        equipment_label=f"{item.brand} {item.model}" if item else "",
                        manufacturer=item.brand if item else "",
                        channel=channels.get(row.verdict_id) or row.channel,
                        status=row.status,
                        amount_eur=round(sum(p[0] for p in group), 2),
                        realized=realized,
                        resolved_at=max(resolved)
                        if resolved
                        else row.updated_at
                        if row.status == "resolved"
                        else None,
                        reference=references.get(row.id),
                    )
                )
        guard_lines = []
        for purchase in unlinked:
            item = equipment.get(purchase.equipment_id)
            guard_lines.append(
                PurchaseGuardSavingsLine(
                    purchase_request_id=purchase.id,
                    equipment_label=f"{item.brand} {item.model}" if item else "",
                    manufacturer=item.brand if item else "",
                    state=purchase.state,
                    amount_eur=round(float(purchase.amount), 2),
                    realized=purchase.state == PurchaseGuardState.SAVING_REALIZED.value,
                    resolved_at=purchase.resolved_at,
                )
            )
    return SavingsReport(
        generated_at=utc_now(),
        company=company,
        **totals,
        journal_ok=journal_ok,
        journal_head=head,
        lines=lines,
        purchase_guard_lines=guard_lines,
    )


def _csv_cell(value: str) -> str:
    if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")):
        return "'" + value
    return value


@router.get("/savings.csv")
def savings_csv(request: Request) -> Response:
    report = savings(request)
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter=";")
    writer.writerow(
        [
            "Dossier",
            "Équipement",
            "Fabricant",
            "Canal",
            "Statut",
            "Montant EUR",
            "Réalisé",
            "Résolu le",
            "Référence",
        ]
    )
    for line in report.lines:
        writer.writerow(
            [
                _csv_cell(value)
                for value in (
                    line.case_id,
                    line.equipment_label,
                    line.manufacturer,
                    enum_label(line.channel),
                    enum_label(line.status),
                    f"{line.amount_eur:.2f}",
                    "oui" if line.realized else "non",
                    line.resolved_at or "",
                    line.reference or "",
                )
            ]
        )
    for guard in report.purchase_guard_lines:
        writer.writerow(
            [
                _csv_cell(value)
                for value in (
                    "",
                    guard.equipment_label,
                    guard.manufacturer,
                    "",
                    enum_label(guard.state),
                    f"{guard.amount_eur:.2f}",
                    "oui" if guard.realized else "non",
                    guard.resolved_at or "",
                    "",
                )
            ]
        )
    return Response(
        content=stream.getvalue().encode("utf-8-sig"),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": (
                "attachment; filename=warrantypilot-economies-"
                f"{report.generated_at.date().isoformat()}.csv"
            )
        },
    )
