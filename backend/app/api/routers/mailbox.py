import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import AbstractContextManager, asynccontextmanager, suppress
from email.utils import parseaddr
from typing import cast

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel

from app.actions.email.config import MailConfigError, MailUpdate, MailView
from app.actions.email.internet import ConnectionResult, InternetMail
from app.actions.email.runtime import MailRuntime
from app.api.dependencies import orchestrator_for, require_admin
from app.api.routers.followup import _record_result, active_followup_cases
from app.contracts.enums import DocumentSource
from app.intake.service import IntakeService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/mailbox", tags=["mailbox"], dependencies=[Depends(require_admin)])


@asynccontextmanager
async def _in_thread[T](context: AbstractContextManager[T]) -> AsyncIterator[T]:
    # Shield the enter so cancellation cannot strand an open IMAP connection.
    enter = asyncio.create_task(asyncio.to_thread(context.__enter__))
    try:
        value = await asyncio.shield(enter)
    except asyncio.CancelledError:
        if await asyncio.gather(enter, return_exceptions=True) and not enter.exception():
            await asyncio.to_thread(context.__exit__, None, None, None)
        raise
    try:
        yield value
    except BaseException as error:
        if not await asyncio.to_thread(context.__exit__, type(error), error, error.__traceback__):
            raise
    else:
        await asyncio.to_thread(context.__exit__, None, None, None)


class TestResult(BaseModel):
    smtp: ConnectionResult
    imap: ConnectionResult


def _runtime(request: Request) -> MailRuntime:
    runtime = getattr(request.app.state, "mail_runtime", None)
    if runtime is None:
        raise HTTPException(status_code=503, detail="mailbox_not_configured")
    return cast(MailRuntime, runtime)


@router.get("", response_model=MailView)
def read_mailbox(runtime: MailRuntime = Depends(_runtime)) -> MailView:
    return runtime.resolve()[1]


@router.put("", response_model=MailView)
async def update_mailbox(request: Request, runtime: MailRuntime = Depends(_runtime)) -> MailView:
    try:
        config = MailUpdate.model_validate(await request.json())
    except ValueError:
        raise HTTPException(status_code=422, detail="invalid_settings") from None
    try:
        await asyncio.to_thread(runtime.save, config)
    except MailConfigError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    request.app.state.mail_schedule_changed.set()
    return (await asyncio.to_thread(runtime.resolve))[1]


def _configured(runtime: MailRuntime) -> InternetMail:
    mail, view = runtime.resolve()
    if mail is None:
        raise HTTPException(status_code=409, detail=view.problem or "mailbox_not_configured")
    return mail


@router.post("/test", response_model=TestResult)
async def test_mailbox(runtime: MailRuntime = Depends(_runtime)) -> TestResult:
    mail = await asyncio.to_thread(_configured, runtime)
    smtp, imap = await asyncio.gather(
        asyncio.to_thread(mail.test_smtp), asyncio.to_thread(mail.test_imap)
    )
    return TestResult(smtp=smtp, imap=imap)


async def poll_mailbox(application: FastAPI, runtime: MailRuntime) -> dict[str, object]:
    from app.api.routers.intake import intake_documents

    async with application.state.mail_poll_lock:
        mail = await asyncio.to_thread(_configured, runtime)
        try:
            async with _in_thread(mail.deliveries()) as (batch, acknowledge):
                if not batch:
                    return {"messages": [], "replies": 0}
                messages = [item.message for item in batch]
                matched: dict[str, str] = {}
                followups = []
                for case in await asyncio.to_thread(active_followup_cases, application):
                    for result in await asyncio.to_thread(
                        runtime.match_replies, mail, case, messages
                    ):
                        message_id = str(result["message_id"])
                        if message_id in matched:
                            continue
                        matched[message_id] = str(case.id)
                        followups.append((case.id, result))
                pending = [
                    message
                    for message in messages
                    if parseaddr(str(message.get("From", "")))[1].casefold()
                    != mail.config.sender.casefold()
                ]
                intake = IntakeService(
                    mail,
                    intake_documents(),
                    demo_senders=runtime.settings.demo_mode,
                    sender_domain=mail.config.sender.rpartition("@")[2],
                    document_source=DocumentSource.EMAIL,
                )
                orchestrator = await asyncio.to_thread(orchestrator_for, application)
                with runtime.sessions() as session:
                    summary = await intake.poll(
                        session, orchestrator=orchestrator, messages=pending, replies=matched
                    )
                logged = 0
                for case_id, result in followups:
                    recorded, _ = await asyncio.to_thread(
                        _record_result, application, case_id, {"kind": "email_reply", **result}
                    )
                    logged += int(recorded)
                await asyncio.to_thread(acknowledge)
                return {**summary, "replies": logged}
        except Exception as error:
            logger.warning("Mailbox poll failed: %s", type(error).__name__)
            raise HTTPException(status_code=502, detail="poll_failed") from None


@router.post("/poll")
async def poll_now(request: Request, runtime: MailRuntime = Depends(_runtime)) -> dict[str, object]:
    return await poll_mailbox(request.app, runtime)


async def periodic_mailbox(application: FastAPI, runtime: MailRuntime, view: MailView) -> None:
    changed: asyncio.Event = application.state.mail_schedule_changed
    while True:
        interval = view.config.interval_seconds if view.mode == "smtp_imap" and view.config else 0
        try:
            await asyncio.wait_for(changed.wait(), timeout=interval or None)
        except TimeoutError:
            with suppress(HTTPException):
                await poll_mailbox(application, runtime)
        else:
            changed.clear()
            _, view = await asyncio.to_thread(runtime.resolve)
