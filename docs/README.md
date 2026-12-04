# Telegram Control documentation

Start with the path that matches what you are trying to do.

## Getting started

- [Install on a local Mac](getting-started/local-mac.md)
- [Set up a Telegram project group](getting-started/telegram-group.md)
- [Telegram voice and photos for remote Herdr sessions](getting-started/linux-herdr.md)

## User guides

- [Choose providers and optional capabilities](guides/providers-and-capabilities.md)
- [Run a Mac-only bot for Mac Herdr sessions](guides/mac-bot.md)
- [Customize prompts, defaults, and status presentation](guides/customization.md)
- [Set a Linux host's time zone: local for people, UTC for machines](guides/host-timezone.md)
- [Move the Telegram hub to another host in one cutover](guides/hub-cutover.md)
- [Alert only the owner from an unattended job](guides/owner-alerts.md)

## Reference

- [Configuration reference](reference/configuration.md)
- [Security and permission model](reference/security.md)
- [Telegram message formatting and style](TELEGRAM_MESSAGE_STYLE.md)
- [`/help` inside Telegram](../telegram_help.py), the source for the live
  command guide

## Maintainers and contributors

- [Contributing](../CONTRIBUTING.md)
- [Governance and behavioral-change policy](../GOVERNANCE.md)
- [GitHub maintainer setup](contributing/maintainer-setup.md)
- [Repository architecture](contributing/architecture.md)
- [Implementation notes](IMPLEMENTATION_NOTES.md), including exact invariants,
  failure behavior, migrations, and verification history
- [Original build plan](BUILD_PLAN.md)

## Screenshots

The [`assets/screenshots/`](assets/screenshots/) directory is reserved for
versioned setup and usage screenshots. Its README records the required shots
and the privacy checks that must happen before adding them.
