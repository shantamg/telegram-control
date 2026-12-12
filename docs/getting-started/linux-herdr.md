# Telegram voice and photos for remote Herdr sessions

Use one Telegram Control receiver per bot token. The receiver can run on a
Herdr host and connect to other Herdr hosts over restricted SSH commands.
Both directions still work when the phone's Herdr client disconnects.

On the receiver, install Telegram Control with its Git submodule at
`~/.local/share/telegram-control/app` and leave user services enabled after
logout with `loginctl enable-linger`. Install Python 3, ffmpeg with libopus,
Herdr Core, and the provider CLIs you plan to use. In
`~/.local/share/telegram-control/speech`, create a Python virtual environment
named `venv` with `sherpa-onnx` and `piper-tts`. Put the four files from
[the sherpa-onnx Parakeet V3 int8 release](https://k2-fsa.github.io/sherpa/onnx/pretrained_models/offline-transducer/nemo-transducer-models.html)
(`encoder.int8.onnx`, `decoder.int8.onnx`, `joiner.int8.onnx` and `tokens.txt`)
alongside a Piper voice model named `voice.onnx` and its `voice.onnx.json`.
The configured voice speed applies to that model.

From the checkout, run `python3 telegram_bridge.py setup` to pair over hidden
input, then `python3 telegram_control.py install-skills`. If the bot was already
in service, coordinate its receiver cutover and preserve the old workspace
and session data before pairing. Pairing uses Telegram's update stream.
For a cutover that pauses Mac topics, set `"herdr_only_receiver": true` in
the receiver's private config. The receiver preserves authorized updates
outside linked Herdr topics in `telegram_updates` under `held_for_mac`,
without creating replacement sessions or running those updates. The old
controller's saved polling cursor should seed the Linux database after the
old receiver drains and stops.

Copy `deploy/telegram-control.service` to `~/.config/systemd/user/`, then run
`systemctl --user daemon-reload` and
`systemctl --user enable --now telegram-control.service` on the sole receiver.
Authorize a private forum with the bot as a topics admin and bind it to the
project's folder on the receiver. For a local agent in that folder, ask it to
continue in Telegram or to send a voice note. The helper returns the topic link.

## Add a Herdr host to the same bot

Install the application code and skills on the peer. It needs Herdr Core and
its provider CLI. The receiver holds the token and processes media uploads.

Create a dedicated SSH key per direction and use authenticated, pinned host
keys. On the peer, restrict the receiver key in `authorized_keys` with
`restrict,command="/usr/bin/python3 /absolute/path/herdr_telegram.py relay"`.
On the receiver, restrict the peer key with the same command plus
`--peer peer-name`. Use separate SSH aliases for these keys, and set
`IdentitiesOnly yes` and `StrictHostKeyChecking yes` for those aliases.

Put `{"hub":"receiver-ssh-alias"}` in the peer's
`~/.config/telegram-bridge/herdr-relay.json`. On the receiver, use this shape:

```json
{
  "peers": {
    "peer-name": {
      "ssh": "peer-ssh-alias",
      "script": "/absolute/peer/path/herdr_telegram.py",
      "group": "Name of a bound private Telegram forum"
    }
  }
}
```

The group is a default for links from that peer. Use an exact group name when
the peer serves multiple projects.

### A peer that cannot reach the receiver (pull)

When the receiver accepts no inbound connections, turn the peer-to-receiver
call around. The peer's `herdr-relay.json` is just `{"hub_mode": "pull"}`.
Every request its sessions make (link, text, voice, photo, reply, unlink,
handover, teardown) is written to `~/.config/telegram-bridge/relay-spool/` as
one JSON file per request id, and the command waits up to 30 seconds for the
receiver's answer. If none comes, it prints `{"queued": true, "request_id":
…}` and exits 0: the request stays spooled for the receiver's next
connection, so a Telegram or receiver outage never blocks an agent. An
unanswered request is dropped after a day.

On the receiver, mark the peer `"pull": true` and run the poller as its own
user service, separate from the controller:

```json
{
  "peers": {
    "peer-name": {
      "ssh": "peer-ssh-alias",
      "script": "/absolute/peer/path/herdr_telegram.py",
      "group": "Lovely",
      "pull": true
    }
  }
}
```

```sh
cp ~/.local/share/telegram-control/app/deploy/telegram-relay-poll.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now telegram-relay-poll.service
```

The poller holds one SSH session per `pull` peer on the existing
receiver-to-peer alias, whose key the peer already restricts to the relay's
forced command; no new key or reach is added. It sends the relay action
`watch`: the peer streams its spooled requests and accepts only `answer`
lines back. The receiver runs each request exactly as if the peer had pushed
it (checking the live terminal through `inspect` first) and records the
answer under `controller_state` key `herdr-pull:<peer>:<id>` for a week, so a
request streamed again after a dropped connection is answered from the
record, not run twice. `inspect` and `deliver` (the receiver typing a
Telegram reply into the peer's session) are unchanged. The peer side relay
accepts only `inspect`, `deliver`, `desk`, `watch` and `answer`.

After editing the receiver's peers, run `systemctl --user restart
telegram-relay-poll.service`; this restarts only the poller, never the
controller. The poller also exits every six hours so the unit restarts it on
the current release. A peer still on code without `watch` is logged and
retried every ten minutes.

### Route each Herdr space to its own group

The receiver's `herdr-relay.json` may also map Herdr spaces to groups, so a
session's topic opens in its space's group on every host:

```json
{
  "spaces": {
    "Tooling": "Telegram Control",
    "Akasha": "Scheduler 4",
    "Lovely": "Lovely"
  },
  "peers": {
    "peer-name": {
      "ssh": "peer-ssh-alias",
      "script": "/absolute/peer/path/herdr_telegram.py",
      "group": "Lovely"
    },
    "mac": {"outbound_only": true, "group": "Lovely", "groups": ["Telegram Control"]}
  }
}
```

Keys are Herdr space names (the terminal's `space` or `agent.space_name`
label). Values are the display names of groups bound on the receiver. Bind
each target group in Telegram first: add the bot as an admin that can manage
topics and bind the group to Telegram Control. A mapped group that is not
bound is skipped. A new link picks its group in this order: an explicit
`--group`; the session's desk group (below); the group mapped to the session's space; the bound group whose
project path contains the session's working directory; the peer's `group`.
The receiver reads a two-way peer's space itself, through the relay's
`inspect`. Without a `spaces` key, or for a peer too old to report its space,
links choose their group exactly as before. Existing topics stay in their
group: Telegram cannot move a topic.

### Route each desk to its own group

A desk (a folder with `DESK.md`, whose sessions `desk` labels with `desk=` and
`role=`) can have its own group, ahead of its space's:

```json
{
  "desk_groups": {
    "peer-name:/home/me/desks/water": "Water",
    "/home/me/desks/hq": "HQ"
  }
}
```

A key is `<machine>:<desk folder>` or a bare desk folder for any machine; the
machine is the receiver's key for a peer, or the receiver's own short host
name for its local sessions, and the machine form is tried first. A value is
a bound group's display name or its chat id. The desk group is checked after
an explicit `--group` and before the space map, for the desk's lead topic and
for any session whose terminal carries that desk label. A desk group that is
not bound is skipped like an unbound space group, and the `link` reply says so
in `group_note`. A bad entry is skipped and reported on stderr, never fatal.
On the receiver, `herdr-telegram check-groups` lists every `desk_groups` and
`spaces` entry with the bound group it resolves to and every problem. Its
`bound_group_rights` list shows the receiver bot's membership status and
Manage topics and Change group info permissions for every bound group,
using null for unavailable permission fields. It exits 1 if there is a
problem (including a failed rights lookup); it changes nothing. Outbound-only sessions (the Mac)
carry no desk label the receiver can check, so only `spaces` applies to them.

Start a session on the peer in Herdr and ask
it to continue in Telegram. The receiver checks the peer's live terminal and
agent identity before linking, forwarding a turn, or accepting a reply.

From a linked session, use `herdr-telegram photo path/to/screenshot.png` with
an optional `--caption`. The file can be a PNG or JPEG up to 10 MB. The
relay transfers it from the peer to the receiver, which queues it for the
linked topic. Repeating the same image and caption checks its delivery.

### Hosts that allow outbound connections only

For a host that should never accept a connection from the receiver, give
its dedicated, restricted SSH key a peer entry with `"outbound_only": true`
and a `group` naming its private forum. The receiver uses that key to
identify the host. The host's launcher checks the agent locally, and the
receiver sends photos and voice notes to that agent's exact active binding.
New topics for this peer open in its configured group. The receiver
cannot check an outbound host's space, so a space it reports moves a topic
only when the mapped group is on the peer's `groups` allow-list (the example
above lets the Mac's Tooling sessions open in "Telegram Control"); otherwise
the topic opens in `group`. An explicit `--group` must be `group` or on that
list. These topics receive posts from Herdr. The conversation continues in Herdr itself.

Such a topic is named with a suffix, for example "Plates · mac, posts only",
using the peer's name from `herdr-relay.json`, so the limit is visible before
anyone types. The base name is shortened to keep the whole within Telegram's
128 characters. What an outbound topic cannot do, and why:

- **A reply never reaches the session.** A message, voice note or button
  answer typed in the topic gets a fixed notice and is dropped. Nothing
  connects into an outbound host, and having the host pull text from the
  receiver and type it into a session would be a bot-to-Mac prompt path: a
  session holding the owner's mail, cloud and keychain access would take
  instructions from a bot, and the check that a message came from the owner
  happens on that bot.
- **Button questions (`ask`) are refused** for the same reason: the answer
  would come back into the host.
- **The receiver cannot tell whether the session is alive**, since `inspect`
  is not offered for outbound peers. The topic closes when the host unlinks it
  at session end, or by `prune` after its idle days.

Linking, text, voice notes, photos and unlink work, as posts the host sends
over its own outbound connection. For a conversation on the go, run the work
in a session on a two-way host instead, or give the Mac its own bot: a
[Mac bot](../guides/mac-bot.md) polls Telegram itself, so Telegram rather
than a bot machine vouches for the owner, and replies, voice notes and
button answers reach Mac sessions again.

### Desk lead topics

A Herdr terminal that `desk` labels `role=lead` with a `desk` folder links
the desk's **lead topic**: one durable topic per desk, in the group mapped to
its space. The receiver keys it by the peer machine and the desk folder
(`controller_state` key `herdr-lead:<machine>:<desk>`), not by the agent
process, so a restart, resume, `/clear` or renewal keeps the topic: the next
lead session of that desk takes the binding over on `link`, or with
`herdr-telegram handover --from tN`. The receiver reads the desk labels
through its own `inspect` of the terminal, never from the request. `unlink`
from a lead keeps the topic; `prune` closes it only when the desk's `DESK.md`
is gone, which it asks the peer through the relay's `desk` action (an older
peer, or one it cannot reach, keeps the topic). Outbound-only hosts cannot
hold a lead topic. `desk` can also make these calls for a lead it starts or
renews, naming the terminal: `link --lead --terminal tN` and
`handover --from tOld --to tNew` (same Unix user only; a host without
Telegram prints that there is nothing to do and exits 0). A new lead topic is
named `<desk> lead`; `herdr-telegram rename [--name NAME]` renames the
caller's linked topic, and `rename --lead --terminal tN` a lead's, through the
service's outbox (it reads no token).

### Alerts from unattended jobs

Any peer with a `hub` (and the receiver itself) can run
`herdr-telegram alert-owner --key KEY --state down|up` from a timer. The
receiver accepts the relay's `owner-alert` action from every configured
peer and sends it only to the paired private chat. No extra SSH key or
peer setting is needed. See [owner alerts](../guides/owner-alerts.md).

## Roll out the same commands across the fleet

Install Herdr Core and a Codex CLI that supports `--no-daemon` on each host.
Clone this repository with its submodule, check out the same reviewed commit on
each host, and keep each release in its own directory. For example:

```sh
revision=REVIEWED_COMMIT_SHA
release="$HOME/.local/share/telegram-control/app-$revision"
mkdir -p "$(dirname "$release")"
git clone --recurse-submodules https://github.com/shantamg/telegram-control.git "$release"
git -C "$release" checkout --detach "$revision"
git -C "$release" submodule update --init
python3 "$release/deploy/herdr-host.py" install
python3 "$release/deploy/herdr-host.py" check
```

Use the same Python for both invocations. On a Mac, choose a Python 3.9+ that can
import `plistlib`. The installer uses its absolute path for the handoff
launcher. The current release can be checked from
`~/.local/share/telegram-control/app/deploy/herdr-host.py`.

The installer points the stable `app` link at the selected checkout. It installs
the shared **herdr-session** and **herdr-telegram-handoff** skills, their
relative Claude skill links, the Herdr Codex template, and the
`herdr-spawn`, `herdr-show`, `herdr-tree`, `herdr-resume`, and `herdr-telegram` commands. The Codex wrapper
uses `--no-daemon` only in a Herdr terminal. The launcher uses the existing
desktop bridge on a Mac that has one configured.

When a Herdr session starts a child on the same machine, the child opens in
the parent's space. Use `herdr-spawn --space "Project" --tab "Task"` to choose
the space and tab. Use `herdr-show <terminal> --space "Project"` to move an
existing tab on that machine, and `herdr-tree` to inspect the hierarchy.

Keep the receiver's bot token, controller database, SSH relay identities, and
peer settings in place across releases. Peers need the restricted SSH relay
described above. Keep a single active receiver for the token. On that receiver,
verify the outbox and worker leases are clear before restarting the service
against the new `app` link. Verify the service is active, then test one existing
route. Re-running the installer from the previous checkout rolls the tools back.

### Session history

Enable the history recorder once on each host after installing the shared tools.
On macOS, use the Python from installation and run this from the app user's login.
Linux uses the same account's systemd user service and requires `lsof` for Codex.

```sh
python3 ~/.local/share/telegram-control/app/deploy/herdr-host.py enable-history
herdr-tree --all
herdr-resume <terminal>
herdr-resume <machine>/<terminal>
```

The recorder saves exact conversation IDs from running Codex and Claude sessions,
including app tabs and `herdr-spawn` sessions. Once Codex has opened a transcript
or published its PID-tagged ID, the recorder can associate it with the tab.
Closing a tab keeps the old record. `herdr-tree --all` shows closing times in UTC.
A closed record without a verified ID can still be browsed. Resuming creates a new
terminal on the original machine, with the saved tab, directory and conversation.
To carry it into Telegram, link the reopened terminal from the agent.

### Updates on use

Push shared changes through the Telegram Control repository and merge them into
`main`. On each use, the installed Herdr session and Telegram launchers check
their checkout’s Git origin for the latest commit on `main`. Direct receiver
and relay invocations also check. If an update is available, the host downloads
a separate checkout with its pinned submodules, installs its skills and tools,
and runs the requested command from the new release. Simultaneous checks share
a host lock. A failed check prints a warning once and continues with the active
installation. It is recorded in `~/.local/share/telegram-control/.update-failed`
until a check succeeds. The Linux receiver requests a drained supervisor reload.

Install the fleet package once on each new host. Older installations need one
manual upgrade to a release with the updater. To inspect the active revision:

```sh
python3 ~/.local/share/telegram-control/app/deploy/herdr-host.py check --compare-branch main
```

Exit code 0 means the revision matches and all tools are present. Exit code 2
means the installed and published revisions differ. Exit code 3 means only
that an installed skill still holds an unfilled `{{…}}` placeholder or a legacy
`telegram-*` skill is installed; the `skills` object in the report names them.
Exit code 4 means the Herdr Core server's own `PATH` lacks `~/.local/bin`;
the `terminal_path` object shows the server's `PATH`. Every terminal inherits
that environment, and a server first started over a non-login ssh session gets
the system default. Agents started through the installed launchers still put
`~/.local/bin` first, but a plain shell in a terminal does not find `hc`,
`gate` or `desk`. To fix it at the source, start the Herdr Core server again
from a login shell when no terminals need it.
Exit code 5 means the last self-update failed; the `update_failed` object
holds the revision it wanted and the installer's reason.
The codes are checked in this order, so 5 is returned only when none of 1 to 4
applies; the report always carries every finding.

The installer also moves a receiver’s packaged `on_message.py` configuration
to the stable `app/on_message.py` path. The host check verifies this incoming
handler path as well as the installed revision. The inbox worker reads the
configuration at startup, so a receiver whose handler path changed needs
the queued supervisor reload.
