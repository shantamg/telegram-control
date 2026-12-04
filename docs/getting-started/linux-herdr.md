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
the peer serves multiple projects. Start a session on the peer in Herdr and ask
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
New topics for this peer open in its configured group. These topics
receive posts from Herdr. The conversation continues in Herdr itself.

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
and runs the requested command from the new release. After a check, a host
does not check again for five minutes, so a merge can take up to five minutes
to reach a host that was used just before it. Simultaneous checks share
a host lock. A failed check prints a warning and continues with the active
installation. The Linux receiver requests a drained supervisor reload.

Install the fleet package once on each new host. Older installations need one
manual upgrade to a release with the updater. To inspect the active revision:

```sh
python3 ~/.local/share/telegram-control/app/deploy/herdr-host.py check --compare-branch main
```

Exit code 0 means the revision matches and all tools are present. Exit code 2
means the installed and published revisions differ.

### Hold updates on a host

A merge to `main` reaches every host on its next use. To roll a change out
one host at a time, put the other hosts on hold. A host is on hold while the
file `~/.local/share/telegram-control/.hold-updates` exists. While it is on
hold, launchers make no network call, install nothing and submit no receiver
reload. They do not wait for an update in progress. They run the installed
release as usual and print one fixed line on each use: `Herdr updates are on
hold on this host. See: herdr-host.py hold-status`. The first line of the file
is the reason that `hold-status` shows. An empty file still holds. So does
anything at that path that is not a readable regular file, such as a symlink,
a directory or a pipe. For those, `hold-status` gives a generic reason and does
not echo the content. Only releases that include this switch honour the file.

`hold` waits for any update already running on the host, for up to five
minutes, before it writes the file. Once `hold` returns, no update is in
progress and none will start. `hold` refuses, and changes nothing, while a
receiver reload is waiting to be submitted (the file `.receiver-reload-pending`
exists). A hold then would leave the receiver running its old code under the
new release for as long as the hold lasts. Run any Herdr command so the
launcher submits the restart. That command also installs the current `main`.
If it prints `Herdr update check failed`, fix that cause first, because the
file stays until the check succeeds. Then check that `hold-status` shows
`"receiver_reload_pending": false` and run `hold` again. On a host that is
already held, a Herdr command cannot clear the file, because a held launcher
submits nothing. Release that host first. As an operator fallback, queue the
restart yourself with the Python the launcher runs, which is named on the
second line of `~/.local/bin/herdr-telegram`. Delete the file only if the
request prints `Restart queued.`, as the `&&` below does:

```sh
deploy=~/.local/share/telegram-control
py=$(awk 'NR == 2 { print $2 }' ~/.local/bin/herdr-telegram)
"$py" "$deploy/app/telegram_control.py" request-restart \
  --reason "Apply updated Herdr integration" &&
  rm "$deploy/.receiver-reload-pending"
```

A receiver restart that the launcher already submitted to the receiver's queue
before the hold still runs when its work drains. The hold cannot see or cancel
that request.

```sh
host=~/.local/share/telegram-control/app/deploy/herdr-host.py
python3 $host hold "Canary on slam-bot for PR 123"
python3 $host hold-status
python3 $host release --verified <main revision checked on the canary>
```

`hold-status` prints the installed release, its revision, whether the host is
on hold and why, and whether a receiver reload is waiting to be submitted.
`hold`, `release` and `hold-status` act on the directory that the installed
`herdr-telegram` launcher uses, whatever `XDG_DATA_HOME` is set to in the
current shell. Without an installed launcher, or when the release it points
to is missing, they change nothing and exit with code 1. `release` deletes the
last check time and then the hold, so the next launcher use updates at once.
If `release` fails, the host stays on hold.

On a held host, `release` needs `--verified` with the full revision of `main`
that you checked on the canary. It reads `main` on origin and refuses, changing
nothing, if `main` is anything else, for example because another change merged
during the canary. A host without a hold, such as the canary, needs no
revision. Given `--verified`, it runs the same check and can refuse. A released
host installs whatever `main` is at its next use, so run a Herdr command on it
right after `release`. A merge between the two would reach it unchecked.

To stage a rollout:

1. Before merging, check that every host runs a release with the `hold`
   command and has no update pending: run any Herdr command on it, then
   `check --compare-branch main`, which must exit 0. Then run `hold` with a
   reason on every host except the canary, and confirm each with
   `hold-status`, which must show `"held": true` and
   `"receiver_reload_pending": false`. If `hold` reports a pending receiver
   reload, clear it as described above and run `hold` again. If `hold` fails
   with "invalid choice", that host predates the hold. Do not create the file
   by hand, because its launcher ignores it. Use a Herdr command on it once so
   it updates, then run `hold` again.
2. Merge the change into `main`.
3. On the canary, run `release`. The canary has no hold, so this only deletes
   its last check time and skips the five-minute wait. Then run any Herdr
   command, such as `herdr-tree`, and `check --compare-branch main`. Exit code
   0 means it took the new revision. Exit code 2 means it still runs the old
   one: the update check failed or has not run, so read the launcher's warning
   and repeat this step. Exit code 1 means a tool is missing, the `ls-remote`
   call failed or the incoming handler path does not match. Read the message
   and fix that before continuing. Verify the change there, and note the
   `revision` that `hold-status` shows on the canary.
4. On each held host, one at a time if you like, run
   `release --verified <revision>` with that revision, then a Herdr command
   at once, and check that `hold-status` shows no hold and that revision. If
   `release` says `main` on origin is a different revision, either a newer
   change merged or the revision you gave is wrong, such as the pull request
   head instead of its merge commit. Repeat step 3 on the canary for the
   revision on origin, then release with it.

To abandon a rollout, leave the holds in place and revert the change on
`main`. On the canary, run `release`, a Herdr command and
`check --compare-branch main` as in step 3. Exit code 0 means it took the revert.
Without `release`, the canary takes the revert on its first use five minutes
or more after its last check. The held hosts never install the change. Once
the canary runs the revert, release the held hosts as in step 4 with the
revert's revision.

The installer also moves a receiver’s packaged `on_message.py` configuration
to the stable `app/on_message.py` path. The host check verifies this incoming
handler path as well as the installed revision. The inbox worker reads the
configuration at startup, so a receiver whose handler path changed needs
the queued supervisor reload.
