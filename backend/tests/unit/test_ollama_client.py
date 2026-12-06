import httpx2
import pytest

from app.ingestion.ollama_client import OllamaClient, OllamaRequestError, text_engine


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    monkeypatch.setenv("MISTRAL_API_KEY", "")
    monkeypatch.setenv("WP_OLLAMA_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("WP_OLLAMA_MODEL", "model")


def test_selection_requires_both_settings(monkeypatch):
    assert text_engine() == "ollama"
    monkeypatch.setenv("WP_OLLAMA_MODEL", " ")
    assert text_engine() == "rules"
    with pytest.raises(OllamaRequestError, match="WP_OLLAMA_URL and WP_OLLAMA_MODEL"):
        OllamaClient()


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx2.Response(200, content=b"not JSON"), "invalid response"),
        (httpx2.Response(200, json={"choices": []}), "invalid response"),
        (
            httpx2.Response(200, json={"choices": [{"message": {"content": "not JSON"}}]}),
            "invalid classification JSON",
        ),
        (
            httpx2.Response(
                200, json={"choices": [{"message": {"content": '{"kind":"invoice"}'}}]}
            ),
            "invalid mail classification",
        ),
        (httpx2.Response(404, text="private config"), "configured model is installed"),
    ],
)
def test_classification_rejects_invalid_response(monkeypatch, response, error):
    monkeypatch.setattr("app.ingestion.ollama_client.httpx2.post", lambda *a, **k: response)
    with pytest.raises(OllamaRequestError, match=error) as caught:
        OllamaClient().classify(untrusted_text="sample")
    assert "private config" not in str(caught.value)
    if response.status_code == 404:
        assert caught.value.status == 404


def test_timeout_is_reported_without_exposing_url(monkeypatch):
    def timeout(*args, **kwargs):
        raise httpx2.ReadTimeout("private ip")

    monkeypatch.setattr("app.ingestion.ollama_client.httpx2.post", timeout)
    with pytest.raises(OllamaRequestError, match="^Ollama request timed out$"):
        OllamaClient().rephrase("Which device is affected?")
