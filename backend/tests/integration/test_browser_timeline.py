import asyncio
from datetime import date
from pathlib import Path
from threading import Event
from time import monotonic

import httpx
import pytest
from sqlalchemy import event, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request

from app.actions.browser.adapter import BrowserPortalAdapter, current_browser_action
from app.actions.browser.drivers.base import PortalJob, PortalSubmission
from app.actions.browser.settings import BrowserEngine, BrowserSettings
from app.api import main
from app.api.dependencies import get_orchestrator
from app.api.main import _browser_step_recorder, create_app
from app.contracts.enums import (
    ActionResultStatus,
    CaseStatus,
    Channel,
    EventType,
    RealityBadge,
    VerdictValue,
)
from app.contracts.models import Action, BrowserPortalClaim, BrowserPortalPayload, Verdict
from app.core.db import create_schema, make_engine, make_session_factory
from app.core.journal import append_event
from app.core.settings import AppSettings
from app.core.tables import cases, events
from app.testing.fakes import FakeRulesEngine
from tests.auth_helpers import open_test_session
from tests.integration.helpers import create_case


class TimelineDriver:
    def __init__(self, screenshot_path: Path) -> None:
        self.screenshot_path = screenshot_path

    async def submit(self, job: PortalJob) -> PortalSubmission:
        self.screenshot_path.write_bytes(b"\x89PNG\r\n\x1a\n")
        await job.reporter.step("Dossier Dell créé", self.screenshot_path)
        return PortalSubmission(
            case_number="FAKE0001",
            url=f"{job.portal_url}/confirmation/FAKE0001",
            screenshot_path=self.screenshot_path,
        )


async def test_browser_steps_are_persisted_in_the_case_timeline(
    session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    case, _ = create_case(session_factory)
    settings = BrowserSettings(
        portal_url="http://127.0.0.1:8100",
        test_mode=True,
        test_origins=["127.0.0.1:8100"],
        runtime_dir=tmp_path / "runtime",
    )
    claim = BrowserPortalClaim(
        service_tag="7XK4L93",
        problem_category="Écran",
        problem_description="L'écran de démonstration reste noir après démarrage.",
        contact_first_name="Camille",
        contact_last_name="Martin",
        contact_email="camille.martin@appelia.example",
        contact_phone="0000000000",
        company_name="Appelia SAS",
        address_line1="1 rue de l'Exemple",
        postal_code="75000",
        city="Paris",
        availability_date=date(2026, 11, 21),
        availability_slot="Matin 8h–12h",
    )
    payload = BrowserPortalPayload(url=settings.portal_url, portal_claim=claim)
    action = Action(
        case_id=case.id,
        channel=Channel.BROWSER_PORTAL,
        kind="portal_claim",
        idempotency_key=f"case:{case.id}:browser_portal:7XK4L93",
        payload=payload.model_dump(mode="json"),
        badge=RealityBadge.REPRODUCTION,
    )
    screenshot_path = tmp_path / "capture.png"
    adapter = BrowserPortalAdapter(
        settings,
        on_step=_browser_step_recorder(session_factory),
        drivers={BrowserEngine.SCRIPTED: TimelineDriver(screenshot_path)},
    )

    result = await adapter.execute(action)

    assert result.status == ActionResultStatus.SUCCESS
    with session_factory() as session:
        step_events = session.execute(
            select(events.c.actor, events.c.payload)
            .where(
                events.c.case_id == str(case.id),
                events.c.type == EventType.ACTION_STEP.value,
            )
            .order_by(events.c.seq)
        ).all()
    assert step_events
    assert step_events[0].actor == "agent"
    assert step_events[0].payload == {
        "action_id": str(action.id),
        "text": "[scripted] Dossier Dell créé",
        "screenshot_path": str(screenshot_path),
        "screenshot_name": "capture.png",
        "screenshot_action_id": str(action.id),
        "screenshot_url": (f"/api/cases/{case.id}/screenshots/capture.png?action_id={action.id}"),
    }
    assert step_events[-1].payload["case_number"] == "FAKE0001"


@pytest.mark.parametrize("journal_failure", [False, True], ids=["contention", "write-failure"])
async def test_browser_timeline_under_load(
    tmp_path: Path,
    app_settings: AppSettings,
    monkeypatch: pytest.MonkeyPatch,
    journal_failure: bool,
) -> None:
    database_url = f"sqlite:///{tmp_path / 'portal-load.sqlite3'}"
    settings = app_settings.model_copy(update={"database_url": database_url})
    engine = make_engine(database_url)
    create_schema(engine)
    factory = make_session_factory(engine)
    monkeypatch.setenv("WP_BROWSER_RUNTIME_DIR", str(tmp_path / "browser"))
    case, person_id = create_case(factory)
    application = create_app(app_settings=settings, app_engine=engine)
    form_open = asyncio.Event()
    record_form = asyncio.Event()
    finish_browser = asyncio.Event()
    writer_locked = Event()
    browser_attempted_write = Event()
    read_requests_complete = Event()
    screenshot = tmp_path / "form.png"

    class PausedDriver(TimelineDriver):
        async def submit(self, job: PortalJob) -> PortalSubmission:
            screenshot.write_bytes(b"form screenshot")
            form_open.set()
            await record_form.wait()
            await job.reporter.step("Formulaire ouvert", screenshot)
            await finish_browser.wait()
            return await super().submit(job)

    @event.listens_for(engine, "checkout")
    def shorten_busy_timeout(connection, *_args) -> None:
        connection.execute("PRAGMA busy_timeout=1800")

    @event.listens_for(engine, "before_cursor_execute")
    def detect_browser_write(_conn, _cursor, statement, *_args) -> None:
        if statement == "BEGIN IMMEDIATE" and current_browser_action() is not None:
            browser_attempted_write.set()

    def hold_writer() -> None:
        with factory.begin() as session:
            session.execute(
                update(cases)
                .where(cases.c.id == str(case.id))
                .values(updated_at=case.updated_at.isoformat())
            )
            writer_locked.set()
            assert browser_attempted_write.wait(5)
            # Also append, to exercise SQLite -> journal locking while the step is queued.
            read_requests_complete.wait(1.2)
            append_event(
                session, EventType.ACTION_STEP, case_id=str(case.id), payload={"text": "Concurrent"}
            )

    if journal_failure:

        def fail_form_write(session, event_type, **kwargs):
            payload = kwargs.get("payload", {})
            if event_type == EventType.ACTION_STEP and payload.get("text", "").endswith(
                "Formulaire ouvert"
            ):
                raise OperationalError(
                    "INSERT INTO events", {}, RuntimeError("injected write failure")
                )
            return append_event(session, event_type, **kwargs)

        monkeypatch.setattr(main, "append_event", fail_form_write)

    try:
        async with application.router.lifespan_context(application):
            adapter = application.state.services["action_adapters"][Channel.BROWSER_PORTAL]
            adapter.drivers[BrowserEngine.SCRIPTED] = PausedDriver(screenshot)
            application.state.services["rules_engine"] = FakeRulesEngine(
                Verdict(
                    value=VerdictValue.COVERED,
                    channel=Channel.BROWSER_PORTAL,
                    explanation_fr="Couvert",
                    explanation_en="Covered",
                )
            )
            orchestrator = get_orchestrator(Request({"type": "http", "app": application}))
            assert (await orchestrator.run(case.id)).status == CaseStatus.AWAITING_VALIDATION
            _, token = open_test_session(application, role="operator", person_id=str(person_id))
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=application),
                base_url="http://testserver",
                headers={"Authorization": f"Bearer {token}"},
            ) as client:
                case_url = f"/api/cases/{case.id}"
                run = asyncio.create_task(client.post(f"{case_url}/validate", json={}))
                try:
                    await asyncio.wait_for(form_open.wait(), 5)
                    if not journal_failure:
                        writer = asyncio.create_task(asyncio.to_thread(hold_writer))
                        try:
                            assert await asyncio.to_thread(writer_locked.wait, 3), (
                                "action held a transaction while waiting for the browser"
                            )
                            started = monotonic()
                            record_form.set()
                            assert await asyncio.to_thread(browser_attempted_write.wait, 3)
                            responses = await asyncio.gather(
                                client.get("/api/health"),
                                *(
                                    client.get(url)
                                    for _ in range(8)
                                    for url in (case_url, f"{case_url}/events")
                                ),
                            )
                            elapsed = monotonic() - started
                            assert all(response.status_code == 200 for response in responses)
                            assert responses[1].json()["status"] == CaseStatus.SENDING.value
                            assert not run.done()
                            assert elapsed < 1, (
                                f"browser journal contention blocked API reads for {elapsed:.2f} s"
                            )
                        finally:
                            record_form.set()
                            read_requests_complete.set()
                            await writer
                finally:
                    record_form.set()
                    finish_browser.set()
                    response = await asyncio.wait_for(run, 8)
                assert response.status_code == 200, response.text
                assert screenshot.is_file()
                journal = (await client.get(f"{case_url}/events")).json()
                if journal_failure:
                    assert response.json()["status"] == CaseStatus.FAILED.value
                    assert any(
                        row["type"] == EventType.ACTION_FAILED.value
                        and row["payload"]["error"] == "step_journal_failed"
                        for row in journal
                    )
                else:
                    assert response.json()["status"] == CaseStatus.TRACKED.value
                    texts = [
                        row["payload"]["text"]
                        for row in journal
                        if row["type"] == EventType.ACTION_STEP.value
                    ]
                    assert texts[:2] == ["Concurrent", "[scripted] Formulaire ouvert"]
    finally:
        engine.dispose()
