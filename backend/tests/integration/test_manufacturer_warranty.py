from datetime import date
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, inspect, select, update

from app.api.main import create_app
from app.core.manufacturer_warranty import (
    DELL_TOKEN_URL,
    ManufacturerWarranty,
    Provider,
    RateLimited,
    reserve_lookup,
)
from app.core.tables import (
    documents,
    equipment,
    equipment_documents,
    facts,
    manufacturer_warranty_checks,
    manufacturer_warranty_limits,
)
from tests.auth_helpers import login
from tests.integration.test_production_accounts import production as production
from tests.integration.test_production_accounts import setup_body


def _add_device(session, brand="Dell", serial="ABC1234"):
    key = str(uuid4())
    session.execute(
        equipment.insert().values(
            id=key,
            brand=brand,
            model="Latitude 5430",
            serial=serial,
            category="laptop",
            currency="EUR",
            in_loan_stock=False,
            purchase_date=date(2026, 1, 1),
        )
    )
    return key


def _add_invoice_evidence(session, key):
    doc_id = str(uuid4())
    session.execute(
        documents.insert().values(
            id=doc_id,
            kind="invoice",
            filename="invoice.pdf",
            sha256="1" * 64,
            mime="application/pdf",
            source="upload",
            untrusted=True,
        )
    )
    session.execute(equipment_documents.insert().values(equipment_id=key, document_id=doc_id))
    for field, value in (
        ("warranty_term_months", 36),
        ("purchase_date", "2026-01-01"),
        ("ship_date", "2026-01-01"),
        ("serial_number", "ABC1234"),
    ):
        session.execute(
            facts.insert().values(
                id=str(uuid4()),
                field=field,
                value=value,
                provenance={"document_id": doc_id, "excerpt": str(value)},
                confidence=1,
                source="human",
            )
        )


def _path(key):
    return f"/api/equipment/{key}/manufacturer-warranty"


def test_production_lookup_preserves_local_result_and_throttles(production, session_factory):
    application, setup_key = production
    calls = []

    def transport(request):
        calls.append(request)
        if str(request.url) == DELL_TOKEN_URL:
            return httpx.Response(200, json={"access_token": "opaque", "expires_in": 60})
        assert request.url.params.multi_items() == [("servicetags", "ABC1234")]
        return httpx.Response(
            200,
            json=[
                {
                    "serviceTag": "ABC1234",
                    "invalid": False,
                    "duplicated": False,
                    "entitlements": [
                        {"startDate": "2025-01-01T00:00:00Z", "endDate": "2099-01-01T00:00:00Z"}
                    ],
                }
            ],
        )

    with (
        httpx.Client(transport=httpx.MockTransport(transport)) as vendor,
        TestClient(application, base_url="https://testserver") as client,
    ):
        configured = application.state.app_settings.model_copy(
            update={
                "dell_warranty_client_id": SecretStr("id"),
                "dell_warranty_client_secret": SecretStr("secret"),
            }
        )
        with session_factory.begin() as session:
            key = _add_device(session)
            second = _add_device(session, serial="NEW1234")
            hp = _add_device(session, brand="HP", serial="MANUAL")
            _add_invoice_evidence(session, key)
        path = _path(key)
        assert client.get(path).status_code == 401
        assert client.post(path).status_code == 401
        assert client.post("/api/auth/workspace", json=setup_body(setup_key)).status_code == 201
        unconfigured = client.get(path).json()
        assert unconfigured["capability"]["missing_variables"] == [
            "WP_DELL_WARRANTY_CLIENT_ID",
            "WP_DELL_WARRANTY_CLIENT_SECRET",
        ]
        assert client.post(path).status_code == 409
        assert client.get(_path(hp)).json()["capability"]["status"] == "unavailable"
        assert client.post(_path(hp)).status_code == 409
        application.state.manufacturer_warranty = ManufacturerWarranty(configured, vendor)

        local = next(
            item
            for item in client.get("/api/equipment/overview").json()
            if item["equipment_id"] == key
        )
        before = client.get(path).json()
        assert before["capability"]["status"] == "available"
        assert before["local_warranty_end"] == local["warranty_end"] == "2028-12-31"
        assert before["comparison"] == "manufacturer_missing"
        assert before["last_result"] is None
        assert not calls

        checked = client.post(path, json={"serial": "USER-OVERRIDE"})
        assert checked.status_code == 200, checked.text
        result = checked.json()
        assert result["last_result"]["status"] == "covered"
        assert result["last_result"]["warranty_end"] == "2099-01-01"
        assert result["comparison"] == "mismatch"
        assert result["days_delta"] == (date(2099, 1, 1) - date(2028, 12, 31)).days
        assert client.get(path).json() == result

        application.state.manufacturer_warranty = ManufacturerWarranty(configured, vendor)
        for equipment_id, delay in [(key, 60), (second, 6)]:
            throttled = client.post(_path(equipment_id))
            assert throttled.status_code == 429
            assert 0 < int(throttled.headers["Retry-After"]) <= delay
            assert throttled.json()["detail"]["code"] == "rate_limited"
        assert len(calls) == 2
        assert local in client.get("/api/equipment/overview").json()
        with session_factory.begin() as session:
            session.execute(
                update(equipment).where(equipment.c.id == key).values(serial="REPLACED")
            )
        assert client.get(path).json()["last_result"] is None


def test_upstream_429_cools_down_provider_without_storing_a_result(production, session_factory):
    application, setup_key = production
    calls = []

    def transport(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "113"})

    with (
        httpx.Client(transport=httpx.MockTransport(transport)) as vendor,
        TestClient(application, base_url="https://testserver") as client,
    ):
        settings = application.state.app_settings.model_copy(
            update={
                "lenovo_warranty_client_id": SecretStr("test-token"),
            }
        )
        application.state.manufacturer_warranty = ManufacturerWarranty(settings, vendor)
        with session_factory.begin() as session:
            first = _add_device(session, "Lenovo", "PF1234")
            second = _add_device(session, "Lenovo", "PF1235")
        assert client.post("/api/auth/workspace", json=setup_body(setup_key)).status_code == 201
        response = client.post(_path(first))
        assert response.status_code == 429
        assert 0 < int(response.headers["Retry-After"]) <= 113
        assert response.json()["detail"]["code"] == "provider_rate_limited"
        assert client.get(_path(first)).json()["last_result"] is None
        response = client.post(_path(second))
        assert response.status_code == 429
        assert response.headers["Retry-After"] == "113"
        assert len(calls) == 1


def test_rate_cooldowns_expire_and_equipment_rejection_does_not_consume_provider_slot(
    session_factory,
):
    with session_factory.begin() as session:
        first = _add_device(session)
        second = _add_device(session)
    with session_factory.begin() as session:
        reserve_lookup(session, first, Provider.DELL, 1000)
    with pytest.raises(RateLimited) as error, session_factory.begin() as session:
        reserve_lookup(session, first, Provider.DELL, 1006)
    assert error.value.retry_after == 54
    with session_factory.begin() as session:
        reserve_lookup(session, second, Provider.DELL, 1006)
    with session_factory.begin() as session:
        reserve_lookup(session, first, Provider.DELL, 1060)


def test_demo_prohibits_access_even_with_session(app_settings, db_engine):
    with TestClient(create_app(app_settings, db_engine)) as client:
        login(client)
        path = _path(uuid4())
        for response in (client.get(path), client.post(path)):
            assert response.status_code == 404
            assert "demo mode" in response.json()["detail"]


def test_upgrade_warranty_migration_from_0011_email(tmp_path):
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    engine = create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "0011_email")
        # The initial migration uses current metadata; reconstruct the old layout.
        manufacturer_warranty_limits.drop(connection)
        manufacturer_warranty_checks.drop(connection)
        key = _add_device(connection)
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "0012_lot_i")
        assert inspect(connection).has_table(manufacturer_warranty_checks.name)
        assert inspect(connection).has_table(manufacturer_warranty_limits.name)
        assert connection.scalar(select(equipment.c.id)) == key
        command.downgrade(config, "0011_email")
        assert not inspect(connection).has_table(manufacturer_warranty_checks.name)
    engine.dispose()
