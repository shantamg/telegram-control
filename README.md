# Telegram Control

Run Claude Code or Codex on your Mac from Telegram.

Telegram Control gives each project its own private Telegram group and each
conversation its own topic. Send text, files, photos, or optional voice notes;
the controller durably queues the work, runs the selected coding agent in the
bound local folder, streams progress, and sends the final answer back to
Telegram.

The default experience is deliberately direct:

```text
private project group
└── Telegram topic ──▶ one Claude or Codex session in one local workspace
```

There is no required central routing agent. After a group is bound to a folder,
create a topic and start talking. An older conversational Control layer remains
available as an opt-in feature for people who want natural-language workspace
discovery and delegation.

The guided installer is for a local Mac. For a server-hosted
Herdr handoff, see [Linux Herdr setup](docs/getting-started/linux-herdr.md).
For replies, voice notes and buttons into Mac Herdr sessions, the Mac runs
its own bot: see [Mac bot](docs/guides/mac-bot.md).

## What you need

| Capability | Required? | What happens without it |
| --- | --- | --- |
| macOS and Python 3.9+ at `/usr/bin/python3` | Yes | Installation stops with a specific readiness error. |
| A private Telegram bot | Yes | `SETUP.command` walks you through BotFather and pairing. |
| Claude Code **or** Codex CLI | Yes, one or both | Install and authenticate at least one CLI, then verify it manually in Terminal. `doctor` checks the executable and version, not login state. A Claude-only installation does not need Codex. |
| Ollama | No | Codex topics can use locally installed Ollama models; cloud providers remain available without it. |
| Handy + Parakeet V3 + ffmpeg | No | Text and file messages work; local voice transcription is unavailable. |
| ffmpeg (macOS `say` is built in) | No | Text replies work; the Listen button cannot create spoken replies. |
| tmux | No | Normal topic conversations work; console takeover and detached workers are unavailable. |
| Conversational Control agent | No, off by default | Groups bind by exact path with `/bind`; no Codex router is started. |

The core controller and test suite have no third-party Python-package
dependencies. Optional voice tools are separate local executables. Provider
authentication is owned by the Claude Code and Codex CLIs, just as it is in
your terminal.

## Install on a local Mac

```sh
git clone --recurse-submodules https://github.com/shantamg/telegram-control.git
cd telegram-control
./SETUP.command
```

The setup assistant verifies the bot token, stores it in the macOS Keychain,
and waits for a message from the one Telegram account that will be authorized.
After the foreground echo test succeeds, press Control-C and run:

```sh
./telegram_control.py bootstrap
```

`bootstrap` runs the readiness checks, initializes the durable database,
seeds this checkout as the default **Telegram Control** group workspace,
installs the shared agent skills, attempts to publish the Telegram command
menu, and installs the login LaunchAgent. The seed uses the checkout's resolved
path, so cloning somewhere else requires no path edit. A transient
menu-publication failure is reported as a warning without aborting
installation; retry it with `./telegram_control.py sync-commands`. Confirm the
result with:

```sh
./telegram_control.py status
```

Other known groups can be registered the same way before they exist, so
binding never needs a typed path:
`./telegram_control.py register-group --name "<group title>" --folder <path>`
(`--list` shows them). The owner still confirms each bind with one tap; see
[docs/FLOW.md](docs/FLOW.md).

For the human checkpoints, troubleshooting, and uninstall details, follow the
[complete local-Mac setup guide](docs/getting-started/local-mac.md).

Installed Herdr fleet commands check this repository’s `main` branch on use
and install new revisions before dispatch. See the
[host installation and update guide](docs/getting-started/linux-herdr.md#updates-on-use).
Run `herdr-tree --all` to browse closed Herdr terminals and `herdr-resume <terminal>`
to reopen a saved Codex or Claude conversation. The history recorder is enabled
once per host. See [session history setup](docs/getting-started/linux-herdr.md#session-history).

## Connect the first project

1. Send `/newgroup` to the bot's private chat.
2. Create a private Telegram group and enable **Topics**.
3. Use Telegram's **View as Topics** display mode, not **View as Messages**.
   This is a separate per-account display choice and makes each agent
   conversation feel like its own chat.
4. Tap the link from `/newgroup` to add the bot with the requested admin rights.
5. The bot automatically posts a welcome card in General explaining the next
   steps. For an ordinary project group, send `/bind` followed by an exact
   existing folder:

   ```text
   /bind ~/Software/my-project
   ```

6. Confirm the folder and provider. Telegram Control reuses the ordinary topic
   where binding happened, or creates **Start Here** when setup happened in
   General. Send a message there to begin.

The first private group named **Telegram Control** is a shortcut: installation
has already seeded this repository's checkout, so adding the bot offers that
exact folder for confirmation without requiring `/bind`. Confirming that seeded
setup also applies the bundled 🎛 group avatar.

See [Set up a Telegram project group](docs/getting-started/telegram-group.md)
for the exact Telegram settings and why each permission is needed.

To disconnect a project group, first finish active turns and consoles and stop
its detached workers. Then send `/removegroup` in General or any ordinary topic
and confirm the removal card. Telegram Control deletes every managed topic,
archives its topic agents, clears their provider-session pointers, and revokes
the workspace binding. It cannot delete the Telegram group itself, so remove
the bot or delete the group in Telegram after cleanup finishes.

## Everyday behavior

- One project group can contain many independent topic conversations.
- General is the group's setup and administration surface. Telegram sometimes
  omits its thread ID, so Telegram Control normalizes it to Telegram's reserved
  topic ID 1; General is never turned into a disposable agent topic.
- Topic sessions and queues survive controller restarts.
- `/projects` lists every connected workspace with its active topic and session
  counts, whether it came from the older project catalog or a bound group.
- `/status` inspects the current Control surface; in an agent topic it opens
  the same runtime card as `/agent`.
- `/agent` can pause or resume the topic agent, change provider, backend,
  model, or effort, and start or resume a provider session. Codex topics can
  choose dynamically discovered local Ollama models; Claude topics include a
  pinned Opus 4.8 choice alongside the moving Opus alias.
- Sending `/compact` by itself in a Claude or Codex topic runs native context
  compaction and keeps the topic bound to the same provider session. It queues
  behind active work and confirms success when compaction finishes.
- `/voice` previews and changes the global spoken-reply voice and speed.
- Replying to the progress card steers the active turn; guidance sent while
  Claude is inside a tool call stays pending until Claude acknowledges it.
  **Stop** remains independently available while work is active and interrupts
  it. A failed agent worker is recovered without restarting unrelated active
  topics.
- Photos and documents up to 20 MB are saved to private local paths the agent
  can inspect.
- `/help` is the in-Telegram source of truth for commands and workflows.
- Agents can create more conversational topics when asked.
- In a local Herdr agent, say **Continue this in Telegram**. The installed
  `herdr-telegram-handoff` skill opens a topic in your bound private project
  group and returns its link. Text, images and whole voice notes continue
  the running conversation. A photo, a PNG or JPEG file up to 10 MB or an
  album is saved on the machine where the agent runs, and the agent gets its
  path with your caption. Voice turns receive the answer as text and a playable reply.
  Say **Remove this Telegram topic** in that Herdr conversation, or use
  `/teardown` in Telegram. Confirm the permanent deletion of the topic and
  its history. The agent keeps running in Herdr. To end both, ask the linked
  agent to **end this session and delete its Telegram topic**. It previews
  the topic with `herdr-telegram end-session` and confirms deletion before
  ending the terminal. Closing a client window leaves the topic in place.
  `herdr-telegram unlink` closes the session's own topic and keeps its
  history; on the receiver, `herdr-telegram prune` closes the topics of
  sessions that have ended. A desk lead (a terminal `desk` labels
  `role=lead`) gets one durable topic for its desk: the desk's next lead
  session takes it over on `link` or `herdr-telegram handover --from tN`,
  `unlink` keeps it, and `prune` closes it only when the desk is gone. It is
  named after the desk (`<desk> lead`); `herdr-telegram rename` renames a
  session's linked topic.
  The receiver's `herdr-relay.json` chooses each topic's group by desk
  (`desk_groups`), then Herdr space (`spaces`); `herdr-telegram check-groups`
  checks both maps against the bound groups and reports the bot’s group rights (see
  [linux-herdr](docs/getting-started/linux-herdr.md)).
  A Herdr host that cannot reach the receiver can still be a peer: it spools
  its requests and the receiver collects them (`"hub_mode": "pull"`, see
  [linux-herdr](docs/getting-started/linux-herdr.md)).
  Typed messages in two-way topics receive a queued receipt that updates on
  delivery and becomes the answer. Use `/status` for the terminal address.
- An unattended job (a systemd timer, cron) can alert only the owner, in the
  bot's private chat, when a check goes down, stays down, or recovers:
  `herdr-telegram alert-owner --key KEY --state down|up`. See
  [owner alerts](docs/guides/owner-alerts.md).
- Optional detached workers use tmux for work that must outlive one turn. The
  parent starts and briefs a worker, then finishes instead of polling its tmux
  pane. After a reboot, Telegram Control resumes the exact provider session and
  has it verify its native scheduled and background work.

## Telegram commands

Telegram publishes these from `telegram_help.COMMANDS`, so typing `/` shows the
relevant subset in private bot chats and project groups. Telegram has no
topic-level command scope, so General and ordinary topics in one group share
the group menu. Report-only detached-worker topics display that menu but do not
accept commands.

| Command | Where to use it | What it does |
| --- | --- | --- |
| `/help` | Paired chat or ordinary project topic | Opens the button-driven guide. |
| `/agent` | Managed agent topic | Inspects and manages runtime, provider, model, effort, lifecycle, and sessions. |
| `/compact` | Managed agent topic | Compacts context while keeping the same provider session. |
| `/status` | Paired chat or ordinary project topic | Inspects the current surface; in an agent topic it opens the agent card. |
| `/voice` | Paired chat or ordinary project topic | Stages, previews, and confirms the global spoken-reply voice and speed. |
| `/projects` | Paired chat or ordinary project topic | Lists connected workspaces without exposing local paths. |
| `/newgroup` | Paired private chat | Creates the link for adding the bot to a private project group. |
| `/showcase` | Paired chat or ordinary project topic | Previews rich messages, styled buttons, reactions, guided replies, and other native Telegram UI. |
| `/bind <path>` | Authorized, unbound private project group | Confirms an exact existing workspace and available provider. |
| `/removegroup` | Ordinary topic in a bound project group | Confirms safe removal of the binding and every managed topic. |
| `/teardown` | Managed agent topic | Confirms removal of that topic and its agent binding. |

## Customize without changing the project

Behavioral preferences are layered so personal choices do not need to become
forks or change defaults for everyone:

```text
built-in defaults
  < private per-install config
  < workspace .telegram-control.json
  < workspace .telegram-control.local.json
```

You can choose the default provider, opt into a topic confirmation step, add
standing context or response-style guidance, and select compact, standard, or
detailed topic status text. The core safety and routing contract cannot be
replaced through these settings.

Start with [Customization and configuration](docs/guides/customization.md) and
inspect the resolved result with `./telegram_control.py config show`.

### Project accounts

Use [project accounts](docs/guides/project-accounts.md) to pair a Claude Code
login and a Codex CLI login under a company name. The optional shell wrapper
asks on first launch and saves the choice in a private `.ai-account.local`
file. Telegram topics, the session picker, and tmux launches use that same
workspace binding.

### Allowlisted local-action buttons

An owner-authorized durable callback can run a local command that has been
explicitly allowlisted in
`~/.config/telegram-control/local-actions.json`. Telegram carries only an
opaque callback token and an action key; it never receives the command or local
paths. Commands run directly without a shell, have a maximum two-minute
timeout, and normally return bounded stdout to the originating topic. A trusted
integration can set `suppress_output: true` on the durable callback payload
when the command updates an existing Telegram card itself; failures are still
posted to the topic.

The configuration file must be owned by the current macOS user and must not be
group- or world-writable. A local action is not exposed automatically: a
trusted local integration must also create a reusable `local_action_run`
callback action for the exact chat, topic, and authorized Telegram owner.

## Documentation

The [documentation index](docs/README.md) separates first-time setup, user
guides, configuration reference, implementation details, and contributor
policy. In particular:

- [Local Mac setup](docs/getting-started/local-mac.md)
- [Telegram group and topic setup](docs/getting-started/telegram-group.md)
- [Providers and optional capabilities](docs/guides/providers-and-capabilities.md)
- [Customization](docs/guides/customization.md)
- [Host time zone](docs/guides/host-timezone.md)
- [Owner alerts from unattended jobs](docs/guides/owner-alerts.md)
- [Security model](docs/reference/security.md)
- [Telegram message style](docs/TELEGRAM_MESSAGE_STYLE.md)
- [GitHub maintainer setup](docs/contributing/maintainer-setup.md)
- [Repository architecture](docs/contributing/architecture.md)
- [Exact implementation notes](docs/IMPLEMENTATION_NOTES.md)
- [Original build plan](docs/BUILD_PLAN.md)

## Repository map

| Area | Main files |
| --- | --- |
| Pairing and Telegram transport | `SETUP.command`, `telegram_bridge.py` |
| Mac bot: a Mac-only receiver for Mac Herdr sessions ([guide](docs/guides/mac-bot.md)) | `mac_bot.py`, `deploy/local.telegram-control-mac-bot.plist` |
| CLI, supervisor, and durable workers | `telegram_control.py` |
| Per-update commands and confirmations | `on_message.py` |
| SQLite schema, queues, routes, and lifecycle | `durable_store.py` |
| Claude and Codex execution/session state | `provider_adapters.py`, `claude_sessions.py`, `codex_sessions.py`, `provider_defaults.py` |
| Shared terminal and Telegram account selection | `ai_accounts.py` (shim for the [ai-accounts](https://github.com/shantamg/ai-accounts) submodule in `vendor/ai-accounts`) |
| Help, formatting, inventory, and voice UI | `telegram_help.py`, `telegram_formatting.py`, `workspace_catalog.py`, `voice_settings.py`, `voice_responses.py` |
| Optional Control router | `router_contract.py`, `router_eval.py`, `discovery.py` |
| Agent-scoped Telegram capabilities | `agent_telegram.py`, `skills/` |
| Herdr topics across hosts: links, posts, relay, pull relay, topic icons | `herdr_telegram.py`, `relay_poll.py`, `topic_icons.py` (`deploy/telegram-relay-poll.service`), [hub cutover runbook](docs/guides/hub-cutover.md) |
| Per-host admission gate for heavy agent work (`gate`). Remote jobs size their memory cap from recent runs or `gate run --remote auto --mem 6G CMD`. Gate admits jobs locally or remotely when the host has room for both the cap and a desk reserve. A lease, a wait marker and `gate status` hold only a command summary (`npm run test fp:0123456789`: the installed program, allowlisted subcommand words, a keyed fingerprint of the line), never the command text, which can hold a secret anywhere | `deploy/resource-gate.py`, installed by `deploy/herdr-host.py install`; `scripts/redact-gate-memory.py` cleans a `memory.jsonl` an earlier gate wrote |
| Default Telegram group artwork | `assets/telegram-control-group-icon.png` |
| Tests and exact mechanism history | `tests/`, `docs/IMPLEMENTATION_NOTES.md` |

## Contributing

Issues, focused pull requests, and forks are welcome. Please read
[CONTRIBUTING.md](CONTRIBUTING.md) and [GOVERNANCE.md](GOVERNANCE.md) before
changing core behavior. User preferences should normally become explicit,
layered configuration rather than new universal defaults.

Run the dependency-free test suite with:

```sh
/usr/bin/python3 -m unittest discover -s tests -v
```

## Security

Only the Telegram account confirmed during pairing is accepted, only in its
paired private chat or explicitly authorized private forum groups. The bot
token stays in the macOS Keychain and is not passed to providers.

Managed agents intentionally run with permissive provider settings by default
because unattended turns cannot answer interactive permission prompts. Anyone
who controls the paired Telegram account can therefore cause code to run with
the agent's local permissions. Read the [security model](docs/reference/security.md)
before binding sensitive folders, and report vulnerabilities according to
[SECURITY.md](SECURITY.md).

## Project status

Telegram Control is personal software used daily by its maintainer. The local
Mac setup is the supported path, but it is not a hosted service or a polished
consumer product. The durable core is extensively tested; new installations
should still begin with a non-sensitive workspace.

Use `hc run codex-review` for new Codex information or review sessions. For edits, create a linked Git worktree on a feature branch and run `hc run codex-writer` there. Both are installed by the Herdr host installer. The review shell uses read-only access and the writer uses workspace-write. External connectors keep their own permissions.
