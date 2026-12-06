import re
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.settings import AppSettings, InsecureConfigurationError
from app.core.tables import Base, login_attempts, workspace

DEMO_COMPANY = "Appelia"
DEMO_LEGAL_NAME = "Appelia SAS"
DEMO_DOMAIN = "appelia.example"
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_LOCAL_PART = re.compile(r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*")


@dataclass(frozen=True)
class Workspace:
    name: str
    email_domain: str
    siren: str | None
    contact_email: str | None


def normalize_domain(value: str) -> str:
    domain = value.strip().casefold()
    if not _DOMAIN.fullmatch(domain) or domain.endswith((".example", ".invalid", ".test")):
        raise ValueError("Enter a company email domain")
    return domain


def normalize_email(value: str) -> str:
    email = value.strip().casefold()
    local, _, domain = email.rpartition("@")
    if len(local) > 64 or not _LOCAL_PART.fullmatch(local) or not _DOMAIN.fullmatch(domain):
        raise ValueError("Enter a valid email address")
    return email


def read_workspace(session: Session, *, lock: bool = False) -> Workspace | None:
    query = select(workspace).where(workspace.c.id == 1)
    row = session.execute(query.with_for_update() if lock else query).first()
    if row is None:
        return None
    return Workspace(row.name, row.email_domain, row.siren, row.contact_email)


def company_identity(session: Session, settings: AppSettings) -> Workspace:
    if not settings.is_production:
        return Workspace(DEMO_COMPANY, DEMO_DOMAIN, None, None)
    configured = read_workspace(session)
    if configured is None:
        raise RuntimeError("Production workspace is not initialized")
    return configured


def assert_workspace_configuration(session: Session, settings: AppSettings) -> None:
    configured = read_workspace(session)
    if configured is not None and not settings.is_production:
        raise InsecureConfigurationError("A production database cannot run in demo mode")
    if not settings.is_production or configured is not None:
        return
    for table in Base.metadata.sorted_tables:
        if table in (workspace, login_attempts):
            continue
        if session.execute(select(1).select_from(table).limit(1)).first() is not None:
            raise InsecureConfigurationError("First production setup requires an empty database")
    if settings.setup_key is None:
        raise InsecureConfigurationError("Set WP_SETUP_KEY before starting production setup")
