from io import BytesIO
from typing import Literal

import httpx2
from fastapi import APIRouter, Depends
from PIL import Image, ImageDraw
from pydantic import BaseModel

from app.actions.browser.settings import BrowserEngine, BrowserSettings
from app.api.dependencies import get_app_settings, require_admin
from app.core.settings import AppSettings
from app.ingestion.mistral_client import (
    CHAT_MODEL,
    OCR_MODEL,
    MistralClient,
    MistralRequestError,
    mistral_key,
)
from app.ingestion.ollama_client import OllamaClient, OllamaRequestError, OllamaSettings

router = APIRouter(prefix="/settings/ai", tags=["ai"], dependencies=[Depends(require_admin)])

Engine = Literal["ocr", "classification", "chat", "hcompany", "ollama"]
State = Literal[
    "configured",
    "missing_key",
    "production_only",
    "demo_only",
    "not_selected",
    "local_rules",
    "mistral_preferred",
]


class EngineStatus(BaseModel):
    id: Engine
    state: State
    can_test: bool


class TestResult(BaseModel):
    ok: bool
    status: int | None = None
    message: str


def _browser_key(browser: BrowserSettings) -> str:
    return browser.hcompany_api_key.get_secret_value().strip() if browser.hcompany_api_key else ""


@router.get("", response_model=list[EngineStatus])
def engine_status(settings: AppSettings = Depends(get_app_settings)) -> list[EngineStatus]:
    mistral = bool(mistral_key())
    ollama = OllamaSettings().configured
    browser = BrowserSettings.from_env()
    hcompany = bool(_browser_key(browser))
    mistral_state: State = "configured" if mistral else "missing_key"
    production_state: State = mistral_state if settings.is_production else "production_only"
    if settings.is_production:
        browser_state: State = "demo_only"
    elif not hcompany:
        browser_state = "missing_key"
    elif browser.browser_engine != BrowserEngine.HCOMPANY:
        browser_state = "not_selected"
    else:
        browser_state = "configured"
    ollama_state: State = (
        "mistral_preferred" if mistral else "configured" if ollama else "local_rules"
    )
    return [
        EngineStatus(id="ocr", state=mistral_state, can_test=mistral),
        EngineStatus(id="classification", state=production_state, can_test=mistral),
        EngineStatus(id="chat", state=production_state, can_test=mistral),
        EngineStatus(id="hcompany", state=browser_state, can_test=hcompany),
        EngineStatus(id="ollama", state=ollama_state, can_test=ollama),
    ]


def _ocr_sample() -> bytes:
    image = Image.new("RGB", (400, 110), "white")
    ImageDraw.Draw(image).text((20, 30), "Warranty OCR test", fill="black", font_size=28)
    with BytesIO() as buffer:
        image.save(buffer, "PNG")
        return buffer.getvalue()


def _test_hcompany(browser: BrowserSettings) -> TestResult:
    key = _browser_key(browser)
    if not key:
        return TestResult(ok=False, message="Set WP_BROWSER_HCOMPANY_API_KEY in .env.")
    try:
        response = httpx2.post(
            browser.hcompany_base_url.rstrip("/") + "/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": browser.hcompany_model,
                "messages": [{"role": "user", "content": "Reply with OK."}],
                "max_tokens": 32,
            },
            timeout=10.0,
        )
    except httpx2.RequestError as exc:
        detail = (str(exc) or type(exc).__name__).replace(key, "[redacted]")
        return TestResult(ok=False, message=detail)
    if not response.is_success:
        return TestResult(
            ok=False, status=response.status_code, message=response.text.replace(key, "[redacted]")
        )
    try:
        text = response.json()["choices"][0]["message"]["content"]
    except (ValueError, IndexError, KeyError, TypeError):
        text = None
    if not isinstance(text, str) or not text.strip():
        return TestResult(ok=False, status=response.status_code, message="No text in response")
    return TestResult(ok=True, status=response.status_code, message=text.replace(key, "[redacted]"))


@router.post("/{engine}/test", response_model=TestResult)
def test_engine(engine: Engine) -> TestResult:
    if engine == "hcompany":
        return _test_hcompany(BrowserSettings.from_env())
    if engine == "ollama":
        try:
            ollama = OllamaClient()
            result = ollama.rephrase("Which device is affected?")
        except OllamaRequestError as exc:
            return TestResult(ok=False, status=exc.status, message=str(exc))
        return TestResult(ok=True, status=200, message=f"{ollama.model}: {result}")
    key = mistral_key()
    if not key:
        return TestResult(ok=False, message="Set MISTRAL_API_KEY in .env.")
    try:
        client = MistralClient()
        if engine == "ocr":
            result = f"{OCR_MODEL}: " + " ".join(p.markdown for p in client.ocr(_ocr_sample()))
        elif engine == "classification":
            result = f"{CHAT_MODEL}: " + client.classify(
                untrusted_text="The laptop screen stopped displaying any image."
            )
        else:
            result = f"{CHAT_MODEL}: " + client.rephrase("Which device is affected?")
    except MistralRequestError as exc:
        return TestResult(ok=False, status=exc.status, message=str(exc))
    return TestResult(ok=True, status=200, message=result.replace(key, "[redacted]"))
