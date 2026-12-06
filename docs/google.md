# Google Contacts and Calendar

Both are optional. Background sync can resolve contact names from Google
Contacts, and the [action scanner](actions.md) can create Google Calendar
events. Each needs a one-time OAuth setup; enable only the service you use.

1. **One-time setup** in the
   [Google Cloud Console](https://console.cloud.google.com/):
   - Create a project (or pick an existing one).
   - **APIs & Services → Library**: enable **People API** for contact
     refresh, **Google Calendar API** for calendar actions, or both.
   - **Google Auth Platform → Audience**: choose External and add yourself as
     a test user while configuring the app. External apps left in **Testing**
     issue refresh tokens that expire after seven days for these non-basic
     scopes. For durable personal use, publish the app **In production**;
     personal apps with fewer than 100 users can remain unverified, although
     Google displays an unverified-app warning. See
     [Google's refresh-token expiration documentation][google-token-expiry].
   - **Credentials → Create Credentials → OAuth client ID → Desktop app**.
     Download the JSON.
2. **Install the credential locally.** The default directory is
   `~/.config/saidwhen`; set `IMSG_GOOGLE_AUTH_DIR=/path/to/dir` to use
   another one, for example to keep different Google accounts apart.

   ```bash
   mkdir -p ~/.config/saidwhen
   chmod 700 ~/.config/saidwhen
   mv ~/Downloads/YOUR_DOWNLOADED_CLIENT_SECRET.json \
     ~/.config/saidwhen/client_secret.json
   chmod 600 ~/.config/saidwhen/client_secret.json
   ```

3. **First-run authorization.** Each service opens its own least-privilege
   browser consent:

   ```bash
   .venv/bin/saidwhen-google login --service contacts
   .venv/bin/saidwhen-google login --service calendar
   # Or authorize both, one after the other:
   .venv/bin/saidwhen-google login --service all
   ```

   The tokens are stored separately in that directory as
   `contacts_token.json` and `calendar_token.json` (both 0600). Background
   runs use only an existing token for their service and never open a
   browser.

Calendar also needs `IMSG_CALENDAR_ID` in `.env`; see
[Turning it on](actions.md#turning-it-on).

## Managing tokens

- **Refresh.** A cached token normally refreshes without the client JSON. A
  new consent or a reauthorization needs it.
- **Remove.** `.venv/bin/saidwhen-google logout --service contacts` (or
  `calendar`, or `all`) deletes the local token. It does not revoke the
  app's grant at Google; for that, remove the app under your Google
  Account's third-party connections.
- **Older installs.** A combined `token.json` is migrated into the two
  stores and the old file is removed. That keeps unattended runs working but
  cannot narrow the scopes of the existing refresh token at Google. For a
  strict least-privilege migration, remove the app under your Google
  Account's third-party connections, run `logout --service all`, then
  authorize each service you need.

[google-token-expiry]: https://developers.google.com/identity/protocols/oauth2#expiration
