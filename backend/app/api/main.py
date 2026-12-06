import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from threading import Lock
from typing import Any, cast
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.engine import Engine, ScalarResult
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.actions.browser.adapter import (
    BrowserPortalAdapter,
    current_browser_action,
    current_browser_case_number,
)
from app.actions.browser.errors import StepJournalError
from app.actions.browser.settings import BrowserSettings
from app.actions.email.adapter import build_email_adapters
from app.actions.email.ledger import ActionResultsLedger, JsonlSentLedger
from app.actions.email.replies import EmailReplyChecker
from app.actions.email.transports import (
    GmailTransport,
    LocalSmtpTransport,
    MailTransport,
    refresh_token_provider,
)
from app.actions.manual import ManualAdapter
from app.api.dependencies import require_session
from app.api.routers import (
    accounts,
    agent,
    auth,
    cases,
    chat,
    demo,
    followup,
    health,
    imports,
    intake,
    journal,
    manufacturers,
    notifications,
    overview,
    purchase_guard,
    reports,
    scan,
    settings,
)
from app.api.routers.followup import run_followup_tick
from app.api.security import origin_guard_and_anchor, security_headers_middleware
from app.contracts.enums import ActionResultStatus, Channel, EventType
from app.contracts.interfaces import ActionAdapter
from app.contracts.models import Case, Settings
from app.core.db import SessionLocal, create_schema, engine, make_session_factory
from app.core.journal import append_event, configure_journal_key
from app.core.settings import AppSettings, assert_secure_configuration, get_settings
from app.core.settings_store import read_settings
from app.core.status import recover_interrupted_sends
from app.core.tables import action_results, actions, events
from app.core.workspace import DEMO_COMPANY, assert_workspace_configuration
from app.followup.composite import CompositeFollowUp
from app.followup.portal import DellPortalFollowUp, PortalReference
from app.followup.reminders import ReminderOutbox, ReminderPlanner, ReminderScheduler
from app.ingestion.registry import ExtractorRegistry
from app.rules import DEFAULT_RULES_DIR, DeterministicRulesEngine, load_rules
from app.rules.classifier import KeywordIncidentClassifier

logger = logging.getLogger(__name__)


def _browser_step_recorder(
    session_factory: sessionmaker[Session],
) -> Callable[[str, str | None], Awaitable[None]]:
    def record(text: str, screenshot_path: str | None) -> None:
        action = current_browser_action()
        if action is None:
            return
        screenshot_name = Path(screenshot_path).name if screenshot_path is not None else None
        screenshot_action_id = str(action.id)
        if screenshot_path is not None:
            screenshot_parent = Path(screenshot_path).parent.resolve()
            screenshot_root = BrowserSettings.from_env().screenshot_dir.resolve()
            if screenshot_parent.parent == screenshot_root:
                screenshot_action_id = screenshot_parent.name
        screenshot_url = (
            f"/api/cases/{action.case_id}/screenshots/"
            f"{quote(screenshot_name, safe='._-')}?action_id={screenshot_action_id}"
            if screenshot_name is not None
            else None
        )
        payload: dict[str, str | None] = {
            "action_id": str(action.id),
            "text": text,
            "screenshot_path": screenshot_path,
            "screenshot_name": screenshot_name,
            "screenshot_action_id": screenshot_action_id if screenshot_name else None,
            "screenshot_url": screenshot_url,
        }
        case_number = current_browser_case_number()
        if case_number is not None:
            payload["case_number"] = case_number
        with session_factory.begin() as session:
            append_event(
                session,
                EventType.ACTION_STEP,
                actor="agent",
                case_id=str(action.case_id),
                payload=payload,
            )

    async def persist(text: str, screenshot_path: str | None) -> None:
        write = asyncio.create_task(asyncio.to_thread(record, text, screenshot_path))
        try:
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError:
                await write
                raise
        except Exception as exc:
            logger.exception("Could not persist browser action step")
            raise StepJournalError() from exc

    return persist


def _build_mail_transport(app_settings: AppSettings) -> MailTransport:
    credentials = (
        app_settings.gmail_client_id,
        app_settings.gmail_client_secret,
        app_settings.gmail_refresh_token,
        app_settings.gmail_label_id,
    )
    if all(credentials):
        client_id = app_settings.gmail_client_id
        client_secret = app_settings.gmail_client_secret
        refresh_token = app_settings.gmail_refresh_token
        label_id = app_settings.gmail_label_id
        assert client_id is not None
        assert client_secret is not None
        assert refresh_token is not None
        assert label_id is not None
        return GmailTransport(
            token_provider=refresh_token_provider(
                client_id.get_secret_value(),
                client_secret.get_secret_value(),
                refresh_token.get_secret_value(),
            ),
            label_id=label_id,
        )
    return LocalSmtpTransport(
        port=app_settings.smtp_port,
        maildir_path=app_settings.maildir_path,
    )


def _build_sent_ledger(
    app_settings: AppSettings,
    session_factory: sessionmaker[Session],
) -> JsonlSentLedger:
    return JsonlSentLedger(
        app_settings.email_sent_ledger_path,
        read_ledger=ActionResultsLedger(session_factory),
    )


def _build_email_adapters(
    app_settings: AppSettings,
    session_factory: sessionmaker[Session],
    transport: MailTransport | None = None,
    ledger: JsonlSentLedger | None = None,
) -> dict[Channel, ActionAdapter]:
    def settings_provider() -> Settings:
        with session_factory() as session:
            return read_settings(session)

    selected_transport = transport or _build_mail_transport(app_settings)
    selected_ledger = ledger or _build_sent_ledger(app_settings, session_factory)
    return cast(
        dict[Channel, ActionAdapter],
        build_email_adapters(
            selected_transport,
            settings_provider,
            app_settings.email_sender,
            selected_ledger,
            app_settings.email_ai_disclosure,
            recipient_policy=app_settings.mode,
        ),
    )


def _resolve_portal_reference(
    session_factory: sessionmaker[Session], case: Case
) -> PortalReference | None:
    with session_factory() as session:
        action_events: ScalarResult[Any] = session.execute(
            select(events.c.payload)
            .where(
                events.c.case_id == str(case.id),
                events.c.type == EventType.ACTION_SUCCEEDED.value,
            )
            .order_by(events.c.seq.desc())
        ).scalars()
        for event_payload in action_events:
            if not isinstance(event_payload, dict):
                continue
            action_id = event_payload.get("action_id")
            if not isinstance(action_id, str):
                continue
            proof = session.execute(
                select(action_results.c.proof)
                .join(actions, actions.c.id == action_results.c.action_id)
                .where(
                    actions.c.id == action_id,
                    actions.c.case_id == str(case.id),
                    actions.c.channel == Channel.BROWSER_PORTAL.value,
                    action_results.c.status == ActionResultStatus.SUCCESS.value,
                )
            ).scalar_one_or_none()
            if not isinstance(proof, str):
                continue
            try:
                parsed = json.loads(proof)
            except (TypeError, ValueError):
                continue
            case_number = parsed.get("case_number") if isinstance(parsed, dict) else None
            if isinstance(case_number, str) and case_number:
                return PortalReference.from_number(case_number)
    return None


async def _periodic_followup(application: FastAPI, interval_s: float) -> None:
    while True:
        await asyncio.sleep(interval_s)
        try:
            await asyncio.to_thread(run_followup_tick, application)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Periodic follow-up pass failed")


def create_app(
    app_settings: AppSettings | None = None,
    app_engine: Engine | None = None,
    session_factory: sessionmaker[Session] | None = None,
    services: dict[str, object] | None = None,
) -> FastAPI:
    active_engine = app_engine or engine
    active_session_factory = session_factory or (
        SessionLocal if active_engine is engine else make_session_factory(active_engine)
    )

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        active_settings = app_settings or get_settings()
        assert_secure_configuration(active_settings)
        configure_journal_key(active_settings.journal_anchor_key)
        active_settings.anchor_file.parent.mkdir(parents=True, exist_ok=True)
        create_schema(active_engine)
        with active_session_factory() as session:
            assert_workspace_configuration(session, active_settings)
        recover_interrupted_sends(active_session_factory)
        application.state.engine = active_engine
        application.state.session_factory = active_session_factory
        application.state.app_settings = active_settings
        application.state.followup_tick_lock = Lock()
        if services is None:
            production = active_settings.is_production
            gmail_configured = all(
                (
                    active_settings.gmail_client_id,
                    active_settings.gmail_client_secret,
                    active_settings.gmail_refresh_token,
                    active_settings.gmail_label_id,
                    active_settings.email_sender,
                )
            )
            mail_transport = (
                _build_mail_transport(active_settings)
                if not production or gmail_configured
                else None
            )
            sent_ledger = _build_sent_ledger(active_settings, active_session_factory)
            adapters: dict[Channel, ActionAdapter] = {
                Channel.MANUAL: ManualAdapter(production=production),
            }
            if mail_transport is not None:
                email_adapters = _build_email_adapters(
                    active_settings, active_session_factory, mail_transport, sent_ledger
                )
                if production:
                    adapters[Channel.EMAIL_RESELLER] = email_adapters[Channel.EMAIL_RESELLER]
                else:
                    adapters.update(email_adapters)
            if not production:
                adapters[Channel.BROWSER_PORTAL] = BrowserPortalAdapter(
                    BrowserSettings.from_env(),
                    on_step=_browser_step_recorder(active_session_factory),
                )
            application.state.services = {
                "extractor": ExtractorRegistry(),
                "rules_engine": DeterministicRulesEngine(
                    today=lambda: active_settings.today,
                    company_name=DEMO_COMPANY if active_settings.demo_mode else None,
                    classifier=KeywordIncidentClassifier(),
                ),
                "rules": load_rules(DEFAULT_RULES_DIR),
                "action_adapters": adapters,
            }
            application.state.services["follow_up"] = CompositeFollowUp(
                email=EmailReplyChecker(
                    mail_transport,
                    sent_ledger,
                    sender=active_settings.email_sender,
                )
                if mail_transport is not None
                else None,
                portal=DellPortalFollowUp(
                    lambda case: _resolve_portal_reference(active_session_factory, case)
                )
                if not production
                else None,
            )
        else:
            application.state.services = services
        outbox = ReminderOutbox(active_settings.followup_outbox_path)
        application.state.reminder_outbox = outbox
        application.state.reminder_scheduler = ReminderScheduler(ReminderPlanner(), outbox)
        task = None
        if active_settings.followup_interval_s > 0:
            task = asyncio.create_task(
                _periodic_followup(application, active_settings.followup_interval_s)
            )
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            if app_engine is None:
                active_engine.dispose()

    configured_settings = app_settings or get_settings()
    assert_secure_configuration(configured_settings)
    docs_enabled = (
        configured_settings.environment == "dev" and not configured_settings.is_production
    )
    application = FastAPI(
        title="WarrantyPilot API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    application.state.app_settings = configured_settings
    application.state.session_factory = active_session_factory
    application.state.chat_conversations = {}
    application.state.scans = {}
    application.state.scan_tasks = set()
    application.state.import_batches = {}
    application.state.import_tasks = set()
    if configured_settings.is_production:

        @application.exception_handler(RequestValidationError)
        async def redact_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
            if request.url.path.startswith("/api/auth/"):
                return JSONResponse(status_code=422, content={"detail": "Invalid account fields"})
            return await request_validation_exception_handler(request, exc)

        application.include_router(accounts.router, prefix="/api")
    application.middleware("http")(origin_guard_and_anchor)
    application.middleware("http")(security_headers_middleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=configured_settings.effective_cors_origins(),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )
    application.add_middleware(
        TrustedHostMiddleware, allowed_hosts=configured_settings.effective_trusted_hosts()
    )
    application.include_router(health.router, include_in_schema=False)
    for public_router in (health.router, auth.router):
        application.include_router(public_router, prefix="/api")
    for api_router in (
        overview.router,
        imports.router,
        manufacturers.router,
        intake.router,
        cases.router,
        followup.router,
        chat.router,
        scan.router,
        reports.router,
        notifications.router,
        purchase_guard.router,
        journal.router,
        agent.router,
        settings.router,
    ):
        application.include_router(
            api_router, prefix="/api", dependencies=[Depends(require_session)]
        )
    if not configured_settings.is_production:
        application.include_router(
            demo.router, prefix="/api", dependencies=[Depends(require_session)]
        )
    _mount_frontend_dist(application, configured_settings.frontend_dist_dir)
    return application


def _mount_frontend_dist(application: FastAPI, dist_dir: Path | None) -> None:
    if dist_dir is None:
        return
    resolved_root = dist_dir.expanduser().resolve()
    index_file = resolved_root / "index.html"
    if not index_file.is_file():
        return

    @application.get("/{full_path:path}", include_in_schema=False)
    def serve_frontend(full_path: str) -> Response:
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not Found")
        if full_path:
            candidate = (resolved_root / full_path).resolve()
            if candidate.is_relative_to(resolved_root) and candidate.is_file():
                return FileResponse(candidate)
        return FileResponse(index_file)


app = create_app()
