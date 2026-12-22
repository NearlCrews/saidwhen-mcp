# Host setup: a dedicated Mac

SaidWhen is meant to run unattended on an always-on Mac that is
signed in to Messages, typically a dedicated Mac mini. It works on any Mac,
but the archive is only as complete as the time that Mac spends awake and
logged in:

- Messages history reaches the archive only while this Mac's Messages account
  is signed in and the Mac is running.
- The scheduled sync is a per-user LaunchAgent. It runs only while that user
  is logged in, never at the login window.
- The MCP server speaks stdio, so your MCP host launches it on this Mac.

A laptop that sleeps in a bag works for occasional manual syncs, not as an
archive you can rely on.

This guide covers what to configure on the Mac itself. Nothing here needs
Recovery mode: leave System Integrity Protection on, and never change
permissions on Apple's Messages database.

## 1. Account and Messages

1. Use a macOS user account that stays logged in on this Mac. Everything
   below is per user: the LaunchAgents, the privacy approvals, and the
   archive.
2. Sign in to Messages with the Apple Account whose history you want.
3. In Messages → Settings → iMessage, turn on **Enable Messages in iCloud** so
   conversations from your other devices reach this Mac.
4. In Messages → Settings → General, set **Keep messages** to **Forever**.
   The mirror keeps what it has already copied, but it cannot copy what
   Messages deleted before a sync saw it.
5. Open Messages once and let it finish downloading history before the first
   `saidwhen-sync` run.

## 2. Install

Follow [Install](../README.md#install): clone, run `./setup.sh`, then
`.venv/bin/saidwhen-sync`. `setup.sh` creates the virtual environment, the
`saidwhen-*` commands in `.venv/bin`, the private data directory, and `.env`.

## 3. Privacy permissions

macOS asks for each of these in a dialog on the Mac's own screen. Approve
them at the Mac or over Screen Sharing; they cannot be approved over SSH.

| Permission | Needed for | How to grant |
| --- | --- | --- |
| Full Disk Access for your terminal app | Running `setup.sh` and `saidwhen-sync` by hand | System Settings → Privacy & Security → Full Disk Access, enable the terminal, then quit and reopen it |
| Full Disk Access for the project's Python | The scheduled sync | See below |
| Contacts | Contact names from Apple Contacts | Run `.venv/bin/saidwhen-sync --refresh-names` once interactively and approve the prompt |
| Automation (Contacts) | The AppleScript contact fallback, when used | Approved in the same interactive run |
| Automation (Reminders) | Action scanner reminders only | Approve the prompt macOS shows when the first reminder is written; the scheduled scan gets its own prompt |

Google Contacts and Calendar use browser sign-in (`saidwhen-google login`),
not a macOS permission.

### Full Disk Access for the scheduled sync

A LaunchAgent does not inherit your terminal's access. After
`./setup.sh --install-scheduler`:

1. Print the real interpreter path:

   ```bash
   .venv/bin/python -c 'import os, sys; print(os.path.realpath(sys.executable))'
   ```

2. Open System Settings → Privacy & Security → Full Disk Access, click **+**,
   press Command-Shift-G, paste that path, and add it. Make sure its switch
   is on.
3. Rerun `./setup.sh --install-scheduler` to restart the agent. It waits up
   to about 15 seconds for a running sync to stop, and exits with an error if
   macOS still does not load the agent. Then read the log:

   ```bash
   tail -n 50 ~/Library/Logs/saidwhen/saidwhen-sync.log
   ```

A line ending `Sync complete.` is the proof. Which program macOS holds
responsible for a background job has varied between releases, so trust the
log rather than the settings pane. Upgrading Python (for example with
`brew upgrade`) can change the interpreter path; repeat these steps if the
log starts reporting a protected-database error.

## 4. Keep it awake and bring it back after a power cut

In System Settings → Energy, turn on **Prevent automatic sleeping when the
display is off**, **Start up automatically after a power failure**, and
**Wake for network access**. The same from a terminal:

```bash
sudo pmset -a sleep 0 disksleep 0
sudo pmset -a autorestart 1
sudo pmset -a womp 1
pmset -g          # confirm
```

## 5. Restarts, FileVault, and automatic login

After any restart nothing runs until the user logs in. Decide in advance how
that login happens:

- **FileVault on (recommended).** The archive is your private message
  history, and FileVault is what protects it if the Mac is stolen. The cost:
  after a restart or power cut the disk stays locked until someone types the
  password at the Mac. For a restart you plan, `sudo fdesetup authrestart`
  restarts and unlocks once without the prompt. Check the state with
  `fdesetup status`.
- **FileVault off with automatic login.** System Settings → Users & Groups →
  **Automatically log in as** gives a fully unattended recovery, but anyone
  who takes the Mac can read the disk. macOS normally does not offer
  automatic login while FileVault is on.

Automatic macOS updates restart the Mac. Either turn off automatic
installation in System Settings → General → Software Update and update by
hand, or expect to log in after each update.

After a restart, confirm the jobs came back:

```bash
./setup.sh --scheduler-status
tail -n 20 ~/Library/Logs/saidwhen/saidwhen-sync.log
```

## 6. File permissions

The project sets these itself:

| Path | Mode | Set by |
| --- | --- | --- |
| `.env` | 0600 | `setup.sh` |
| `IMSG_DATA_DIR` (default `~/Library/Application Support/saidwhen`) | 0700, files 0600 | `setup.sh` and every run |
| `IMSG_LOG_DIR` (default `~/Library/Logs/saidwhen`) | 0700, logs 0600 | `--install-scheduler` and each scheduled run |
| `~/Library/LaunchAgents/local.saidwhen-*.plist` | 0600 | `--install-scheduler` |
| Google tokens in `~/.config/saidwhen` | 0600 | `saidwhen-google login` |

A run tightens a data, log, or token path that has looser modes, and refuses
to use one that is a symlink or belongs to another user.

`.env` is different: a command never changes it and never stops because of
it. A `.env` that is a symlink, belongs to another user, or is readable by
others is ignored as a whole with a warning, and the built-in defaults apply.
Those include the default `IMSG_DATA_DIR`, so a command can then use, or
start, a different archive than the one you configured.

Two things are yours to do:

- If you create or replace `.env` by hand, run `chmod 600 .env`.
- When you install the Google OAuth client file, run the `chmod 700` and
  `chmod 600` commands shown in
  [Google Contacts and Calendar](google.md).

Do not `chmod` or copy `~/Library/Messages/chat.db`; the project only ever
opens it read-only.

## 7. Remote administration

A headless Mac needs a way in. In System Settings → General → Sharing, turn
on **Screen Sharing** (needed for the privacy prompts above) and, if you
want a shell, **Remote Login**. Keep both on your own network or a VPN.
The MCP server itself is stdio only: never expose it on a network port.

## Checklist

- [ ] Dedicated user stays logged in; Messages signed in with Messages in
      iCloud on and **Keep messages: Forever**
- [ ] `./setup.sh` and a first interactive `saidwhen-sync` succeed
- [ ] Full Disk Access granted to the terminal app and to the project's
      Python
- [ ] Contacts (and Reminders, if used) prompts approved interactively
- [ ] `./setup.sh --install-scheduler`, then `Sync complete.` appears in the
      log from a scheduled run
- [ ] Sleep disabled; restart after power failure on
- [ ] FileVault and restart plan decided
- [ ] Screen Sharing reachable only from your own network
