"""API tests for /api/import/* endpoints (CSV/XLSX, batch invoices, linking, OCR confirm)."""

from __future__ import annotations

import io
import json
import struct
import time
import asyncio
import threading
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont

from app.api.main import create_app
from app.api.routers import imports as import_routes
from app.contracts.enums import EventType, FactSource
from app.core.journal import append_event
from app.core.db import create_schema, make_engine
from app.core.settings import AppSettings
from app.core.tables import documents, equipment, events, facts, suppliers
from tests.auth_helpers import login
from sqlalchemy.orm import Session


@contextmanager
def _client(tmp_path: Path) -> Iterator[tuple[TestClient, Any]]:
    engine = make_engine(f"sqlite:///{tmp_path / 'api.db'}")
    create_schema(engine)
    app_settings = AppSettings(
        database_url=f"sqlite:///{tmp_path / 'api.db'}",
        storage_dir=tmp_path / "store",
    )
    app = create_app(app_settings=app_settings, app_engine=engine)
    with TestClient(app) as client:
        login(client)
        yield client, engine


def _png_invoice(lines: list[str]) -> bytes:
    img = Image.new("RGB", (1200, 700), color="white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            30,
        )
    except OSError:
        font = ImageFont.load_default()
    y = 40
    for line in lines:
        draw.text((40, y), line, fill="black", font=font)
        y += 52
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _disable_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr("app.ingestion.local_ocr.shutil.which", lambda _name: None)


def test_ocr_status_and_preflight_endpoints(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _):
        resp = client.get("/api/import/ocr/status")
        assert resp.status_code == 200
        body = resp.json()
        assert "active_engine" in body
        assert "tesseract_installed" in body

        preflight = client.get("/api/demo/preflight")
        assert preflight.status_code == 200
        names = [c["name"] for c in preflight.json()["checks"]]
        assert "ocr" in names


def test_template_downloads(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _):
        r_eq = client.get("/api/import/templates/equipment")
        assert r_eq.status_code == 200
        assert "marque;modele;numero_de_serie" in r_eq.text

        r_ppl = client.get("/api/import/templates/people")
        assert r_ppl.status_code == 200
        assert "nom;email;service;site" in r_ppl.text

        assert client.get("/api/import/templates/unknown").status_code == 422


def test_png_upload_without_ocr_stays_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_ocr(monkeypatch)
    with _client(tmp_path) as (client, _):
        response = client.post(
            "/api/documents/upload",
            files={"file": ("scan.png", _png_invoice(["FACTURE FAC-1"]), "image/png")},
        )
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "pending_extraction"
        assert response.json()["ocr_engine"] == "none"


def test_batch_png_upload_without_ocr_stays_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _disable_ocr(monkeypatch)
    with _client(tmp_path) as (client, _):
        response = client.post(
            "/api/import/invoices/batch",
            files=[("files", ("scan.png", _png_invoice(["FACTURE FAC-2"]), "image/png"))],
        )
        assert response.status_code == 202, response.text
        batch_id = response.json()["batch_id"]

        status_body: dict[str, Any] = {}
        for _ in range(40):
            poll = client.get(f"/api/import/invoices/batch/{batch_id}")
            assert poll.status_code == 200, poll.text
            status_body = poll.json()
            if status_body["status"] != "running":
                break
            time.sleep(0.05)

        assert status_body["status"] == "completed"
        item = status_body["items"][0]
        assert item["status"] == "pending_extraction"
        assert item["ocr_engine"] == "none"
        assert item["error"] is None


def test_parse_preview_commit_equipment_flow(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _):
        csv_bytes = (
            b"brand,model,serial,category,purchase_date,purchase_price,currency,supplier\n"
            b"Dell,Latitude 5540,SN-API-001,laptop,2026-01-10,1200,EUR,Dell France\n"
            b"HP,EliteBook 840,SN-API-002,laptop,2026-01-12,1350,EUR,HP Pro\n"
        )

        r_parse = client.post(
            "/api/import/parse",
            files={"file": ("parc.csv", csv_bytes, "text/csv")},
            data={"kind": "equipment"},
        )
        assert r_parse.status_code == 200
        parsed = r_parse.json()
        assert parsed["total_rows"] == 2
        mapping = parsed["suggested_mapping"]
        assert mapping["serial"] == "serial"

        r_preview = client.post(
            "/api/import/preview",
            files={"file": ("parc.csv", csv_bytes, "text/csv")},
            data={"kind": "equipment", "mapping": json.dumps(mapping)},
        )
        assert r_preview.status_code == 200
        assert r_preview.json()["valid_count"] == 2

        r_commit = client.post(
            "/api/import/commit",
            files={"file": ("parc.csv", csv_bytes, "text/csv")},
            data={"kind": "equipment", "mapping": json.dumps(mapping)},
        )
        assert r_commit.status_code == 200
        report = r_commit.json()
        assert report["created"] == 2
        assert sum(report["warranty_summary"].values()) == 2

        # Second commit deduplicates both rows by serial
        r_commit2 = client.post(
            "/api/import/commit",
            files={"file": ("parc.csv", csv_bytes, "text/csv")},
            data={"kind": "equipment", "mapping": json.dumps(mapping)},
        )
        assert r_commit2.status_code == 200
        assert r_commit2.json()["created"] == 0
        assert r_commit2.json()["duplicates"] == 2


def test_tabular_routes_parse_in_worker_threads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parser_thread_ids: list[int] = []
    worker_thread_ids: list[int] = []
    original_parser = import_routes.parse_tabular_file
    original_to_thread = asyncio.to_thread

    def record_parser_thread(filename: str, content: bytes) -> Any:
        parser_thread_ids.append(threading.get_ident())
        return original_parser(filename, content)

    async def track_to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        def run_in_worker(*inner_args: Any, **inner_kwargs: Any) -> Any:
            worker_thread_ids.append(threading.get_ident())
            return func(*inner_args, **inner_kwargs)

        return await original_to_thread(run_in_worker, *args, **kwargs)

    monkeypatch.setattr(import_routes, "parse_tabular_file", record_parser_thread)
    monkeypatch.setattr(import_routes.asyncio, "to_thread", track_to_thread)
    csv_bytes = b"name,email,role,site\nAlex Martin,alex@example.fr,IT,Paris\n"
    mapping = json.dumps({"name": "name", "email": "email", "role": "role", "site": "site"})

    with _client(tmp_path) as (client, _):
        for path in ("/api/import/parse", "/api/import/preview", "/api/import/commit"):
            response = client.post(
                path,
                files={"file": ("people.csv", csv_bytes, "text/csv")},
                data={"kind": "people", "mapping": mapping},
            )
            assert response.status_code == 200, response.text

    assert len(parser_thread_ids) == 3
    assert all(thread_id in worker_thread_ids for thread_id in parser_thread_ids)


@pytest.mark.parametrize(
    "path", ["/api/import/parse", "/api/import/preview", "/api/import/commit"]
)
def test_tabular_routes_read_body_before_workspace_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    order: list[str] = []
    original_multipart = import_routes._parse_multipart
    original_workspace_check = import_routes._require_workspace_ready
    csv_bytes = b"brand,model,serial\nDell,Latitude,SN-ORDER-1\n"

    async def read_multipart_first(*args: Any, **kwargs: Any) -> Any:
        result = await original_multipart(*args, **kwargs)
        order.append("multipart")
        return result

    with _client(tmp_path) as (client, _):
        production_settings = client.app.state.app_settings.model_copy(
            update={"mode": "production"}
        )

        def check_workspace_after_body(session: Any, _settings: Any) -> Any:
            order.append("workspace")
            return original_workspace_check(session, production_settings)

        monkeypatch.setattr(import_routes, "_parse_multipart", read_multipart_first)
        monkeypatch.setattr(
            import_routes, "_require_workspace_ready", check_workspace_after_body
        )
        response = client.post(
            path,
            files={"file": ("fleet.csv", csv_bytes, "text/csv")},
            data={"kind": "equipment", "mapping": "{}"},
        )

    assert response.status_code == 409
    assert response.json()["detail"] == "Workspace setup required"
    assert order == ["multipart", "workspace"]


def test_batch_zip_upload_manual_link_and_fact_confirm(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, engine):
        sup_id = str(uuid4())
        eq_id = str(uuid4())
        with engine.begin() as conn:
            conn.execute(
                suppliers.insert().values(
                    id=sup_id,
                    name="Dell",
                    address="1 rue de Paris",
                    postal_code="75001",
                    city="Paris",
                    country="FR",
                    siret="12345678901234",
                    email="sav@dell.fr",
                )
            )
            conn.execute(
                equipment.insert().values(
                    id=eq_id,
                    brand="Dell",
                    model="OptiPlex 7010",
                    serial="SN-UNMATCHED-1",
                    category="desktop",
                    purchase_date=date(2026, 1, 5),
                    currency="EUR",
                    in_loan_stock=False,
                )
            )

        # Create a ZIP containing a PNG invoice with no matching serial
        png = _png_invoice(
            [
                "FACTURE N° FAC-ZIP-1",
                "Date de facture : 05/01/2026",
                "Total TTC : 899,00 EUR",
            ]
        )
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zf:
            zf.writestr("facture_scan.png", png)

        r_batch = client.post(
            "/api/import/invoices/batch",
            files=[("files", ("factures.zip", zip_buf.getvalue(), "application/zip"))],
        )
        assert r_batch.status_code == 202
        batch_id = r_batch.json()["batch_id"]

        # Poll until batch finishes
        status_body: dict[str, object] = {}
        for _ in range(40):
            poll = client.get(f"/api/import/invoices/batch/{batch_id}")
            assert poll.status_code == 200
            status_body = poll.json()
            if status_body["status"] != "running":
                break
            time.sleep(0.05)

        assert status_body["status"] == "completed"
        assert status_body["progress"] == 100
        items = status_body["items"]
        assert isinstance(items, list) and len(items) == 1
        doc_id = items[0]["document_id"]
        assert doc_id is not None

        # Manually link the document to equipment and verify warranty recalculation
        r_link = client.post(
            f"/api/import/documents/{doc_id}/link",
            json={"equipment_id": eq_id},
        )
        assert r_link.status_code == 200
        linked = r_link.json()
        assert linked["equipment_id"] == eq_id
        assert linked["verdict"] in {
            "covered",
            "likely_covered",
            "to_verify",
            "not_covered",
            "out_of_manufacturer",
        }

        # Insert a low-confidence OCR fact and confirm it via human endpoint
        low_fact_id = str(uuid4())
        with engine.begin() as conn:
            conn.execute(
                facts.insert().values(
                    id=low_fact_id,
                    equipment_id=eq_id,
                    document_id=doc_id,
                    incident_id=None,
                    field="serial",
                    value="SN-LOW-1",
                    provenance={
                        "id": str(uuid4()),
                        "document_id": doc_id,
                        "page": 1,
                        "excerpt": "SN-LOW-1",
                        "char_span": None,
                    },
                    confidence=0.55,
                    source=FactSource.STRUCTURED.value,
                )
            )

        r_review = client.get(f"/api/import/documents/{doc_id}/review")
        assert r_review.status_code == 200
        assert any(
            f["id"] == low_fact_id and f["needs_confirmation"] for f in r_review.json()["facts"]
        )

        r_confirm = client.post(
            f"/api/import/facts/{low_fact_id}/confirm",
            json={"value": "SN-CONFIRMED-1"},
        )
        assert r_confirm.status_code == 200
        assert r_confirm.json()["confidence"] == 1.0
        assert r_confirm.json()["source"] == "human"
        assert r_confirm.json()["value"] == "SN-CONFIRMED-1"

        with engine.connect() as conn:
            ev = conn.execute(events.select()).fetchall()
        assert any(row.type == "fact_corrected" for row in ev)


def test_fact_confirmation_rejects_quarantined_documents_and_security_facts(
    tmp_path: Path,
) -> None:
    with _client(tmp_path) as (client, engine):
        quarantined_document_id = str(uuid4())
        security_document_id = str(uuid4())
        quarantined_fact_id = str(uuid4())
        security_fact_id = str(uuid4())
        with Session(engine) as session, session.begin():
            for document_id, filename in (
                (quarantined_document_id, "quarantined.pdf"),
                (security_document_id, "security.pdf"),
            ):
                session.execute(
                    documents.insert().values(
                        id=document_id,
                        kind="invoice",
                        filename=filename,
                        sha256=uuid4().hex * 2,
                        mime="application/pdf",
                        source="upload",
                    )
                )
            session.execute(
                facts.insert().values(
                    id=quarantined_fact_id,
                    document_id=quarantined_document_id,
                    field="serial",
                    value="UNTRUSTED-SERIAL",
                    provenance={},
                    confidence=0.5,
                    source=FactSource.STRUCTURED.value,
                )
            )
            session.execute(
                facts.insert().values(
                    id=security_fact_id,
                    document_id=security_document_id,
                    field="security.suspicious",
                    value=[{"kind": "hidden_text"}],
                    provenance={},
                    confidence=1.0,
                    source=FactSource.CLASSIFIER.value,
                )
            )
            append_event(
                session,
                EventType.INTAKE_DOCUMENT_RECEIVED,
                actor="system",
                payload={"document_id": quarantined_document_id, "state": "quarantined"},
            )
        with engine.connect() as conn:
            corrected_events_before = sum(
                row.type == EventType.FACT_CORRECTED.value for row in conn.execute(events.select())
            )

        for fact_id in (quarantined_fact_id, security_fact_id):
            response = client.post(
                f"/api/import/facts/{fact_id}/confirm",
                json={"value": "ATTACKER-CONTROLLED"},
            )
            assert response.status_code == 409
            assert "quarantaine" in response.json()["detail"].lower()

        with engine.connect() as conn:
            assert (
                conn.execute(facts.select().where(facts.c.id == quarantined_fact_id))
                .one()
                .value
                == "UNTRUSTED-SERIAL"
            )
            assert (
                conn.execute(facts.select().where(facts.c.id == security_fact_id))
                .one()
                .value
                == [{"kind": "hidden_text"}]
            )
            corrected_events_after = sum(
                row.type == EventType.FACT_CORRECTED.value for row in conn.execute(events.select())
            )
        assert corrected_events_after == corrected_events_before


def test_batch_rejects_zip_path_traversal(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _):
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as zf:
            zf.writestr("../evil.pdf", b"%PDF-1.4")

        resp = client.post(
            "/api/import/invoices/batch",
            files=[("files", ("bad.zip", zip_buf.getvalue(), "application/zip"))],
        )
        assert resp.status_code == 400


@pytest.mark.parametrize("damage", ["encrypted", "deflate"])
def test_batch_rejects_unreadable_zip_member(tmp_path: Path, damage: str) -> None:
    filename = "facture.pdf"
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, b"%PDF-1.4")
    data = bytearray(archive.getvalue())
    if damage == "encrypted":
        struct.pack_into("<H", data, 6, 1)
        struct.pack_into("<H", data, data.index(b"PK\x01\x02") + 8, 1)
    else:
        data[30 + len(filename)] = 0xFF

    with _client(tmp_path) as (client, _):
        response = client.post(
            "/api/import/invoices/batch",
            files=[("files", ("invalid.zip", bytes(data), "application/zip"))],
        )
    assert response.status_code == 400, response.text


def test_structured_document_without_facts_stays_pending(tmp_path: Path) -> None:
    with _client(tmp_path) as (client, _):
        response = client.post(
            "/api/documents/upload",
            files={"file": ("invoice.xml", b"<Invoice/>", "application/xml")},
        )
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["state"] == "pending_extraction"
        assert result["facts"] == 0
        detail = client.get(f"/api/documents/{result['document_id']}")
        assert detail.json()["state"] == "pending_extraction"


def test_production_workspace_import_rbac_and_manufacturers(tmp_path: Path) -> None:
    db_path = tmp_path / "prod.db"
    engine = make_engine(f"sqlite:///{db_path}")
    create_schema(engine)
    setup_key = "a" * 64
    app_settings = AppSettings(
        mode="production",
        environment="production",
        database_url=f"sqlite:///{db_path}",
        storage_dir=tmp_path / "store",
        journal_anchor_key="b" * 64,
        setup_key=setup_key,
        trusted_hosts=["testserver"],
        cors_origins=["https://testserver"],
    )
    app = create_app(app_settings=app_settings, app_engine=engine)
    admin_password = "OrionAdminPassword2026!"
    op_password = "OrionOperatorPass2026!"

    with TestClient(app, base_url="https://testserver") as admin:
        setup = admin.post(
            "/api/auth/workspace",
            json={
                "setup_key": setup_key,
                "company_name": "Atelier Orion",
                "email_domain": "orion.fr",
                "name": "Claire Orion",
                "email": "claire@orion.fr",
                "password": admin_password,
            },
        )
        assert setup.status_code == 201

        # Template uses the production company's email domain, never Appelia
        tpl = admin.get("/api/import/templates/people")
        assert tpl.status_code == 200
        assert "orion.fr" in tpl.text
        assert "appelia" not in tpl.text.casefold()

        # Admin creates an operator account
        op_res = admin.post(
            "/api/auth/users",
            json={
                "name": "Luc Operateur",
                "email": "luc@orion.fr",
                "password": op_password,
                "role": "operator",
            },
        )
        assert op_res.status_code == 201

        # Admin imports people & equipment with a #90 manufacturer alias
        ppl_csv = b"nom;email;service;site\nNina Vega;nina@orion.fr;IT;Lyon\n"
        r_ppl = admin.post(
            "/api/import/commit",
            files={"file": ("people.csv", ppl_csv, "text/csv")},
            data={"kind": "people", "mapping": json.dumps({})},
        )
        assert r_ppl.status_code == 200
        assert r_ppl.json()["created"] == 1

        eq_csv = (
            b"marque;modele;numero_de_serie;date_achat;utilisateur\n"
            b"Hewlett-Packard;EliteBook 840 G10;ORION-HP-001;2026-01-15;nina@orion.fr\n"
        )
        r_eq = admin.post(
            "/api/import/commit",
            files={"file": ("fleet.csv", eq_csv, "text/csv")},
            data={"kind": "equipment", "mapping": json.dumps({})},
        )
        assert r_eq.status_code == 200
        body = r_eq.json()
        assert body["created"] == 1
        assert body["rows"][0]["data"]["brand"] == "HP"

        # Equipment endpoint lists only the company's imported equipment (zero Appelia data)
        overview = admin.get("/api/equipment")
        assert overview.status_code == 200
        items = overview.json()
        assert len(items) == 1
        assert items[0]["brand"] == "HP"
        assert items[0]["serial"] == "ORION-HP-001"
        assert "appelia" not in overview.text.casefold()

        # Operator is rejected (403) on fleet/people bulk import endpoints
        with TestClient(app, base_url="https://testserver") as operator:
            sign_in = operator.post(
                "/api/auth/sign-in",
                json={"email": "luc@orion.fr", "password": op_password},
            )
            assert sign_in.status_code == 200
            r_parse = operator.post(
                "/api/import/parse",
                files={"file": ("fleet.csv", eq_csv, "text/csv")},
                data={"kind": "equipment"},
            )
            assert r_parse.status_code == 403
            r_commit = operator.post(
                "/api/import/commit",
                files={"file": ("fleet.csv", eq_csv, "text/csv")},
                data={"kind": "equipment", "mapping": json.dumps({})},
            )
            assert r_commit.status_code == 403
