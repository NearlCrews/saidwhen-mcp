"""Batch failure isolation in ``action_scanner.extract_actions``.

A RateLimitError on one batch must not lose earlier or later batches.
"""

import json

from saidwhen import config
from saidwhen.actions import scanner as action_scanner
from tests._helpers import action_payload, make_fake_openai


def test_batch_failure_isolation(monkeypatch):
    monkeypatch.setattr(config, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(config, "ACTIONS_ENABLED", True)
    monkeypatch.setattr(config, "USER_NAME", "Tester")
    monkeypatch.setattr(config, "KIDS", [])

    from saidwhen.store.bursts import Burst

    # One trigger per request prevents one response's item cap from silently
    # consuming another trigger's result.
    messages = [
        {
            "rowid": i,
            "sender": "Alice",
            "date_str": "2025-01-01",
            "text": f"thing {i}",
            "date_unix": 1735689600.0 + i,
            "chat": "Alice",
            "chat_id": 1,
            "is_context": False,
        }
        for i in range(2)
    ]
    burst_list = [Burst(chat_id=1, chat="Alice", messages=messages, has_new=True, oldest_ts=0.0)]

    good = json.dumps(
        {
            "items": [
                action_payload(
                    title="pay rent",
                    description="d",
                    date="2025-02-01",
                    priority="medium",
                    trigger_rowid=1,
                )
            ]
        }
    )

    # action_scanner catches openai.OpenAIError — using the base class avoids
    # fabricating a full httpx.Response for RateLimitError's constructor.
    from openai import OpenAIError

    # Request 0 raises, request 1 returns one item.
    fake_client = make_fake_openai([OpenAIError("simulated rate limit"), good])
    monkeypatch.setattr("openai.OpenAI", lambda **_: fake_client)

    result = action_scanner.extract_actions(burst_list)

    # Batch 1 survived; batch 0 was skipped without blowing up.
    assert len(result) == 1
    assert result[0].title == "pay rent"


def test_safe_provider_error_metadata_is_control_safe():
    class ProviderError(RuntimeError):
        status_code = True
        request_id = "req-good\nforged"

    error = ProviderError("private body")

    rendered = action_scanner._safe_extraction_error(error)

    assert "private body" not in rendered
    assert "status=" not in rendered
    assert "\n" not in rendered
    assert "request_id=req-good forged" in rendered
