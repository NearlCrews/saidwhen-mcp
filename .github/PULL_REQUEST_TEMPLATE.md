## Summary

Describe the change and why it is needed.

## Validation

- [ ] Ruff lint and format checks pass.
- [ ] Mypy passes.
- [ ] The mocked test suite passes.
- [ ] `pip check` and `pip-audit` pass.
- [ ] Shell/plist checks pass when those files changed.

## Privacy and safety

- [ ] No real messages, contacts, phone numbers, email addresses, local paths,
      OAuth files, dotenv files, API keys, database files, or provider payloads
      are included.
- [ ] Local FTS still works without a key or network access.
- [ ] Any message-upload or external-write path remains explicit and opt-in.
- [ ] MCP fencing, structured errors, pagination, and response caps are intact.
- [ ] MCP tool, parameter, or result-field changes are reflected in the tool
      descriptions, README, and `skills/apple/saidwhen/SKILL.md`.
- [ ] Schema changes use a new forward-only, idempotent migration.
