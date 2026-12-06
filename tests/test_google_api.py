"""``google_api`` — auth bootstrap, refresh, service caching."""

import importlib
import json
import stat
from pathlib import Path

import pytest


@pytest.fixture
def google_api_module(tmp_path, monkeypatch):
    """Reload google_api with a fresh GOOGLE_AUTH_DIR pointing at tmp_path.

    Module-level path constants are evaluated at import, so we must reload
    after setting the env var.
    """
    monkeypatch.setenv("IMSG_GOOGLE_AUTH_DIR", str(tmp_path))
    from saidwhen.integrations import google_api

    importlib.reload(google_api)
    google_api._reset_for_tests()
    return google_api


def _write_client_secret(dirpath: Path) -> Path:
    p = dirpath / "client_secret.json"
    p.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "x.apps.googleusercontent.com",
                    "client_secret": "test-fixture",  # pragma: allowlist secret
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "redirect_uris": ["http://localhost"],
                }
            }
        )
    )
    return p


def _write_token(
    dirpath: Path,
    *,
    expired: bool = False,
    filename: str = "token.json",
    scopes: list[str] | None = None,
) -> Path:
    """A minimal authorized-user token file. ``expired`` flips ``expiry`` to
    the past so the credentials object reports as not-valid."""
    expiry = "2000-01-01T00:00:00Z" if expired else "2999-01-01T00:00:00Z"
    p = dirpath / filename
    p.write_text(
        json.dumps(
            {
                "token": "access",
                "refresh_token": "refresh",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": "x.apps.googleusercontent.com",
                "client_secret": "test-fixture",  # pragma: allowlist secret
                "scopes": scopes
                or [
                    "https://www.googleapis.com/auth/contacts.readonly",
                    "https://www.googleapis.com/auth/calendar.events",
                ],
                "expiry": expiry,
            }
        )
    )
    return p


def test_no_token_non_interactive_raises(google_api_module, tmp_path):
    """No token + non-interactive → surface a clear error rather than hang."""
    with pytest.raises(google_api_module.GoogleAuthError, match="No valid contacts token"):
        google_api_module.get_credentials(interactive=False)


def test_no_client_secret_interactive_raises(google_api_module, tmp_path, monkeypatch):
    """Interactive bootstrap with no client_secret.json → clean error."""

    # Block the consent flow so a misconfigured test can't pop a browser.
    def fake_flow(*args, **kwargs):
        raise AssertionError("InstalledAppFlow should not be called")

    monkeypatch.setattr(
        "saidwhen.integrations.google_api.InstalledAppFlow.from_client_config",
        fake_flow,
    )
    with pytest.raises(google_api_module.GoogleAuthError, match="Missing OAuth client"):
        google_api_module.get_credentials(interactive=True)


def test_existing_valid_token_loaded(google_api_module, tmp_path):
    _write_client_secret(tmp_path)
    _write_token(tmp_path, expired=False)
    creds = google_api_module.get_credentials(interactive=False)
    assert creds.token == "access"
    assert creds.refresh_token == "refresh"


def test_token_with_non_google_refresh_origin_is_rejected(google_api_module, tmp_path):
    token_path = _write_token(tmp_path, expired=False, filename="contacts_token.json")
    payload = json.loads(token_path.read_text())
    payload["token_uri"] = "https://untrusted.invalid/token"
    token_path.write_text(json.dumps(payload))

    with pytest.raises(google_api_module.GoogleAuthError, match="No valid contacts token"):
        google_api_module.get_credentials(interactive=False)


def test_token_with_non_google_universe_is_rejected(google_api_module, tmp_path):
    token_path = _write_token(tmp_path, expired=False, filename="contacts_token.json")
    payload = json.loads(token_path.read_text())
    payload["universe_domain"] = "untrusted.invalid"
    token_path.write_text(json.dumps(payload))

    with pytest.raises(google_api_module.GoogleAuthError, match="No valid contacts token"):
        google_api_module.get_credentials(interactive=False)


def test_expired_token_non_interactive_raises(google_api_module, tmp_path, monkeypatch):
    """Expired token with no network = refresh fails = surfaced clearly."""
    _write_client_secret(tmp_path)
    _write_token(tmp_path, expired=True)

    from google.auth.exceptions import RefreshError

    def fail_refresh(self, request):
        raise RefreshError("simulated network failure")

    monkeypatch.setattr(
        "google.oauth2.credentials.Credentials.refresh",
        fail_refresh,
    )
    with pytest.raises(google_api_module.GoogleAuthError, match="Token refresh failed"):
        google_api_module.get_credentials(interactive=False)


def test_service_handle_is_cached(google_api_module, tmp_path, monkeypatch):
    _write_client_secret(tmp_path)
    _write_token(tmp_path, expired=False)
    builds: list = []

    def fake_build(name, version, **kwargs):
        builds.append(name)
        return object()

    monkeypatch.setattr("saidwhen.integrations.google_api.build", fake_build)

    a = google_api_module.get_calendar_service()
    b = google_api_module.get_calendar_service()
    assert a is b
    assert builds == ["calendar"]


def test_service_transport_has_bounded_timeout(google_api_module, tmp_path, monkeypatch):
    _write_token(tmp_path, expired=False)
    captured = {}

    def fake_build(name, version, **kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr("saidwhen.integrations.google_api.build", fake_build)
    google_api_module.get_people_service(interactive=False)
    authorized_http = captured["http"]
    assert authorized_http.http.timeout == google_api_module.GOOGLE_HTTP_TIMEOUT_SECONDS
    assert captured["num_retries"] == 0


def test_google_transport_rejects_oversized_body_before_json(monkeypatch, google_api_module):
    monkeypatch.setattr(google_api_module, "GOOGLE_MAX_RESPONSE_BYTES", 8)
    monkeypatch.setattr(
        google_api_module.httplib2.Http,
        "request",
        lambda *_args, **_kwargs: ({"content-encoding": "identity"}, b"123456789"),
    )
    transport = google_api_module._BoundedHttp(timeout=1)

    with pytest.raises(OSError, match="byte limit"):
        transport.request("https://www.googleapis.com/test")


def test_google_transport_refuses_redirects(monkeypatch, google_api_module):
    captured = {}

    def fake_request(*_args, **kwargs):
        captured.update(kwargs)
        return {"content-encoding": "identity"}, b"{}"

    monkeypatch.setattr(google_api_module.httplib2.Http, "request", fake_request)
    transport = google_api_module._BoundedHttp(timeout=1)

    transport.request("https://www.googleapis.com/test", redirections=5)

    assert captured["redirections"] == 0


def test_close_services_closes_cached_transport(google_api_module):
    closed = []

    class Transport:
        def close(self):
            closed.append(True)

    google_api_module._people_service = type("Service", (), {"_http": Transport()})()

    google_api_module.close_services()

    assert closed == [True]
    assert google_api_module._people_service is None


def test_close_services_sanitizes_cleanup_failure(google_api_module, capsys):
    class Transport:
        def close(self):
            raise RuntimeError("private transport detail")

    google_api_module._people_service = type("Service", (), {"_http": Transport()})()

    google_api_module.close_services()

    stderr = capsys.readouterr().err
    assert "RuntimeError" in stderr
    assert "private transport detail" not in stderr
    assert google_api_module._people_service is None


def test_saved_token_is_atomic_and_owner_only(google_api_module, tmp_path, monkeypatch):
    class FakeCredentials:
        def to_json(self):
            return json.dumps(
                {
                    "token": "synthetic",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "client_id": "client",
                    "client_secret": "test-fixture",  # pragma: allowlist secret
                }
            )

    google_api_module._save_token(
        FakeCredentials(),
        google_api_module._CONTACTS_TOKEN_PATH,
    )
    token = tmp_path / "contacts_token.json"
    assert json.loads(token.read_text())["token"] == "synthetic"
    assert stat.S_IMODE(token.stat().st_mode) == 0o600
    assert not list(tmp_path.glob(".contacts_token.json.*.tmp"))


def test_interactive_oauth_wait_is_bounded(google_api_module, tmp_path, monkeypatch):
    _write_client_secret(tmp_path)
    captured = {}

    class FakeCredentials:
        valid = True

        def to_json(self):
            return json.dumps(
                {
                    "token": "synthetic",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "client_id": "client",
                    "client_secret": "test-fixture",  # pragma: allowlist secret
                }
            )

    class FakeFlow:
        def run_local_server(self, **kwargs):
            captured.update(kwargs)
            return FakeCredentials()

    monkeypatch.setattr(
        google_api_module.InstalledAppFlow,
        "from_client_config",
        lambda *_args, **_kwargs: FakeFlow(),
    )

    google_api_module.get_credentials(interactive=True)

    assert captured["port"] == 0
    assert captured["timeout_seconds"] == 300


def test_interactive_oauth_rejects_non_google_endpoints(
    google_api_module,
    tmp_path,
    monkeypatch,
):
    path = _write_client_secret(tmp_path)
    payload = json.loads(path.read_text())
    payload["installed"]["token_uri"] = "https://untrusted.invalid/token"
    path.write_text(json.dumps(payload))
    monkeypatch.setattr(
        google_api_module.InstalledAppFlow,
        "from_client_config",
        lambda *_args, **_kwargs: pytest.fail("unsafe OAuth config reached the flow"),
    )

    with pytest.raises(google_api_module.GoogleAuthError, match="Invalid OAuth client"):
        google_api_module.get_credentials(interactive=True)


def test_interactive_oauth_failure_is_sanitized(google_api_module, tmp_path, monkeypatch):
    _write_client_secret(tmp_path)

    class FakeFlow:
        def run_local_server(self, **_kwargs):
            raise OSError("/private/provider/detail")

    monkeypatch.setattr(
        google_api_module.InstalledAppFlow,
        "from_client_config",
        lambda *_args, **_kwargs: FakeFlow(),
    )

    with pytest.raises(
        google_api_module.GoogleAuthError,
        match=r"OAuth consent failed \(OSError\)",
    ) as caught:
        google_api_module.get_credentials(interactive=True)
    assert "/private/provider/detail" not in str(caught.value)


def test_logout_refuses_symlinked_token(google_api_module, tmp_path, capsys):
    target = tmp_path / "unrelated.json"
    target.write_text('{"keep":true}', encoding="utf-8")
    (tmp_path / "token.json").symlink_to(target)

    assert google_api_module.main(["logout"]) == 1
    assert target.exists()
    assert "Google logout failed" in capsys.readouterr().err


def test_legacy_combined_token_is_split_and_removed(google_api_module, tmp_path, capsys):
    legacy = _write_token(tmp_path)

    contacts_creds = google_api_module.get_credentials(
        service="contacts",
        interactive=False,
    )
    calendar_creds = google_api_module.get_credentials(
        service="calendar",
        interactive=False,
    )

    assert contacts_creds.has_scopes(google_api_module.CONTACT_SCOPES)
    assert not contacts_creds.has_scopes(google_api_module.CALENDAR_SCOPES)
    assert calendar_creds.has_scopes(google_api_module.CALENDAR_SCOPES)
    assert not calendar_creds.has_scopes(google_api_module.CONTACT_SCOPES)
    assert not legacy.exists()
    assert (tmp_path / "contacts_token.json").exists()
    assert (tmp_path / "calendar_token.json").exists()
    assert "does not down-scope" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("service", "expected_scope", "expected_filename"),
    [
        (
            "contacts",
            "https://www.googleapis.com/auth/contacts.readonly",
            "contacts_token.json",
        ),
        (
            "calendar",
            "https://www.googleapis.com/auth/calendar.events",
            "calendar_token.json",
        ),
    ],
)
def test_new_consent_is_service_specific(
    google_api_module,
    tmp_path,
    monkeypatch,
    service,
    expected_scope,
    expected_filename,
):
    _write_client_secret(tmp_path)
    captured = {}

    class FakeCredentials:
        valid = True

        def to_json(self):
            return json.dumps(
                {
                    "token": "synthetic",
                    "refresh_token": "refresh",
                    "client_id": "client",
                    "client_secret": "test-fixture",  # pragma: allowlist secret
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "scopes": [expected_scope],
                }
            )

    class FakeFlow:
        def run_local_server(self, **_kwargs):
            return FakeCredentials()

    def fake_flow(client_config, scopes):
        assert client_config["installed"]["client_id"] == "x.apps.googleusercontent.com"
        captured["scopes"] = tuple(scopes)
        return FakeFlow()

    monkeypatch.setattr(
        google_api_module.InstalledAppFlow,
        "from_client_config",
        fake_flow,
    )

    google_api_module.get_credentials(service=service, interactive=True)

    assert captured["scopes"] == (expected_scope,)
    assert (tmp_path / expected_filename).exists()
    other = (
        "calendar_token.json"
        if expected_filename == "contacts_token.json"
        else "contacts_token.json"
    )
    assert not (tmp_path / other).exists()


def test_service_specific_logout_preserves_other_token(google_api_module, tmp_path):
    _write_token(
        tmp_path,
        filename="contacts_token.json",
        scopes=list(google_api_module.CONTACT_SCOPES),
    )
    calendar = _write_token(
        tmp_path,
        filename="calendar_token.json",
        scopes=list(google_api_module.CALENDAR_SCOPES),
    )

    assert google_api_module.main(["logout", "--service", "contacts"]) == 0

    assert not (tmp_path / "contacts_token.json").exists()
    assert calendar.exists()


def test_service_specific_logout_safely_splits_legacy_token(google_api_module, tmp_path):
    legacy = _write_token(tmp_path)

    assert google_api_module.main(["logout", "--service", "contacts"]) == 0

    assert not legacy.exists()
    assert not (tmp_path / "contacts_token.json").exists()
    assert (tmp_path / "calendar_token.json").exists()


def test_token_refresh_uses_bounded_no_redirect_transport(google_api_module, tmp_path, monkeypatch):
    """Explicit refreshes share the API calls' bounded httplib2 transport.

    The ``requests`` adapter follows redirects, has no response-size ceiling,
    and is not a declared dependency.
    """
    import google_auth_httplib2
    from google.auth.exceptions import RefreshError

    _write_token(tmp_path, expired=True)
    seen = {}

    def capture_refresh(self, request):
        seen["request"] = request
        raise RefreshError("stop after capture")

    monkeypatch.setattr(
        "google.oauth2.credentials.Credentials.refresh",
        capture_refresh,
    )
    with pytest.raises(google_api_module.GoogleAuthError, match="Token refresh failed"):
        google_api_module.get_credentials(interactive=False)

    request = seen["request"]
    assert isinstance(request, google_auth_httplib2.Request)
    assert isinstance(request.http, google_api_module._BoundedHttp)
    assert request.http.timeout == google_api_module.GOOGLE_HTTP_TIMEOUT_SECONDS


def test_google_transport_errors_cover_offline_and_refresh_failures(google_api_module):
    """Callers can catch every per-call transport/auth failure in one tuple."""
    import httplib2
    from google.auth.exceptions import RefreshError, TransportError

    for error in (
        httplib2.ServerNotFoundError("offline"),
        httplib2.RedirectLimit("redirect", {}, b""),
        RefreshError("revoked"),
        TransportError("reset"),
        TimeoutError("slow"),
        google_api_module.GoogleAuthError("no token"),
    ):
        assert isinstance(error, google_api_module.TRANSPORT_ERRORS)


def test_transport_refresh_error_is_wrapped(google_api_module, tmp_path, monkeypatch):
    _write_token(tmp_path, expired=True)

    from google.auth.exceptions import TransportError

    def fail_refresh(self, request):
        raise TransportError("offline")

    monkeypatch.setattr(
        "google.oauth2.credentials.Credentials.refresh",
        fail_refresh,
    )
    with pytest.raises(google_api_module.GoogleAuthError, match="Token refresh failed"):
        google_api_module.get_credentials(interactive=False)


def test_refresh_os_error_is_sanitized(google_api_module, tmp_path, monkeypatch):
    _write_token(tmp_path, expired=True)

    def fail_refresh(self, request):
        raise TimeoutError("/private/network/detail")

    monkeypatch.setattr(
        "google.oauth2.credentials.Credentials.refresh",
        fail_refresh,
    )

    with pytest.raises(
        google_api_module.GoogleAuthError,
        match=r"Token refresh failed \(TimeoutError\)",
    ) as caught:
        google_api_module.get_credentials(interactive=False)
    assert "/private/network/detail" not in str(caught.value)
