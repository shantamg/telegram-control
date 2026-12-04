# Host time zone: local time for people, UTC for machines

A Linux Herdr host usually ships on `Etc/UTC`. Agents on it then report
"done 7:36 AM" for a minute that was 11:36 p.m. in the owner's zone, and an
unqualified time is easy to mistake for a deadline hours away. This guide moves
the host's local time to the owner's zone while keeping UTC wherever a machine
depends on it.

The examples use `America/Los_Angeles`. Substitute your own IANA zone name.
Do not use a fixed abbreviation such as `PST`: it ignores daylight saving.

## The rule

- **People:** dates, times and ETAs shown to a person are in the owner's zone,
  with the zone or offset written next to them (`11:36 PM PT`, `-08:00`).
- **Machines:** timestamps stored or compared by programs stay in UTC or carry
  an explicit offset. Epoch values, timezone-aware UTC values and ISO records
  with `Z` keep their meaning when the host zone changes. Naive values such as
  plain `date`, `ls -l`, and Python's `datetime.now()` or `fromtimestamp()` do
  not.
- **Schedules:** a timer or cron job keeps the cadence it had unless you decide
  otherwise. Changing the host zone silently moves every schedule written in
  local time.

Put the reporting half of the rule where agents read it, in the shared
`CLAUDE.md` or `AGENTS.md` that each project loads:

> Report human-facing dates, times, and ETAs in America/Los_Angeles, with PT or
> the UTC offset. Use explicit zone-aware dates for deadlines and retain UTC for
> machine timestamps.

## Before you change anything

Record what the host does now, so you can compare afterwards and roll back.

```sh
timedatectl
date '+%F %T %Z %z'; date -u '+%F %T %Z %z'
printf 'TZ=%s\n' "${TZ-unset}"
grep -n '^TZ=' /etc/environment ~/.config/environment.d/*.conf 2>/dev/null
systemctl --user show-environment | grep '^TZ=' || true
systemctl list-timers --all > ~/timers-before.txt
systemctl --user list-timers --all >> ~/timers-before.txt
crontab -l; sudo crontab -l; ls /etc/cron.d
```

`list-timers` shows what fires next, not why. A timer whose `OnCalendar=`
names a wall-clock time moves with the zone; one driven by `OnBootSec=` or
`OnUnitActiveSec=` does not. Read each definition before deciding what needs
pinning:

```sh
systemctl cat logrotate.timer
systemctl show -p TimersCalendar -p TimersMonotonic logrotate.timer
```

Make the steps below in order. Pin the machine schedules first, then move the
host zone, so no job runs at a shifted hour in between.

## 1. Pin systemd calendar timers to UTC

For each timer that must keep its UTC cadence, add a drop-in that repeats every
existing `OnCalendar=` expression with a ` UTC` suffix. The empty
`OnCalendar=` line clears the inherited list first; without it the new
expressions are added beside the old local ones and the timer fires twice.
Leave monotonic settings and everything else in the unit alone.

```sh
systemctl cat logrotate.timer           # note every OnCalendar= line
systemd-analyze calendar 'daily UTC'    # validate each pinned expression
sudo systemctl edit logrotate.timer
```

```ini
[Timer]
OnCalendar=
OnCalendar=daily UTC
```

Repeat for each calendar timer, then `sudo systemctl daemon-reload`. User
timers work the same way with `systemctl --user edit`.

**Check:** `systemctl show -p TimersCalendar logrotate.timer` lists only the
UTC expression, and `systemctl list-timers --all` shows the same next run, in
UTC, as `~/timers-before.txt`. After step 3, the next run is displayed in local
time but is still the same instant.

**Roll back:** delete the drop-in `systemctl edit` created,
`/etc/systemd/system/logrotate.timer.d/override.conf`, then
`sudo systemctl daemon-reload`. `sudo systemctl revert logrotate.timer` does the
same but also removes any other local drop-ins for that unit.

## 2. Keep cron on UTC

Cron schedules in the zone of its own daemon process. Pin that zone with a
drop-in on the service:

```sh
sudo systemctl edit cron.service
```

```ini
[Service]
Environment=TZ=Etc/UTC
```

The drop-in reaches cron only when the daemon restarts. A restart of cron is
normally safe, but do it in a quiet window or let the next reboot apply it:

```sh
sudo systemctl daemon-reload && sudo systemctl restart cron.service
```

Jobs started by cron inherit the daemon's `TZ`, so a job that should run in
local time needs its own `TZ=` in the command. Do not rely on `CRON_TZ` unless
you have confirmed the installed cron supports it; Debian and Ubuntu's
`cron 3.0pl1` does not document it.

**Check:** `systemctl show -p Environment cron.service` shows the setting, and
the live daemon has it:
`sudo tr '\0' '\n' < /proc/$(systemctl show -p MainPID --value cron.service)/environ | grep '^TZ='`.
Until the restart, the first check passes and the second does not.

**Roll back:** delete `/etc/systemd/system/cron.service.d/override.conf`,
run `sudo systemctl daemon-reload`, then restart cron in a quiet window.

## 3. Set the host zone

The system zone is the fallback for every process that has no `TZ` of its own,
including services and launches that skip PAM.

```sh
sudo cp -a /etc/timezone /etc/timezone.pre-local 2>/dev/null || true
sudo timedatectl set-timezone America/Los_Angeles
```

On some Ubuntu hosts `timedatectl` updates `/etc/localtime` but leaves the
legacy `/etc/timezone` file unchanged. If it still names the old zone, write
the new name into it with `sudoedit /etc/timezone`.

Leave NTP and the hardware clock alone. The RTC stays in UTC, and AWS request
signing, API timestamps and database instants are unaffected as long as the
clock itself is correct.

**Check:** `timedatectl` shows the new zone with `RTC in local TZ: no` and the
clock synchronized; `date` with `TZ` unset prints the local zone; and
`python3 -c 'from datetime import datetime; print(datetime.now().astimezone().isoformat())'`
prints the local offset.

**Roll back:** `sudo timedatectl set-timezone Etc/UTC`, and restore
`/etc/timezone` from the backup if you edited it.

## 4. Set TZ for login sessions and the user manager

The host zone covers most processes, but an explicit `TZ` makes the choice
visible and survives tools that read the environment before the zone file.

For PAM logins, add or replace the single `TZ` line in `/etc/environment`:

```sh
sudo cp -a /etc/environment /etc/environment.pre-local
sudoedit /etc/environment        # TZ=America/Los_Angeles
```

For the systemd user manager, which starts Herdr's server and holder and the
Telegram Control services, set it now and persist it. Inspect the file first if
it already exists.

```sh
systemctl --user set-environment TZ=America/Los_Angeles
install -d -m 0755 ~/.config/environment.d
printf '%s\n' 'TZ=America/Los_Angeles' > ~/.config/environment.d/60-timezone.conf
systemctl --user daemon-reload
```

`set-environment` lasts until the user manager stops; the `environment.d` file
is what the next user manager reads.

**Check:** in a new login shell, `printf 'TZ=%s\n' "$TZ"` prints the zone, and
`systemctl --user show-environment | grep '^TZ='` shows it.

**Roll back:** `sudo cp -a /etc/environment.pre-local /etc/environment`,
`rm ~/.config/environment.d/60-timezone.conf`,
`systemctl --user unset-environment TZ`, `systemctl --user daemon-reload`.

## 5. Herdr agent panes

Running processes keep the environment they started with, and some cache the
local zone. Existing Herdr panes, the Herdr server and the agents in them do
not change until they are restarted; fresh panes pick up the host zone and the
user manager's `TZ`. Prefer that path. It needs no template edits, and nothing
reinstalls it.

If a template needs an explicit override, put `env` in front of the program
and write the command value **unquoted**:

```yaml
command: /usr/bin/env TZ=America/Los_Angeles /home/me/.local/bin/claude --permission-mode auto
```

Herdr hands the value to the shell exactly as written, quotes included. A value
written as one quoted string, `command: "/usr/bin/env TZ=… …/claude"`, makes the
shell look for a single program whose name is the entire string, and the launch
fails with exit 127. `hc templates` shows the command as Herdr will run it.
Quoting a single path with no spaces is harmless. Keep each provider's existing
arguments, and keep any `herdr-account claude` prefix the installer added.

What the Telegram Control installer (`deploy/herdr-host.py install`) does to
these edits:

- **Codex templates:** `codex.md`, `codex-review.md` and `codex-writer.md`
  under `~/.config/herdr-core/templates/` are rewritten from
  `deploy/herdr-codex-template.md` on every install. A local `TZ=` prefix on a
  Codex template disappears at the next install or upgrade. The `codex`
  wrapper in `~/.local/bin` is regenerated the same way. Rely on the host zone
  and `environment.d` for Codex.
- **Claude template:** `claude.md` belongs to the host. The installer only puts
  `herdr-account claude` in front of the existing command, once, saving the
  original as `claude.md.before-herdr-account`. A `TZ=` prefix there survives
  reinstalls. If the command value is quoted, the installer refuses and asks you
  to add the prefix by hand.

**Check:** open a fresh Codex pane and a fresh Claude pane and ask each agent
to run `date '+%F %T %Z %z'` and `printf 'TZ=%s\n' "${TZ-unset}"`. Do this on
a Herdr server that has been restarted since step 4, as well as on the running
one, before deciding whether existing sessions need recycling.

**Roll back:** back up a template before you edit it, and restore the backup.
`hc templates` should then show the previous command.

## After the change

- Recheck `systemctl list-timers --all` against `~/timers-before.txt`, and
  cron's live `TZ` once it has restarted.
- Look for code that reads naive local time: log parsers, reports that split
  files by date, anything that compares `ls -l` output. Check them across
  midnight in both zones.
- Give AWS CLI and database time arguments an explicit offset or `Z`.

## Full rollback

Undo the steps in reverse: step 5's template backups, step 4's environment
files, `sudo timedatectl set-timezone Etc/UTC` and the `/etc/timezone` backup,
then, if you no longer want them, the cron and timer drop-ins. Restart the affected services and Herdr panes in a quiet
window and compare the timers with `~/timers-before.txt`.
