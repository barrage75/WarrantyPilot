import asyncio
import socket
import socketserver
import ssl
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

import pytest
from aiosmtpd.controller import Controller
from aiosmtpd.smtp import AuthResult, Envelope, LoginPassword
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select, update

from app.actions.email.config import MailConfigError, MailUpdate
from app.actions.email.internet import PROCESSED
from app.actions.email.runtime import MailRuntime
from app.actions.email.transports import GmailTransport, parse_message
from app.api.main import create_app
from app.contracts.models import Settings
from app.core.db import create_schema, make_engine, make_session_factory
from app.core.settings import DEV_MAIL_SECRET_KEY
from app.core.settings_store import write_settings
from app.core.tables import accounts, cases, documents, events, mail_settings, people, suppliers
from app.intake.documents import DocumentIntake
from app.intake.service import IntakeService
from app.intake.transports import MaildirInbox
from tests.auth_helpers import SAMY_ID, login
from tests.integration.intake.test_evidence_linking import add_supplier, invoice, seed_device
from tests.integration.intake.test_intake import mail
from tests.integration.test_production_accounts import setup_body

USERNAME = "company"
PASSWORD = "local-test-mail-password"


class ImapHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.wfile.write(b"* OK Local test IMAP\r\n")
        while line := self.rfile.readline():
            tag, command, *args = line.rstrip().split(maxsplit=2)
            argument = args[0] if args else b""
            if command == b"CAPABILITY":
                self.wfile.write(b"* CAPABILITY IMAP4rev1\r\n")
            elif command == b"LOGIN":
                if argument != f'{USERNAME} "{PASSWORD}"'.encode():
                    self.wfile.write(tag + b" NO [AUTHENTICATIONFAILED] credentials rejected\r\n")
                    continue
            elif command == b"SELECT":
                if argument != b'"Company folder"':
                    self.wfile.write(tag + b" NO mailbox not found\r\n")
                    continue
                self.wfile.write(
                    b"* FLAGS (\\Seen)\r\n* 3 EXISTS\r\n"
                    b"* OK [PERMANENTFLAGS (\\Seen \\*)] writable\r\n"
                )
            elif command == b"UID":
                operation, _, data = argument.partition(b" ")
                server = self.server
                if operation == b"SEARCH":
                    assert data.startswith(f"UNKEYWORD {PROCESSED} SMALLER ".encode())
                    uids = b" ".join(uid for uid in server.messages if uid not in server.marked)
                    self.wfile.write(b"* SEARCH " + uids + b"\r\n")
                elif operation == b"FETCH":
                    uid, args = data.split(maxsplit=1)
                    assert args == b"(BODY.PEEK[])"
                    raw = server.messages[uid]
                    size = str(len(raw)).encode()
                    self.wfile.write(b"* 1 FETCH (UID " + uid + b" BODY[] {" + size + b"}\r\n")
                    self.wfile.write(raw + b")\r\n")
                elif operation == b"STORE":
                    uids, args = data.split(maxsplit=1)
                    assert args == f"+FLAGS.SILENT ({PROCESSED})".encode()
                    server.marked.update(uids.split(b","))
                else:
                    raise AssertionError(operation)
            elif command == b"LOGOUT":
                self.wfile.write(b"* BYE closing\r\n" + tag + b" OK logout\r\n")
                return
            else:
                raise AssertionError(command)
            self.wfile.write(tag + b" OK " + command + b" complete\r\n")


class ImapServer(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, context: ssl.SSLContext) -> None:
        super().__init__(("127.0.0.1", 0), ImapHandler)
        self.context = context
        self.messages: dict[bytes, bytes] = {}
        self.marked: set[bytes] = set()

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        sock, address = super().get_request()
        return self.context.wrap_socket(sock, server_side=True), address


class SmtpCapture:
    def __init__(self) -> None:
        self.messages: list[EmailMessage] = []

    async def handle_DATA(self, server, session, envelope: Envelope) -> str:
        self.messages.append(parse_message(envelope.original_content))
        return "250 accepted"


def authenticate(server, session, envelope, mechanism, auth_data) -> AuthResult:
    valid = isinstance(auth_data, LoginPassword) and (auth_data.login, auth_data.password) == (
        USERNAME.encode(),
        PASSWORD.encode(),
    )
    return AuthResult(success=valid, handled=False)


@pytest.fixture
def tls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ssl.SSLContext:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "local.pem"
    pem.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path = tmp_path / "local.key"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem, key_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(pem))
    return context


@pytest.fixture(params=["starttls", "ssl"])
def servers(tls: ssl.SSLContext, request: pytest.FixtureRequest) -> Generator:
    handler = SmtpCapture()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    ssl_option = {"tls_context" if request.param == "starttls" else "ssl_context": tls}
    smtp = Controller(
        handler,
        hostname="127.0.0.1",
        port=port,
        authenticator=authenticate,
        auth_require_tls=request.param == "starttls",
        **ssl_option,
    )
    smtp.start()
    with ImapServer(tls) as imap:
        thread = Thread(target=imap.serve_forever, daemon=True)
        thread.start()
        try:
            yield (
                handler,
                imap,
                {
                    "smtp": {
                        "host": "localhost",
                        "port": port,
                        "security": request.param,
                        "username": USERNAME,
                    },
                    "imap": {
                        "host": "localhost",
                        "port": imap.server_address[1],
                        "security": "ssl",
                        "username": USERNAME,
                    },
                    "smtp_password": PASSWORD,
                    "imap_password": PASSWORD,
                    "sender": "claims@company.test",
                    "folder": "Company folder",
                    "interval_seconds": 0,
                },
            )
        finally:
            imap.shutdown()
            thread.join()
            smtp.stop()


def test_real_mailbox_end_to_end(tmp_path, monkeypatch, app_settings, servers) -> None:
    smtp, imap, config = servers
    config = {**config, "sender": ""}
    monkeypatch.setenv("WP_INTAKE_DOCUMENTS", str(tmp_path / "documents"))
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    setup_key = "test-only-workspace-key-for-mailboxes-1234"
    settings = app_settings.model_validate(
        {
            **app_settings.model_dump(),
            "mode": "production",
            "email_sender": "unused@not-the-workspace.fr",
            "setup_key": setup_key,
            "journal_anchor_key": setup_key,
            "cors_origins": ["https://testserver"],
            "secret_key": SecretStr("test-only-random-key-for-mailboxes-1234"),
        }
    )
    engine = make_engine(f"sqlite:///{tmp_path / 'mail.db'}")
    sessions = make_session_factory(engine)
    application = create_app(settings, engine, sessions)
    with TestClient(application, base_url="https://testserver") as api:
        assert api.get("/api/mailbox").status_code == 401
        setup = api.post(
            "/api/auth/workspace",
            json=setup_body(
                setup_key,
                company_name="Studio Company",
                email_domain="company.fr",
                email="mailbox@company.fr",
            ),
        )
        assert setup.status_code == 201, setup.text
        admin_id = setup.json()["person_id"]
        with sessions.begin() as session:
            device, employee = seed_device(session)
            add_supplier(session, [device])
            session.execute(update(suppliers).values(email="claims@vendor.fr"))
            session.execute(
                update(people)
                .where(people.c.id == str(employee.id))
                .values(
                    name="Paul Martin",
                    email="employee@company.fr",
                    access_role="operator",
                )
            )
            session.execute(
                people.insert().values(
                    id=str(uuid4()),
                    name="External",
                    email="external@elsewhere.fr",
                    access_role="operator",
                )
            )
            session.execute(
                accounts.insert().values(
                    person_id=str(employee.id),
                    email="employee@company.fr",
                    password_hash="unused",
                    active=True,
                )
            )
            write_settings(
                session,
                Settings(
                    email_allowlist=["claims@vendor.fr"],
                    auto_send_threshold_eur="500",
                ),
            )

        login(api, role="operator", person_id=str(employee.id))
        for method, path in [
            ("GET", "/api/mailbox"),
            ("PUT", "/api/mailbox"),
            ("POST", "/api/mailbox/test"),
            ("POST", "/api/mailbox/poll"),
        ]:
            assert api.request(method, path, json=config).status_code == 403
        login(api, person_id=admin_id)
        assert (
            api.put("/api/mailbox", json={**config, "sender": "external@vendor.fr"}).status_code
            == 422
        )
        result = api.put("/api/mailbox", json=config)
        assert result.status_code == 200, result.text
        assert result.json()["config"]["sender"] == "mailbox@company.fr"
        login(api, role="operator", person_id=str(employee.id))
        assert api.post("/api/intake/poll").status_code == 403
        login(api, person_id=admin_id)
        assert "password" not in result.text and PASSWORD not in api.get("/api/mailbox").text
        with sessions() as session:
            assert PASSWORD not in str(session.scalar(select(mail_settings.c.config)))
        wrong = {**config, "smtp_password": "wrong-password"}
        assert api.put("/api/mailbox", json=wrong).status_code == 200
        failed = api.post("/api/mailbox/test").json()
        assert failed["smtp"]["ok"] is False and "535" in failed["smtp"]["detail"]
        assert failed["imap"]["ok"] is True
        assert api.put("/api/mailbox", json=config).status_code == 200
        assert (
            api.put(
                "/api/mailbox",
                json={
                    **config,
                    "smtp_password": None,
                    "imap_password": None,
                },
            ).status_code
            == 200
        )
        tested = api.post("/api/mailbox/test").json()
        assert "235" in tested["smtp"]["detail"] and tested["imap"]["ok"] is True
        assert smtp.messages == []

        content = invoice().replace(b"Appelia", b"Studio Company")
        failure = mail(f"Mon casque {device.serial} est en panne.", sender="employee@company.fr")
        bill = mail("Facture jointe", sender="vendor@vendor.fr")
        bill.add_attachment(content, maintype="application", subtype="xml", filename="facture.xml")
        for uid, message in enumerate((bill, failure), start=1):
            message.replace_header("Message-ID", f"<test-{uid}@company.fr>")
            imap.messages[str(uid).encode()] = message.as_bytes()
        received = api.post("/api/mailbox/poll")
        assert received.status_code == 200, received.text
        result = received.json()
        assert [item["state"] for item in result["messages"]] == ["invoice", "failure"]
        _, incident = result["messages"]
        case_id = incident["case_id"]
        assert smtp.messages == []
        assert api.get(f"/api/cases/{case_id}").json()["status"] == "awaiting_validation"
        validated = api.post(f"/api/cases/{case_id}/validate", json={})
        assert validated.status_code == 200, validated.text
        assert validated.json()["status"] in {"sent", "tracked"}
        assert api.post(f"/api/cases/{case_id}/validate", json={}).status_code == 409
        assert len(smtp.messages) == 1
        sent = smtp.messages[0]
        assert sent["From"] == "mailbox@company.fr"
        assert "Studio Company" in sent.get_body().get_content()
        assert sent["X-WarrantyPilot-AI"] == "generated"
        (attachment,) = sent.iter_attachments()
        assert attachment.get_filename() == "facture.xml"
        assert attachment.get_payload(decode=True) == content

        reply = mail(
            "<p>Votre demande est <b>acceptée</b>.</p><script>refusée</script>",
            sender="support@vendor.fr",
            message_id="<test-3@company.fr>",
        )
        reply.replace_header("Content-Type", "text/html; charset=utf-8")
        reply["In-Reply-To"] = str(sent["Message-ID"])
        reply.add_attachment(
            content.replace(b"APP-001", b"APP-002").replace(b"FAKE-001", b"FAKE-002"),
            maintype="application",
            subtype="xml",
            filename="followup.xml",
        )
        imap.messages[b"6"] = reply.as_bytes()
        forged = mail(
            "Votre demande est refusée.",
            sender="claims@attacker.fr",
            message_id="<forged-reply@attacker.fr>",
        )
        forged["In-Reply-To"] = str(sent["Message-ID"])
        imap.messages[b"3"] = forged.as_bytes()
        spoofed = mail(
            "Mon casque est en panne.",
            sender="employee@company.fr",
            message_id="<spoofed@company.fr>",
        )
        spoofed["Authentication-Results"] = "mx.company.fr; spf=pass; dmarc=fail"
        imap.messages[b"4"] = spoofed.as_bytes()
        malformed = mail(
            "Certainement refusée.",
            sender="support@vendor.fr",
            message_id="<bad-charset@vendor.fr>",
        )
        malformed["In-Reply-To"] = str(sent["Message-ID"])
        malformed.replace_header("Content-Type", "text/plain; charset=no-such-charset")
        imap.messages[b"5"] = malformed.as_bytes()
        external = mail(
            "Mon casque est en panne.",
            sender="external@elsewhere.fr",
            message_id="<external@elsewhere.fr>",
        )
        imap.messages[b"9"] = external.as_bytes()
        with monkeypatch.context() as patch:

            def fail_to_record(*args, **kwargs):
                raise RuntimeError("simulated follow-up write failure")

            patch.setattr("app.api.routers.mailbox._record_result", fail_to_record)
            assert api.post("/api/mailbox/poll").status_code == 502
            assert imap.marked == {b"1", b"2"}
        with sessions() as session:
            assert session.scalar(select(func.count()).select_from(documents)) == 2
            assert session.scalar(select(func.count()).select_from(cases)) == 1
        received = api.post("/api/mailbox/poll")
        assert received.status_code == 200, received.text
        result = received.json()
        assert result["replies"] == 1
        assert [item["state"] for item in result["messages"]] == ["duplicate"] * 5
        with sessions() as session:
            receipts = list(session.scalars(select(events.c.payload)))
            assert [
                entry["outcome"] for entry in receipts if entry.get("kind") == "email_reply"
            ] == ["accepted"]
            ignored = {entry.get("reason") for entry in receipts if entry.get("state") == "ignored"}
            assert {"authentication_failed", "malformed_message", "unknown_sender"} <= ignored
        assert api.get(f"/api/cases/{case_id}").json()["status"] == "tracked"
        assert imap.marked == {b"1", b"2", b"3", b"4", b"5", b"6", b"9"}
        assert api.post("/api/mailbox/poll").json() == {"messages": [], "replies": 0}
        imap.messages[b"7"] = failure.as_bytes()
        assert api.post("/api/mailbox/poll").json()["messages"][0]["state"] == "duplicate"

        forwarded = mail(
            "Message pour information.",
            sender="employee@company.fr",
            message_id="<forwarded@company.fr>",
        )
        forwarded.add_attachment(failure, filename="incident.eml")
        imap.messages[b"10"] = forwarded.as_bytes()
        assert api.post("/api/mailbox/poll").json()["messages"] == [
            {
                "message_id": "<forwarded@company.fr>",
                "state": "ignored",
                "reason": "other",
                "rejected": ["invalid_attachment"],
            }
        ]

        imap.messages[b"8"] = mail("Message périodique").as_bytes()
        assert api.put("/api/mailbox", json={**config, "interval_seconds": 1}).status_code == 200
        deadline = monotonic() + 5
        while b"8" not in imap.marked and monotonic() < deadline:
            sleep(0.05)
        assert b"8" in imap.marked


def test_public_demo_key_is_rejected_outside_demo(app_settings, servers) -> None:
    _, _, raw = servers
    engine = make_engine("sqlite://")
    create_schema(engine)
    sessions = make_session_factory(engine)
    demo = MailRuntime(app_settings, sessions)
    config = MailUpdate.model_validate(raw)
    demo.save(config)
    assert demo.resolve()[1].mode == "smtp_imap"
    for key in (None, SecretStr(DEV_MAIL_SECRET_KEY)):
        runtime = MailRuntime(
            app_settings.model_copy(
                update={
                    "demo_mode": False,
                    "secret_key": key,
                }
            ),
            sessions,
        )
        assert runtime.resolve()[1].problem == "missing_secret_key"
        with pytest.raises(MailConfigError, match="missing_secret_key"):
            runtime.save(config)


@pytest.mark.parametrize("variable", ["WP_MAIL_CONFIG", "WP_MAIL_MICROSOFT"])
def test_invalid_mail_environment_keeps_api_available(
    tmp_path, monkeypatch, app_settings, variable
) -> None:
    monkeypatch.setenv(variable, "{bad json")
    engine = make_engine(f"sqlite:///{tmp_path / 'mail.db'}")
    sessions = make_session_factory(engine)
    with TestClient(create_app(app_settings, engine, sessions)) as api:
        with sessions.begin() as session:
            session.execute(
                people.insert().values(id=str(SAMY_ID), name="Admin", access_role="admin")
            )
        login(api, person_id=SAMY_ID)
        response = api.get("/api/mailbox")
        assert response.status_code == 200
        assert response.json()["mode"] == "error"
        assert response.json()["problem"] == "invalid_environment"


def test_gmail_poll_resolves_and_fetches_off_event_loop(
    tmp_path, monkeypatch, app_settings
) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'mail.db'}")
    sessions = make_session_factory(engine)
    application = create_app(app_settings, engine, sessions)
    with TestClient(application) as api:
        with sessions.begin() as session:
            session.execute(
                people.insert().values(id=str(SAMY_ID), name="Admin", access_role="admin")
            )
        login(api, person_id=SAMY_ID)
        runtime = application.state.mail_runtime
        resolve = runtime.resolve
        gmail = GmailTransport(lambda: "", "label")

        def off_loop_resolve():
            with pytest.raises(RuntimeError, match="no running event loop"):
                asyncio.get_running_loop()
            return resolve()

        def off_loop_fetch():
            with pytest.raises(RuntimeError, match="no running event loop"):
                asyncio.get_running_loop()
            return [mail("Autre", message_id="<gmail@company.test>")]

        monkeypatch.setattr(runtime, "resolve", off_loop_resolve)
        monkeypatch.setattr(runtime, "gmail", gmail)
        monkeypatch.setattr(gmail, "fetch_replies", off_loop_fetch)
        response = api.post("/api/intake/poll")
        assert response.status_code == 200, response.text
        assert response.json()["messages"][0]["message_id"] == "<gmail@company.test>"


async def test_attachment_preparation_precedes_sqlite_transaction(tmp_path, monkeypatch) -> None:
    engine = make_engine(f"sqlite:///{tmp_path / 'mail.db'}")
    create_schema(engine)
    sessions = make_session_factory(engine)
    storage = DocumentIntake(tmp_path / "docs")
    intake = IntakeService(MaildirInbox(tmp_path / "inbox"), storage)
    bill = mail("Facture jointe")
    bill.add_attachment(invoice(), maintype="application", subtype="xml", filename="facture.xml")
    prepare = storage.prepare
    with sessions() as session:

        async def before_transaction(*args, **kwargs):
            assert not session.in_transaction()
            return await prepare(*args, **kwargs)

        monkeypatch.setattr(storage, "prepare", before_transaction)
        result = await intake.poll(session, messages=[bill])
        assert result["messages"][0]["state"] == "invoice"
