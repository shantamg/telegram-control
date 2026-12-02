# runaway-watch

`deploy/runaway-watch.py` watches memory and disk growth on a Linux bot and
says which agent started the work that is growing. Only when enforcement is
switched on, it stops a clear memory runaway before the host runs out. Disk
pressure is only ever reported, plus the gate hold. It is one stdlib-only
Python file. It ships **report-only**: with `enforce_signals` and
`enforce_hold` off (the defaults), it logs and messages what it WOULD do and
changes nothing.

It exists because of the 2026-12-02 mmc-bot outage (8 CPUs, 32 GB, no swap).
Between 07:00 and 07:08 the host stopped answering at load 214. The kernel
OOM-killed a `gate job` Blender at 9.7 GB, which had grown about 1.4 GB/h for
seven hours, while four heavy gate runs and an ungated 3 GB ts-node dev
server also ran.

## What it reads

Its only inputs are `/proc`, `/sys/fs/cgroup`, the gate's state directory
(`~/.local/state/resource-gate/`) and its own config. It treats text from
agents and gate leases as data to show (redacted). It never acts on that
text. Log files are named in reports, never read. The watchdog keeps no state
files of its own.

Every state file it reads (gate leases and the hold flag) is read the same
way. The reader opens it without following symlinks and
without blocking. It accepts only a regular file, and reads a bounded number
of bytes (leases 16 KB, the hold 4 KB). A FIFO, symlink, oversized or
malformed file is skipped. A lease needs an integer `pid` and a `started`
that is a finite number in a sane range, checked before it is converted.

| Every 5 s (light tick) | Every 30 s (full tick) |
| --- | --- |
| `MemAvailable + SwapFree` (headroom), memory and IO PSI, free space on `disk_path` | every process: stat, status (RSS + swap), cgroup, `write_bytes`; cmdline and `HC_TERMINAL_ID` once per process image |

**Units.** A process in a gate scope (`*.scope` or `*.service` directly under
`gate.slice` or `gate-background.slice`) belongs to that scope. Its size is
the cgroup's `memory.current` minus page cache, plus shmem and swap, so a
render that writes large files is not counted as growth. Any other process
belongs to the tree below the nearest boundary: an agent (its direct child
starts the unit, so one test run with many workers is one unit), pid 1,
`systemd`, tmux, Herdr, `hc`, `sshd`, a change of user, or a change of
cgroup. Its size is the summed RSS plus swap.

**Owner**, in order:

1. a gate scope: the gate lease (`~/.local/state/resource-gate/*.json`) whose
   holder pid is an ancestor of the scope, and that lease's terminal. The
   lease is trusted only if its holder is the process that wrote it: the
   lease's `started` is after boot (`btime`), and the holder started no more
   than 1 s after it (clock-tick rounding). A lease left by a recycled pid,
   or one that cannot be verified, is ignored, and attribution falls through
   to the next rule. Since reports carry no log contents, the residual risk
   of a wrong lease is only a wrong owner name;
2. `HC_TERMINAL_ID` from the process's own `/proc/<pid>/environ`;
3. the nearest `claude` or `codex` ancestor's `HC_TERMINAL_ID`;
4. otherwise unowned (uid and redacted command).

## When it acts

Each unit's history (one sample per full tick) is fitted by least squares
over three windows.

A new unit's first `startup_grace_min` (5 min) is startup, not growth. Those
samples are left out of every fit, so a test run whose workers take a few
minutes to come up is not "growing". A unit already running when the
watchdog starts is dated from its process start time, so it gets no grace.

The grace delays the fast path. The earliest a new unit can be a fast-growth
stop target is about 9.5 min after it appears: the 5 min grace, then a
5-minute fast window that the fit accepts once it covers all but 1.5 full
ticks (45 s), rounded up to the next full tick. `SecondReviewTest` pins this
at 570 s. The host-level hold still applies during that time.

| Growth class | Condition |
| --- | --- |
| steady leak | slope >= 0.5 GB/h over a full 60 min window, R² >= 0.9, size >= 10% RAM |
| sustained growth | slope > 1 GB/h over a full 10 min window, R² > 0.8, and the last 5 min still above half that |
| fast growth | slope > 0.5 GB/min over 5 min, R² >= 0.8, and the last 2.5 min still above half that |

Size alone never qualifies. Postgres at 1.3 GB and a steady 2.4 GB `tsc` are
not growing, so they are never flagged.

- **Projected exhaustion.** For the host, headroom divided by the summed
  slopes of the growing units. For one unit, headroom divided by that unit's
  own slope. A new job's step up in memory is not counted as growth. Step-ups
  are covered by the headroom and PSI limits below.
- **Runaway** means all three of: the unit is growing; it is larger than
  15% of RAM, or its own slope exhausts the host within 60 min; and the
  projected exhaustion is under 60 min.

| Host level | Condition |
| --- | --- |
| STOP | headroom < 5% of RAM, or memory PSI `full avg10` > 30% for 20 s |
| WARN | projected exhaustion < 30 min, or memory PSI `full avg60` > 10% |

| Unit stage | Condition | Who hears |
| --- | --- | --- |
| NOTICE | a steady leak, or growing with projected exhaustion < 2 h | owner (once) |
| WARN | growing, and projected exhaustion < 30 min or the host at WARN or STOP | owner and coordinator |
| STOP | a runaway while the host is at STOP | owner and coordinator; with `enforce_signals`, SIGTERM, then SIGKILL 10 s later |

- **Who gets stopped.** At most one process per 60 s. Runaways are tried in
  order of evidence: an hour-long steady leak first, then 10-minute growth,
  then the fast path, then slope. With enforcement on, a candidate whose
  SIGTERM is declined (it is gone, moved or now protected; see the safety
  rules) does not use up the 60 s. It is not retried until the next scan,
  and the next candidate is tried in the same tick.
  - The target is one process: the eligible member that grew most over the
    unit's qualifying window. Growth is tracked per pid, start time and
    unit. A recycled pid, or a live process that moves into another unit (or
    leaves and comes back), starts from a new baseline, so only growth while
    continuously in that unit counts.
  - That process must explain at least half of the unit's growth. If none
    does (for example, the growth is in a protected child), nothing is
    killed and the unit is reported.
  - A unit is never stopped wholesale and never for its size alone.
  - Agents, their shells and the protected names are never stopped.
- **Pressure with no runaway** (several ordinary test runs at once). When the
  host reaches WARN or STOP, the watchdog never kills anything. It writes
  `~/.local/state/resource-gate/hold.flag` (`{reason, until, set_by,
  set_at}`) only with `enforce_hold`. It refreshes `until` (10 min) while
  pressure lasts and removes the flag after 2 min below WARN. The hold is
  also set while a runaway is being handled. Only the hold notification to
  the coordinator speaks for the hold; unit reports never mention it.
- **Disk is report-only.** Nothing is ever signalled, paused or deleted for
  disk. Free space on `disk_path` is fitted over 10 min.
  - When the projected time to full is under 2 h (NOTICE) or 30 min (WARN),
    or free space is under `stop_disk_free_gb` (3 GB, STOP), the watchdog
    reports the top writers by `/proc/<pid>/io` `write_bytes` rate (at least
    2 MB/s, up to three) to the top writer's owner. WARN and STOP also go to
    the coordinator.
  - The report says this is evidence, not proof: `write_bytes` counts writes
    to every filesystem, not just `disk_path`.
  - Under 3 GB free, the gate hold is set as for memory pressure (with
    `enforce_hold`), and announced by the hold notification.
  - Every disk report lists the writer's open directories, including
    deleted-but-open files such as Chrome's `/dev/shm`, and, if configured,
    `du` of `du_dirs` run every 10 min at idle IO priority.
  - The disk candidate is reassessed only when the unit table changes or
    free space crosses the stop line, not every 5 s.

### Safety rules in the code

- **A fresh check before each signal (R3).** Before SIGTERM it calls
  `os.pidfd_open(pid)`. Then, with the pidfd held, it re-reads the process.
  The same check runs again right before the SIGKILL 10 s later, through the
  same pidfd. It declines the signal and reports why unless all of these
  still hold:
  - the start time (`/proc/<pid>/stat` field 22) and argv are those
    observed;
  - it is not protected, judged on its fresh `comm`, uid and argv, and on a
    fresh read of its parent for the agent-shell rule;
  - it is still in the selected unit: the same gate scope in
    `/proc/<pid>/cgroup`, or for a process tree, the unit's root still among
    its freshly read ancestors in the same cgroup.

  Signals go through `signal.pidfd_send_signal`. So a target that exec'd
  something else, moved to another unit, was renamed to a protected name, or
  whose parent became an agent, is not signalled.
- **Report-only really is.** With `enforce_signals` off, nothing is ever
  signalled. `once` builds an observe-only watchdog with no hold changes and
  no signals.
- **The hold notification is the one source of truth.** It reports each
  real outcome:
  - `hold set`;
  - `would hold (report-only)`;
  - `hold FAILED: <error>`, retried every 60 s, also when the refresh of an
    adopted hold fails;
  - `hold cleared`;
  - `clear FAILED: <error>`, retried every 60 s until it is cleared.

  It also says that a hold only affects new gate admissions; running work is
  untouched.
- **A hold survives a restart.** A hold left by an earlier run is not
  cleared at startup. When enforcing, the first decision adopts it only if it
  is ours and its `until` is valid and within the next hour. An adopted hold
  is refreshed while the pressure lasts and cleared after 2 min of calm. Any
  other hold, and every hold in report-only mode, is left to expire.
- **Protected.** `sshd`, `tailscaled`, `systemd*`, `journald`, `postgres`,
  `hc`, `herdr*`, `tmux`, `claude` and `codex` processes and their direct
  shells, the gate, the watchdog and its ancestors, kernel threads, every
  process of another user, and the config's `protected` patterns (fnmatch on
  the command name and argv[0] or argv[1] basename).

## Messages and privacy (R4)

Each report gives:

- what: pid, redacted command, cwd, gate scope and lease, owner and how it
  was found, and for a gate job the path of its log
  (`~/.local/state/resource-gate/jobs/<name>.log`, or the `journalctl`
  command). The log's contents are never read or sent;
- why: size and percentage of RAM, slope, window and R², headroom, PSI,
  projected exhaustion;
- the peak size;
- for a NOTICE caused by a leak, the 60-minute fit;
- how to rerun the work: a memory cap, smaller batches,
  `--runInBand` or `--maxWorkers`, or waiting for room.

Reports go out through `hc send <terminal> <text>`. The calls are queued and
sent by one background thread, so a stop never waits on a message. A report
also goes to `coordinator` when the owner's agent is gone, has used no CPU
for 10 min, or fails to receive it. Everything is logged to the journal.

- From `/proc/<pid>/environ` only `HC_TERMINAL_ID` is kept. The rest is
  discarded at once and never logged.
- Commands are redacted before they leave the process.
  Commands are redacted one argument at a time before joining, so a value
  with spaces in it (`--password 'two words'`, `API_TOKEN=a b c`) is hidden
  whole. Redacted forms:
  - `name=value`, `name: value` and `--flag value` where the name contains
    token, secret, key, password, passwd, auth, credential, cookie or
    session, and `mysql -pSECRET`;
  - Bearer and Basic credentials;
  - `user:pass@` in URLs;
  - `AKIA…`, `sk-…`, `ghp_…`/`github_pat_…` and `xox…` tokens, and JWTs;
  - hex strings of 32 or more characters, and mixed-case base64 strings of
    32 or more characters, with or without digits;
  - mixed-case strings of 32 or more base64 characters that contain `/` or
    `+` and no digits. A run that starts with `/` or `~` and has no `+` is
    kept as a path.

  On macOS, `ps` loses argument boundaries, so reports show only the
  executable name.
- A gate job's log path is given only when its job name passes redaction
  unchanged.
- NUL and every C0 and C1 control character except newline and tab
  (including U+009B, the one-byte CSI) are stripped from every message. The
  sender thread survives any error in one message, and the main loop
  restarts it if it ever dies.

## Privilege (R6)

There is no root daemon. On the bots, every agent, test run, dev server and
gate job runs as `ubuntu`. A process running as `ubuntu` can read their
`environ`, `io` and `fd` entries and signal them without any capability. The
processes that must survive (`sshd`, `postgres`, `tailscaled`, `systemd`)
run as other users, so this process cannot signal them at all. That is a
safety property the watchdog gets for free.

The unit is a **system** unit with `User=%i`
(`deploy/runaway-watch@.service`, enabled as `runaway-watch@ubuntu`), not a
`systemd --user` unit. The system manager, as root, applies
`OOMScoreAdjust=-1000`, `Nice=-5` and `IOSchedulingClass=realtime` before
switching to the user. An unprivileged user manager may only raise
`oom_score_adj`, never lower it, and cannot set a negative nice value or
realtime IO. A system unit also sits in `system.slice`, outside the user
slice whose memory it watches. `MemoryMin=64M` and `CPUWeight=1000` keep it
scheduled. `WatchdogSec=60` with `sd_notify` over a stdlib socket restarts
it if a tick hangs.

The unit opens no listening port and runs with `NoNewPrivileges`,
`ProtectSystem=full` and related hardening.

The code and config are root-owned (`/usr/local/lib/runaway-watch/`,
`/etc/runaway-watch/config.json`), so agents cannot change the switches or
the protected list. At startup the config is opened once without following
symlinks. That descriptor is checked and then read, so the file checked is
the file parsed. It must be a regular file of at most 64 KB, owned by root or
by the service user, and not group- or world-writable. Its contents are
checked against a schema with bounds and cross-checks. Any problem means it
starts anyway on the built-in defaults, which are report-only, and logs why.

The watchdog does as little as possible in its loop:

- The light tick reads four small files and calls one `statvfs`.
- The command line and environment are read once per process image.
- When memory PSI `full avg10` is at or above 20%, it skips the full scan
  and acts on the cached unit table for up to 5 minutes.
- The stop path is a pidfd open, two `/proc` reads and one syscall.

## Install (not done by this change)

On each bot, from a checkout:

```sh
sudo install -D -o root -g root -m 0755 deploy/runaway-watch.py /usr/local/lib/runaway-watch/runaway-watch.py
sudo install -D -o root -g root -m 0644 deploy/runaway-watch@.service /etc/systemd/system/runaway-watch@.service
sudo install -D -o root -g root -m 0644 deploy/runaway-watch.example.json /etc/runaway-watch/config.json
sudoedit /etc/runaway-watch/config.json        # set "coordinator" (mmc-bot: akasha-master's hc terminal)
sudo -u ubuntu /usr/bin/python3 /usr/local/lib/runaway-watch/runaway-watch.py check-config /etc/runaway-watch/config.json
sudo -u ubuntu /usr/bin/python3 /usr/local/lib/runaway-watch/runaway-watch.py once     # one scan, acts on nothing
sudo systemctl daemon-reload
sudo systemctl enable --now runaway-watch@ubuntu.service
journalctl -u runaway-watch@ubuntu -f
```

The `gate` that honours the hold flag comes from the same PR
(`deploy/resource-gate.py`, installed by `herdr-host.py install` as before).
An older gate ignores `hold.flag`.

**Turning on enforcement**, after a period of report-only logs that look
right:

1. Set `"enforce_hold": true` and restart the unit.
2. Later, set `"enforce_signals": true` and restart again.

Every threshold above is a config key; `check-config` prints them all.

**systemd-oomd backstop** (optional; it cannot predict, attribute or
report): a user drop-in `~/.config/systemd/user/gate.slice.d/oomd.conf` with
`[Slice]` `ManagedOOMMemoryPressure=kill` and
`ManagedOOMMemoryPressureLimit=60%`, on hosts where `systemd-oomd` runs.

## Undo

```sh
sudo systemctl disable --now runaway-watch@ubuntu.service
sudo rm /etc/systemd/system/runaway-watch@.service && sudo systemctl daemon-reload
sudo rm -r /usr/local/lib/runaway-watch /etc/runaway-watch
rm -f ~ubuntu/.local/state/resource-gate/hold.flag          # the gate also ignores it once expired
```

Until `until` passes, a hold can also be lifted by deleting `hold.flag`, and
`gate off` bypasses everything.

## macOS

It stays report-only. There are no cgroups, PSI or pidfds. Headroom is
`kern.memorystatus_level` × `hw.memsize`, processes come from `ps`, and
owners come from ancestry only, because the environment is not read. Reports
show only each command's executable name. Writes are not measured, signals and holds are never enabled, and `once` works. A
launchd agent is not shipped. To try it, run `runaway-watch.py run --config
<path>` from a LaunchAgent with `KeepAlive`.

## Verification

`tests/test_runaway_watch.py` builds fake `/proc`, `/sys/fs/cgroup`, PSI and
meminfo trees on disk and runs the real parsers against them. The tests
cover:

- attribution order and grouping;
- steady tsc, postgres and dev servers never flagged;
- the 10%-of-RAM leak NOTICE, and owner versus coordinator routing;
- pressure with no runaway: a hold, and no kill even with enforcement on;
- the would-stop and enforced TERM then KILL paths;
- PID reuse aborting the signal;
- environ reduced to `HC_TERMINAL_ID`;
- redaction;
- disk reports with no signal even when enforcing, the top writers in order,
  and no pause machinery left in the source;
- protected processes;
- invalid configs.

`ReviewRegressionTest` keeps the regression tests for the first review's
findings that still apply. `SecondReviewTest` adds one per fix from the
second review, each written first and seen failing:
- growth history restarting when a live pid changes unit;
- FIFO, symlinked, oversized and malformed state files skipped without
  stalling;
- a prior hold left to expire or be reassessed;
- digit-less base64 with `/` or `+`, and the macOS executable-only command;
- the 1 s lease allowance;
- the hold outcome text;
- stop text built only when sent;
- C1 controls;
- the startup grace and the time to the first fast-path target.

`ThirdReviewTest` covers the third review:
- repeat-offender tracking gone;
- unit reports that never mention the hold;
- a failed clear, and a failed refresh of an adopted hold;
- the log path only for a name redaction leaves alone;
- SIGTERM declined after a move to another cgroup, a protected `comm`, or a
  parent that became an agent;
- SIGKILL aborted after a move;
- a declined candidate giving way to the next in the same tick;
- the adoption window;
- no token-shaped literal anywhere in the test file. Every fake credential
  is assembled at runtime.

`tests/test_resource_gate.py` covers the hold. Admission, the hook and
`check spawn` refuse while it is current. Waiters keep waiting and are
admitted when it lifts. An expired, too-long or malformed hold is ignored.
The gate reads at most 4 KB, from a regular file opened without following
symlinks, and range-checks `until` before converting it. It ignores the hold
on any error: a 400-digit `until`, NaN, a boolean, a 100 KB file or a
symlink. It also ignores a hold whose `until` is more than an hour after the
file's mtime (from the same `fstat`), so a hold written far into the future
never turns on in its last hour.

**Outage replay** (`OutageReplayTest`, revision R1). The trace runs from
00:00 to 07:08:50 in 5 s steps:

- Blender grows linearly from 0.4 GB at 00:12 to 9.7 GB at 07:08
  (1.34 GB/h);
- four agents at 0.6 GB each, Herdr, postgres at 1.3 GB, and the ungated
  ts-node at 3.0 GB;
- a gated tsc at 2.4 GB from 05:40;
- gated jest runs of 3.0 GB at 06:15, 3.5 GB at 06:35 and 3.0 GB at 06:58,
  each ramping up and then jittering;
- base memory set so `MemAvailable` reaches about 0 at 07:08, and memory PSI
  driven by headroom.

It produces:

| Event | Time | Cause |
| --- | --- | --- |
| NOTICE to t1 (Blender's owner) | 02:17:30 | Blender passes 3.2 GB (10% of RAM) with more than 60 min of R² ≈ 1 growth |
| WARN to t1 and the coordinator, and the WOULD-hold report | 06:59:40 | the last jest run takes headroom under 5% of RAM and PSI `full avg60` over 10%; Blender is projected to exhaust memory in 71 min, so it is not yet a runaway |
| STOP (would) of pid 2001, Blender | 07:00:00 | headroom 1.0 GB, Blender projected to exhaust it in 43 min |

The replay checks that nothing else is ever flagged or targeted.

A second replay (`test_replay_with_slow_staggered_test_startup`) starts each
jest run's four workers 90 s apart, so each run takes 5.5 min to plateau. It
produces NOTICE 02:17:30, WARN and WOULD-hold 07:00:20, and WOULD-STOP
07:01:45. Blender is still the only target, and no test run is ever counted
as growing.

Not verified: a run on a real bot. No real pidfd signal, cgroup or `hc send`
has been exercised by these tests.
