# runaway-watch

`deploy/runaway-watch.py` watches memory and disk growth on a Linux bot, says
which agent started the work that is growing, and, only when enforcement is
switched on, stops a clear runaway before the host runs out. It is one
stdlib-only Python file. It ships **report-only**: with `enforce_signals` and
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
agents, gate leases and logs as data to show (redacted). It never acts on
that text.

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
   holder pid is an ancestor of the scope, and that lease's terminal;
2. `HC_TERMINAL_ID` from the process's own `/proc/<pid>/environ`;
3. the nearest `claude` or `codex` ancestor's `HC_TERMINAL_ID`;
4. otherwise unowned (uid and redacted command).

## When it acts

Each unit's history (one sample per full tick) is fitted by least squares
over three windows. The repeat-offender factor `f` is 1, or 0.5 after two
stops of the same terminal and command within 24 h.

| Growth class | Condition |
| --- | --- |
| steady leak | slope >= `f`×0.5 GB/h over a full 60 min window, R² >= 0.9, size >= `f`×10% RAM |
| sustained growth | slope > `f`×1 GB/h over a full 10 min window, R² > 0.8 |
| fast growth | slope > `f`×0.5 GB/min over 5 min, R² >= 0.8, and the last 2.5 min still above half that |

Size alone never qualifies. Postgres at 1.3 GB and a steady 2.4 GB `tsc` are
not growing, so they are never flagged.

- **Projected exhaustion.** For the host, headroom divided by the summed
  slopes of the growing units. For one unit, headroom divided by that unit's
  own slope. A new job's step up in memory is not counted as growth. Step-ups
  are covered by the headroom and PSI limits below.
- **Runaway** means all three of: the unit is growing; it is larger than
  `f`×15% of RAM, or its own slope exhausts the host within 60 min; and the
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

- **Who gets stopped.** One unit per 60 s, the fastest grower. In a gate
  scope, every process the watchdog may signal is stopped. In a process tree,
  only the process that grew most since it was first seen. Agents, their
  shells and the protected names are never stopped.
- **Pressure with no runaway** (several ordinary test runs at once). When the
  host reaches WARN or STOP, the watchdog never kills anything. It writes
  `~/.local/state/resource-gate/hold.flag` (`{reason, until, set_by,
  set_at}`) only with `enforce_hold`. It refreshes `until` (10 min) while
  pressure lasts and removes the flag after 2 min below WARN. It sends the
  coordinator one report with the unit table. The hold is also set while a
  runaway is being handled.
- **Disk.** When free space on `disk_path` is under 3 GB and a unit writes at
  least 2 MB/s (from `/proc/<pid>/io` deltas), that unit's top writer is
  paused with SIGSTOP. Nothing is lost while it is paused, and no file is
  ever deleted. It is resumed with SIGCONT once free space is above 5 GB. A
  process resumed by hand is dropped from the list. Pauses are kept in
  `~/.local/state/runaway-watch/paused.json`, so a restarted watchdog still
  resumes them. Before free space gets that low, the owner gets a NOTICE or
  WARN with the fill rate. Every disk report lists the writer's open
  directories, including deleted-but-open files such as Chrome's `/dev/shm`,
  and, if configured, `du` of `du_dirs` run every 10 min at idle IO priority.

### Safety rules in the code

- **PID reuse (R3).** Before any signal it calls `os.pidfd_open(pid)`, then
  re-reads the start time (`/proc/<pid>/stat` field 22) and the cmdline and
  compares them with what it observed. It signals with
  `signal.pidfd_send_signal`. On any mismatch it drops the action. The later
  SIGKILL or SIGCONT uses the same pidfd.
- **SIGSTOP and postgres (R5).** It never pauses postgres, or a process with
  a TCP socket on port 5432 (`/proc/<pid>/net/tcp*`) or a unix socket
  connected to `.s.PGSQL.*`. Socket peers come from netlink `sock_diag`, the
  data `ss -x` shows, read with the stdlib. If it cannot tell, it refuses and
  reports instead. Every pause report says how to resume: `kill -CONT <pid>`,
  and that the watchdog resumes it by itself.
- **Protected.** `sshd`, `tailscaled`, `systemd*`, `journald`, `postgres`,
  `hc`, `herdr*`, `tmux`, `claude` and `codex` processes and their direct
  shells, the gate, the watchdog and its ancestors, kernel threads, every
  process of another user, and the config's `protected` patterns (fnmatch on
  the command name and argv[0] or argv[1] basename).

## Messages and privacy (R4)

Each report gives:

- what: pid, redacted command, cwd, gate scope and lease, owner and how it
  was found;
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
- Commands and log lines are redacted before they leave the process:
  - `name=value`, `name: value` and `--flag value` where the name contains
    token, secret, key, password, passwd, auth, credential, cookie or
    session;
  - Bearer and Basic credentials;
  - `user:pass@` in URLs;
  - `AKIA…`, `sk-…`, `ghp_…`/`github_pat_…` and `xox…` tokens;
  - hex strings of 32 or more characters, and mixed-case base64 strings of
    32 or more characters.
- The last 20 lines of a gate job's log (its `jobs/<name>.log`, or
  `journalctl --user -u gate-job-<name>`) go to the owner terminal only,
  never to the coordinator.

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
the protected list. At startup the config must be owned by root or by the
service user and must not be group- or world-writable. It is checked against
a schema with bounds and cross-checks. Any problem means it starts anyway on
the built-in defaults, which are report-only, and logs why.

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
cat ~ubuntu/.local/state/runaway-watch/paused.json          # only with enforce_signals: kill -CONT each pid listed
rm -r ~ubuntu/.local/state/runaway-watch
```

A clean stop resumes anything it paused if disk space allows. Until `until`
passes, a hold can also be lifted by deleting `hold.flag`, and `gate off`
bypasses everything.

## macOS

It stays report-only. There are no cgroups, PSI or pidfds. Headroom is
`kern.memorystatus_level` × `hw.memsize`, processes come from `ps`, and
owners come from ancestry only, because the environment is not read. Writes
are not measured, signals and holds are never enabled, and `once` works. A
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
- no log tail to the coordinator;
- the SIGSTOP refusal over TCP and unix sockets, and failing closed;
- pause and resume;
- protected processes;
- repeat offenders;
- invalid configs;
- the netlink parser.

`tests/test_resource_gate.py` covers the hold. Admission, the hook and
`check spawn` refuse while it is current. Waiters keep waiting and are
admitted when it lifts. An expired, too-long or malformed hold is ignored.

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
| STOP (would) of pid 2001, Blender's scope | 07:00:00 | headroom 1.0 GB, Blender projected to exhaust it in 43 min |

The replay checks that nothing else is ever flagged or targeted.

Not verified: a run on a real bot. No real pidfd signal, netlink dump,
cgroup or `hc send` has been exercised by these tests.
