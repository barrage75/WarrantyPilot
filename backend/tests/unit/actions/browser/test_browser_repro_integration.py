"""End-to-end runs of the real adapter against the local Dell reproduction."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from app.actions.browser import BrowserPortalAdapter, BrowserSettings, HCompanyDriver
from app.actions.browser.allowlist import UrlAllowlist
from app.actions.browser.claim import parse_claim
from app.actions.browser.drivers._session import VIEWPORT_HEIGHT, VIEWPORT_WIDTH, GuardedBrowser
from app.actions.browser.drivers.base import BrowserSessionJob, StepReporter
from app.actions.browser.prepare_asus import AsusPrepareAllowlist
from app.actions.browser.store import request_token_for
from app.contracts.enums import ActionResultStatus

from .conftest import SLOW_SECONDS, ReproServer, free_port
from .support import PNG_MAGIC, claim_payload, make_action

Steps = list[tuple[str, str | None]]


@pytest.fixture
def repro(dell_repro: ReproServer) -> ReproServer:
    dell_repro.reset()
    return dell_repro


def settings_for(repro: ReproServer, tmp_path: Path, **overrides: Any) -> BrowserSettings:
    values: dict[str, Any] = {
        "portal_url": repro.url,
        "test_mode": True,
        "test_origins": [f"127.0.0.1:{repro.port}", f"localhost:{repro.port}"],
        "runtime_dir": tmp_path / "runtime",
        "navigation_timeout_seconds": 10,
        "action_timeout_seconds": 60,
    }
    values.update(overrides)
    return BrowserSettings(**values)


def adapter_for(
    repro: ReproServer, tmp_path: Path, steps: Steps | None = None, **overrides: Any
) -> BrowserPortalAdapter:
    def on_step(text: str, path: str | None) -> None:
        if steps is not None:
            steps.append((text, path))

    return BrowserPortalAdapter(settings_for(repro, tmp_path, **overrides), on_step=on_step)


async def test_scripted_driver_files_the_request_up_to_the_case_number(repro, tmp_path) -> None:
    steps: Steps = []
    adapter = adapter_for(repro, tmp_path, steps)
    action = make_action(url=repro.url + "/support/home/fr-fr")

    result = await adapter.execute(action)

    assert result.status == ActionResultStatus.SUCCESS, result.error
    proof = json.loads(result.proof or "")
    cases = repro.cases()
    assert [c["number"] for c in cases] == [proof["case_number"]]
    assert cases[0]["tag"] == "7XK4L93"
    confirmation = "/support/incidents-online/fr-fr/servicerequest/confirmation/"
    assert proof["url"] == f"{repro.url}{confirmation}{proof['case_number']}"
    assert Path(proof["screenshot_path"]).read_bytes().startswith(PNG_MAGIC)
    assert proof["request_token"] == request_token_for(action.case_id)
    shots = [path for _, path in steps if path]
    assert len(shots) >= 4 and all(Path(p).exists() for p in shots)
    assert any("Connexion" in text for text, _ in steps)
    assert any(text.startswith("[scripted] Dossier Dell créé") for text, _ in steps)
    assert steps[-1][0].startswith("[scripted] Dossier créé (")


async def test_repeated_action_never_creates_a_second_case(repro, tmp_path) -> None:
    action = make_action(url=repro.url)
    first = await adapter_for(repro, tmp_path).execute(action)
    again = await adapter_for(repro, tmp_path).execute(action)
    retry = await adapter_for(repro, tmp_path / "other-runtime").execute(
        make_action(
            url=repro.url,
            case_id=action.case_id,
            key=f"case:{action.case_id}:browser_portal:7XK4L93",
        )
    )

    numbers = {json.loads(r.proof or "")["case_number"] for r in (first, again, retry)}
    assert len(numbers) == 1
    assert len(repro.cases()) == 1


@pytest.mark.parametrize(
    ("mode", "error"), [("500", "portal_error"), ("timeout", "portal_timeout")]
)
async def test_failure_modes_are_clean_failures(repro, tmp_path, mode, error) -> None:
    steps: Steps = []
    adapter = adapter_for(repro, tmp_path, steps)

    result = await adapter.execute(
        make_action(url=repro.url, claim=claim_payload(repro_fail_mode=mode))
    )

    assert result.status == ActionResultStatus.FAILURE
    assert result.error == error
    assert result.proof is None
    assert repro.cases() == []
    assert any("Soumission refusée" in text and path for text, path in steps)


async def test_slow_portal_beyond_timeout_fails_then_retry_reuses_the_case(repro, tmp_path) -> None:
    case_id = uuid4()
    slow = await adapter_for(repro, tmp_path, navigation_timeout_seconds=0.5).execute(
        make_action(url=repro.url, case_id=case_id, claim=claim_payload(repro_fail_mode="slow"))
    )
    assert slow.status == ActionResultStatus.FAILURE
    assert slow.error == "portal_timeout"

    await asyncio.sleep(SLOW_SECONDS + 0.5)
    late_cases = repro.cases()
    retry = await adapter_for(repro, tmp_path).execute(
        make_action(
            url=repro.url,
            case_id=case_id,
            key=f"case:{case_id}:browser_portal:7XK4L93",
        )
    )

    assert retry.status == ActionResultStatus.SUCCESS
    assert len(repro.cases()) == 1
    if late_cases:
        assert json.loads(retry.proof or "")["case_number"] == late_cases[0]["number"]


async def test_slow_portal_within_timeout_succeeds(repro, tmp_path) -> None:
    result = await adapter_for(repro, tmp_path).execute(
        make_action(url=repro.url, claim=claim_payload(repro_fail_mode="slow"))
    )

    assert result.status == ActionResultStatus.SUCCESS
    assert len(repro.cases()) == 1


@pytest.mark.parametrize(
    ("tag", "error"), [("ZZZ0000", "unknown_service_tag"), ("4HB2QM2", "warranty_expired")]
)
async def test_portal_refusals_are_failures(repro, tmp_path, tag, error) -> None:
    result = await adapter_for(repro, tmp_path).execute(
        make_action(url=repro.url, claim=claim_payload(service_tag=tag))
    )

    assert result.status == ActionResultStatus.FAILURE
    assert result.error == error
    assert repro.cases() == []


async def test_portal_validation_error_is_reported(repro, tmp_path) -> None:
    result = await adapter_for(repro, tmp_path).execute(
        make_action(url=repro.url, claim=claim_payload(availability_date="2026-11-14"))
    )

    assert result.error == "portal_validation_error"
    assert repro.cases() == []


async def test_attachment_from_payload_is_uploaded(repro, tmp_path) -> None:
    pdf = tmp_path / "facture-fictive.pdf"
    pdf.write_bytes(b"%PDF-1.4\n% fictitious invoice\n%%EOF\n")
    result = await adapter_for(repro, tmp_path).execute(
        make_action(url=repro.url, claim=claim_payload(attachment_path=str(pdf)))
    )

    assert result.status == ActionResultStatus.SUCCESS, result.error


class _ExternalRedirect(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(302)
        self.send_header("Location", "https://support.example.invalid/servicerequest")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        return


@pytest.fixture
def redirecting_server() -> Iterator[int]:
    port = free_port()
    server = HTTPServer(("127.0.0.1", port), _ExternalRedirect)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield port
    server.shutdown()


async def test_redirect_outside_allowlist_stops_the_action(
    repro, tmp_path, redirecting_server
) -> None:
    origin = f"http://127.0.0.1:{redirecting_server}"
    adapter = adapter_for(
        repro,
        tmp_path,
        portal_url=origin,
        test_origins=[f"127.0.0.1:{redirecting_server}"],
    )

    result = await adapter.execute(make_action(url=origin))

    assert result.status == ActionResultStatus.FAILURE
    assert result.error == "url_not_allowed"


def completion(*calls: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "content": None,
                    "reasoning": "Do not include this in history",
                    "tool_calls": [
                        {
                            "id": f"call-{index}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)},
                        }
                        for index, (name, arguments) in enumerate(calls)
                    ],
                }
            }
        ]
    }


@pytest.fixture
def fake_models_api() -> Iterator[tuple[str, list[dict[str, Any]], list[tuple[int, dict]]]]:
    requests: list[dict[str, Any]] = []
    responses: list[tuple[int, dict]] = []

    class FakeModelsAPI(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            if (
                self.path != "/v1/chat/completions"
                or self.headers.get("Authorization") != "Bearer fake-model-test"
            ):
                self.send_error(401)
                return
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(json.loads(body))
            if not responses:
                self.send_error(500)
                return
            status, payload = responses.pop(0)
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def log_message(self, *args: object) -> None:
            return

    with HTTPServer(("127.0.0.1", 0), FakeModelsAPI) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", requests, responses
        finally:
            server.shutdown()
            thread.join()


def holo_settings(base_url: str) -> dict[str, Any]:
    return {
        "browser_engine": "hcompany",
        "hcompany_api_key": "fake-model-test",
        "hcompany_base_url": base_url,
    }


@pytest.mark.parametrize("status", [200, 503])
async def test_ai_api_failure_falls_back_to_scripted(
    repro, tmp_path, adapter_logs, fake_models_api, status
) -> None:
    base_url, requests, responses = fake_models_api
    responses.append((status, {"unexpected": True}))

    steps: Steps = []
    adapter = adapter_for(repro, tmp_path, steps, **holo_settings(base_url))

    result = await adapter.execute(make_action(url=repro.url))

    assert result.status == ActionResultStatus.SUCCESS
    assert json.loads(result.proof or "")["engine"] == "scripted"
    assert len(repro.cases()) == 1
    body = requests[0]
    assert body["tool_choice"] == "required" and body["model"] == "holo4-27b"
    assert body["messages"][-1]["content"][1]["type"] == "image_url"
    assert any("bascule sur le moteur scripté" in text for text, _ in steps)
    assert "falling back to scripted" in adapter_logs.text


@pytest.mark.parametrize("model_lost", ["early_answer", "budget"])
async def test_holo_stops_without_submission(repro, tmp_path, fake_models_api, model_lost) -> None:
    base_url, requests, responses = fake_models_api
    response = (
        completion(("answer", {"content": "Done: 123"}))
        if model_lost == "early_answer"
        else completion(("scroll", {"direction": "down"}), ("scroll", {"direction": "down"}))
    )
    responses.append((200, response))
    steps: Steps = []
    adapter = adapter_for(repro, tmp_path, steps, agent_max_steps=1, **holo_settings(base_url))

    result = await adapter.execute(make_action(url=repro.url))

    assert result.status == ActionResultStatus.FAILURE
    assert result.error == "agent_needs_operator"
    assert result.proof is None
    assert repro.cases() == []
    assert len(requests) == 1
    assert sum("Étape 1" in text for text, _ in steps) == (model_lost == "budget")
    assert any("agent_needs_operator" in text and path for text, path in steps)


async def screenshot_target(browser, selector: str) -> dict[str, int] | None:
    box = await browser.page.locator(selector).bounding_box()
    assert box is not None
    x = box["x"] + box["width"] / 2
    y = box["y"] + box["height"] / 2
    if not (0 < y < VIEWPORT_HEIGHT):
        return None
    return {"x": round(1000 * x / VIEWPORT_WIDTH), "y": round(1000 * y / VIEWPORT_HEIGHT)}


async def test_holo_fills_and_submits_repro_with_verified_proof(
    repro, tmp_path, fake_models_api, monkeypatch
) -> None:
    base_url, requests, responses = fake_models_api
    action = make_action(url=repro.url)
    claim = parse_claim(action.payload)
    fields = {
        "problemCategory": claim.problem_category,
        **{key: value for key, value in claim.form_values().items() if value},
        "availabilitySlot": claim.availability_slot,
    }
    original_screenshot = GuardedBrowser.screenshot_bytes

    async def observe(browser):
        assert repro.cases() == [], "only the verified form can be submitted"
        for field, value in fields.items():
            selector = f"#{field}"
            if await browser.page.locator(selector).input_value() == value:
                continue
            coords = await screenshot_target(browser, selector)
            if coords is None:
                call = ("scroll", {"direction": "down"})
            elif field in {"problemCategory", "availabilitySlot"}:
                call = ("select_option", {**coords, "element": field, "option": value})
            else:
                call = ("write", {**coords, "element": field, "text": value})
            break
        else:
            call = ("answer", {"content": "The fields are ready."})
        responses.append((200, completion(call)))
        return await original_screenshot(browser)

    monkeypatch.setattr(GuardedBrowser, "screenshot_bytes", observe)
    steps: Steps = []
    adapter = adapter_for(
        repro, tmp_path, steps, fallback_to_scripted=False, **holo_settings(base_url)
    )

    result = await adapter.execute(action)

    assert result.status == ActionResultStatus.SUCCESS, (result.error, steps)
    proof = json.loads(result.proof or "")
    assert proof["engine"] == "hcompany"
    assert [case["number"] for case in repro.cases()] == [proof["case_number"]]
    assert len(requests) >= len(fields)
    for body in requests:
        assert body["chat_template_kwargs"] == {"enable_thinking": True}
        image_count = sum(
            part["type"] == "image_url"
            for message in body["messages"]
            if isinstance(message["content"], list)
            for part in message["content"]
        )
        assert 1 <= image_count <= 3
        assert all("reasoning" not in message for message in body["messages"])
        assert "demo-only" not in json.dumps(body)
    captures = [Path(path) for text, path in steps if path and "Étape" in text]
    assert len(captures) >= len(fields)
    assert all(path.read_bytes().startswith(PNG_MAGIC) for path in captures)


@pytest.fixture
def fake_asus_site() -> Iterator[tuple[str, int, list[str]]]:
    requests: list[str] = []

    class FakeAsus(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            requests.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"""
              <form action="/submit" method="post">
                <input id="serial_no" name="serial_no" style="width: 250px">
                <button>Submit</button>
              </form>
              <script>
                document.querySelector('#serial_no').addEventListener('input', () => {
                  fetch('/submitted-via-input', {method: 'POST'});
                });
                setInterval(() => {
                  if (document.querySelector('#serial_no').value) fetch('/autodraft');
                }, 20);
              </script>""")

        def do_POST(self) -> None:  # noqa: N802
            requests.append(self.path)
            self.send_error(500)

        def log_message(self, *args: object) -> None:
            return

    with HTTPServer(("127.0.0.1", 0), FakeAsus) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/fr/info/sn", server.server_port, requests
        finally:
            server.shutdown()
            thread.join()


async def test_asus_prepare_only_keeps_serial_out_of_network(
    tmp_path, fake_models_api, fake_asus_site, monkeypatch
) -> None:
    base_url, model_requests, responses = fake_models_api
    url, port, site_requests = fake_asus_site
    allowlist = AsusPrepareAllowlist()
    assert allowlist.allows("https://rma.asus.com/fr/info/sn")
    assert not allowlist.allows("https://rma.asus.com.example.net/fr/info/sn")
    assert not allowlist.allows(url)
    seen: list[str] = []
    original_step = GuardedBrowser.step

    async def step(browser, text, label):
        if label == "prepared":
            seen.append(await browser.page.locator("#serial_no").input_value())
            assert await browser.page.evaluate(
                "async () => fetch('/submit', {method: 'POST'}).then(() => false, () => true)"
            )
            assert await browser.page.evaluate(
                "async () => fetch('/autodraft').then(() => false, () => true)"
            )
        return await original_step(browser, text, label)

    original_screenshot = GuardedBrowser.screenshot_bytes

    async def observe(browser):
        coords = await screenshot_target(browser, "#serial_no")
        assert coords is not None
        responses.append((200, completion(("write", {**coords, "text": "DEVICE_SERIAL"}))))
        return await original_screenshot(browser)

    monkeypatch.setattr(GuardedBrowser, "screenshot_bytes", observe)
    monkeypatch.setattr(GuardedBrowser, "step", step)
    job = BrowserSessionJob(
        screenshot_dir=tmp_path,
        allowlist=UrlAllowlist.for_test_port(port),
        settings=BrowserSettings(**holo_settings(base_url)),
        reporter=StepReporter(None, "hcompany"),
    )
    serial = "LOCAL-TEST-123"
    await HCompanyDriver().prepare(job, url=url, host="127.0.0.1", serial=serial)
    assert seen == [serial]
    assert site_requests == ["/fr/info/sn"]
    assert len(model_requests) == 1 and serial not in json.dumps(model_requests)
