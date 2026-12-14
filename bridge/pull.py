#!/usr/bin/env python3
"""Hermes kanban SSH bridge: pull mode.

Fetches the requests the peer queued for this machine, applies each one
locally exactly as receive.py would for an SSH push, then acknowledges it.
Used where the peer cannot reach this machine by SSH.

    pull.py           one poll (at most 20 entries), then exit
    pull.py --watch   stay connected (op watch): every new entry is applied
                      within about a second; reconnects with backoff

Idempotent: card creation uses idempotency keys, and a report for a card
that is no longer a waiting bridge card is acknowledged without change.
"""
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import receive  # noqa: E402
import send  # noqa: E402

FINAL_PREFIXES = ("card is not a blocked bridge card", "unsupported", "invalid", "missing")
LOCK = os.path.join(send.BRIDGE_DIR, "pull.lock")


def apply(peer, request):
    if not isinstance(request, dict) or request.get("op") not in ("file", "report"):
        raise receive.BridgeError("unsupported queued op")
    handler = receive.op_file if request["op"] == "file" else receive.op_report
    return handler(peer, request)


def handle(peer, item):
    """Apply one entry. Returns True when it may be acked."""
    entry_id = item.get("id")
    try:
        answer = apply(peer, item.get("request"))
        receive.log(peer, "pull", "ok", f"{entry_id} {answer}")
        return True
    except receive.BridgeError as exc:
        final = str(exc).startswith(FINAL_PREFIXES)
        receive.log(peer, "pull", "final" if final else "error", f"{entry_id} {exc}"[:300])
        return final


def poll_once(peer):
    items = send.call_peer({"op": "poll"}).get("items", [])
    acked = []
    for item in items:
        if not handle(peer, item):
            break  # keep order: retry this entry on the next run
        acked.append(item["id"])
    if acked:
        send.call_peer({"op": "ack", "ids": acked})
    return acked


def watch(peer, cfg):
    backoff = 1
    while True:
        started = time.time()
        proc = subprocess.Popen(send.ssh_command(cfg), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, encoding="utf-8", shell=False,
                                creationflags=send.no_window())
        proc.stdin.write(json.dumps({"op": "watch"}))
        proc.stdin.close()
        receive.log(peer, "watch", "connected", "")
        for line in proc.stdout:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if "id" in item and handle(peer, item):
                try:
                    send.call_peer({"op": "ack", "ids": [item["id"]]})
                except (send.BridgeError, OSError, ValueError) as exc:
                    receive.log(peer, "watch", "error", f"ack: {exc}"[:300])
        proc.wait()
        receive.log(peer, "watch", "disconnected", f"exit {proc.returncode}")
        backoff = 1 if time.time() - started > 60 else min(backoff * 2, 30)
        time.sleep(backoff)


def single_instance():
    """Exit when another pull.py --watch holds the lock."""
    fh = open(LOCK, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print(json.dumps({"ok": False, "error": "another watcher is running"}))
        sys.exit(0)
    return fh


def main():
    cfg = send.load_config()
    peer = cfg["peer"]
    if sys.argv[1:] == ["--watch"]:
        lock = single_instance()  # noqa: F841 (held for the process lifetime)
        watch(peer, cfg)
        return 0
    try:
        print(json.dumps({"ok": True, "acked": poll_once(peer)}))
        return 0
    except (send.BridgeError, OSError, ValueError) as exc:
        receive.log(peer, "pull", "error", f"poll: {exc}"[:300])
        print(json.dumps({"ok": False, "error": str(exc)[:500]}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
