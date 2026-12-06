import secrets
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import Select, delete, func, insert, select, update
from sqlalchemy.orm import Session

from app.contracts.models import utc_now
from app.core.auth import AccessRole, Operator, hash_token
from app.core.tables import accounts, auth_sessions, login_attempts, people

_hasher = PasswordHasher()
_dummy_hash = _hasher.hash(secrets.token_urlsafe(32))
LOGIN_WINDOW_SECONDS = 300
LOGIN_ACCOUNT_LIMIT = 5
LOGIN_ADDRESS_LIMIT = 30


@dataclass(frozen=True)
class Account:
    operator: Operator
    email: str
    active: bool
    password_hash: str


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, encoded: str | None) -> bool:
    try:
        return _hasher.verify(encoded or _dummy_hash, password) and encoded is not None
    except (InvalidHashError, VerificationError):
        return False


def _account_query() -> Select[tuple[str, str, str, str, bool, str]]:
    return select(
        people.c.id,
        people.c.name,
        people.c.access_role,
        accounts.c.email,
        accounts.c.active,
        accounts.c.password_hash,
    ).join(accounts, accounts.c.person_id == people.c.id)


def read_accounts(session: Session) -> list[Account]:
    return [
        Account(
            Operator(row.id, row.name, row.access_role), row.email, row.active, row.password_hash
        )
        for row in session.execute(_account_query().order_by(accounts.c.email))
    ]


def create_account(
    session: Session, *, name: str, email: str, password_hash: str, role: AccessRole
) -> Operator:
    person_id = session.execute(
        select(people.c.id)
        .outerjoin(accounts, accounts.c.person_id == people.c.id)
        .where(
            func.lower(people.c.email) == email.casefold(),
            accounts.c.person_id.is_(None),
        )
        .order_by(people.c.id)
        .limit(1)
    ).scalar_one_or_none()
    if person_id is None:
        person_id = str(uuid4())
        session.execute(
            insert(people).values(id=person_id, name=name, email=email, access_role=role)
        )
    else:
        person_id = str(person_id)
        session.execute(
            update(people).where(people.c.id == person_id).values(name=name, access_role=role)
        )
    session.execute(
        insert(accounts).values(
            person_id=person_id, email=email, password_hash=password_hash, active=True
        )
    )
    return Operator(person_id, name, role)


def revoke_sessions(session: Session, person_id: str) -> None:
    session.execute(delete(auth_sessions).where(auth_sessions.c.person_id == person_id))


def replace_password(session: Session, person_id: str, password: str) -> None:
    session.execute(
        update(accounts)
        .where(accounts.c.person_id == person_id)
        .values(password_hash=hash_password(password))
    )
    revoke_sessions(session, person_id)


def change_access(session: Session, person_id: str, *, active: bool, role: AccessRole) -> None:
    session.execute(update(accounts).where(accounts.c.person_id == person_id).values(active=active))
    session.execute(update(people).where(people.c.id == person_id).values(access_role=role))
    revoke_sessions(session, person_id)


def authenticate(
    session: Session,
    *,
    email: str,
    password: str,
    address: str,
    purpose: Literal["login", "password"] = "login",
) -> tuple[Operator | None, int | None]:
    now = int(utc_now().timestamp())
    prefix = "" if purpose == "login" else "pw:"
    address_key = prefix + "ip:" + hash_token(address)
    session.execute(delete(login_attempts).where(login_attempts.c.expires_at <= now))
    address_attempt = session.execute(
        select(login_attempts).where(login_attempts.c.scope == address_key)
    ).first()
    if address_attempt is not None and address_attempt.attempts >= LOGIN_ADDRESS_LIMIT:
        return None, int(address_attempt.expires_at) - now

    account_key = prefix + "account:" + hash_token(email)
    account_attempt = session.execute(
        select(login_attempts).where(login_attempts.c.scope == account_key)
    ).first()
    if account_attempt is not None and account_attempt.attempts >= LOGIN_ACCOUNT_LIMIT:
        return None, int(account_attempt.expires_at) - now
    row = session.execute(_account_query().where(accounts.c.email == email)).first()
    valid = verify_password(password, row.password_hash if row is not None else None)
    if valid and row is not None and row.active:
        session.execute(delete(login_attempts).where(login_attempts.c.scope == account_key))
        return Operator(row.id, row.name, row.access_role), None

    _count_failure(session, address_key, now, address_attempt is not None)
    _count_failure(session, account_key, now, account_attempt is not None)
    return None, None


def _count_failure(session: Session, key: str, now: int, exists: bool) -> None:
    if exists:
        session.execute(
            update(login_attempts)
            .where(login_attempts.c.scope == key)
            .values(attempts=login_attempts.c.attempts + 1)
        )
    else:
        session.execute(
            insert(login_attempts).values(
                scope=key, attempts=1, expires_at=now + LOGIN_WINDOW_SECONDS
            )
        )
