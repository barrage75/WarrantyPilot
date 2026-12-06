from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_DEMO_PASSWORD = "appelia-demo"
DEFAULT_ANCHOR_KEYS = frozenset(
    {"local-dev-only-change-me", "not-a-real-key-change-before-use", "change-me", ""}
)
DEFAULT_SECRET_KEYS = frozenset(
    {
        "local-dev-only-change-me",
        "not-a-real-key-change-before-use",
        "change-me",
        "dev-secret-key",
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
    database_url: str = "sqlite:///runtime/warrantypilot.db"
    journal_anchor_key: SecretStr = SecretStr("local-dev-only-change-me")
    secret_key: SecretStr | None = None
    anchor_file: Path = Path("runtime/anchors/anchors.jsonl")
    smtp_port: int = Field(default=2525, ge=1, le=65535)
    maildir_path: Path = Path("runtime/mail")
    email_sent_ledger_path: Path = Path("runtime/email_sent.jsonl")
    email_sender: str = "warrantypilot@appelia.example"
    email_ai_disclosure: bool = True
    followup_interval_s: float = Field(default=0, ge=0)
    followup_outbox_path: Path = Path("runtime/followup.sqlite3")
    gmail_client_id: SecretStr | None = None
    gmail_client_secret: SecretStr | None = None
    gmail_refresh_token: SecretStr | None = None
    gmail_label_id: str | None = None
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

    def effective_cookie_secure(self) -> bool:
        if self.cookie_secure is not None:
            return self.cookie_secure
        return self.environment != "dev"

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
            if self.environment != "dev" and tuple(self.cors_origins) == _DEFAULT_CORS_ORIGINS:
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
            if self.environment != "dev" and tuple(self.trusted_hosts) == _DEFAULT_TRUSTED_HOSTS:
                return _dedupe([*derived, "127.0.0.1", "localhost"])
            return _dedupe([*self.trusted_hosts, *derived])
        return list(self.trusted_hosts)

    def active_demo_password(self) -> str:
        if self.demo_password is not None and self.demo_password.get_secret_value():
            return self.demo_password.get_secret_value()
        if self.environment == "dev":
            return DEV_DEMO_PASSWORD
        raise InsecureConfigurationError("WP_DEMO_PASSWORD is required outside env=dev")


class InsecureConfigurationError(RuntimeError):
    pass


def assert_secure_configuration(settings: AppSettings) -> None:
    if settings.environment == "dev":
        return
    if settings.journal_anchor_key.get_secret_value().strip() in DEFAULT_ANCHOR_KEYS:
        raise InsecureConfigurationError(
            "WP_JOURNAL_ANCHOR_KEY uses a public default value outside env=dev"
        )
    if (
        settings.secret_key is not None
        and settings.secret_key.get_secret_value().strip() in DEFAULT_SECRET_KEYS
    ):
        raise InsecureConfigurationError(
            "WP_SECRET_KEY uses a public default value outside env=dev"
        )
    password = settings.active_demo_password()
    if password.strip() == DEV_DEMO_PASSWORD:
        raise InsecureConfigurationError(
            "WP_DEMO_PASSWORD cannot use the dev default outside env=dev"
        )


@lru_cache
def get_settings() -> AppSettings:
    return AppSettings()
