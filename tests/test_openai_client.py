"""Provider-safe OpenAI SDK client configuration."""

from __future__ import annotations

import httpx2
import openai
import pytest

from saidwhen import config
from saidwhen.integrations import openai_client

SENTINEL = object()
# conftest replaces ``openai.OpenAI`` for each test; keep the class itself for
# tests that run the SDK over an in-process transport.
_REAL_OPENAI = openai.OpenAI


@pytest.fixture(autouse=True)
def reset_clients():
    openai_client._reset_for_tests()
    yield
    openai_client._reset_for_tests()


@pytest.fixture
def openai_constructor(monkeypatch):
    """Capture ``OpenAI(**kwargs)`` construction; close captured transports."""
    captured: list[dict] = []
    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: captured.append(kwargs) or SENTINEL)
    yield captured
    for kwargs in captured:
        http_client = kwargs.get("http_client")
        if http_client is not None:
            http_client.close()


def test_openai_direct_uses_configured_model_and_bounded_client(monkeypatch, openai_constructor):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "  direct-key  ")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://untrusted.invalid/v1")

    backend = openai_client.get_completion_backend()

    assert backend is not None
    assert backend.client is SENTINEL
    assert backend.model == "gpt-6-luna"
    assert len(openai_constructor) == 1
    kwargs = openai_constructor[0]
    assert kwargs["api_key"] == "direct-key"  # pragma: allowlist secret
    assert kwargs["timeout"] == openai_client.OPENAI_TIMEOUT_SECONDS
    assert kwargs["max_retries"] == openai_client.OPENAI_MAX_RETRIES
    assert isinstance(kwargs["http_client"], httpx2.Client)
    assert kwargs["http_client"].follow_redirects is False
    assert kwargs["base_url"] == openai_client.OPENAI_BASE_URL


def test_completion_backend_shares_the_embedding_client(monkeypatch, openai_constructor):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "direct-key")

    embed_client = openai_client.get_openai_client()
    backend = openai_client.get_completion_backend()

    assert backend is not None
    assert backend.client is embed_client
    assert len(openai_constructor) == 1


def test_action_model_env_override_is_respected(monkeypatch, openai_constructor):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "direct-key")
    monkeypatch.setattr(config, "ACTION_EXTRACTION_MODEL", "gpt-test-model")

    backend = openai_client.get_completion_backend()

    assert backend is not None
    assert backend.model == "gpt-test-model"


def test_openrouter_support_is_fully_removed():
    """Regression: extraction is OpenAI-only; the OpenRouter surface is gone."""
    assert not hasattr(config, "OPENROUTER_API_KEY")
    assert not hasattr(config, "OPENROUTER_BASE_URL")


def test_whitespace_credentials_are_absent(monkeypatch):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "\n")
    monkeypatch.setattr(
        openai,
        "OpenAI",
        lambda **_: pytest.fail("SDK constructor must not run without a key"),
    )

    assert openai_client.has_completion_credentials() is False
    assert openai_client.get_openai_client() is None
    assert openai_client.get_completion_backend() is None


def test_empty_model_is_rejected_before_allocating_transport(monkeypatch, capsys):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "direct-key")
    monkeypatch.setattr(config, "ACTION_EXTRACTION_MODEL", " \t ")
    monkeypatch.setattr(
        openai,
        "OpenAI",
        lambda **_: pytest.fail("SDK constructor must not run for an empty model"),
    )

    assert openai_client.get_completion_backend() is None
    assert "configuration error" in capsys.readouterr().err


def test_provider_response_stream_is_byte_bounded(monkeypatch):
    monkeypatch.setattr(openai_client, "OPENAI_MAX_RESPONSE_BYTES", 8)
    request = httpx2.Request("POST", "https://api.openai.com/v1/test")
    response = httpx2.Response(
        200,
        request=request,
        stream=httpx2.ByteStream(b"123456789"),
        headers={"content-encoding": "identity"},
    )

    openai_client._bound_provider_response(response)

    with pytest.raises(httpx2.ReadError, match="byte limit"):
        response.read()


def test_provider_rejects_encoded_response_before_json_parse():
    request = httpx2.Request("POST", "https://api.openai.com/v1/test")
    response = httpx2.Response(
        200,
        request=request,
        stream=httpx2.ByteStream(b"compressed"),
        headers={"content-encoding": "gzip"},
    )

    with pytest.raises(httpx2.ReadError, match="identity"):
        openai_client._bound_provider_response(response)


def test_client_cleanup_failure_is_sanitized_and_does_not_escape(capsys):
    class Client:
        def close(self):
            raise RuntimeError("private transport detail")

    openai_client._embed_client = Client()

    openai_client.close_clients()

    stderr = capsys.readouterr().err
    assert "RuntimeError" in stderr
    assert "private transport detail" not in stderr
    assert openai_client._embed_client is None


def _mock_transport(monkeypatch, handler) -> None:
    """Run the real SDK client over an in-process transport."""
    monkeypatch.setattr(openai, "OpenAI", _REAL_OPENAI)
    monkeypatch.setattr(
        openai_client,
        "_bounded_http_client",
        lambda: httpx2.Client(transport=httpx2.MockTransport(handler)),
    )


@pytest.mark.parametrize(
    "response",
    [
        {"text": "<html>private page</html>"},
        {"content": b'{"data": [', "headers": {"content-type": "application/json"}},
        {"json": [1]},
        {"json": {"data": 5}},
        {"status_code": 500, "json": {"error": {"message": "private detail"}}},
    ],
    ids=["html", "cut-json", "array", "scalar-data", "server-error"],
)
def test_every_unusable_embedding_answer_is_a_sanitized_runtime_error(monkeypatch, response):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "synthetic")
    fields = {"status_code": 200, **response}
    _mock_transport(monkeypatch, lambda _request: httpx2.Response(**fields))

    with pytest.raises(RuntimeError, match="embedding batch") as caught:
        openai_client.embed_texts(["hello"])

    assert "private" not in str(caught.value)


def test_request_that_cannot_be_encoded_is_a_sanitized_runtime_error(monkeypatch):
    # The configuration refuses such a key; the client must not depend on it.
    monkeypatch.setattr(config, "OPENAI_API_KEY", "\u201csynthetic\u201d")
    _mock_transport(monkeypatch, lambda _request: pytest.fail("nothing may be sent"))

    with pytest.raises(RuntimeError, match=r"embedding batch failed \(UnicodeEncodeError\)"):
        openai_client.embed_texts(["hello"])


def test_unreadable_ca_bundle_leaves_no_client(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "synthetic")
    monkeypatch.setattr(openai, "OpenAI", _REAL_OPENAI)
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "local-account-name.pem"))

    assert openai_client.get_openai_client() is None
    assert openai_client.get_completion_backend() is None
    with pytest.raises(RuntimeError, match="client is unavailable"):
        openai_client.embed_texts(["hello"])

    stderr = capsys.readouterr().err
    assert "configuration error" in stderr
    assert "local-account-name" not in stderr
