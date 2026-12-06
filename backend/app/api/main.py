import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import quote

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select
from sqlalchemy.engine import Engine, ScalarResult
from sqlalchemy.orm import Session, sessionmaker
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.actions.browser.adapter import (
    BrowserPortalAdapter,
    current_browser_action,
    current_browser_case_number,
)
from app.actions.browser.settings import BrowserSettings
from app.actions.email.runtime import MailRuntime
from app.actions.manual import ManualAdapter
from app.api.dependencies import require_session
from app.api.routers import (
    agent,
    auth,
    cases,
    chat,
    demo,
    followup,
    health,
    intake,
    journal,
    mailbox,
    notifications,
    overview,
    purchase_guard,
    reports,
    scan,
    settings,
)
from app.api.routers.followup import run_followup_tick
from app.api.security import origin_guard_and_anchor
from app.contracts.enums import ActionResultStatus, Channel, EventType
from app.contracts.models import Case
from app.core.db import SessionLocal, create_schema, engine, make_session_factory
from app.core.journal import append_event, configure_journal_key
from app.core.settings import AppSettings, assert_secure_configuration, get_settings
from app.core.status import recover_interrupted_sends
from app.core.tables import action_results, actions, events
from app.followup.composite import CompositeFollowUp
from app.followup.portal import DellPortalFollowUp, PortalReference
from app.followup.reminders import ReminderOutbox, ReminderPlanner, ReminderScheduler
from app.ingestion.registry import ExtractorRegistry
from app.rules import DEFAULT_RULES_DIR, DeterministicRulesEngine, load_rules
from app.rules.classifier import KeywordIncidentClassifier

logger = logging.getLogger(__name__)


def _browser_step_recorder(
    session_factory: sessionmaker[Session],
) -> Callable[[str, str | None], None]:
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

    return record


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
        recover_interrupted_sends(active_session_factory)
        application.state.engine = active_engine
        application.state.session_factory = active_session_factory
        application.state.app_settings = active_settings
        application.state.followup_tick_lock = Lock()
        mail_task = None
        if services is None:
            mail_runtime = MailRuntime(active_settings, active_session_factory)
            application.state.mail_runtime = mail_runtime
            application.state.mail_poll_lock = asyncio.Lock()
            application.state.mail_schedule_changed = asyncio.Event()
            application.state.services = {
                "extractor": ExtractorRegistry(),
                "rules_engine": DeterministicRulesEngine(
                    today=active_settings.demo_today,
                    classifier=KeywordIncidentClassifier(),
                ),
                "rules": load_rules(DEFAULT_RULES_DIR),
                "action_adapters": {
                    **mail_runtime.adapters(),
                    Channel.BROWSER_PORTAL: BrowserPortalAdapter(
                        BrowserSettings.from_env(),
                        on_step=_browser_step_recorder(active_session_factory),
                    ),
                    Channel.MANUAL: ManualAdapter(),
                },
            }
            application.state.services["follow_up"] = CompositeFollowUp(
                email=mail_runtime,
                portal=DellPortalFollowUp(
                    lambda case: _resolve_portal_reference(active_session_factory, case)
                ),
            )
            mail_task = asyncio.create_task(
                mailbox.periodic_mailbox(application, mail_runtime, mail_runtime.resolve()[1])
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
            for background in (mail_task, task):
                if background is not None:
                    background.cancel()
                    with suppress(asyncio.CancelledError):
                        await background
            if app_engine is None:
                active_engine.dispose()

    configured_settings = app_settings or get_settings()
    assert_secure_configuration(configured_settings)
    docs_enabled = configured_settings.environment == "dev"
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
    application.middleware("http")(origin_guard_and_anchor)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=configured_settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )
    application.add_middleware(
        TrustedHostMiddleware, allowed_hosts=configured_settings.trusted_hosts
    )
    for public_router in (health.router, auth.router):
        application.include_router(public_router, prefix="/api")
    for api_router in (
        overview.router,
        intake.router,
        cases.router,
        followup.router,
        chat.router,
        scan.router,
        reports.router,
        notifications.router,
        purchase_guard.router,
        journal.router,
        mailbox.router,
        agent.router,
        settings.router,
        demo.router,
    ):
        application.include_router(
            api_router, prefix="/api", dependencies=[Depends(require_session)]
        )
    return application


app = create_app()
