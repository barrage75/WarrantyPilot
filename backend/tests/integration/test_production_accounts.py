import hashlib
import mailbox
import secrets
import time
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, update

from app.api.main import create_app
from app.contracts.enums import (
    Channel,
    DocumentKind,
    DocumentSource,
    EventType,
    RealityBadge,
    VerdictValue,
)
from app.contracts.models import Document, Settings, Verdict
from app.core.accounts import LOGIN_ACCOUNT_LIMIT
from app.core.orchestrator import Orchestrator
from app.core.settings import InsecureConfigurationError, assert_secure_configuration
from app.core.settings_store import write_settings
from app.core.tables import (
    accounts,
    cases,
    documents,
    equipment,
    equipment_documents,
    equipment_suppliers,
    events,
    people,
    suppliers,
    workspace,
)
from tests.auth_helpers import login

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
            "secret_key": secrets.token_urlsafe(32),
            "email_sender": "",
            "cors_origins": [],
            "public_url": "https://testserver",
            "domain": "testserver",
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


def test_create_account_reuses_imported_employee(production, session_factory):
    application, key = production
    imported_person_id = str(uuid4())
    equipment_id = str(uuid4())

    with TestClient(application, base_url="https://testserver") as client:
        setup = client.post("/api/auth/workspace", json=setup_body(key))
        assert setup.status_code == 201, setup.text
        with session_factory.begin() as session:
            session.execute(
                insert(people).values(
                    id=imported_person_id,
                    name="Imported Alice",
                    email="ALICE@ORION.FR",
                    role="Technicienne informatique",
                )
            )
            session.execute(
                insert(equipment).values(
                    id=equipment_id,
                    brand="Dell",
                    model="Latitude",
                    serial="SN-IMPORTED-ALICE",
                    category="laptop",
                    assigned_to=imported_person_id,
                    currency="EUR",
                    in_loan_stock=False,
                )
            )
        response = client.post(
            "/api/auth/users",
            json={
                "name": "Alice Martin",
                "email": "alice@orion.fr",
                "role": "operator",
                "password": PASSWORD,
            },
        )

    assert response.status_code == 201, response.text
    assert response.json()["person_id"] == imported_person_id
    with session_factory() as session:
        person = (
            session.execute(select(people).where(people.c.id == imported_person_id))
            .mappings()
            .one()
        )
        account = (
            session.execute(select(accounts).where(accounts.c.person_id == imported_person_id))
            .mappings()
            .one()
        )
        assignment = session.scalar(
            select(equipment.c.assigned_to).where(equipment.c.id == equipment_id)
        )
    assert person["name"] == "Alice Martin"
    assert person["access_role"] == "operator"
    assert person["role"] == "Technicienne informatique"
    assert account["email"] == "alice@orion.fr"
    assert assignment == imported_person_id


def test_production_bootstrap_and_existing_sessions(production, session_factory):
    application, key = production
    with TestClient(application, base_url="https://testserver") as admin:
        assert admin.get("/docs").status_code == 404
        assert admin.get("/health").headers["strict-transport-security"].startswith("max-age=")
        assert admin.get("/health", headers={"Host": "untrusted.example"}).status_code == 400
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
            for email in (correct["email"], "unknown@orion.fr"):
                failure = client.post(
                    "/api/auth/sign-in", json={"email": email, "password": "wrong"}
                )
                assert (failure.status_code, failure.json()) == (
                    401,
                    {"detail": "Invalid credentials"},
                )
    with TestClient(application, base_url="https://testserver") as client:
        limited = client.post("/api/auth/sign-in", json=correct)
        assert limited.status_code == 429
        assert limited.headers["Retry-After"] == "300"
        unknown = client.post("/api/auth/sign-in", json={**correct, "email": "unknown@orion.fr"})
        assert (unknown.status_code, unknown.json(), unknown.headers["Retry-After"]) == (
            limited.status_code,
            limited.json(),
            limited.headers["Retry-After"],
        )
        now += timedelta(seconds=300)
        assert (
            client.post(
                "/api/auth/sign-in", json={**correct, "email": "unknown@orion.fr"}
            ).status_code
            == 401
        )
        assert client.post("/api/auth/sign-in", json=correct).status_code == 200


def test_current_password_checks_are_limited_across_sessions(production, monkeypatch):
    application, key = production
    now = datetime.now(UTC)
    monkeypatch.setattr("app.core.accounts.utc_now", lambda: now)
    change = {"current_password": PASSWORD, "new_password": "Different test passphrase 77!"}
    with (
        TestClient(application, base_url="https://testserver") as first,
        TestClient(application, base_url="https://testserver") as second,
    ):
        assert first.post("/api/auth/workspace", json=setup_body(key)).status_code == 201
        for _ in range(LOGIN_ACCOUNT_LIMIT):
            assert (
                first.put(
                    "/api/auth/password", json={**change, "current_password": "wrong"}
                ).status_code
                == 401
            )
        assert (
            second.post(
                "/api/auth/sign-in", json={"email": "camille@orion.fr", "password": PASSWORD}
            ).status_code
            == 200
        )
        limited = second.put("/api/auth/password", json=change)
        assert limited.status_code == 429
        assert limited.headers["Retry-After"] == "300"
        assert second.get("/api/auth/me").status_code == 200
        now += timedelta(seconds=300)
        assert second.put("/api/auth/password", json=change).status_code == 204
        assert first.get("/api/auth/me").status_code == 401


def test_production_scan_and_sender_domain(production, monkeypatch, tmp_path, session_factory):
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
        triage = incoming["<camille@orion.fr>"]
        assert triage["state"] == "triage"
        assert triage["reason"] == "equipment_unidentified"
        assert triage["questions"]
        assert incoming["<camille@appelia.example>"]["reason"] == "unknown_sender"
        case_id = triage["case_id"]
        path = f"/api/cases/{case_id}"
        case = client.get(path).json()
        assert case["status"] == "prepared"
        assert case["equipment_id"] is None
        assert client.post(path + "/validate", json={}).status_code == 409
        # Older inbox cases may already have been marked as awaiting validation.
        with session_factory.begin() as session:
            session.execute(
                update(cases).where(cases.c.id == case_id).values(status="awaiting_validation")
            )
        refused = client.post(path + "/validate", json={})
        assert refused.status_code == 409
        assert refused.json()["detail"] == "Case requires an identified equipment"
        with session_factory() as session:
            assert (
                session.scalar(
                    select(events.c.seq).where(
                        events.c.case_id == case_id, events.c.type == EventType.VALIDATED.value
                    )
                )
                is None
            )
        assert client.get(path + "/actions").json() == []


def test_production_document_link_uses_workspace_clock(production, monkeypatch, session_factory):
    application, key = production
    settings = application.state.app_settings
    today = settings.today
    settings.demo_today = today - timedelta(days=90)
    end = today + timedelta(days=30)
    monkeypatch.setattr(
        "app.api.routers.imports.inventory_verdict",
        lambda *_: (VerdictValue.COVERED, {"warranty_end": end}),
    )
    equipment_id, document_id = str(uuid4()), str(uuid4())
    with TestClient(application, base_url="https://testserver") as client:
        assert client.post("/api/auth/workspace", json=setup_body(key)).status_code == 201
        with session_factory.begin() as session:
            session.execute(
                insert(equipment).values(
                    id=equipment_id,
                    brand="Dell",
                    model="Latitude",
                    serial="LINK-CLOCK",
                    category="laptop",
                    currency="EUR",
                    in_loan_stock=False,
                )
            )
            session.execute(
                insert(documents).values(
                    id=document_id,
                    kind=DocumentKind.INVOICE.value,
                    filename="invoice.pdf",
                    sha256="a" * 64,
                    mime="application/pdf",
                    source=DocumentSource.UPLOAD.value,
                )
            )
        result = client.post(
            f"/api/import/documents/{document_id}/link", json={"equipment_id": equipment_id}
        )
        assert result.status_code == 200
        assert result.json()["warranty_end"] == end.isoformat()
        assert result.json()["days_left"] == (end - settings.today).days


def test_chat_rejects_whitespace_only_message(production):
    application, key = production
    with TestClient(application, base_url="https://testserver") as client:
        person_id = client.post("/api/auth/workspace", json=setup_body(key)).json()["person_id"]
        conversation = client.post("/api/chat/conversations").json()
        result = client.post(
            f"/api/chat/conversations/{conversation['id']}/messages",
            json={"reporter_id": person_id, "text": " \t\n "},
        )
        assert result.status_code == 422


def test_production_rejects_demo_database_and_insecure_configuration(production, session_factory):
    application, _ = production
    settings = application.state.app_settings
    for overrides in [
        {"journal_anchor_key": "local-dev-only-change-me"},
        {"secret_key": "change-me"},
        {"cookie_secure": False},
        {"public_url": "http://testserver"},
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


@pytest.mark.parametrize(
    ("mode", "recipient", "allowlisted", "sent"),
    [
        ("demo", "warranty@reseller.example", "warranty@reseller.example", True),
        ("demo", "warranty@reseller.fr", "warranty@reseller.fr", False),
        ("production", "warranty@reseller.fr", "warranty@reseller.fr", True),
        ("production", "warranty@reseller.fr", "other@reseller.fr", False),
        ("production", "warranty@bad_domain.fr", "warranty@bad_domain.fr", False),
    ],
)
def test_approved_reseller_claim_recipient_policy(
    mode,
    recipient,
    allowlisted,
    sent,
    app_settings,
    db_engine,
    session_factory,
    monkeypatch,
    tmp_path,
):
    key = secrets.token_urlsafe(32)
    settings = app_settings.model_validate(
        {
            **app_settings.model_dump(),
            "mode": mode,
            "setup_key": key,
            "journal_anchor_key": key,
            "cors_origins": ["https://testserver"],
            "email_sender": "warranty@orion.fr"
            if mode == "production"
            else app_settings.email_sender,
            "gmail_client_id": "test",
            "gmail_client_secret": "test",
            "gmail_refresh_token": "test",
            "gmail_label_id": "test",
        }
    )
    sent_messages = []

    class FakeTransport:
        badge = RealityBadge.REAL if mode == "production" else RealityBadge.REPRODUCTION
        name = "fake-mail"

        def send(self, message):
            sent_messages.append(message)

        def find_sent(self, _message_id):
            return False

        def fetch_replies(self):
            return []

    monkeypatch.setattr("app.actions.email.runtime.GmailTransport", lambda *_: FakeTransport())
    monkeypatch.setattr(
        Orchestrator,
        "_evaluate_verdict",
        staticmethod(
            lambda *_: Verdict(
                value=VerdictValue.COVERED,
                channel=Channel.EMAIL_RESELLER,
                explanation_fr="Couvert",
                explanation_en="Covered",
            )
        ),
    )
    with TestClient(create_app(settings, db_engine), base_url="https://testserver") as client:
        if mode == "production":
            person = client.post("/api/auth/workspace", json=setup_body(key)).json()["person_id"]
        else:
            person = login(client).person_id
        equipment_id, supplier_id = str(uuid4()), str(uuid4())
        invoice_bytes = b"%PDF-local test attachment"
        invoice_path = tmp_path / "invoice.pdf"
        invoice_path.write_bytes(invoice_bytes)
        invoice = Document(
            kind=DocumentKind.INVOICE,
            source=DocumentSource.UPLOAD,
            filename=str(invoice_path),
            sha256=hashlib.sha256(invoice_bytes).hexdigest(),
            mime="application/pdf",
        )
        with session_factory.begin() as session:
            write_settings(session, Settings(email_allowlist=[allowlisted]))
            session.execute(
                insert(equipment).values(
                    id=equipment_id,
                    brand="Jabra",
                    model="Evolve",
                    serial="ORION65",
                    category="headset",
                    assigned_to=person,
                    currency="EUR",
                    in_loan_stock=False,
                )
            )
            session.execute(
                insert(suppliers).values(
                    id=supplier_id,
                    name="Reseller",
                    email=recipient,
                    address="1 rue du Port",
                    postal_code="75001",
                    city="Paris",
                    country="France",
                    siret="12345678900013",
                )
            )
            session.execute(
                insert(equipment_suppliers).values(
                    equipment_id=equipment_id, supplier_id=supplier_id
                )
            )
            session.execute(insert(documents).values(**invoice.model_dump(mode="json")))
            session.execute(
                insert(equipment_documents).values(
                    equipment_id=equipment_id, document_id=str(invoice.id)
                )
            )
        conversation_id = client.post("/api/chat/conversations").json()["id"]
        report = client.post(
            f"/api/chat/conversations/{conversation_id}/messages",
            json={"reporter_id": person, "text": "Mon casque ORION65 ne charge plus."},
        )
        assert report.status_code == 200, report.text
        path = f"/api/cases/{report.json()['case_id']}"
        assert client.get(path).json()["status"] == "awaiting_validation"
        assert sent_messages == []
        approved = client.post(path + "/validate", json={})
        assert approved.status_code == 200, approved.text
        [entry] = client.get(path + "/actions").json()
        assert entry["action"]["channel"] == "email_reseller"
        if sent:
            assert entry["results"][0]["status"] == "success"
            assert [message["To"] for message in sent_messages] == [recipient]
            if mode == "production":
                assert sent_messages[0]["From"] == "camille@orion.fr"
                assert (
                    next(sent_messages[0].iter_attachments()).get_payload(decode=True)
                    == invoice_bytes
                )
        else:
            expected = (
                "recipient_not_allowed"
                if recipient == allowlisted
                else "email address is not on the allowlist"
            )
            assert entry["results"][0]["error"] == expected
            assert sent_messages == []
