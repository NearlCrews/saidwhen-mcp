"""Shared test config and fixtures.

Reusable factory functions live in ``tests._helpers`` (importable as a
module). This file holds only pytest fixtures — pytest discovers conftests
specially, but doesn't add them to ``sys.modules`` under their bare name.
"""

import os
import sys
import threading
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# Tests run against the checkout without installing it: ``src`` for the
# package, the root for ``tests._helpers``.
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

# This code runs before pytest imports test modules. Force collection itself
# away from developer secrets and live integrations; per-test fixtures below
# then replace paths with each test's own temporary directory. Any other setting
# a developer exported is dropped, so every test starts from the defaults.
for _name in [name for name in os.environ if name.startswith("IMSG_")]:
    del os.environ[_name]
os.environ.update(
    {
        "IMSG_SKIP_DOTENV": "1",
        "OPENAI_API_KEY": "",
        "IMSG_ENABLE_SEMANTIC_INDEX": "0",
        "IMSG_ACTIONS_ENABLED": "0",
        "IMSG_SHOW_MESSAGE_CONTENT": "0",
        "IMSG_EXPOSE_CONTACT_RESOURCE": "0",
        "IMSG_CALENDAR_ID": "",
        "IMSG_CHAT_DB": "/dev/null/saidwhen-tests/chat.db",
        "IMSG_DATA_DIR": "/dev/null/saidwhen-tests/data",
        "IMSG_GOOGLE_AUTH_DIR": "/dev/null/saidwhen-tests/google",
        "IMSG_TIMEZONE": "America/New_York",
        "IMSG_DEFAULT_REGION": "US",
        "IMSG_DEFAULT_SEARCH_MODE": "local",
    }
)


@pytest.fixture(autouse=True)
def _sandbox_private_paths(monkeypatch, tmp_path):
    """Force every test away from real Messages, state, and vector data."""
    from saidwhen import config
    from saidwhen.store import db

    data_dir = tmp_path / "private-data"
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "CHAT_DB", tmp_path / "blocked-chat.db")
    monkeypatch.setattr(config, "SQLITE_DB", data_dir / "imessages.db")
    monkeypatch.setattr(config, "LANCEDB_DIR", data_dir / "lancedb")
    monkeypatch.setattr(config, "STATE_FILE", data_dir / "sync_state.json")
    # Sync fingerprints the AddressBook files (names, sizes, mtimes) to decide
    # on a contact refresh; point it at a path that does not exist unless a
    # test builds one.
    monkeypatch.setattr(db, "_APPLE_ADDRESSBOOK_ROOT", tmp_path / "blocked-addressbook")
    db.close_all_conns()
    monkeypatch.setattr(db, "_local", threading.local())

    action_module = sys.modules.get("saidwhen.actions.scanner")
    if action_module is not None:
        monkeypatch.setattr(action_module, "STATE_FILE", data_dir / "scanner_state.json")
        # The same file sync and search lock, as in production.
        monkeypatch.setattr(action_module, "_LOCK_FILE", data_dir / "sync.lock")
    yield
    db.close_all_conns()


@pytest.fixture(autouse=True)
def _no_real_reminders(monkeypatch):
    """Keep every test away from the Reminders app and an installed ``remindctl``.

    ``osascript`` exists on every Mac, so an unmocked reminder write would
    reach the developer's real Reminders. Tests capture the command by
    patching ``bounded_subprocess.run``; anything else fails to start.
    """
    from saidwhen.actions import delivery as action_delivery

    monkeypatch.setattr(action_delivery, "_OSASCRIPT", "/dev/null/saidwhen-tests/osascript")
    monkeypatch.setattr(action_delivery, "_remindctl_available", lambda: False)
    monkeypatch.setattr(action_delivery, "_reminders_scriptable", lambda: True)


@pytest.fixture
def no_date_has_passed(monkeypatch):
    """Scan on a day before every fixed date in the tests, so no action is late.

    The scanner parks an action for a day that is over. Tests about anything
    else must not start failing once their made-up dates are in the past.
    """
    from saidwhen.actions import scanner as action_scanner

    monkeypatch.setattr(action_scanner, "_today", lambda: date(2025, 1, 1))


@pytest.fixture(autouse=True)
def _reset_openai_clients(monkeypatch):
    """Reset the shared OpenAI client cache between tests.

    The client is a module-level singleton in ``openai_client``; tests that
    monkeypatch ``openai.OpenAI`` need a fresh client built after the patch.
    """
    from saidwhen import config

    monkeypatch.setattr(config, "OPENAI_API_KEY", None)
    # A developer's private .env must never make the test suite upload data,
    # expose bodies, or permit side effects. Tests that exercise an opt-in
    # boundary enable the relevant setting explicitly.
    monkeypatch.setattr(config, "ENABLE_SEMANTIC_INDEX", False)
    monkeypatch.setattr(config, "DEFAULT_SEARCH_MODE", "local")
    monkeypatch.setattr(config, "ACTIONS_ENABLED", False)
    monkeypatch.setattr(config, "SHOW_MESSAGE_CONTENT", False)
    monkeypatch.setattr(config, "EXPOSE_CONTACT_RESOURCE", False)
    monkeypatch.setattr(config, "CALENDAR_ID", "")
    import openai

    def _refuse_openai(*args, **kwargs):
        raise RuntimeError(
            "Test attempted to construct a real OpenAI client. Mock openai.OpenAI explicitly."
        )

    monkeypatch.setattr(openai, "OpenAI", _refuse_openai)
    mod = sys.modules.get("saidwhen.integrations.openai_client")
    if mod is not None:
        mod._reset_for_tests()
    yield
    mod = sys.modules.get("saidwhen.integrations.openai_client")
    if mod is not None:
        mod._reset_for_tests()


@pytest.fixture(autouse=True)
def _reset_provider_caches():
    """Keep provider snapshots and local backend singletons test-isolated."""

    def reset() -> None:
        db_module = sys.modules.get("saidwhen.store.db")
        if db_module is not None:
            db_module._google_contacts_cache = db_module.ProviderSnapshot()
            db_module._google_contacts_ts = 0.0
        search_module = sys.modules.get("saidwhen.search")
        if search_module is not None:
            search_module._lance_table_cache = None
            search_module._lance_health_version = None
            search_module._lance_health_initialized = False
        sync_module = sys.modules.get("saidwhen.sync")
        if sync_module is not None:
            sync_module._lance_table_cache = None
        mcp_module = sys.modules.get("saidwhen.mcp_server")
        if mcp_module is not None:
            mcp_module._reset_status_caches()

    reset()
    yield
    reset()


@pytest.fixture(autouse=True)
def _block_real_google_apis(monkeypatch):
    """Defense-in-depth: any test that forgets to mock the Google service
    layer raises rather than walking the OAuth flow / hitting the network.
    Tests that need Google services should monkey-patch back to a fake.
    """

    def _refuse(*args, **kwargs):
        raise RuntimeError(
            "Test attempted to call real Google API. "
            "Mock google_api.get_calendar_service / get_people_service."
        )

    from saidwhen.integrations import google_api

    monkeypatch.setattr(google_api, "get_calendar_service", _refuse)
    monkeypatch.setattr(google_api, "get_people_service", _refuse)
    yield
    google_api._reset_for_tests()


@pytest.fixture(autouse=True)
def _block_real_apple_contacts(monkeypatch):
    """Require tests to opt into a fake before reading Apple Contacts."""
    from saidwhen.store import db

    def _refuse(*args, **kwargs):
        raise RuntimeError(
            "Test attempted to read real Apple Contacts. "
            "Mock the Apple contact boundary explicitly."
        )

    monkeypatch.setattr(db, "_load_apple_contacts", _refuse)


@pytest.fixture
def mirror(tmp_path, monkeypatch):
    """Empty SQLite mirror at tmp_path/imessages.db with the real schema."""
    from saidwhen import config
    from saidwhen.store import db

    path = tmp_path / "imessages.db"
    monkeypatch.setattr(config, "SQLITE_DB", path)
    monkeypatch.setattr(db, "_local", threading.local())
    conn = db.get_conn(path)
    yield conn
    db.close_all_conns()


@pytest.fixture
def chat_db(tmp_path, monkeypatch):
    """A synthetic read-only chat.db that ``sync`` reads (``tests._chat_db_harness``)."""
    from tests._chat_db_harness import create_chat_db

    return create_chat_db(tmp_path / "chat.db", monkeypatch)
