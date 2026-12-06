from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import insert

from app.api.main import create_app
from app.core.db import create_schema, make_engine, make_session_factory
from app.core.settings import (
    DEV_DEMO_PASSWORD,
    AppSettings,
    InsecureConfigurationError,
    assert_secure_configuration,
)
from app.core.tables import people


def _prod_settings(tmp_path: Path, **overrides: object) -> AppSettings:
    defaults: dict[str, object] = {
        "WP_ENV": "prod",
        "database_url": "sqlite:///:memory:",
        "journal_anchor_key": SecretStr("strong-anchor-key-prod-0123456789"),
        "secret_key": SecretStr("strong-secret-key-prod-0123456789"),
        "demo_password": SecretStr("strong-admin-password-prod"),
        "demo_mode": False,
        "domain": "warranty.example.com",
        "public_url": "https://warranty.example.com",
        "anchor_file": tmp_path / "anchors" / "anchors.jsonl",
        "maildir_path": tmp_path / "mail",
        "email_sent_ledger_path": tmp_path / "email_sent.jsonl",
        "followup_interval_s": 0,
        "followup_outbox_path": tmp_path / "followup.sqlite3",
        "journal_archive_dir": tmp_path / "journal-archive",
    }
    defaults.update(overrides)
    return AppSettings(_env_file=None, **defaults)  # type: ignore[arg-type]


def test_prod_rejects_default_secret_key_and_dev_password(tmp_path: Path) -> None:
    good = _prod_settings(tmp_path)
    assert_secure_configuration(good)

    with pytest.raises(InsecureConfigurationError, match="WP_SECRET_KEY"):
        assert_secure_configuration(
            good.model_copy(update={"secret_key": SecretStr("not-a-real-key-change-before-use")})
        )

    with pytest.raises(InsecureConfigurationError, match="WP_DEMO_PASSWORD"):
        assert_secure_configuration(
            good.model_copy(update={"demo_password": SecretStr(DEV_DEMO_PASSWORD)})
        )

    dev = AppSettings(_env_file=None, environment="dev")
    assert_secure_configuration(dev)


def test_example_env_uses_mode_specific_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    example = Path(__file__).resolve().parents[3] / ".env.example"
    monkeypatch.delenv("WP_DATABASE_URL", raising=False)
    monkeypatch.delenv("WP_ANCHOR_FILE", raising=False)
    for mode, directory in [("demo", "runtime"), ("production", "runtime/production")]:
        monkeypatch.setenv("WP_MODE", mode)
        settings = AppSettings(_env_file=example)
        assert settings.database_url == f"sqlite:///{directory}/warrantypilot.db"
        assert settings.anchor_file == Path(directory) / "anchors" / "anchors.jsonl"


def test_cors_and_trusted_hosts_derived_from_domain(tmp_path: Path) -> None:
    settings = _prod_settings(
        tmp_path,
        domain="warranty.example.com",
        public_url="https://warranty.example.com",
    )
    assert settings.effective_cors_origins() == ["https://warranty.example.com"]
    assert settings.effective_trusted_hosts() == [
        "warranty.example.com",
        "127.0.0.1",
        "localhost",
    ]


def test_security_headers_and_secure_cookie_in_prod(tmp_path: Path) -> None:
    settings = _prod_settings(tmp_path)
    engine = make_engine("sqlite:///:memory:")
    create_schema(engine)
    session_factory = make_session_factory(engine)
    admin_id = str(uuid4())
    with session_factory.begin() as session:
        session.execute(
            insert(people).values(
                id=admin_id,
                name="Admin Prod",
                email="admin@example.com",
                role="responsable informatique",
                access_role="admin",
            )
        )

    app = create_app(app_settings=settings, app_engine=engine, session_factory=session_factory)
    with TestClient(app, base_url="https://warranty.example.com") as client:
        root_health = client.get("/health")
        assert root_health.status_code == 200
        assert root_health.json() == {"status": "ok"}
        assert root_health.headers["x-content-type-options"] == "nosniff"
        assert root_health.headers["x-frame-options"] == "DENY"
        assert root_health.headers["referrer-policy"] == "strict-origin-when-cross-origin"
        assert "default-src 'self'" in root_health.headers["content-security-policy"]
        assert "max-age=31536000" in root_health.headers["strict-transport-security"]

        api_health = client.get("/api/health")
        assert api_health.status_code == 200
        assert api_health.json() == {"status": "ok"}

        login_resp = client.post(
            "/api/auth/login",
            json={"person_id": admin_id, "password": "strong-admin-password-prod"},
            headers={"Origin": "https://warranty.example.com"},
        )
        assert login_resp.status_code == 200
        set_cookie = login_resp.headers["set-cookie"].lower()
        assert "httponly" in set_cookie
        assert "secure" in set_cookie
        assert "samesite=strict" in set_cookie
    engine.dispose()


def test_static_frontend_spa_serving_and_traversal_guard(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("<!doctype html><html><body>Warranty</body></html>")
    (dist_dir / "assets" / "app.js").write_text("console.log('ok');")
    (tmp_path / "secret.txt").write_text("do-not-leak")

    settings = _prod_settings(tmp_path, frontend_dist_dir=dist_dir)
    engine = make_engine("sqlite:///:memory:")
    create_schema(engine)
    app = create_app(
        app_settings=settings,
        app_engine=engine,
        session_factory=make_session_factory(engine),
    )

    with TestClient(app, base_url="https://warranty.example.com") as client:
        home = client.get("/")
        assert home.status_code == 200
        assert "Warranty" in home.text

        asset = client.get("/assets/app.js")
        assert asset.status_code == 200
        assert "console.log('ok');" in asset.text

        spa_route = client.get("/cases/some-id")
        assert spa_route.status_code == 200
        assert "Warranty" in spa_route.text

        unknown_api = client.get("/api/does-not-exist")
        assert unknown_api.status_code == 404
        assert unknown_api.json() == {"detail": "Not Found"}

        traversal = client.get("/..%2Fsecret.txt")
        assert "do-not-leak" not in traversal.text
    engine.dispose()
