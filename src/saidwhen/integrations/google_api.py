"""Google People + Calendar API auth and service singletons.

Uses ``InstalledAppFlow`` for first-run OAuth consent, then refreshes
service-specific tokens transparently on subsequent calls.

Files (all owner-only, 0600):
- ``$IMSG_GOOGLE_AUTH_DIR/client_secret.json`` — OAuth client config you download
  from console.cloud.google.com (Desktop app credential type).
- ``$IMSG_GOOGLE_AUTH_DIR/contacts_token.json`` — People API read-only token.
- ``$IMSG_GOOGLE_AUTH_DIR/calendar_token.json`` — Calendar event read/write token.

Older installations used one combined ``token.json``. A valid combined token
is migrated once into the two service-specific stores without printing or
otherwise exposing its contents.

``IMSG_GOOGLE_AUTH_DIR`` defaults to ``~/.config/saidwhen/``.

Usage::

    from saidwhen.integrations.google_api import get_calendar_service, get_people_service
    cal = get_calendar_service(interactive=False)
    cal.events().insert(calendarId="primary", body=event).execute()
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import stat
import sys
import threading
import urllib.parse
from pathlib import Path
from typing import Any, Literal, cast

import httplib2
from google.auth.exceptions import GoogleAuthError as GoogleLibraryAuthError
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from google_auth_httplib2 import Request as HttplibRequest
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import Resource, build
from googleapiclient.errors import HttpError

from saidwhen import config

# Each service receives only its required scope. Keep ``SCOPES`` as a
# compatibility alias for recognizing the legacy combined token.
CONTACT_SCOPES = ("https://www.googleapis.com/auth/contacts.readonly",)
CALENDAR_SCOPES = ("https://www.googleapis.com/auth/calendar.events",)
SCOPES = [*CONTACT_SCOPES, *CALENDAR_SCOPES]
GoogleService = Literal["contacts", "calendar"]
GOOGLE_HTTP_TIMEOUT_SECONDS = 30
GOOGLE_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
_GOOGLE_AUTH_URIS = frozenset(
    {
        _GOOGLE_AUTH_URI,
        "https://accounts.google.com/o/oauth2/v2/auth",
    }
)
_GOOGLE_LOOPBACK_REDIRECT_URIS = frozenset({"http://localhost", "http://localhost/"})
_GOOGLE_ALLOWED_REDIRECT_URIS = _GOOGLE_LOOPBACK_REDIRECT_URIS | {"urn:ietf:wg:oauth:2.0:oob"}
_GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"  # noqa: S105 - public endpoint


_AUTH_DIR = config.path_setting(
    "IMSG_GOOGLE_AUTH_DIR",
    os.getenv("IMSG_GOOGLE_AUTH_DIR", "").strip() or "~/.config/saidwhen",
)
_CLIENT_SECRET_PATH = _AUTH_DIR / "client_secret.json"
_CONTACTS_TOKEN_PATH = _AUTH_DIR / "contacts_token.json"
_CALENDAR_TOKEN_PATH = _AUTH_DIR / "calendar_token.json"
_LEGACY_TOKEN_PATH = _AUTH_DIR / "token.json"


class GoogleAuthError(RuntimeError):
    """Google auth cannot proceed.

    Raised when there is no client_secret, a refresh failed, or the process is
    non-interactive and holds no valid token.
    """


# Failures one authorized API call can raise besides ``HttpError``: this
# module's auth errors, google-auth refresh/transport errors raised by
# ``AuthorizedHttp`` mid-call, httplib2 errors that are not ``OSError``
# (``ServerNotFoundError`` when offline, ``RedirectLimit``), replies that are
# cut off or not HTTP (``IncompleteRead``, ``BadStatusLine``), and socket errors.
TRANSPORT_ERRORS: tuple[type[Exception], ...] = (
    GoogleAuthError,
    GoogleLibraryAuthError,
    httplib2.HttpLib2Error,
    http.client.HTTPException,
    OSError,
)
# Every failure one authorized API call's ``execute()`` can raise.
API_CALL_ERRORS: tuple[type[Exception], ...] = (HttpError, *TRANSPORT_ERRORS)


def _auth_file_exists(path: Path) -> bool:
    """Check an auth path without following a final-component symlink."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as e:
        raise GoogleAuthError(f"Unable to inspect auth file ({type(e).__name__})") from None
    return True


def _harden_auth_file(path: Path) -> None:
    """Require an owner-controlled regular auth file, then enforce mode 0600."""
    try:
        st = path.lstat()
    except OSError as e:
        raise GoogleAuthError(f"Unable to inspect auth file ({type(e).__name__})") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise GoogleAuthError("Auth file must be a regular non-symlink")
    if st.st_uid != os.getuid():
        raise GoogleAuthError("Auth file is not owned by the current user")
    try:
        config.secure_file(path)
    except RuntimeError as e:
        raise GoogleAuthError(f"Unable to secure auth file ({type(e).__name__})") from None


def _service_auth(service: GoogleService) -> tuple[tuple[str, ...], Path]:
    """Return the fixed scope and token path for a supported integration."""
    if service == "contacts":
        return CONTACT_SCOPES, _CONTACTS_TOKEN_PATH
    if service == "calendar":
        return CALENDAR_SCOPES, _CALENDAR_TOKEN_PATH
    raise ValueError("unsupported Google service")


def _save_token(creds: Credentials, token_path: Path) -> None:
    """Atomically and durably write a mode-0600 OAuth token."""
    try:
        payload = json.loads(creds.to_json())
    except (TypeError, ValueError) as e:
        raise GoogleAuthError(
            f"OAuth client returned an invalid token ({type(e).__name__})"
        ) from None
    if not isinstance(payload, dict):
        raise GoogleAuthError("OAuth client returned a non-object token")
    try:
        _validate_authorized_user_info(payload)
    except ValueError as error:
        raise GoogleAuthError(
            f"OAuth client returned unsafe token metadata ({type(error).__name__})"
        ) from None
    try:
        config.atomic_write_json(token_path, payload)
    except (OSError, RuntimeError) as e:
        raise GoogleAuthError(f"Unable to store OAuth token ({type(e).__name__})") from None


def _read_auth_json(path: Path) -> dict[str, Any]:
    """Read bounded auth JSON through a validated non-symlink descriptor."""
    try:
        payload = config.read_private_json(path)
    except config.PrivateFileError as e:
        raise GoogleAuthError(f"Unable to read auth file safely ({type(e).__name__})") from None
    except (UnicodeError, json.JSONDecodeError) as e:
        raise ValueError("invalid auth JSON") from e
    if not isinstance(payload, dict):
        raise ValueError("auth JSON root must be an object")
    return cast(dict[str, Any], payload)


def _validate_client_credentials(source: dict[str, Any]) -> None:
    """Require a bounded, NUL-free OAuth client ID and secret."""
    for field in ("client_id", "client_secret"):
        value = source.get(field)
        if not isinstance(value, str) or not value or len(value) > 4_096 or "\x00" in value:
            raise ValueError(f"OAuth {field} is invalid")


def _validate_authorized_user_info(info: dict[str, Any]) -> None:
    """Require cached refresh credentials to stay on Google's fixed origin."""
    if info.get("token_uri") != _GOOGLE_TOKEN_URI:
        raise ValueError("OAuth token endpoint is not the supported Google origin")
    if info.get("universe_domain", "googleapis.com") != "googleapis.com":
        raise ValueError("OAuth universe is not the supported Google domain")
    _validate_client_credentials(info)
    for optional_field in ("token", "refresh_token", "expiry", "quota_project_id"):
        value = info.get(optional_field)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"OAuth {optional_field} must be text")
    scopes = info.get("scopes")
    if (
        scopes is not None
        and not isinstance(scopes, str)
        and not (isinstance(scopes, list) and all(isinstance(scope, str) for scope in scopes))
    ):
        raise ValueError("OAuth scopes are invalid")


def _validate_client_config(client_config: dict[str, Any]) -> None:
    """Accept only a bounded Google Desktop-app OAuth configuration."""
    installed = client_config.get("installed")
    if not isinstance(installed, dict):
        raise ValueError("OAuth configuration is not a Desktop app")
    if installed.get("auth_uri") not in _GOOGLE_AUTH_URIS:
        raise ValueError("OAuth authorization endpoint is not the supported Google origin")
    if installed.get("token_uri") != _GOOGLE_TOKEN_URI:
        raise ValueError("OAuth token endpoint is not the supported Google origin")
    _validate_client_credentials(installed)
    redirect_uris = installed.get("redirect_uris")
    if (
        not isinstance(redirect_uris, list)
        or not redirect_uris
        or len(redirect_uris) > 10
        or not any(uri in _GOOGLE_LOOPBACK_REDIRECT_URIS for uri in redirect_uris)
        or not all(uri in _GOOGLE_ALLOWED_REDIRECT_URIS for uri in redirect_uris)
    ):
        raise ValueError("OAuth redirect URI is not a supported loopback URI")


def _load_token(path: Path, scopes: tuple[str, ...]) -> Credentials | None:
    """Load a token only when its serialized grant contains every scope."""
    try:
        info = _read_auth_json(path)
        _validate_authorized_user_info(info)
        granted = Credentials.from_authorized_user_info(info)
        if not granted.has_scopes(scopes):
            return None
        # Narrow the in-process credential metadata to this service even when
        # a legacy refresh token was originally granted both scopes.
        return Credentials.from_authorized_user_info(info, scopes)
    except (FileNotFoundError, ValueError, TypeError, AttributeError):
        return None


def _migrate_legacy_combined_token() -> bool:
    """Split a valid legacy combined token and remove the broad local file.

    OAuth refresh tokens cannot be down-scoped locally. The narrowed files
    constrain what this application requests and ensure future consent flows
    are service-specific. To revoke the legacy grant server-side, remove the
    app's access in the Google Account first, then delete the local tokens and
    authorize each service separately.
    """
    try:
        _LEGACY_TOKEN_PATH.lstat()
    except FileNotFoundError:
        return False
    except OSError as e:
        raise GoogleAuthError(
            f"Unable to inspect legacy OAuth token ({type(e).__name__})"
        ) from None

    try:
        legacy_info = _read_auth_json(_LEGACY_TOKEN_PATH)
        _validate_authorized_user_info(legacy_info)
        legacy = Credentials.from_authorized_user_info(legacy_info)
    except (FileNotFoundError, ValueError, TypeError, AttributeError):
        return False
    if not legacy.has_scopes(SCOPES):
        return False

    services: tuple[GoogleService, ...] = ("contacts", "calendar")
    for service in services:
        scopes, token_path = _service_auth(service)
        if _auth_file_exists(token_path):
            continue
        try:
            narrowed = Credentials.from_authorized_user_info(
                legacy_info,
                scopes,
            )
        except ValueError:
            return False
        _save_token(narrowed, token_path)

    # Preflight both replacements before removing the only legacy copy.
    for service in services:
        scopes, token_path = _service_auth(service)
        if not _auth_file_exists(token_path) or _load_token(token_path, scopes) is None:
            return False
    try:
        _LEGACY_TOKEN_PATH.unlink()
    except OSError as e:
        raise GoogleAuthError(
            f"Unable to finish legacy token migration ({type(e).__name__})"
        ) from None
    print(
        "Migrated the legacy combined Google token into service-specific "
        "local stores. This does not down-scope the existing server-side "
        "grant; revoke the app in your Google Account and re-authorize for "
        "strict separation.",
        file=sys.stderr,
    )
    return True


def get_credentials(
    *,
    service: GoogleService = "contacts",
    interactive: bool = True,
) -> Credentials:
    """Return valid OAuth credentials.

    On first run with no token, walks the user through a browser consent
    flow (only if ``interactive=True``). On subsequent runs, loads the
    service-specific cached token and refreshes it if expired.

    A valid cached token can be used or refreshed without the OAuth client
    file. Raises ``GoogleAuthError`` when a new consent flow is required but
    ``client_secret.json`` is absent, or when refresh fails with
    ``interactive=False``.
    """
    try:
        config.secure_dir(_AUTH_DIR)
    except (OSError, RuntimeError) as e:
        raise GoogleAuthError(
            f"Unable to secure Google auth directory ({type(e).__name__})"
        ) from None
    scopes, token_path = _service_auth(service)
    creds: Credentials | None = None
    if not _auth_file_exists(token_path):
        _migrate_legacy_combined_token()
    if _auth_file_exists(token_path):
        creds = _load_token(token_path, scopes)
        if creds is None:
            print(
                f"Warning: stale or incorrectly scoped {service} token; re-authenticating",
                file=sys.stderr,
            )

    if creds and creds.valid:
        return creds

    if creds and not creds.valid and creds.refresh_token:
        # Refresh through the same bounded, redirect-refusing transport that
        # API calls use; its constructor timeout bounds each socket operation.
        refresh_http = _BoundedHttp(timeout=GOOGLE_HTTP_TIMEOUT_SECONDS)
        try:
            creds.refresh(HttplibRequest(refresh_http))
            _save_token(creds, token_path)
            return creds
        except (GoogleLibraryAuthError, OSError) as e:
            if not interactive:
                raise GoogleAuthError(
                    f"Token refresh failed ({type(e).__name__}). "
                    "Re-run interactively to re-authenticate."
                ) from None
            # Refresh token revoked or scopes changed — fall through to re-auth.
            print(
                f"Warning: refresh failed ({type(e).__name__}); starting new consent flow",
                file=sys.stderr,
            )
        finally:
            refresh_http.close()

    if not interactive:
        raise GoogleAuthError(
            f"No valid {service} token; run an interactive command first to authorize."
        )

    secret_path = _CLIENT_SECRET_PATH
    if not _auth_file_exists(secret_path):
        raise GoogleAuthError(
            "Missing OAuth client configuration. Download a Desktop-app "
            "client_secret.json from Google Cloud Console and place it in "
            "the configured Google auth directory with mode 0600."
        )

    try:
        client_config = _read_auth_json(secret_path)
        _validate_client_config(client_config)
        flow = InstalledAppFlow.from_client_config(client_config, scopes)
    except (OSError, ValueError, KeyError, GoogleAuthError) as e:
        raise GoogleAuthError(f"Invalid OAuth client configuration ({type(e).__name__})") from None
    # ``run_local_server`` opens the user's browser, listens on a random
    # localhost port, and exchanges the auth code for a token. ``port=0``
    # picks a free port so we don't collide with an in-use one.
    try:
        creds = flow.run_local_server(port=0, timeout_seconds=300, prompt="consent")
    except Exception as e:  # noqa: BLE001  # OAuth flow raises library-specific errors; rewrapped without detail
        raise GoogleAuthError(f"OAuth consent failed ({type(e).__name__})") from None
    finally:
        session = getattr(flow, "oauth2session", None)
        close_session = getattr(session, "close", None)
        if callable(close_session):
            close_session()
    _save_token(creds, token_path)
    return creds


_people_service: Resource | None = None
_calendar_service: Resource | None = None
_service_lock = threading.Lock()


_RESPONSE_TOO_LARGE = "Google API response exceeded its byte limit"
_RESPONSE_ENCODED = "Google API returned an encoded response"


class _ResponseRefusedError(OSError):
    """A response body was refused before it was read."""


def _is_identity_encoding(value: object) -> bool:
    return str("identity" if value is None else value).strip().casefold() in {"", "identity"}


class _BoundedHTTPResponse(http.client.HTTPResponse):
    """Response whose whole-body ``read()`` stops at the Google byte limit.

    httplib2 buffers every body with one ``read()`` and inflates it before
    :meth:`_BoundedHttp.request` sees anything. Refusing here means an
    oversized or compressed body is never held in memory. The error is
    raised outside httplib2's retry loop, so the request is not sent again.

    A bounded read also returns a cut-off body as if it were complete, so a
    body shorter than its declared length is reported here.
    """

    def read(self, amt: int | None = None) -> bytes:
        if amt is not None:
            return super().read(amt)
        if not _is_identity_encoding(self.getheader("content-encoding")):
            raise _ResponseRefusedError(_RESPONSE_ENCODED)
        # ``length`` is what Content-Length still promises; None when the
        # body is chunked or runs until the connection closes.
        if self.length is not None and self.length > GOOGLE_MAX_RESPONSE_BYTES:
            raise _ResponseRefusedError(_RESPONSE_TOO_LARGE)
        content = super().read(GOOGLE_MAX_RESPONSE_BYTES + 1)
        if len(content) > GOOGLE_MAX_RESPONSE_BYTES:
            raise _ResponseRefusedError(_RESPONSE_TOO_LARGE)
        if self.length:
            raise http.client.IncompleteRead(content, self.length)
        return content


class _BoundedHTTPSConnection(httplib2.HTTPSConnectionWithTimeout):
    response_class = _BoundedHTTPResponse


class _BoundedHTTPConnection(httplib2.HTTPConnectionWithTimeout):
    response_class = _BoundedHTTPResponse


class _BoundedHttp(httplib2.Http):
    """httplib2 transport that never buffers or parses an oversized API body."""

    def request(
        self,
        uri: str,
        method: str = "GET",
        body: Any = None,
        headers: dict[str, str] | None = None,
        redirections: int = httplib2.DEFAULT_MAX_REDIRECTS,
        connection_type: Any = None,
    ) -> tuple[Any, bytes]:
        request_headers = dict(headers or {})
        request_headers["accept-encoding"] = "identity"
        # Calendar/People calls and token refreshes have fixed Google
        # endpoints. Refuse redirects so an authorization header or private
        # request body cannot be replayed to a different origin.
        redirections = 0
        if connection_type is None:
            # The connection's response class bounds the read itself; the
            # checks after the call are a second line of defence.
            scheme = urllib.parse.urlsplit(uri).scheme.casefold()
            connection_type = (
                _BoundedHTTPSConnection if scheme == "https" else _BoundedHTTPConnection
            )
        try:
            response, content = super().request(
                uri,
                method=method,
                body=body,
                headers=request_headers,
                redirections=redirections,
                connection_type=connection_type,
            )
        except (_ResponseRefusedError, http.client.HTTPException):
            # The refused or cut-off body is still pending on its connection,
            # which must not carry another request.
            for connection in self.connections.values():
                connection.close()
            raise
        if not _is_identity_encoding(response.get("content-encoding")):
            raise OSError(_RESPONSE_ENCODED)
        declared = response.get("content-length")
        if declared is not None:
            try:
                declared_size = int(declared)
            except (TypeError, ValueError):
                raise OSError("Google API returned an invalid content length") from None
            if declared_size < 0 or declared_size > GOOGLE_MAX_RESPONSE_BYTES:
                raise OSError(_RESPONSE_TOO_LARGE)
        if not isinstance(content, bytes) or len(content) > GOOGLE_MAX_RESPONSE_BYTES:
            raise OSError(_RESPONSE_TOO_LARGE)
        return response, content


def _build_service(name: str, version: str, creds: Credentials) -> Resource:
    """Build a service with bounded I/O and no automatic API-call retries.

    The underlying 30-second socket timeout applies to People reads and
    Calendar writes. Individual ``execute`` calls keep their default
    ``num_retries=0``, avoiding duplicate non-idempotent event inserts.
    """
    http = AuthorizedHttp(
        creds,
        http=_BoundedHttp(timeout=GOOGLE_HTTP_TIMEOUT_SECONDS),
    )
    return build(
        name,
        version,
        http=http,
        cache_discovery=False,
        num_retries=0,
    )


def get_people_service(*, interactive: bool = True) -> Resource:
    """Return a cached People API service object.

    Background sync callers pass ``interactive=False`` so an MCP request or
    LaunchAgent can never unexpectedly open an OAuth browser window.
    """
    global _people_service
    if _people_service is None:
        with _service_lock:
            if _people_service is None:
                creds = get_credentials(
                    service="contacts",
                    interactive=interactive,
                )
                # Avoid the deprecated on-disk discovery cache.
                _people_service = _build_service("people", "v1", creds)
    return _people_service


def get_calendar_service(*, interactive: bool = True) -> Resource:
    """Return a cached Calendar API service object."""
    global _calendar_service
    if _calendar_service is None:
        with _service_lock:
            if _calendar_service is None:
                creds = get_credentials(
                    service="calendar",
                    interactive=interactive,
                )
                _calendar_service = _build_service("calendar", "v3", creds)
    return _calendar_service


def _reset_for_tests() -> None:
    """Clear the service-handle cache.

    Tests that monkey-patch ``build`` use this so a fresh patched build runs
    per test.
    """
    close_services()


def close_services() -> None:
    """Best-effort close cached transports without masking the main result."""
    global _people_service, _calendar_service
    with _service_lock:
        services = (_people_service, _calendar_service)
        _people_service = None
        _calendar_service = None
    seen: set[int] = set()
    for service in services:
        transport = getattr(service, "_http", None)
        if transport is None or id(transport) in seen:
            continue
        seen.add(id(transport))
        close = getattr(transport, "close", None)
        if not callable(close):
            close = getattr(getattr(transport, "http", None), "close", None)
        if callable(close):
            try:
                close()
            except Exception as error:  # noqa: BLE001  # best-effort transport cleanup
                print(
                    f"Google transport cleanup failed ({type(error).__name__}).",
                    file=sys.stderr,
                )


def main(argv: list[str] | None = None) -> int:
    """Run the ``saidwhen-google`` command without ever printing private paths."""
    try:
        return _run_command(argv)
    except KeyboardInterrupt:
        print("ERROR: Google credential command interrupted.", file=sys.stderr)
        return 130
    except Exception as error:  # noqa: BLE001  # CLI boundary; message never leaks private data
        print(
            f"ERROR: {type(error).__name__}: Google credential command failed. "
            "Check the Google auth directory and its permissions.",
            file=sys.stderr,
        )
        return 1


def _run_command(argv: list[str] | None) -> int:
    """Authenticate or remove service-specific Google OAuth tokens."""
    parser = argparse.ArgumentParser(description="Manage Google OAuth credentials")
    parser.add_argument(
        "action",
        nargs="?",
        default="login",
        choices=("login", "logout"),
    )
    parser.add_argument(
        "--service",
        choices=("contacts", "calendar", "all"),
        help=("credential to manage; login defaults to contacts and logout defaults to all"),
    )
    args = parser.parse_args(argv)
    try:
        config.secure_dir(_AUTH_DIR)
    except (OSError, RuntimeError) as e:
        print(
            f"Google authentication directory is unsafe or unusable ({type(e).__name__}).",
            file=sys.stderr,
        )
        return 1
    if args.action == "login":
        selected = args.service or "contacts"
        services: tuple[GoogleService, ...] = (
            ("contacts", "calendar") if selected == "all" else (cast(GoogleService, selected),)
        )
        try:
            for service in services:
                get_credentials(service=service, interactive=True)
        except GoogleAuthError as e:
            print(f"Google authentication failed: {e}", file=sys.stderr)
            return 1
        print(f"Authenticated Google service(s): {', '.join(services)}.")
    else:
        selected = args.service or "all"
        try:
            _LEGACY_TOKEN_PATH.lstat()
            legacy_present = True
        except FileNotFoundError:
            legacy_present = False
        except OSError as e:
            print(
                f"Google logout failed ({type(e).__name__}).",
                file=sys.stderr,
            )
            return 1
        if selected != "all" and legacy_present:
            try:
                migrated = _migrate_legacy_combined_token()
            except GoogleAuthError as e:
                print(
                    f"Google logout failed ({type(e).__name__}).",
                    file=sys.stderr,
                )
                return 1
            if not migrated:
                print(
                    "Google logout failed: the legacy token cannot be "
                    "separated; use `logout --service all`.",
                    file=sys.stderr,
                )
                return 1
        paths = {
            "contacts": (_CONTACTS_TOKEN_PATH,),
            "calendar": (_CALENDAR_TOKEN_PATH,),
            "all": (
                _CONTACTS_TOKEN_PATH,
                _CALENDAR_TOKEN_PATH,
                _LEGACY_TOKEN_PATH,
            ),
        }[selected]
        existing: list[Path] = []
        # Validate every target before deleting any, so an unsafe path cannot
        # cause a partial logout.
        for token_path in paths:
            try:
                token_path.lstat()
                _harden_auth_file(token_path)
            except FileNotFoundError:
                continue
            except (GoogleAuthError, OSError) as e:
                print(
                    f"Google logout failed ({type(e).__name__}).",
                    file=sys.stderr,
                )
                return 1
            existing.append(token_path)
        for token_path in existing:
            try:
                token_path.unlink()
            except OSError as e:
                print(
                    f"Google logout failed ({type(e).__name__}).",
                    file=sys.stderr,
                )
                return 1
        if existing:
            close_services()
            print(f"Removed {len(existing)} Google token(s).")
        else:
            print("No matching Google tokens found.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
