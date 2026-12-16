## What changed

<!-- Describe the user-visible and implementation changes. -->

## Why

<!-- Link the issue or explain the concrete need. -->

## Compatibility and risk

<!-- Include persisted-state, mixed-version, security, permission, and default-behavior effects. -->

## Verification

<!-- List exact automated and manual checks. -->

- [ ] Tests for what changed pass: `gate run '/usr/bin/python3 -m unittest tests.test_app_config -v'` (example; `gate run --wait` if refused)
- [ ] Changes named under Verification in `CONTRIBUTING.md`: full `tests/` suite passes on Linux (CI runs macOS only).
- [ ] `git diff --check`
- [ ] User-facing Telegram changes update `telegram_help.py`.
- [ ] Setup/configuration/architecture changes update the focused docs.
- [ ] Exact behavior and verification are recorded in `docs/IMPLEMENTATION_NOTES.md`.
- [ ] No secrets, private Telegram data, personal paths, logs, attachments, or databases are included.
