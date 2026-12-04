#!/usr/bin/python3
"""Hub side of the pull relay: watch each `pull` peer and answer its requests.

A peer that cannot reach the hub (herdr-relay.json `{"hub_mode": "pull"}`)
spools its requests. This process holds one SSH session per peer marked
`"pull": true` in the hub's herdr-relay.json, on the peer's existing
restricted relay alias and forced command, sends `{"action": "watch"}`, runs
each streamed request through `herdr_telegram.serve_peer_request` exactly as a
pushed one, and sends the result back as an `answer` line.

Each answer is also recorded in `controller_state` (`herdr-pull:<peer>:<id>`),
so a request streamed again after a dropped session is answered from that
record instead of running twice. It runs as its own user service
(deploy/telegram-relay-poll.service), outside the controller's supervisor, so
installing or stopping it never restarts the controller.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Callable

import herdr_telegram
import telegram_bridge as bridge
from durable_store import DurableStore, StoreError


PULL_STATE = "herdr-pull:"
PULL_STATE_DAYS = 7
READY_TIMEOUT = 20.0
SILENCE_TIMEOUT = 3 * herdr_telegram.WATCH_HEARTBEAT  # the peer pings every WATCH_HEARTBEAT
OLD_PEER_BACKOFF = 600.0
BACKOFF = (2.0, 5.0, 15.0, 30.0, 60.0)


class OldPeer(Exception):
    """The peer's relay does not know `watch` yet."""


def log(peer: str, text: str) -> None:
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {peer}: {text}", file=sys.stderr, flush=True)


def pull_peers() -> dict[str, str]:
    """Peer name -> SSH alias, for every two-way peer marked `"pull": true`."""
    peers = herdr_telegram.relay_configuration().get("peers", {})
    return {
        name: entry["ssh"] for name, entry in peers.items()
        if isinstance(entry, dict) and entry.get("pull") is True and entry.get("outbound_only") is not True
        and isinstance(entry.get("ssh"), str) and herdr_telegram.SSH_ALIAS.fullmatch(entry["ssh"])
    }


def database() -> Path:
    return bridge.CONFIG_DIR / "controller.sqlite3"


def answer_request(
    peer: str, request_id: str, request: dict,
    serve: Callable[[str, dict], dict] = herdr_telegram.serve_peer_request,
) -> dict:
    """Run one pulled request once; a repeat gets the recorded result."""
    key = f"{PULL_STATE}{peer}:{request_id}"
    with DurableStore(database()) as store:
        recorded = herdr_telegram.read_state(store, key)
    if isinstance(recorded, dict) and isinstance(recorded.get("result"), dict):
        return recorded["result"]
    try:
        result = serve(peer, request)
    except (KeyError, TypeError, ValueError) as exc:
        result = {"error": f"The relay request is invalid: {exc}"}
    except (OSError, subprocess.SubprocessError, StoreError, bridge.BridgeError) as exc:
        result = {"error": str(exc) or "The Herdr relay failed."}
    with DurableStore(database()) as store:
        if not herdr_telegram.reserve_state(store, key, {"result": result, "at": time.time()}):
            herdr_telegram.write_state(store, key, {"result": result, "at": time.time()})
    return result


def forget_old_answers(*, days: float = PULL_STATE_DAYS, now: float | None = None) -> int:
    cutoff = (time.time() if now is None else now) - days * 86400
    with DurableStore(database()) as store:
        return store.connection.execute(
            "DELETE FROM controller_state WHERE key GLOB ? AND updated_at < ?", (f"{PULL_STATE}*", cutoff),
        ).rowcount


def ssh_watch(alias: str) -> subprocess.Popen:
    return subprocess.Popen(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=15",
         "-o", "ServerAliveCountMax=3", alias, "telegram-control"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )


def finish(process: subprocess.Popen) -> None:
    for stream in (process.stdin, process.stdout):
        try:
            stream.close()
        except OSError:
            pass
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def watch_session(
    peer: str, process: subprocess.Popen, *, stop: threading.Event,
    answer: Callable[[str, str, dict], dict] = answer_request,
    ready_timeout: float = READY_TIMEOUT, silence_timeout: float = SILENCE_TIMEOUT,
) -> int:
    """One watch session. Returns how many requests it answered."""
    channel = herdr_telegram.LineChannel(process.stdout.fileno(), process.stdin.fileno())
    channel.send({"action": "watch"})
    hello = channel.receive(ready_timeout)
    if hello is None or hello.get("watch") != "ready":
        # An older peer waits for EOF and then refuses the request.
        if not channel.closed:
            process.stdin.close()
            hello = channel.receive(5) or hello
        raise OldPeer(json.dumps(hello) if hello else "no answer to watch")
    answered, last_heard = 0, time.monotonic()
    while not stop.is_set():
        message = channel.receive(min(1.0, silence_timeout))
        if message is None:
            if channel.closed:
                break
            silence = time.monotonic() - last_heard
            if silence >= silence_timeout:
                raise StoreError(f"the peer was silent for {int(silence)} s")
            continue
        last_heard = time.monotonic()
        if message.get("watch") == "done":
            break
        request_id, request = message.get("id"), message.get("request")
        if not isinstance(request_id, str) or not isinstance(request, dict):
            continue  # ping, or a line this version does not know
        if not herdr_telegram.SPOOL_ID.fullmatch(request_id):
            continue
        result = answer(peer, request_id, request)
        channel.send({"action": "answer", "id": request_id, "result": result})
        answered += 1
    return answered


def watch_peer(
    peer: str, alias: str, *, stop: threading.Event,
    connect: Callable[[str], subprocess.Popen] = ssh_watch,
    answer: Callable[[str, str, dict], dict] = answer_request,
    backoff: tuple = BACKOFF, old_peer_backoff: float = OLD_PEER_BACKOFF,
    sessions: int | None = None,
) -> None:
    """Keep one watch session open to the peer, reconnecting with backoff."""
    failures = 0
    while not stop.is_set() and (sessions is None or sessions > 0):
        if sessions is not None:
            sessions -= 1
        process = connect(alias)
        started = time.monotonic()
        try:
            answered = watch_session(peer, process, stop=stop, answer=answer)
            if answered:
                log(peer, f"answered {answered}")
            failures = 0 if time.monotonic() - started > 30 else failures + 1
            delay = 0.0 if failures == 0 else backoff[min(failures, len(backoff)) - 1]
        except OldPeer as exc:
            log(peer, f"its relay has no watch yet ({exc}); retrying in {int(old_peer_backoff)} s")
            delay = old_peer_backoff
        except (OSError, StoreError) as exc:
            failures += 1
            delay = backoff[min(failures, len(backoff)) - 1]
            log(peer, f"watch failed: {exc}; retrying in {delay:g} s")
        finally:
            finish(process)
        stop.wait(delay)


def run(*, max_seconds: float) -> int:
    peers = pull_peers()
    if not peers:
        # Idle rather than exit, so the unit does not restart in a loop.
        log("hub", "no peer in herdr-relay.json has \"pull\": true; nothing to watch")
        threading.Event().wait(max_seconds)
        return 0
    forget_old_answers()
    stop = threading.Event()
    threads = [
        threading.Thread(target=watch_peer, args=(peer, alias), kwargs={"stop": stop}, name=peer, daemon=True)
        for peer, alias in peers.items()
    ]
    for thread in threads:
        thread.start()
    # Exit after max_seconds; the unit's Restart=always starts the current release.
    stop.wait(max_seconds)
    stop.set()
    for thread in threads:
        thread.join(timeout=60)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--max-seconds", type=float, default=6 * 3600,
                        help="Exit after this long so the service restarts on the current release.")
    args = parser.parse_args()
    return run(max_seconds=args.max_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
