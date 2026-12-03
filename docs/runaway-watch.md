# runaway-watch (observe and log only)

`deploy/runaway-watch.py` watches memory and disk growth on a Linux bot, says
which agent started the work that is growing, and writes what it sees to its
log. That is all it does. It never signals or pauses a process, writes a
file, starts a process or sends a message. Its one output is one JSON object
per line on stdout, which systemd puts in the journal. It is one stdlib-only
Python file.

It exists because of the 2026-12-02 mmc-bot outage (8 CPUs, 32 GB, no swap).
Between 07:00 and 07:08 the host stopped answering at load 214. The kernel
OOM-killed a `gate job` Blender at 9.7 GB, which had grown about 1.4 GB/h for
seven hours, while four heavy gate runs and an ungated 3 GB ts-node dev
server also ran.

This is stage 1: see what it would flag on real hosts before anything acts on
it. Enforcement (stopping a runaway, holding the gate, messaging the owner)
is kept on a separate branch for later and is not part of this program.

## What it reads

Its only inputs are `/proc`, `/sys/fs/cgroup`, the gate's lease files
(`~/.local/state/resource-gate/*.json`, read only) and its own config.
Nothing it reads from agents or leases is acted on, and none of it is logged
as is (see "Event fields and privacy"). Log files are named in events, never
read. Only the first 4 KB of a process's command line is read.

| Every 5 s (light tick) | Every 30 s (full tick) |
| --- | --- |
| `MemAvailable + SwapFree` (headroom), memory and IO PSI, free space on `disk_path` | every process: stat, status (RSS + swap), cgroup, `write_bytes`; cmdline and `HC_TERMINAL_ID` once per process image |

Lease files are opened without following symlinks and without blocking. Only
a regular file of at most 16 KB is read. A FIFO, symlink, oversized or
malformed file is skipped. A lease needs an integer `pid` and a `started`
that is a finite number in a sane range, checked before it is converted.

**Units.** A process in a gate scope (`*.scope` or `*.service` directly under
`gate.slice` or `gate-background.slice`) belongs to that scope. Its size is
the cgroup's `memory.current` minus page cache, plus shmem and swap. Any
other process belongs to the tree below the nearest boundary: an agent (its
direct child starts the unit, so one test run with many workers is one
unit), pid 1, `systemd`, tmux, Herdr, `hc`, `sshd`, a change of user, or a
change of cgroup. A tree's size is the summed RSS plus swap of its processes.
Pages shared between them (forked workers, shared libraries) are counted
more than once. PSS from `smaps_rollup` would fix that, but reading it walks
every page table of every process every 30 s and takes each process's
memory-map lock, which is not cheap on a host that is already thrashing. So
each event carries `size_basis` saying which measure was used.

**Owner**, in order:

1. a gate scope: the gate lease whose holder pid is an ancestor of the scope,
   and that lease's terminal. The lease is trusted only if its `started` is
   after boot and its holder started no more than 1 s after it. A lease left
   by a recycled pid, or one that cannot be verified, is ignored;
2. `HC_TERMINAL_ID` from the process's own `/proc/<pid>/environ` (nothing
   else from the environment is kept);
3. the nearest `claude` or `codex` ancestor's `HC_TERMINAL_ID`;
4. otherwise unowned (with the uid).

## What it flags

Each unit's history (one sample per full tick) is fitted by least squares
over three windows. A new unit's first `startup_grace_min` (5 min) is left
out of every fit, so a test run whose workers take a few minutes to come up
is not "growing". A unit already running when the observer starts is dated
from its process start time.

| Growth class | Condition |
| --- | --- |
| steady leak | slope >= 0.5 GB/h over a full 60 min window, R² >= 0.9, size >= 10% RAM |
| sustained growth | slope > 1 GB/h over a full 10 min window, R² > 0.8, and the last 5 min still above half that |
| fast growth | slope > 0.5 GB/min over 5 min, R² >= 0.8, and the last 2.5 min still above half that |

Size alone never qualifies. `growth` in an event names the shortest window
that qualified, and `leak_fit` is added when the 60-minute leak fit also
holds.

- **Projected exhaustion.** For the host, headroom divided by the summed
  slopes of the growing units. For one unit, headroom divided by its own
  slope.
- **Runaway** means all three of: the unit is growing; it is larger than 15%
  of RAM, or its own slope exhausts the host within 60 min; and the
  projected exhaustion is under 60 min.

| Host level | Condition |
| --- | --- |
| critical | headroom < 5% of RAM, or memory PSI `full avg10` > 30% for 20 s |
| warn | projected exhaustion < 30 min, or memory PSI `full avg60` > 10% |

| Event | Condition |
| --- | --- |
| `notice` | a unit with a steady leak, or growing with projected exhaustion < 2 h |
| `warn` | a growing unit, and projected exhaustion < 30 min or the host at warn or critical |
| `would-stop` | a runaway while the host is critical, ranked by evidence: steady leak, then sustained, then fast growth, then slope (`rank` of `of`). The five highest-ranked get one each per tick; the rest are counted in `suppressed_events` and named in `suppressed_would_stops` |
| `would-stop-held` | a `would-stop` held by the hourly urgent cap, logged at once with only `unit`, `pid`, `rank` and `of` (about 160 bytes). It has its own cap, `max_would_stop_held_per_hour` (6), and the same per-unit dedup |
| `host-warn`, `host-critical` | the host level, its reasons and the ten largest units |
| `disk-notice`, `disk-warn`, `disk-critical` | free space projected to run out in < 2 h or < 30 min (10-minute fit), or under `stop_disk_free_gb` (3 GB). One event per level per low-disk episode for the whole host, listing the top writers from every unit |
| `scan-skipped` | memory PSI `full avg10` >= 20%: the full scan is skipped and the cached unit table used for up to 5 min |
| `tick-failed` | an exception, once per error type every 30 min: only its type, `during` (the event, or the tick, it broke) and `where` (`runaway-watch.py:<line>` of the last frame in this file). Never the message, which can quote anything the observer read. A failure to build one event does not stop the rest of the tick: the other units, the host, disk and would-stop events are still evaluated |
| `started` | at startup, with any config problems |

A `would-stop` names the one process it would have chosen (`target`): the
eligible member that grew most over the unit's qualifying window, if that
explains at least half of the unit's growth. Growth is tracked per pid,
start time and unit, so a recycled pid or a process that changes unit starts
from a new baseline. Agents, their shells, other users' processes, kernel
threads and the protected names (`sshd`, `tailscaled`, `systemd*`,
`journald`, `postgres`, `hc`, `herdr*`, `tmux`, `claude`, `codex`, the gate,
the observer, and the config's `protected` patterns) are never named. When
nothing qualifies, `no_target` says why.

Disk is a host episode: it starts at the first disk notice, warn or critical
and ends when free space is out of all three. Each level is logged once per
episode. The event lists the top writers by `/proc/<pid>/io` `write_bytes`
rate (at least 2 MB/s, up to three, from any unit), with each writer's unit
and owner, and the top writer's open directories, including deleted-but-open
files such as Chrome's `/dev/shm`. `write_bytes` counts
writes to every filesystem, so this is evidence, not proof, and the event
says so.

## How often it logs

- The same event for the same unit (or the host) at most once every
  `event_repeat_min` (30 min). Disk levels are once per episode, as above.
- At most `max_events_per_hour` (60) events in any hour, across the host.
  `would-stop` and `host-critical` do not count toward that cap; they have
  their own, `max_urgent_events_per_hour` (10). The first `would-stop` and
  the first `host-critical` in any hour are logged even when that cap is
  full, so a real emergency is never silent.
- At most five `would-stop` events per tick, for the five highest-ranked
  runaways.
- Events over a cap are dropped. The next event that is logged carries
  `suppressed_events`: for each event kind, the number of distinct events
  held back. A held `would-stop` is also named there, in
  `suppressed_would_stops`, by `unit` and `pid` only (up to 20). The
  would-stops beyond the fifth in a tick are held before the first five
  are logged, so they are named in the same tick.
- A `would-stop` held by the urgent cap is named in the same tick by a
  `would-stop-held` line: `t`, `event`, `host`, `unit`, `pid`, `rank` and
  `of`, nothing else. The same unit gets at most one such line every
  `event_repeat_min`, and at most `max_would_stop_held_per_hour` (6, at most
  12) are logged in any hour. Held lines past that are counted in the next
  ordinary or urgent event's `suppressed_events`. A held line neither
  carries nor clears those counts, so it stays small.
- An event's fields (command summaries, cwd, open files) are read only when
  the event is actually logged. If building them fails, nothing is recorded
  as sent, so the event is tried again.
- Every line is at most 4096 bytes and valid JSON, far under journald's
  48 KB `LineMax`, so a record is never split. A record that would be longer
  is cut in stages and says `"clipped": true`. `t`, `event`, `host`,
  `level`, `unit`, `pid`, `rank`, `of` and `reasons` are kept exact. Every
  other string is cut, first to 512 characters, then 96, then 48. Only then
  are lists (`units`, `writers`, `suppressed_would_stops`,
  `open_directories`) cut to their first 10, 5 and then 3 entries, with
  strings at 24. If even that does not fit, only the exact fields above
  are kept. A record with pathological values in those fields is cut to its
  time, event and host. With every agent-controlled string at its longest,
  the tests measure a `host-critical` with ten rows of the longest commands
  at 4954 bytes, logged as 2469 with all ten rows and commands cut to 96
  characters. A `would-stop` naming 20 held would-stops with 255-character
  unit names is 8287 bytes, logged as 3200 with all 20 pids. The longest
  unclipped line is a 3622-byte `disk-critical`.
- The program keeps no history of what it logged beyond the dedup times;
  the event list exists only when tests ask for one.

**Worst case per day.** In any hour, at most 60 ordinary lines, 11 urgent
lines (10, plus the hour's first `host-critical` once `would-stop` has filled
the cap) and 6 `would-stop-held` lines, so 77. A start adds one `started`
line, so a normal hour logs at most 78. That is 1848 lines a day plus
`started`. At the 4096-byte clip that is 7.6 MB a day, the bound (it was
26.2 MB with the 15 KB clip). A held line is under 400 bytes even with a
255-character unit name, so the real ceiling is 7.0 MB. The outage replay
below produces 14 lines in seven hours.

**Crash loop.** The caps live in memory, so every start resets them and
the first tick after a restart can log `host-critical` again. Until a
restarted observer has about four minutes of samples no unit can show
growth, so it can log only `started`, the host levels, `scan-skipped`,
`tick-failed` and the disk levels. The unit bounds the loop two ways. `RestartSec=30` allows at most 2880 starts a day.
`LogRateLimitIntervalSec=1h` with `LogRateLimitBurst=25` makes journald
drop this unit's lines past 25 an hour times a factor (it logs how many it
dropped). journald multiplies the burst by a factor that grows with the
log2 of its free space, at most 4 with its default size limits (stated
from systemd's source, not yet checked on a bot). So the hard bound is 100
lines an hour, 2400 lines a day, 9.8 MB at the 4096-byte clip. A normal
hour logs at most 78, which fits at factor 4; at a lower factor journald
drops the lines past the limit, so a busy hour can lose events. The likely
shape, a crash on every first tick during an emergency, is a `started`
line (about 140 bytes) and a `host-critical` every 30 s: 240 lines an
hour, of which journald keeps at most 100. With the tests' longest
commands that `host-critical` is logged at 2469 bytes, so at most 5.9 MB a
day; if journald's factor is 1, it keeps 25 lines an hour, at most 2.5 MB a
day at the clip. No `would-stop` or `would-stop-held` can appear in that
loop, because a unit needs minutes of samples to show growth. With the earlier
`RestartSec=5` and no journald limit that shape was 88 MB a day.

## Event fields and privacy

The journal and syslog keep these lines for weeks and root and the `adm`
group can read them, so the observer logs no argument values (one narrow
exception is listed below), environment values or full paths. It does not try to recognise secrets; it leaves out
values. Names do appear: a program's, a script's or module's last path
component, a subcommand, an option's name, a directory's last component,
each only if it is a plain name.

Unit events carry `unit`, `unit_kind`, `pid` and `command` of the unit's
root, `cwd`, `owner` and `owner_via`, `size_bytes`, `peak_bytes`, `pct_ram`,
`size_basis`, `growth`, `slope_gb_h`, `window_min`, `r2`,
`projected_exhaustion_min`, and the host's memory and PSI. `top_process` is
the unit's largest process (by RSS + swap) as `pid` and `command`, so a unit
whose root is an agent's tool shell (`zsh -c source (+1 arg)`) still names
the worker that grows. A gate-scope unit
adds `lease` (pool, slot, job name, age) and, for a `gate job`, the name of
its log file and its `journalctl` command.

- **Commands** (a unit's `command`, `units[].command` in host events,
  `target.command` in `would-stop`, `writers[].command` in disk events) are
  summaries: the program's name; for an interpreter or runner (`python*`,
  `node`, `bun`, `deno`, `ruby`, `perl`, `bash`/`sh`/`zsh`/`dash`/`ksh`,
  `npx`/`bunx`/`pnpx`/`uvx`, `npm`/`pnpm`/`yarn`, `uv`, `poetry`, `pipx`)
  the name of its script, `-m` module or subcommand (`npm run dev`,
  `uv run pytest`) and, for `bash -c`, the first command in the string; the
  names of up to eight options without values (`--foo=bar` is `--foo`,
  `-pSECRET` is `-p`); and a count of every other argument:
  `node jest --runInBand (+3 args)`. A name is logged only if it is at most
  64 characters of letters, digits, `_`, `.`, `+` and `-`, and only its
  last path component. A process with no command line (a kernel thread) is
  `[comm]` under the same rule, else `[?]`.
  - After an option that may take a value (any option not known to be a
    flag), nothing more is named, so an option's value is never taken for
    the script.
  - A `bash -c` string names its first word only after plain assignments
    (`NAME=` followed by letters, digits and `_.,:/@%+-`), and only if that
    word is made of letters, digits and `_.+/-` alone. Any other first word
    names nothing: a quote, `$`, a backtick or a backslash can hide a space,
    so a quoted value can still be running (`PASSPHRASE='a b c' gpg` is
    `bash -c (+1 arg)`), and a redirection (`>/tmp/f prog`), `;`, `~`, `?`,
    or an `=` outside a plain assignment (`K+=v`, `arr[0]=v`,
    `DIR=~/x make`) would make a value the word's last part.
  - A shell option cluster with `s` anywhere (`bash -s`, `sh -xs`) reads
    the script from stdin, so no argument after it is named, even past
    `--`: `bash -s -- ARG` is `bash -s (+1 arg)`.
  - A runner names one verb and the argument after it, never a second
    verb's: `npm run dev` is named, `npm run task ARG` is
    `npm run task (+1 arg)`.
  - An option cluster that contains a code letter anywhere (`c` for shells,
    `e`/`E` for perl and ruby, `c`/`m` for python) is that option:
    `perl -pe CODE` is `perl -p (+1 arg)`. A cluster of known flags between
    `-c` and the code (`bash -c -l CODE`) leaves the code expected, so the
    code is never named as a script.
  - The interpreter's flag letters count only until its first non-option
    argument. After that a short option shows only `-` and its first
    letter: `bash deploy.sh -pSECRET` is `bash deploy.sh -p`. Before it a
    cluster shows at most four letters (`bash -euxo`).
  - A code or module argument still expected after `-c`, `-e` or `-m`
    stays expected past `--`, a long option (`--norc=1`) or an unknown
    option, and is then hidden whole, so `bash -c -- 'x/SECRET'` is
    `bash -c (+1 arg)`. For `python*`, `perl`, `ruby` and `node`, the
    argument after a code option is the code even when it starts with a
    dash: `python3 -c --x=1 a/SECRET` is `python3 -c (+2 args)`.
  - The resource gate (`deploy/resource-gate.py`) holds a byte-identical
    copy of this summarize block, less the watcher-only `INTERPRETERS`,
    `last_part` and `gate_scope`. The gate's cross-copy test compares the
    source text and the output, so both must change together.
  - The one value that can appear is one that starts with `--` and is
    itself shaped like an option name (up to 33 characters of letters,
    digits, `.`, `_` and `-`), which it then shows as.
- **Paths** are their last component, at most 64 characters: `cwd` is
  `render` for `/home/ubuntu/work/render`; `unit` is the gate scope's
  systemd name (`run-r2001.scope`) or `tree:<pid>:<start>`;
  `open_directories` are the directory names with counts (`out (3)`,
  `shm (deleted files) (1)`); `log` is the job's log file name
  (`render.log`, in `~/.local/state/resource-gate/jobs/`).
- **Lease fields**: `pool` only if it is a plain name, and the job `name`
  (with `log` and `journal`) only if it is shaped like a gate job name
  (`[A-Za-z0-9][A-Za-z0-9_.-]{0,40}`, the gate's own rule); otherwise null.
- `owner` is `HC_TERMINAL_ID`, kept only if it is shaped like a terminal id.
- Each field costs time linear in its input. The tests time every
  agent-controlled field at 4 KB and at 500 bytes in six pathological
  shapes; on the owner's Mac the slowest 4 KB input costs 0.15 ms. (The
  redaction patterns this replaced took 430 ms on a 4 KB `--a--a…` path.)
- Lines are written with `json.dumps(ensure_ascii=True)`, so control
  characters arrive escaped and every event is exactly one line.

## Service unit

`deploy/runaway-watch@.service` is a system unit with `User=%i`, enabled as
`runaway-watch@ubuntu`. Run as `ubuntu`, it can read the agents' `/proc`
entries; other users' processes are visible but never named as targets.

- `ExecStart=/usr/bin/python3 -I …`: isolated mode ignores `PYTHON*`
  variables and the user's site-packages, and does not put the script's
  directory first on the import path.
- `OOMScoreAdjust=-1000` and `Nice=-5` are applied by the system manager
  before it switches user, so the observer outlives the pressure it reports.
  They are safe here only because it starts no child process that could
  inherit them; the tests check the source cannot start one.
- `MemoryHigh=192M` and `MemoryMax=256M` bound the observer itself
  (reclaim, then the OOM kill), and `LimitCORE=0` means a crash never writes
  a core dump of memory that held command lines.
- `Type=notify` with `WatchdogSec=60`: it reports ready and pings the
  watchdog over the notify socket (stdlib `socket`), so a hung tick restarts
  it.
- `Restart=always` with `RestartSec=30`, and `LogRateLimitIntervalSec=1h`
  with `LogRateLimitBurst=25`: a crash loop restarts at most every 30 s
  and journald keeps at most 25 of its lines an hour times its free-space
  factor (at most 4), so at most 100; see **Crash loop** above. The two `LogRateLimit`
  settings need systemd 240 or later (Ubuntu 20.04 ships 245); an older
  systemd ignores them with a warning.
- No listener, `NoNewPrivileges`, `ProtectSystem=full` and related
  hardening. It needs no `XDG_RUNTIME_DIR` and no user session.

**Hardening to try on the bot during install.** These are not in the unit
yet because none has been tried on a bot. Add them one at a time in a
drop-in (`sudo systemctl edit runaway-watch@ubuntu`), restart, and check
that `started` and later events still appear:

- `ProtectSystem=strict` (the observer writes nothing);
- `PrivateNetwork=yes` (it needs no network; the notify socket is a Unix
  socket, which this still allows);
- `SystemCallFilter=@system-service` with `SystemCallErrorNumber=EPERM`;
- `ProtectHome=read-only` (it reads lease files under the user's home);
- `RestrictAddressFamilies=AF_UNIX`, `MemoryDenyWriteExecute=yes`,
  `CapabilityBoundingSet=` (empty).

If `once` or the unit stops seeing other processes' `/proc` entries, the
setting that did it is too strict for this observer.

The code and config are root-owned (`/usr/local/lib/runaway-watch/`,
`/etc/runaway-watch/config.json`). The config is opened once without
following symlinks; that descriptor is checked (regular file, at most 64 KB,
owned by root or the service user, not group- or world-writable) and then
read. Its contents are checked against a schema with bounds. Any problem
means the built-in defaults, and the `started` event lists the problems.

## Install (not done by this change)

On each bot, from a checkout:

```sh
sudo install -D -o root -g root -m 0755 deploy/runaway-watch.py /usr/local/lib/runaway-watch/runaway-watch.py
sudo install -D -o root -g root -m 0644 deploy/runaway-watch@.service /etc/systemd/system/runaway-watch@.service
sudo install -D -o root -g root -m 0644 deploy/runaway-watch.example.json /etc/runaway-watch/config.json
sudo -u ubuntu /usr/bin/python3 -I /usr/local/lib/runaway-watch/runaway-watch.py check-config
sudo -u ubuntu /usr/bin/python3 -I /usr/local/lib/runaway-watch/runaway-watch.py once | jq   # one scan
sudo systemctl daemon-reload
sudo systemctl enable --now runaway-watch@ubuntu.service
```

Check, in the `once` output, that no unit is rooted at the `hc` holder or
core. `hc` is a boundary that cuts process trees into units. If the real
process is not recognised as `hc` (it is matched on the command name, and
on the script name when an interpreter runs it), every agent session it
started is lumped into one unit headed by it:

```sh
sudo -u ubuntu /usr/bin/python3 -I /usr/local/lib/runaway-watch/runaway-watch.py once \
  | jq -c 'select(.event == "unit") | {pid, processes, command}'
ps -o pid,args -p "$(pgrep -d, -f '(^|/)hc( |$)')"     # the hc processes, to compare against
```

No row should have an `hc` pid, or a command that is the `hc` core, with
more than a handful of `processes`. If one does, add its name to the
`MANAGERS` list in the code before relying on the attribution.

## Reading its log

```sh
journalctl -u runaway-watch@ubuntu -o cat | jq
journalctl -u runaway-watch@ubuntu -o cat -f | jq 'select(.event != "started")'
journalctl -u runaway-watch@ubuntu -o cat --since today \
  | jq -c 'select(.event == "would-stop") | {t: (.t | todate), unit, owner, target, no_target, reasons}'
```

`-o cat` prints only the message, which is the JSON object. If Python ever
prints a traceback outside a tick, `jq -R 'fromjson? // empty'` skips the
non-JSON lines.

## Undo

```sh
sudo systemctl disable --now runaway-watch@ubuntu.service
sudo systemctl reset-failed runaway-watch@ubuntu.service    # clears a failed state; harmless if none
sudo rm /etc/systemd/system/runaway-watch@.service
sudo systemctl daemon-reload
sudo rm -r /usr/local/lib/runaway-watch /etc/runaway-watch
```

It leaves nothing else behind: no state files, no gate changes.

## Other platforms

It runs on Linux only. Elsewhere, `run` and `once` print one `unsupported`
event and exit with status 2.

## Verification

`tests/test_runaway_watch.py` builds fake `/proc`, `/sys/fs/cgroup`, PSI and
meminfo trees on disk and runs the real parsers against them. Every event
goes through the real stdout logger. It covers:

- attribution order, grouping, lease trust and hostile lease files;
- steady tsc, postgres and dev servers never flagged; the 10%-of-RAM leak
  notice;
- pressure with no runaway: a `host-critical` event and no `would-stop`;
- `would-stop` naming one process, every candidate in the same tick in
  order of evidence, protected processes never named, a target that must
  explain the growth, the startup grace (first fast-path target 570 s after
  a unit appears) and a startup ramp never outranking a leak;
- disk events with the writers in order;
- the per-unit and per-hour caps, the separate urgent cap and its
  first-of-each-kind exception, five `would-stop` events per tick, suppressed
  counts by kind, held would-stops named by unit and pid (in the same tick
  past the fifth, and in the same tick by `would-stop-held` lines under the
  urgent cap, at most six such lines an hour with the rest counted), disk
  episodes, a failed build recording nothing, and fields built only for
  logged events;
- adversarial maximal events (every agent-controlled string at its longest,
  in characters JSON escapes to six bytes: a `host-critical` with ten rows,
  a `disk-critical` with three writers and their open directories, a
  `would-stop` with `top_process` that also names 20 held would-stops with
  255-character unit names) each at most 4096 bytes, valid JSON, with
  `event`, `unit`, `pid`, `level`, `reasons`, `rank` and `of` exact and
  every row, writer and held pid kept;
- command summaries: expected summaries for common commands, no argument
  value from 18 placements of 7 secret shapes (positional, after an unknown
  option, attached, in a `bash -c` string, in a URL), none from quoted
  shell assignments, a flag, `--` or long option between `-c`/`-e` and
  the code, an option
  cluster after the script or a `[comm]` that is not a plain name, a unit's
  largest process named in `top_process`, only 4 KB of the command line
  read; paths logged by their last component; and each
  agent-controlled field costing linear time at 4 KB;
- config validation (including JSON nested past the parser's depth on
  Python 3.9) and the unit file's settings, including the crash-loop
  bound;
- an allow-list over the module's syntax tree, and a test that appending
  each of 25 hostile constructs to a copy of the source makes it fail:
  - imports: exactly `import` of `argparse`, `collections`, `fnmatch`,
    `gc`, `json`, `math`, `os`, `re`, `signal`, `socket`, `stat` (only as
    `statmod`), `sys` and `time`, plus `from __future__ import annotations`
    and `from pathlib import Path`; no other `from` import or alias;
  - `os`, `socket`, `signal` and `sys` appear only as the base of an
    allowed attribute (`sys` only `platform`), never assigned, passed or
    subscripted; `os.path` only `basename`/`dirname`, `os.environ` only
    `get`;
  - `.open` only as `os.open` (flags exactly
    `O_RDONLY|O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC`) or the builtin with a
    literal `"rb"`;
  - `socket.socket` only as `(socket.AF_UNIX, socket.SOCK_DGRAM)`, and
    `sendto` only as `self.sock.sendto(..., self.address)`;
  - no method that writes, deletes, connects or starts a process; no
    `getattr`, `hasattr`, `delattr`, `exec`, `eval`, `compile`,
    `__import__` or `.modules`; `setattr` only on `self`.

  `hc` appears only as a process name to recognise;
- no token-shaped literal in the test file (fixtures are built at runtime).

**Outage replay** (`OutageReplayTest`, revision R1). The trace runs from
00:00 to 07:08:50 in 5 s steps:

- Blender grows linearly from 0.4 GB at 00:12 to 9.7 GB at 07:08;
- four agents, Herdr, postgres at 1.3 GB, and the ungated ts-node at 3.0 GB;
- a gated tsc at 2.4 GB from 05:40, and gated jest runs at 06:15, 06:35 and
  06:58;
- `MemAvailable` reaching about 0 at 07:08, and memory PSI driven by
  headroom.

| Event | Time | Cause |
| --- | --- | --- |
| `notice` for Blender (owner t1) | 02:17:30 | Blender passes 3.2 GB (10% of RAM) with more than 60 min of R² ≈ 1 growth |
| `warn` for Blender, and `host-critical` | 06:59:40 | the last jest run takes headroom under 5% of RAM; Blender is projected to exhaust memory in 71 min, so it is not yet a runaway |
| `would-stop` naming pid 2001, Blender | 07:00:00 | headroom 1.0 GB, Blender projected to exhaust it in 43 min |

Nothing else is ever flagged or named. With each jest run's workers started
90 s apart, the times are 02:17:30, 07:00:20 and 07:01:45, and no test run
is counted as growing.

Not verified: a run on a real bot.
