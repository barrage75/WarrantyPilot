from datetime import UTC, date, datetime
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_DEMO_PASSWORD = "appelia-demo"
DEMO_EMAIL_SENDER = "warrantypilot@appelia.example"
DEV_MAIL_SECRET_KEY = "warrantypilot-public-demo-mail-key"
DEFAULT_ANCHOR_KEYS = frozenset(
    {"local-dev-only-change-me", "not-a-real-key-change-before-use", "change-me", ""}
)
DEFAULT_SECRET_KEYS = frozenset(
    {
        "local-dev-only-change-me",
        "not-a-real-key-change-before-use",
        "change-me",
        "dev-secret-key",
        DEV_MAIL_SECRET_KEY,
        "",
    }
)
_DEFAULT_CORS_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")
_DEFAULT_TRUSTED_HOSTS = ("127.0.0.1", "localhost", "testserver")


def _normalize_origin(value: str) -> str | None:
    parts = urlsplit(value.strip())
    if not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}"


def _extract_hostname(value: str) -> str | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    parsed = urlsplit(cleaned if "://" in cleaned else f"https://{cleaned}")
    return parsed.hostname.lower() if parsed.hostname else None


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="WP_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    environment: str = Field(default="dev", validation_alias="WP_ENV")
    mode: Literal["demo", "production"] = "demo"
    setup_key: SecretStr | None = None
    database_url: str = "sqlite:///runtime/warrantypilot.db"
    journal_anchor_key: SecretStr = SecretStr("local-dev-only-change-me")
    secret_key: SecretStr | None = None
    anchor_file: Path = Path("runtime/anchors/anchors.jsonl")
    smtp_port: int = Field(default=2525, ge=1, le=65535)
    maildir_path: Path = Path("runtime/mail")
    email_sent_ledger_path: Path = Path("runtime/email_sent.jsonl")
    email_sender: str = DEMO_EMAIL_SENDER
    email_ai_disclosure: bool = True
    email_manufacturer_recipients: dict[str, str] = Field(default_factory=dict)
    email_lessor_recipient: str | None = None
    followup_interval_s: float = Field(default=0, ge=0)
    followup_outbox_path: Path = Path("runtime/followup.sqlite3")
    gmail_client_id: SecretStr | None = None
    gmail_client_secret: SecretStr | None = None
    gmail_refresh_token: SecretStr | None = None
    gmail_label_id: str | None = None
    dell_warranty_client_id: SecretStr | None = None
    dell_warranty_client_secret: SecretStr | None = None
    lenovo_warranty_client_id: SecretStr | None = None
    public_url: str | None = None
    domain: str | None = None
    cookie_secure: bool | None = None
    frontend_dist_dir: Path | None = None
    cors_origins: list[str] = Field(default_factory=lambda: list(_DEFAULT_CORS_ORIGINS))
    trusted_hosts: list[str] = Field(default_factory=lambda: list(_DEFAULT_TRUSTED_HOSTS))
    demo_mode: bool = True
    demo_today: date = date(2026, 11, 20)
    demo_password: SecretStr | None = None
    demo_any_password: bool = True
    session_ttl_hours: int = Field(default=8, ge=1, le=24)
    max_auto_threshold_eur: Decimal = Field(default=Decimal("1000"), ge=0)
    journal_archive_dir: Path = Path("runtime/journal-archive")
    auto_anchor_every: int = Field(default=20, ge=1)

    @model_validator(mode="after")
    def production_defaults(self) -> Self:
        if not self.is_production:
            return self
        self.demo_mode = False
        self.demo_any_password = False
        defaults = {
            "database_url": "sqlite:///runtime/production/warrantypilot.db",
            "anchor_file": Path("runtime/production/anchors/anchors.jsonl"),
            "journal_archive_dir": Path("runtime/production/journal-archive"),
            "maildir_path": Path("runtime/production/mail"),
            "email_sent_ledger_path": Path("runtime/production/email_sent.jsonl"),
            "followup_outbox_path": Path("runtime/production/followup.sqlite3"),
            "email_sender": "",
            "cors_origins": [],
        }
        for name, value in defaults.items():
            if name not in self.model_fields_set:
                setattr(self, name, value)
        return self

    @property
    def is_production(self) -> bool:
        return self.mode == "production"

    @property
    def today(self) -> date:
        if self.demo_mode and not self.is_production:
            return self.demo_today
        return datetime.now(UTC).date()

    def effective_cookie_secure(self) -> bool:
        if self.cookie_secure is not None:
            return self.cookie_secure
        return self.is_production or self.environment != "dev"

    def effective_cors_origins(self) -> list[str]:
        derived: list[str] = []
        if self.public_url:
            origin = _normalize_origin(self.public_url)
            if origin:
                derived.append(origin)
        if self.domain:
            host = _extract_hostname(self.domain)
            if host:
                derived.append(f"https://{host}")
        if derived:
            if (self.is_production or self.environment != "dev") and tuple(
                self.cors_origins
            ) == _DEFAULT_CORS_ORIGINS:
                return _dedupe(derived)
            return _dedupe([*self.cors_origins, *derived])
        return list(self.cors_origins)

    def effective_trusted_hosts(self) -> list[str]:
        derived: list[str] = []
        if self.public_url:
            host = _extract_hostname(self.public_url)
            if host:
                derived.append(host)
        if self.domain:
            host = _extract_hostname(self.domain)
            if host:
                derived.append(host)
        if derived:
            if (self.is_production or self.environment != "dev") and tuple(
                self.trusted_hosts
            ) == _DEFAULT_TRUSTED_HOSTS:
                return _dedupe([*derived, "127.0.0.1", "localhost"])
            return _dedupe([*self.trusted_hosts, *derived])
        return list(self.trusted_hosts)

    def active_demo_password(self) -> str:
        if self.demo_password is not None and self.demo_password.get_secret_value():
            return self.demo_password.get_secret_value()
        if self.environment == "dev":
            return DEV_DEMO_PASSWORD
        raise InsecureConfigurationError("WP_DEMO_PASSWORD is required outside env=dev")

    def mail_secret_key(self) -> SecretStr | None:
        demo_development = self.demo_mode and not self.is_production and self.environment == "dev"
        if demo_development and self.secret_key is None:
            return SecretStr(DEV_MAIL_SECRET_KEY)
        if not demo_development and (
            self.secret_key is None
            or self.secret_key.get_secret_value().strip() in DEFAULT_SECRET_KEYS
        ):
            return None
        return self.secret_key


class InsecureConfigurationError(RuntimeError):
    pass


def assert_secure_configuration(settings: AppSettings) -> None:
    if settings.environment == "dev" and not settings.is_production:
        return
    if (
        settings.secret_key is not None
        and settings.secret_key.get_secret_value().strip() in DEFAULT_SECRET_KEYS
    ):
        raise InsecureConfigurationError(
            "WP_SECRET_KEY uses a public default value outside demo development"
        )
    if settings.is_production:
        key = settings.journal_anchor_key.get_secret_value().strip()
        if key in DEFAULT_ANCHOR_KEYS or len(key) < 32:
            raise InsecureConfigurationError("Production requires a private WP_JOURNAL_ANCHOR_KEY")
        if settings.setup_key is not None and len(settings.setup_key.get_secret_value()) < 32:
            raise InsecureConfigurationError("WP_SETUP_KEY must contain at least 32 characters")
        if not settings.effective_cookie_secure():
            raise InsecureConfigurationError("Production requires WP_COOKIE_SECURE")
        hosts = settings.effective_trusted_hosts()
        if not hosts or any("*" in host for host in hosts):
            raise InsecureConfigurationError("Production requires explicit WP_TRUSTED_HOSTS")
        for origin in settings.effective_cors_origins():
            url = urlsplit(origin)
            is_loopback_http = url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1"}
            if (
                "*" in origin
                or not url.hostname
                or (url.scheme != "https" and not is_loopback_http)
            ):
                raise InsecureConfigurationError("Production requires HTTPS WP_CORS_ORIGINS")
        if settings.email_sender.casefold().endswith("@appelia.example"):
            raise InsecureConfigurationError("Production cannot use the demo WP_EMAIL_SENDER")
        return
    if settings.journal_anchor_key.get_secret_value().strip() in DEFAULT_ANCHOR_KEYS:
        raise InsecureConfigurationError(
            "WP_JOURNAL_ANCHOR_KEY uses a public default value outside env=dev"
        )
    password = settings.active_demo_password()
    if password.strip() == DEV_DEMO_PASSWORD:
        raise InsecureConfigurationError(
            "WP_DEMO_PASSWORD cannot use the dev default outside env=dev"
        )


@lru_cache
def get_settings() -> AppSettings:
    return AppSettings()
