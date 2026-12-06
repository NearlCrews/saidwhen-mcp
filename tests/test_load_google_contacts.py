"""``db._load_google_contacts`` — People API pagination + negative cache."""

import time

import google.auth.exceptions
import httplib2

from saidwhen.integrations import google_api
from saidwhen.store import db
from tests._provider_contacts import (
    add_alias,
    add_handles,
    card,
    display_names,
    fake_people_service,
    load_google_pages,
    refresh_with,
)

FAILED = db.ProviderSnapshot()


def _names_by_address(snapshot: db.ProviderSnapshot) -> dict[str, str]:
    return {address: card.name for card in snapshot.cards for address in card.addresses}


def test_paginates_and_normalizes(monkeypatch):
    """Two pages, three contacts total — all phones present, normalized."""
    pages = [
        {
            "connections": [
                {"names": [{"displayName": "Alice"}], "phoneNumbers": [{"value": "555-123-4567"}]},
            ],
            "nextPageToken": "token2",
        },
        {
            "connections": [
                {
                    "names": [{"displayName": "Bram"}],
                    "phoneNumbers": [{"value": "+1 555 234 5678"}, {"value": "(555) 345-6789"}],
                },
                # Skip person without names.
                {"names": [], "phoneNumbers": [{"value": "555-000-0000"}]},
            ],
        },
    ]
    snapshot = load_google_pages(monkeypatch, pages)
    assert snapshot.ok
    out = _names_by_address(snapshot)
    assert out["+15551234567"] == "Alice"
    assert out["+15552345678"] == "Bram"
    assert out["+15553456789"] == "Bram"
    # Anonymous contact not included.
    assert "+15550000000" not in out


def test_negative_cache_skips_re_attempt(monkeypatch):
    """When auth fails, the empty result is cached for the TTL window."""
    calls = {"n": 0}

    def fake_service(**_kwargs):
        calls["n"] += 1
        raise google_api.GoogleAuthError("no auth")

    monkeypatch.setattr(google_api, "get_people_service", fake_service)

    a = db._load_google_contacts()
    b = db._load_google_contacts()
    assert a == FAILED
    assert b == FAILED
    assert calls["n"] == 1, "second call must hit the cache, not re-auth"


def test_cache_expires_after_ttl(monkeypatch):
    """Past the TTL window the cache is re-populated."""
    # Seed an old cache entry.
    db._google_contacts_cache = db.ProviderSnapshot(
        (card("google:people/1", "Stale Example", "old@example.com"),), ok=True
    )
    db._google_contacts_ts = time.time() - 999
    assert load_google_pages(monkeypatch, [{"connections": []}]) == db.ProviderSnapshot(ok=True)


def test_malformed_response_does_not_publish_partial_contacts(monkeypatch):
    pages = [
        {
            "connections": [
                {
                    "names": [{"displayName": "Alice"}],
                    "phoneNumbers": [{"value": "555-123-4567"}],
                }
            ],
            "nextPageToken": "next",
        },
        {"connections": "not-a-list"},
    ]

    assert load_google_pages(monkeypatch, pages) == FAILED


def test_page_limit_rejects_partial_results(monkeypatch):
    pages = [
        {"connections": [], "nextPageToken": "two"},
        {"connections": [], "nextPageToken": "three"},
        {"connections": []},
    ]
    monkeypatch.setattr(db, "_GOOGLE_CONTACTS_MAX_PAGES", 2)

    assert load_google_pages(monkeypatch, pages) == FAILED


def test_two_people_sharing_an_address_get_one_combined_label(monkeypatch, mirror):
    pages = [
        {
            "connections": [
                {
                    "resourceName": "people/one",
                    "names": [{"displayName": "One"}],
                    "emailAddresses": [{"value": "shared@example.com"}],
                },
                {
                    "resourceName": "people/two",
                    "names": [{"displayName": "Two"}],
                    "emailAddresses": [{"value": "shared@example.com"}],
                },
            ]
        }
    ]
    monkeypatch.setattr(
        google_api, "get_people_service", lambda **_kwargs: fake_people_service(pages)
    )
    monkeypatch.setattr(db, "_load_apple_contacts", db.ProviderSnapshot)
    add_handles(mirror, "shared@example.com")

    db.refresh_contact_names(mirror)

    assert display_names(mirror) == {"shared@example.com": "One or Two"}


def test_people_refresh_has_total_runtime_deadline(monkeypatch):
    monotonic = iter((0.0, 0.0, 121.0))
    monkeypatch.setattr(db._time, "monotonic", lambda: next(monotonic))
    monkeypatch.setattr(db, "_GOOGLE_CONTACTS_MAX_RUNTIME_SECONDS", 120.0)

    assert load_google_pages(monkeypatch, [{"connections": []}]) == FAILED


def test_successful_empty_snapshot_retires_google_aliases(monkeypatch, mirror):
    db.upsert_contact(mirror, "+15551234567", "Alice")
    add_alias(mirror, "+15551234567", "Alice", source="google", person_key="google:person-1")
    mirror.commit()

    refresh_with(mirror, monkeypatch, google=[])

    current = mirror.execute(
        "SELECT is_current FROM contact_aliases WHERE source='google'"
    ).fetchone()[0]
    assert current == 0


def _raising_service(error: BaseException):
    class _Request:
        def execute(self):
            raise error

    class _Connections:
        def list(self, **kwargs):
            return _Request()

    class _People:
        def connections(self):
            return _Connections()

    class _Service:
        def people(self):
            return _People()

    return _Service()


def test_offline_transport_error_keeps_last_known_good_names(monkeypatch):
    """Transport/auth errors outside OSError must not abort the sync."""
    for error in (
        httplib2.ServerNotFoundError("offline"),
        google.auth.exceptions.RefreshError("revoked"),
        google.auth.exceptions.TransportError("offline"),
    ):
        monkeypatch.setattr(
            google_api,
            "get_people_service",
            lambda _error=error, **_kwargs: _raising_service(_error),
        )
        db._google_contacts_cache = db.ProviderSnapshot(ok=True)
        db._google_contacts_ts = 0.0

        assert db._load_google_contacts() == FAILED
