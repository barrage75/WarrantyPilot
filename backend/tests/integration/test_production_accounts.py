import mailbox
import secrets
import time
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select

from app.api.main import create_app
from app.core.accounts import LOGIN_ACCOUNT_LIMIT
from app.core.settings import InsecureConfigurationError, assert_secure_configuration
from app.core.tables import accounts, equipment, people, workspace

PASSWORD = "Genuine setup test passphrase 94!"


@pytest.fixture
def production(app_settings, db_engine, monkeypatch, tmp_path):
    monkeypatch.setenv("WP_INTAKE_MAILDIR", str(tmp_path / "inbox"))
    monkeypatch.setenv("WP_INTAKE_DOCUMENTS", str(tmp_path / "docs"))
    settings = app_settings.model_copy(
        update={
            "mode": "production",
            "setup_key": secrets.token_urlsafe(32),
            "journal_anchor_key": secrets.token_urlsafe(32),
            "email_sender": "",
            "cors_origins": ["https://testserver"],
        }
    )
    return create_app(settings.model_validate(settings.model_dump()), db_engine), settings.setup_key


def setup_body(setup_key, **overrides):
    return {
        "company_name": "Atelier Orion",
        "email_domain": "ORION.FR",
        "siren": "012345678",
        "name": "Camille Martin",
        "email": "Camille@Orion.FR",
        "password": PASSWORD,
        "setup_key": setup_key,
        **overrides,
    }


def test_production_bootstrap_and_existing_sessions(production, session_factory):
    application, key = production
    with TestClient(application, base_url="https://testserver") as admin:
        assert admin.get("/docs").status_code == 404
        assert admin.get("/api/auth/people").status_code == 409
        assert admin.get("/api/auth/workspace").json() == {"setup_required": True}
        assert admin.post("/api/auth/workspace", json=setup_body("invalid")).status_code == 403
        weak = admin.post("/api/auth/workspace", json=setup_body(key, password="secret"))
        assert weak.status_code == 422
        assert "secret" not in weak.text
        assert (
            admin.post("/api/auth/workspace", json=setup_body(key, email="admin@example.org"))
        ).status_code == 422
        result = admin.post(
            "/api/auth/workspace", json=setup_body(key), headers={"Origin": "https://testserver"}
        )
        assert result.status_code == 201
        for flag in ("Secure", "HttpOnly", "SameSite=strict", "Path=/api"):
            assert flag in result.headers["Set-Cookie"]
        admin_info = result.json()
        assert admin_info["role"] == "admin"
        assert admin_info["workspace"] == "Atelier Orion"
        assert admin.get("/api/auth/workspace").json() == {"setup_required": False}
        assert admin.post("/api/auth/workspace", json=setup_body(key)).status_code == 409
        assert admin.post("/api/demo/reset", json={"confirm": "RESET"}).status_code == 404
        assert (
            admin.post(
                "/api/auth/login", json={"person_id": admin_info["person_id"], "password": ""}
            )
        ).status_code == 404
        with session_factory() as session:
            configured = session.execute(select(workspace)).one()
            assert (configured.email_domain, configured.siren, configured.contact_email) == (
                "orion.fr",
                "012345678",
                "camille@orion.fr",
            )
            encoded = session.scalar(select(accounts.c.password_hash))
            assert encoded.startswith("$argon2id$")
            assert PASSWORD not in encoded
            assert session.scalars(select(people.c.email)).all() == ["camille@orion.fr"]

        with TestClient(application, base_url="https://testserver") as operator:
            create_body = {
                "name": "Lou",
                "email": "lou@orion.fr",
                "role": "operator",
                "password": PASSWORD,
            }
            created = admin.post("/api/auth/users", json=create_body)
            assert created.status_code == 201
            assert admin.post("/api/auth/users", json=create_body).status_code == 409
            assert len(admin.get("/api/auth/users").json()) == 2
            assert "password" not in admin.get("/api/auth/users").text
            user_path = "/api/auth/users/" + created.json()["person_id"]
            creds = {"email": "LOU@orion.fr", "password": PASSWORD}
            assert operator.post("/api/auth/sign-in", json=creds).status_code == 200
            assert operator.get("/api/auth/users").status_code == 403
            assert admin.put(user_path, json={"active": True, "role": "admin"}).status_code == 204
            assert operator.get("/api/auth/me").status_code == 401
            assert operator.post("/api/auth/sign-in", json=creds).json()["role"] == "admin"
            assert (
                operator.put(user_path, json={"active": False, "role": "operator"}).status_code
                == 409
            )
            assert (
                admin.put(user_path, json={"active": False, "role": "operator"}).status_code == 204
            )
            assert operator.get("/api/auth/me").status_code == 401
            assert operator.post("/api/auth/sign-in", json=creds).status_code == 401

        old_token = admin.cookies["wp_session"]
        new_password = "Different test passphrase 77!"
        assert (
            admin.put(
                "/api/auth/password",
                json={"current_password": PASSWORD, "new_password": new_password},
            ).status_code
            == 204
        )
        assert (
            admin.get("/api/auth/me", headers={"Authorization": "Bearer " + old_token}).status_code
            == 401
        )
        creds = {"email": "camille@orion.fr", "password": PASSWORD}
        assert admin.post("/api/auth/sign-in", json=creds).status_code == 401
        assert (
            admin.post("/api/auth/sign-in", json={**creds, "password": new_password}).status_code
            == 200
        )
        assert admin.post("/api/auth/logout").status_code == 204
        assert admin.get("/api/auth/me").status_code == 401


def test_rate_limit_persists_and_expires(production, monkeypatch):
    application, key = production
    now = datetime.now(UTC)
    monkeypatch.setattr("app.core.accounts.utc_now", lambda: now)
    correct = {"email": "camille@orion.fr", "password": PASSWORD}
    with TestClient(application, base_url="https://testserver") as client:
        assert client.post("/api/auth/workspace", json=setup_body(key)).status_code == 201
        for _ in range(LOGIN_ACCOUNT_LIMIT):
            assert (
                client.post("/api/auth/sign-in", json={**correct, "password": "wrong"}).status_code
                == 401
            )
    with TestClient(application, base_url="https://testserver") as client:
        limited = client.post("/api/auth/sign-in", json=correct)
        assert limited.status_code == 429
        assert limited.headers["Retry-After"] == "300"
        now += timedelta(seconds=300)
        assert client.post("/api/auth/sign-in", json=correct).status_code == 200


def test_production_scan_and_sender_domain(production, monkeypatch, tmp_path):
    application, key = production
    monkeypatch.setattr(
        "data.appelia.load.load_dataset_async", lambda **_: pytest.fail("Demo dataset used")
    )
    with TestClient(application, base_url="https://testserver") as client:
        assert (
            client.post("/api/auth/workspace", json=setup_body(key, siren=None)).status_code == 201
        )
        report = client.get("/api/reports/savings").json()
        assert report["company"] == "Atelier Orion"
        assert report["lines"] == []
        scan_id = client.post("/api/scan").json()["scan_id"]
        for _ in range(100):
            scan = client.get(f"/api/scan/{scan_id}").json()
            if scan["status"] != "running":
                break
            time.sleep(0.01)
        assert (scan["status"], scan["company"], scan["badge"], scan["invoices"]) == (
            "completed",
            "Atelier Orion",
            "real",
            0,
        )
        inbox = mailbox.Maildir(tmp_path / "inbox", create=True)
        for sender in ("camille@orion.fr", "camille@appelia.example"):
            message = EmailMessage()
            message["From"] = sender
            message["Message-ID"] = f"<{sender}>"
            message["Subject"] = "Panne : mon ordinateur ne démarre plus"
            message.set_content("Mon ordinateur est en panne, il ne démarre plus.")
            inbox.add(message)
        result = client.post("/api/intake/poll")
        assert result.status_code == 200
        incoming = {item["message_id"]: item for item in result.json()["messages"]}
        assert incoming["<camille@orion.fr>"]["state"] == "failure"
        assert incoming["<camille@appelia.example>"]["reason"] == "unknown_sender"


def test_production_rejects_demo_database_and_insecure_configuration(production, session_factory):
    application, _ = production
    settings = application.state.app_settings
    for overrides in [
        {"journal_anchor_key": "local-dev-only-change-me"},
        {"cors_origins": ["http://testserver"]},
        {"trusted_hosts": ["*"]},
    ]:
        candidate = settings.model_dump()
        with pytest.raises(InsecureConfigurationError):
            assert_secure_configuration(settings.model_validate({**candidate, **overrides}))
    with session_factory.begin() as session:
        session.execute(insert(people).values(id="demo-person", name="Demo person"))
    with (
        pytest.raises(InsecureConfigurationError, match="requires an empty database"),
        TestClient(application, base_url="https://testserver"),
    ):
        pytest.fail("Production started on a populated demo database")


def test_production_manual_claim_uses_workspace_contact(production, session_factory):
    application, key = production
    with TestClient(application, base_url="https://testserver") as client:
        services = application.state.services
        assert {channel.value for channel in services["action_adapters"]} == {"manual"}
        person = client.post("/api/auth/workspace", json=setup_body(key)).json()["person_id"]
        with session_factory.begin() as session:
            session.execute(
                insert(equipment).values(
                    id="ea29358a-b1c6-4461-9ee8-5397973ea06b",
                    brand="Dell",
                    model="Latitude 5450",
                    serial="ORION47",
                    category="headset",
                    assigned_to=person,
                    currency="EUR",
                    in_loan_stock=False,
                )
            )
        conversation = client.post("/api/chat/conversations").json()
        assert conversation["messages"][0]["textKey"] == "greetingProduction"
        case = client.post(
            f"/api/chat/conversations/{conversation['id']}/messages",
            json={"reporter_id": person, "text": "Mon équipement ORION47 est en panne."},
        )
        assert case.status_code == 200
        path = f"/api/cases/{case.json()['case_id']}"
        assert client.get(path).json()["status"] == "awaiting_validation"
        assert client.get(path + "/actions").json() == []
        validated = client.post(path + "/validate", json={})
        assert validated.json()["status"] == "manual_takeover"
        history = client.get(path + "/actions").json()
        [entry] = history
        assert entry["action"]["channel"] == "manual"
        assert entry["action"]["badge"] == "real"
        payload = entry["action"]["payload"]
        assert payload["company_name"] == "Atelier Orion"
        assert payload["contact_email"] == "camille@orion.fr"
        assert payload["company_siren"] == "012345678"
        assert "url" not in payload and "to" not in payload
        assert entry["results"][0]["proof"] == '{"manual_takeover_required":true}'
