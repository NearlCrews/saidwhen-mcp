# Security policy

## Supported versions

Security fixes are applied to the latest release and the current `main`
branch. Older revisions may receive no patch.

## Reporting a vulnerability

Use GitHub's private vulnerability reporting for this repository:

<https://github.com/NearlCrews/saidwhen-mcp/security/advisories/new>

Do not open a public issue for a suspected vulnerability. Do not attach real
Messages databases, mirror databases, message/contact content, dotenv files,
OAuth files, API keys, private local paths, or raw logs. Reproduce with a
minimal synthetic fixture and describe the affected version, impact, and safe
steps needed to trigger it.

You should receive an initial acknowledgement within seven days. A disclosure
timeline will be coordinated after impact and remediation are understood.

## Deployment scope

This service is designed for local stdio use by one trusted macOS user. It has
no network authentication and must not be exposed as a network service. Local
FTS works without an API key; all archive upload and external-write paths must
remain explicitly enabled.
