import base64
import hashlib
import re
from typing import Literal

from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict, SettingsError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.tables import mail_settings


class MailConfigError(ValueError):
    pass


class Endpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str = Field(pattern=r"^[a-zA-Z0-9.:-]+$", max_length=253)
    port: int = Field(ge=1, le=65535)
    security: Literal["starttls", "ssl"]
    username: str = Field(min_length=1, max_length=512, pattern=r"^[^\x00\r\n]+$")


class MailConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smtp: Endpoint
    imap: Endpoint
    sender: str = Field(default="", pattern=r"^(?:[^\s@<>;,]+@[^\s@<>;,]+)?$", max_length=254)
    folder: str = Field(default="INBOX", min_length=1, max_length=255)
    interval_seconds: int = Field(default=300, ge=0, le=86400)

    @field_validator("folder")
    @classmethod
    def valid_folder(cls, value: str) -> str:
        if re.search(r"[\x00-\x1f\x7f]", value):
            raise ValueError("Invalid IMAP folder")
        return value


class MailUpdate(MailConfig):
    smtp_password: SecretStr | None = None
    imap_password: SecretStr | None = None


class MicrosoftOAuth(BaseModel):
    tenant: str = Field(pattern=r"^[a-zA-Z0-9.-]+$")
    client_id: str
    client_secret: SecretStr | None = None
    refresh_token: SecretStr


class MailEnvironment(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="WP_MAIL_", env_nested_delimiter="__", env_file=".env", extra="ignore"
    )

    config: MailUpdate | None = None
    microsoft: MicrosoftOAuth | None = None


class MailView(BaseModel):
    mode: Literal["local", "gmail", "smtp_imap", "error"]
    source: Literal["database", "environment"] | None = None
    config: MailConfig | None = None
    problem: str | None = None
    can_save: bool = False
    demo_mode: bool = True


def environment() -> MailEnvironment:
    try:
        return MailEnvironment()
    except (ValidationError, SettingsError):
        raise MailConfigError("invalid_environment") from None


def _cipher(secret_key: SecretStr | None) -> Fernet:
    if secret_key is None or len(secret_key.get_secret_value()) < 32:
        raise MailConfigError("missing_secret_key")
    key = hashlib.sha256(
        b"WarrantyPilot/mail-settings/v1\x00" + secret_key.get_secret_value().encode()
    ).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def stored_config(session: Session, secret_key: SecretStr | None) -> MailUpdate | None:
    value = session.scalar(select(mail_settings.c.config).where(mail_settings.c.id == 1))
    if value is None:
        return None
    cipher = _cipher(secret_key)
    try:
        return MailUpdate.model_validate(
            {
                **value,
                **{
                    field: cipher.decrypt(value[field].encode()).decode()
                    for field in ("smtp_password", "imap_password")
                },
            }
        )
    except (InvalidToken, KeyError, ValidationError):
        raise MailConfigError("cannot_decrypt") from None


def validate_credentials(config: MailUpdate) -> None:
    for value in (config.smtp_password, config.imap_password):
        if value is None or not value.get_secret_value():
            raise MailConfigError("missing_password")
        if len(value.get_secret_value()) > 2048:
            raise MailConfigError("invalid_password")


def save_config(session: Session, config: MailUpdate, secret_key: SecretStr | None) -> None:
    cipher = _cipher(secret_key)
    fields = ("smtp_password", "imap_password")
    if any(not getattr(config, field) for field in fields):
        previous = stored_config(session, secret_key)
        if previous is not None:
            for protocol in ("smtp", "imap"):
                if not getattr(config, protocol + "_password") and (
                    getattr(config, protocol) != getattr(previous, protocol)
                ):
                    raise MailConfigError("password_required_for_changed_server")
            config = config.model_copy(
                update={
                    field: getattr(previous, field)
                    for field in fields
                    if not getattr(config, field)
                }
            )
    validate_credentials(config)
    value = config.model_dump(mode="json", exclude=set(fields))
    for field in fields:
        value[field] = cipher.encrypt(getattr(config, field).get_secret_value().encode()).decode()
    updated = session.connection().execute(
        mail_settings.update().where(mail_settings.c.id == 1).values(config=value)
    )
    if not updated.rowcount:
        session.execute(mail_settings.insert().values(id=1, config=value))
    session.commit()
