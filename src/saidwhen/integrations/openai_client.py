"""Shared OpenAI-SDK client singleton.

We use the OpenAI Python SDK as a thin wire client for embeddings and the
Responses API, both against OpenAI direct (``api.openai.com``):

* ``get_openai_client()`` — embeddings.
* ``get_completion_backend()`` — Responses API action extraction,
  using the configured ``IMSG_ACTION_MODEL`` (default ``gpt-6-luna``)
  with strict Structured Outputs. Returns ``None`` when
  ``OPENAI_API_KEY`` is not set so callers can degrade gracefully (no
  action extraction, FTS-only search). This is the canonical statement
  that extraction is OpenAI-only: a configured ``OPENROUTER_API_KEY``
  is ignored.

The client is cached as a module-level singleton and shared by both
surfaces. ``_reset_for_tests`` clears it so monkey-patched
``openai.OpenAI`` constructors take effect.
"""

from __future__ import annotations

import math
import sys
from collections.abc import Iterator
from numbers import Real
from typing import Any, NamedTuple

import httpx2

from saidwhen import config

# The SDK default is ten minutes and two automatic retries. Callers here manage
# their own per-run wall-clock and request budgets (rescheduling across runs
# rather than retrying inside the SDK), so put a practical ceiling on each
# attempt and default SDK-level retries to zero.
OPENAI_TIMEOUT_SECONDS = 45.0
OPENAI_MAX_RETRIES = 0
OPENAI_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
OPENAI_BASE_URL = "https://api.openai.com/v1"

_embed_client: Any = None
_completion_backend: CompletionBackend | None = None
_completion_backend_cached: bool = False


class CompletionBackend(NamedTuple):
    """A configured Responses client paired with its model id."""

    client: Any
    model: str


class _BoundedResponseStream(httpx2.SyncByteStream):
    """Stop a response before the SDK can materialize oversized JSON."""

    def __init__(
        self,
        stream: httpx2.SyncByteStream,
        *,
        request: httpx2.Request,
    ) -> None:
        self._stream = stream
        self._request = request

    def __iter__(self) -> Iterator[bytes]:
        received = 0
        for chunk in self._stream:
            received += len(chunk)
            if received > OPENAI_MAX_RESPONSE_BYTES:
                raise httpx2.ReadError(
                    "provider response exceeded the configured byte limit",
                    request=self._request,
                )
            yield chunk

    def close(self) -> None:
        self._stream.close()


def _bound_provider_response(response: httpx2.Response) -> None:
    """Enforce identity encoding and declared/streamed response byte caps."""
    encoding = response.headers.get("content-encoding", "identity").strip().casefold()
    if encoding not in {"", "identity"}:
        raise httpx2.ReadError(
            "provider ignored the required identity response encoding",
            request=response.request,
        )
    content_length = response.headers.get("content-length")
    if content_length:
        try:
            declared = int(content_length)
        except ValueError:
            raise httpx2.ReadError(
                "provider returned an invalid content length",
                request=response.request,
            ) from None
        if declared < 0 or declared > OPENAI_MAX_RESPONSE_BYTES:
            raise httpx2.ReadError(
                "provider response exceeded the configured byte limit",
                request=response.request,
            )
    if not isinstance(response.stream, httpx2.SyncByteStream):
        raise httpx2.ReadError(
            "provider returned an unsupported response stream",
            request=response.request,
        )
    response.stream = _BoundedResponseStream(
        response.stream,
        request=response.request,
    )


def _bounded_http_client() -> httpx2.Client:
    """Build the shared SDK transport with a pre-JSON response ceiling."""
    return httpx2.Client(
        timeout=OPENAI_TIMEOUT_SECONDS,
        follow_redirects=False,
        headers={"Accept-Encoding": "identity"},
        event_hooks={"response": [_bound_provider_response]},
    )


def has_completion_credentials() -> bool:
    """Return whether the shared OpenAI credential contains a non-space value."""
    return bool(config.OPENAI_API_KEY and config.OPENAI_API_KEY.strip())


def _make_client(api_key: str) -> Any:
    """Build an OpenAI SDK client against the default OpenAI endpoint.

    The ``openai`` import is intentionally kept inside the helper so
    importing this module stays cheap when no key is configured.
    """
    from openai import OpenAI

    key = api_key.strip()
    if not key:
        raise ValueError("API key is empty")
    http_client = _bounded_http_client()
    try:
        return OpenAI(
            api_key=key,
            base_url=OPENAI_BASE_URL,
            timeout=OPENAI_TIMEOUT_SECONDS,
            max_retries=OPENAI_MAX_RETRIES,
            http_client=http_client,
        )
    except BaseException:
        http_client.close()
        raise


def get_openai_client() -> Any:
    """Shared OpenAI client. Returns None if no ``OPENAI_API_KEY``."""
    global _embed_client
    if _embed_client is not None:
        return _embed_client
    key = config.OPENAI_API_KEY
    if not key or not key.strip():
        return None
    try:
        from openai import OpenAIError
    except ImportError:
        print("  openai SDK not installed", file=sys.stderr)
        return None
    try:
        _embed_client = _make_client(key)
    except ImportError:
        print("  openai SDK not installed", file=sys.stderr)
        return None
    except (OSError, ValueError, httpx2.HTTPError, httpx2.InvalidURL, OpenAIError) as error:
        # OSError: unreadable CA bundle; InvalidURL/OpenAIError: bad proxy or env config.
        print(
            f"  OpenAI client configuration error ({type(error).__name__})",
            file=sys.stderr,
        )
        return None
    return _embed_client


def get_completion_backend() -> CompletionBackend | None:
    """Return the shared OpenAI client paired with the extraction model.

    Returns ``None`` when ``OPENAI_API_KEY`` is not set so callers can
    skip action extraction without raising. Non-None results are module-cached,
    so repeat calls are free.
    """
    global _completion_backend, _completion_backend_cached
    if _completion_backend_cached and _completion_backend is not None:
        return _completion_backend
    try:
        model = config.ACTION_EXTRACTION_MODEL.strip()
        if not model:
            raise ValueError("action extraction model is empty")
        client = get_openai_client()
        _completion_backend = (
            CompletionBackend(client=client, model=model) if client is not None else None
        )
    except ValueError as error:
        print(
            f"  Completion client configuration error ({type(error).__name__})",
            file=sys.stderr,
        )
        _completion_backend = None
    _completion_backend_cached = _completion_backend is not None
    return _completion_backend


def without_retries(client: Any, timeout_seconds: float) -> Any:
    """Scope ``client`` to one attempt with its own timeout.

    Callers that hold a run budget retry by rescheduling, never inside the
    SDK. A test double without ``with_options`` is returned unchanged.
    """
    with_options = getattr(client, "with_options", None)
    if not callable(with_options):
        return client
    return with_options(timeout=timeout_seconds, max_retries=0)


def embed_texts(
    texts: list[str],
    *,
    timeout_seconds: float = OPENAI_TIMEOUT_SECONDS,
) -> list[list[float]]:
    """Embed one bounded batch with no SDK-level retry, in input order.

    Every failure is a :class:`RuntimeError` whose message names at most an
    exception type: never upstream payloads, URLs, or credentials.
    """
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise RuntimeError("embedding runtime budget exhausted")
    client = get_openai_client()
    if client is None:
        raise RuntimeError(
            "OpenAI client is unavailable"
            if has_completion_credentials()
            else "OPENAI_API_KEY not set"
        )
    try:
        from openai import OpenAIError
    except ImportError as error:
        raise RuntimeError("OpenAI SDK is unavailable") from error
    try:
        response = without_retries(client, timeout_seconds).embeddings.create(
            input=[config.truncate_embedding_input(text) for text in texts],
            model=config.EMBED_MODEL,
            dimensions=config.VECTOR_DIM,
        )
    except (OpenAIError, OSError, ValueError, AttributeError, TypeError) as error:
        # The SDK lets an unencodable request (ValueError) and an answer that
        # is not the documented JSON (the other two, or ValueError) through.
        raise RuntimeError(f"embedding batch failed ({type(error).__name__})") from None
    try:
        response_items = list(response.data)
    except (AttributeError, TypeError):
        raise RuntimeError("embedding batch returned malformed data") from None
    indexed_vectors: dict[int, list[float]] = {}
    for item in response_items:
        index = getattr(item, "index", None)
        if (
            isinstance(index, bool)
            or not isinstance(index, int)
            or not 0 <= index < len(texts)
            or index in indexed_vectors
        ):
            raise RuntimeError("embedding batch returned invalid indexes")
        vector = getattr(item, "embedding", None)
        if not isinstance(vector, list) or len(vector) != config.VECTOR_DIM:
            raise RuntimeError("embedding batch returned an unexpected vector dimension")
        normalized_vector: list[float] = []
        for component in vector:
            if (
                isinstance(component, bool)
                or not isinstance(component, Real)
                or not math.isfinite(float(component))
            ):
                raise RuntimeError("embedding batch returned an invalid vector value")
            normalized_vector.append(float(component))
        indexed_vectors[index] = normalized_vector
    # Indexes are unique and in range, so only a short answer can remain.
    if len(indexed_vectors) != len(texts):
        raise RuntimeError(
            f"embedding batch returned {len(indexed_vectors)} vectors for {len(texts)} inputs"
        )
    return [indexed_vectors[index] for index in range(len(texts))]


def _reset_for_tests() -> None:
    """Clear cached clients.

    Tests that monkey-patch ``openai.OpenAI`` use this so a fresh patched
    client builds per test.
    """
    close_clients()


def close_clients() -> None:
    """Best-effort close cached transports without masking the main result."""
    global _embed_client, _completion_backend, _completion_backend_cached
    clients = [
        _embed_client,
        _completion_backend.client if _completion_backend is not None else None,
    ]
    seen: set[int] = set()
    _embed_client = None
    _completion_backend = None
    _completion_backend_cached = False
    for client in clients:
        if client is None or id(client) in seen:
            continue
        seen.add(id(client))
        close = getattr(client, "close", None)
        if callable(close):
            try:
                close()
            except Exception as error:  # noqa: BLE001  # best-effort transport cleanup
                print(
                    f"  Warning: OpenAI transport cleanup failed ({type(error).__name__})",
                    file=sys.stderr,
                )
