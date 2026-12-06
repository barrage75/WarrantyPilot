import hmac
from typing import Annotated
from uuid import UUID

from anyio import from_thread
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.dependencies import (
    get_app_settings,
    get_session,
    require_admin,
    require_session,
    session_token,
)
from app.api.routers.auth import SessionInfo, issue_session
from app.core.accounts import (
    authenticate,
    change_access,
    create_account,
    hash_password,
    read_accounts,
    replace_password,
)
from app.core.auth import SESSION_COOKIE, AccessRole, Operator, resolve_session
from app.core.settings import AppSettings
from app.core.tables import accounts, workspace
from app.core.workspace import Workspace, normalize_domain, normalize_email, read_workspace

router = APIRouter(prefix="/auth", tags=["production accounts"])
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
StrongPassword = Annotated[str, Field(min_length=15, max_length=256)]


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(max_length=254)
    password: str = Field(max_length=256)

    @field_validator("email")
    @classmethod
    def clean_email(cls, value: str) -> str:
        return normalize_email(value)


class NewAccount(Credentials):
    name: Name
    password: StrongPassword

    @field_validator("password")
    @classmethod
    def strong_password(cls, value: str) -> str:
        return validate_password(value)


class SetupRequest(NewAccount):
    company_name: Name
    email_domain: str = Field(max_length=253)
    siren: str | None = Field(default=None, pattern=r"^[0-9]{9}$")
    setup_key: str = Field(max_length=512)

    @field_validator("email_domain")
    @classmethod
    def clean_domain(cls, value: str) -> str:
        return normalize_domain(value)


class CreateUser(NewAccount):
    role: AccessRole


class AccessUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool
    role: AccessRole


class PasswordUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(max_length=256)
    new_password: StrongPassword

    @field_validator("new_password")
    @classmethod
    def strong_password(cls, value: str) -> str:
        return validate_password(value)


def validate_password(value: str) -> str:
    if len(set(value.casefold())) < 8 or value.strip() != value:
        raise ValueError("Use a varied passphrase without leading or trailing spaces")
    return value


class SetupStatus(BaseModel):
    setup_required: bool


class UserInfo(AccessUpdate):
    person_id: UUID
    name: str
    email: str


def initialized_workspace(session: Session, *, lock: bool = False) -> Workspace:
    configured = read_workspace(session, lock=lock)
    if configured is None:
        raise HTTPException(status_code=409, detail="Workspace setup is required")
    return configured


def require_company_email(email: str, domain: str) -> None:
    if email.rpartition("@")[2] != domain:
        raise HTTPException(status_code=422, detail="Email must use the workspace domain")


def check_credentials(
    session: Session,
    verified: Operator | None,
    retry: int | None,
    invalid_detail: str,
) -> Operator:
    if verified is not None:
        return verified
    session.commit()
    if retry is not None:
        raise HTTPException(
            status_code=429, detail="Too many attempts", headers={"Retry-After": str(retry)}
        )
    raise HTTPException(status_code=401, detail=invalid_detail)


def lock_authenticated_workspace(
    request: Request, session: Session, operator: Operator
) -> Workspace:
    configured = initialized_workspace(session, lock=True)
    token = session_token(request)
    if not token or resolve_session(session, token, production=True) != operator:
        raise HTTPException(status_code=401, detail="Authentication required")
    return configured


@router.get("/workspace", response_model=SetupStatus)
def workspace_status(session: Session = Depends(get_session)) -> SetupStatus:
    return SetupStatus(setup_required=read_workspace(session) is None)


@router.post("/workspace", response_model=SessionInfo, status_code=201)
def setup_workspace(
    body: SetupRequest,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
    settings: AppSettings = Depends(get_app_settings),
) -> SessionInfo:
    if read_workspace(session) is not None:
        raise HTTPException(status_code=409, detail="Workspace already exists")
    key = settings.setup_key
    if key is None or not hmac.compare_digest(
        body.setup_key.encode(), key.get_secret_value().encode()
    ):
        raise HTTPException(status_code=403, detail="Invalid setup key")
    require_company_email(body.email, body.email_domain)
    try:
        session.execute(
            insert(workspace).values(
                id=1,
                name=body.company_name,
                email_domain=body.email_domain,
                siren=body.siren,
                contact_email=body.email,
            )
        )
    except IntegrityError as error:
        raise HTTPException(status_code=409, detail="Workspace already exists") from error
    operator = create_account(
        session,
        name=body.name,
        email=body.email,
        password_hash=hash_password(body.password),
        role="admin",
    )
    result = issue_session(response, session, operator, settings)
    schedule_changed = getattr(request.app.state, "mail_schedule_changed", None)
    if schedule_changed is not None:
        from_thread.run_sync(schedule_changed.set)
    return result


@router.post("/sign-in", response_model=SessionInfo)
def sign_in(
    body: Credentials,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
    settings: AppSettings = Depends(get_app_settings),
) -> SessionInfo:
    initialized_workspace(session, lock=True)
    operator, retry = authenticate(
        session,
        email=body.email,
        password=body.password,
        address=request.client.host if request.client else "unknown",
    )
    verified = check_credentials(session, operator, retry, "Invalid credentials")
    return issue_session(response, session, verified, settings)


@router.get("/users", response_model=list[UserInfo])
def list_users(
    session: Session = Depends(get_session), _: Operator = Depends(require_admin)
) -> list[UserInfo]:
    return [
        UserInfo(
            person_id=UUID(account.operator.person_id),
            name=account.operator.name,
            email=account.email,
            active=account.active,
            role=account.operator.role,
        )
        for account in read_accounts(session)
    ]


@router.post("/users", response_model=UserInfo, status_code=201)
def add_user(
    body: CreateUser,
    request: Request,
    session: Session = Depends(get_session),
    operator: Operator = Depends(require_admin),
) -> UserInfo:
    configured = lock_authenticated_workspace(request, session, operator)
    require_company_email(body.email, configured.email_domain)
    try:
        new_user = create_account(
            session,
            name=body.name,
            email=body.email,
            password_hash=hash_password(body.password),
            role=body.role,
        )
        session.commit()
    except IntegrityError as error:
        raise HTTPException(status_code=409, detail="An account already uses this email") from error
    return UserInfo(
        person_id=UUID(new_user.person_id),
        name=new_user.name,
        email=body.email,
        role=new_user.role,
        active=True,
    )


@router.put("/users/{person_id}", status_code=204)
def update_user(
    person_id: UUID,
    body: AccessUpdate,
    request: Request,
    session: Session = Depends(get_session),
    operator: Operator = Depends(require_admin),
) -> None:
    lock_authenticated_workspace(request, session, operator)
    if str(person_id) == operator.person_id:
        raise HTTPException(status_code=409, detail="You cannot change your own access")
    target = next(
        (a for a in read_accounts(session) if a.operator.person_id == str(person_id)), None
    )
    if target is None:
        raise HTTPException(status_code=404, detail="Account not found")
    if target.active != body.active or target.operator.role != body.role:
        change_access(session, str(person_id), active=body.active, role=body.role)
    session.commit()


@router.put("/password", status_code=204)
def update_password(
    body: PasswordUpdate,
    request: Request,
    response: Response,
    session: Session = Depends(get_session),
    operator: Operator = Depends(require_session),
    settings: AppSettings = Depends(get_app_settings),
) -> Response:
    lock_authenticated_workspace(request, session, operator)
    email: str = session.execute(
        select(accounts.c.email).where(accounts.c.person_id == operator.person_id)
    ).scalar_one()
    verified, retry = authenticate(
        session,
        email=email,
        password=body.current_password,
        address=request.client.host if request.client else "unknown",
        purpose="password",
    )
    check_credentials(session, verified, retry, "Invalid current password")
    if body.current_password == body.new_password:
        raise HTTPException(status_code=422, detail="Choose a different password")
    replace_password(session, operator.person_id, body.new_password)
    session.commit()
    response.status_code = 204
    response.delete_cookie(
        SESSION_COOKIE,
        path="/api",
        secure=settings.effective_cookie_secure(),
        httponly=True,
        samesite="strict",
    )
    return response
