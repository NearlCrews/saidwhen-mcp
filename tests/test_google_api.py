"""``google_api`` — auth bootstrap, refresh, service caching."""

import http.client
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
    yield google_api
    google_api._reset_for_tests()
    monkeypatch.undo()
    importlib.reload(google_api)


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
        http.client.IncompleteRead(b"", 5),
        http.client.BadStatusLine("garbled"),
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


class _ScriptedSocket:
    """A socket that records what is sent and replays one canned HTTP reply."""

    def __init__(self, reply: bytes, sent: list[bytes]) -> None:
        self._reply = reply
        self._sent = sent
        self.read_bytes = 0

    def sendall(self, data) -> None:
        self._sent.append(bytes(data))

    def makefile(self, *_args, **_kwargs):
        import io

        owner = self

        class _Counting(io.BytesIO):
            def read(self, size=-1):
                data = super().read(size)
                owner.read_bytes += len(data)
                return data

            def readinto(self, buffer):
                count = super().readinto(buffer)
                owner.read_bytes += count
                return count

        return _Counting(self._reply)

    def settimeout(self, _timeout) -> None:
        pass

    def close(self) -> None:
        pass


@pytest.fixture
def scripted_transport(monkeypatch, google_api_module):
    """A real ``_BoundedHttp`` whose connections talk to scripted sockets.

    httplib2's own request and read path runs unmodified; only the socket is
    replaced, so nothing leaves the process.
    """
    state: dict = {"sent": [], "sockets": [], "reply": b""}

    def connect(connection) -> None:
        connection.sock = _ScriptedSocket(state["reply"], state["sent"])
        state["sockets"].append(connection.sock)

    for connection_type in (
        google_api_module._BoundedHTTPConnection,
        google_api_module._BoundedHTTPSConnection,
    ):
        monkeypatch.setattr(connection_type, "connect", connect)
    monkeypatch.setattr(google_api_module, "GOOGLE_MAX_RESPONSE_BYTES", 8)
    inflated = []
    original = google_api_module.httplib2._decompressContent
    monkeypatch.setattr(
        google_api_module.httplib2,
        "_decompressContent",
        lambda response, content, *args: (
            inflated.append(len(content)) or original(response, content, *args)
        ),
    )
    state["inflated"] = inflated
    state["transport"] = google_api_module._BoundedHttp(timeout=1)
    return state


def _reply(headers: list[str], body: bytes) -> bytes:
    return ("HTTP/1.1 200 OK\r\n" + "".join(f"{h}\r\n" for h in headers) + "\r\n").encode() + body


def _chunked(body: bytes, size: int = 4) -> bytes:
    chunks = [body[i : i + size] for i in range(0, len(body), size)]
    return b"".join(b"%x\r\n%s\r\n" % (len(chunk), chunk) for chunk in chunks) + b"0\r\n\r\n"


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_declared_oversized_body_is_refused_unread(scripted_transport, scheme):
    body = b"x" * 5_000_000
    scripted_transport["reply"] = _reply([f"Content-Length: {len(body)}"], body)

    with pytest.raises(OSError, match="byte limit"):
        scripted_transport["transport"].request(f"{scheme}://www.googleapis.com/test")

    # Refused from the header alone: the body never reached httplib2's buffer.
    assert scripted_transport["inflated"] == []
    assert scripted_transport["sockets"][0].read_bytes < 100_000
    assert len(scripted_transport["sent"]) == 1
    connection = scripted_transport["transport"].connections[f"{scheme}:www.googleapis.com"]
    assert connection.sock is None


@pytest.mark.parametrize(
    "headers",
    [["Transfer-Encoding: chunked"], ["Connection: close"]],
    ids=["chunked", "until-close"],
)
def test_undeclared_oversized_body_stops_one_byte_past_the_limit(
    scripted_transport, google_api_module, headers
):
    body = b"x" * 5_000_000
    encoded = _chunked(body, size=4096) if "chunked" in headers[0] else body
    scripted_transport["reply"] = _reply(headers, encoded)
    read_sizes = []
    real_read = google_api_module.http.client.HTTPResponse.read

    def recording_read(response, amt=None):
        read_sizes.append(amt)
        return real_read(response, amt)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(google_api_module.http.client.HTTPResponse, "read", recording_read)
        with pytest.raises(OSError, match="byte limit"):
            scripted_transport["transport"].request("https://www.googleapis.com/test")

    assert read_sizes == [9]
    assert scripted_transport["inflated"] == []
    assert len(scripted_transport["sent"]) == 1


def test_compressed_body_is_refused_before_it_is_inflated(scripted_transport):
    import gzip

    bomb = gzip.compress(b"\0" * 5_000_000)
    scripted_transport["reply"] = _reply(
        [f"Content-Length: {len(bomb)}", "Content-Encoding: gzip"], bomb
    )

    with pytest.raises(OSError, match="encoded response"):
        scripted_transport["transport"].request("https://www.googleapis.com/test")

    assert scripted_transport["inflated"] == []
    assert len(scripted_transport["sent"]) == 1


@pytest.mark.parametrize("framing", ["length", "chunked"])
def test_body_at_the_limit_is_returned_and_the_connection_reused(scripted_transport, framing):
    body = b"12345678"
    scripted_transport["reply"] = (
        _reply([f"Content-Length: {len(body)}"], body)
        if framing == "length"
        else _reply(["Transfer-Encoding: chunked"], _chunked(body))
    )
    transport = scripted_transport["transport"]

    response, content = transport.request("https://www.googleapis.com/test")

    assert (response.status, content) == (200, body)
    assert b"accept-encoding: identity" in scripted_transport["sent"][0].lower()
    # The body was read to its end, so the connection stays open for reuse.
    assert transport.request("https://www.googleapis.com/test")[1] == body
    assert len(scripted_transport["sockets"]) == 1
    assert len(scripted_transport["sent"]) == 2


@pytest.mark.parametrize("sent_bytes", [0, 3], ids=["empty", "partial"])
def test_body_shorter_than_its_declared_length_is_an_error(scripted_transport, sent_bytes):
    """httplib2 would otherwise hand the cut body back as a complete answer."""
    scripted_transport["reply"] = _reply(["Content-Length: 8"], b"12345678"[:sent_bytes])
    transport = scripted_transport["transport"]

    with pytest.raises(http.client.IncompleteRead):
        transport.request("https://www.googleapis.com/test")

    assert len(scripted_transport["sent"]) == 1
    # The broken connection is dropped, so the next call starts on a new one.
    scripted_transport["reply"] = _reply(["Content-Length: 8"], b"12345678")
    assert transport.request("https://www.googleapis.com/test")[1] == b"12345678"
    assert len(scripted_transport["sockets"]) == 2
    assert len(scripted_transport["sent"]) == 2


_CUT_REPLIES = {
    "declared-length": _reply(["Content-Length: 40"], b'{"connections": ['),
    "chunked": _reply(["Transfer-Encoding: chunked"], b"28\r\n" + b'{"connections": ['),
    "status-line": b"garbled\r\n\r\n",
}


@pytest.mark.parametrize("reply", _CUT_REPLIES.values(), ids=_CUT_REPLIES.keys())
def test_cut_or_garbled_reply_fails_only_the_google_contact_refresh(
    scripted_transport, google_api_module, monkeypatch, capsys, reply
):
    """A sync must keep Apple names and build chunks when Google's answer breaks."""
    from google.oauth2.credentials import Credentials

    from saidwhen.store import db

    monkeypatch.setattr(google_api_module, "GOOGLE_MAX_RESPONSE_BYTES", 1024)
    service = google_api_module._build_service("people", "v1", Credentials("synthetic"))
    monkeypatch.setattr(google_api_module, "get_people_service", lambda **_: service)
    scripted_transport["reply"] = reply

    snapshot = db._load_google_contacts()

    assert snapshot.ok is False
    warning = capsys.readouterr().err
    assert "Google People API failed" in warning
    assert "connections" not in warning


@pytest.mark.parametrize("reply", _CUT_REPLIES.values(), ids=_CUT_REPLIES.keys())
def test_cut_or_garbled_calendar_reply_keeps_the_documented_outcomes(
    scripted_transport, google_api_module, monkeypatch, capsys, reply
):
    from google.oauth2.credentials import Credentials

    from saidwhen import config
    from saidwhen.actions import scanner

    monkeypatch.setattr(google_api_module, "GOOGLE_MAX_RESPONSE_BYTES", 1024)
    service = google_api_module._build_service("calendar", "v3", Credentials("synthetic"))
    monkeypatch.setattr(google_api_module, "get_calendar_service", lambda **_: service)
    monkeypatch.setattr(config, "CALENDAR_ID", "primary")
    scripted_transport["reply"] = reply

    assert scanner.backfill_event("event-id", dry_run=True) == 2
    assert scanner._patch_event_description("event-id", "updated") is False
    assert "connections" not in capsys.readouterr().err


def test_caller_supplied_connection_type_is_kept(monkeypatch, google_api_module):
    captured = {}

    def fake_request(*_args, **kwargs):
        captured.update(kwargs)
        return {"content-encoding": "identity"}, b"{}"

    monkeypatch.setattr(google_api_module.httplib2.Http, "request", fake_request)
    transport = google_api_module._BoundedHttp(timeout=1)

    transport.request("https://www.googleapis.com/test")
    assert captured["connection_type"] is google_api_module._BoundedHTTPSConnection
    transport.request("http://localhost/test")
    assert captured["connection_type"] is google_api_module._BoundedHTTPConnection
    transport.request("https://www.googleapis.com/test", connection_type=dict)
    assert captured["connection_type"] is dict


@pytest.mark.parametrize("action", ["login", "logout"])
def test_unusable_auth_directory_is_reported_without_its_path(
    google_api_module, tmp_path, monkeypatch, capsys, action
):
    not_a_directory = tmp_path / "local-account-name"
    not_a_directory.write_text("", encoding="utf-8")
    monkeypatch.setattr(google_api_module, "_AUTH_DIR", not_a_directory)

    assert google_api_module.main([action]) == 1

    captured = capsys.readouterr()
    assert "FileExistsError" in captured.err
    assert "local-account-name" not in captured.out + captured.err


def test_unusable_auth_directory_is_an_auth_error_for_callers(
    google_api_module, tmp_path, monkeypatch
):
    not_a_directory = tmp_path / "local-account-name"
    not_a_directory.write_text("", encoding="utf-8")
    monkeypatch.setattr(google_api_module, "_AUTH_DIR", not_a_directory)

    with pytest.raises(google_api_module.GoogleAuthError, match="FileExistsError") as caught:
        google_api_module.get_credentials(interactive=False)
    assert "local-account-name" not in str(caught.value)


@pytest.mark.parametrize(
    ("error", "status", "message"),
    [
        (LookupError("private detail"), 1, "LookupError"),
        (KeyboardInterrupt(), 130, "interrupted"),
    ],
    ids=["unexpected", "interrupt"],
)
def test_command_boundary_hides_details(
    google_api_module, monkeypatch, capsys, error, status, message
):
    def fail(**_kwargs):
        raise error

    monkeypatch.setattr(google_api_module, "get_credentials", fail)

    assert google_api_module.main(["login"]) == status

    stderr = capsys.readouterr().err
    assert message in stderr
    assert "private detail" not in stderr
