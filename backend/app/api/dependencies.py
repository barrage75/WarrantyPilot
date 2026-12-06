from collections.abc import Generator
from typing import cast
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.auth import SESSION_COOKIE, Operator, resolve_session
from app.core.db import begin_read_transaction
from app.core.orchestrator import Orchestrator
from app.core.settings import AppSettings
from app.core.tables import people
from app.rules import DEFAULT_RULES_DIR, load_rules


def _require_person(session: Session, person_id: UUID) -> None:
    exists = session.execute(select(people.c.id).where(people.c.id == str(person_id))).first()
    if exists is None:
        raise HTTPException(status_code=404, detail="Human approver not found")


def get_session(request: Request) -> Generator[Session, None, None]:
    session = request.app.state.session_factory()
    try:
        yield session
    finally:
        session.close()


def get_read_session(request: Request) -> Generator[Session, None, None]:
    with request.app.state.session_factory() as session:
        begin_read_transaction(session)
        yield session


def get_app_settings(request: Request) -> AppSettings:
    return cast(AppSettings, request.app.state.app_settings)


def get_orchestrator(request: Request) -> Orchestrator:
    return orchestrator_for(request.app)


def orchestrator_for(application: FastAPI) -> Orchestrator:
    services = application.state.services
    rules = services.get("rules")
    if rules is None:
        rules = load_rules(DEFAULT_RULES_DIR)
    mail = getattr(application.state, "mail_runtime", None)
    adapters = services["action_adapters"]
    if mail is not None:
        adapters = {**adapters, **mail.adapters()}
    return Orchestrator(
        session_factory=application.state.session_factory,
        extractor=services["extractor"],
        rules_engine=services["rules_engine"],
        action_adapters=adapters,
        app_settings=application.state.app_settings,
        rules=rules,
    )


def session_token(request: Request) -> str | None:
    authorization = request.headers.get("authorization", "")
    scheme, _, credentials = authorization.partition(" ")
    if scheme.casefold() == "bearer" and credentials.strip():
        return credentials.strip()
    return request.cookies.get(SESSION_COOKIE) or None


def require_session(request: Request) -> Operator:
    token = session_token(request)
    operator = None
    if token:
        with request.app.state.session_factory() as session:
            begin_read_transaction(session)
            operator = resolve_session(
                session, token, production=get_app_settings(request).is_production
            )
    if operator is None:
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return operator


def require_admin(operator: Operator = Depends(require_session)) -> Operator:
    if not operator.is_admin:
        raise HTTPException(status_code=403, detail="Administrator role required")
    return operator


def actor_for(operator: Operator, claimed_person_id: UUID | None) -> str:
    if claimed_person_id is not None and str(claimed_person_id) != operator.person_id:
        raise HTTPException(status_code=403, detail="person_id does not match the session")
    return operator.actor
