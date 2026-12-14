#!/usr/bin/env python3
"""Hermes kanban SSH bridge: receiving side.

Runs only as the forced command of the bridge key in authorized_keys:
    receive.py --peer <peer-name>
Reads one JSON request (max 64 KiB) from stdin and writes one JSON answer.

Requests:
  {"op": "file", "origin": "<peer card id>", "title": "...", "body": "..."}
      Files card W in local triage (no assignee, the operator promotes it)
      and a return card R assigned to the local bridge profile <peer>,
      child of W, that reports W's result back once W is done.
  {"op": "report", "card": "<local card id>", "text": "..."}
      Completes the local card with the peer's result. Allowed only for a
      blocked or scheduled (parked) card assigned to the bridge profile <peer>.
  {"op": "poll"}  returns queued requests from <bridge dir>/outbox
  {"op": "ack", "ids": [...]}  moves handed-over entries to outbox/acked
  {"op": "watch"}  stays open and streams each new outbox entry as a line
      (pull mode: a peer that cannot be reached by SSH fetches its requests)

The bridge dir is $HERMES_BRIDGE_DIR, default ~/.hermes/bridge.
No shell is used: every hermes call is an argument list.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

MAX_REQUEST = 64 * 1024
MAX_TITLE = 200
MAX_TEXT = 20000
CARD_RE = re.compile(r"^t_[0-9a-f]{6,16}$")
PEER_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
BRIDGE_DIR = os.environ.get("HERMES_BRIDGE_DIR") or os.path.join(
    os.path.expanduser("~"), ".hermes", "bridge")
LOG = os.path.join(BRIDGE_DIR, "receive.log")
OUTBOX = os.path.join(BRIDGE_DIR, "outbox")
ENTRY_RE = re.compile(r"^\d{8}T\d{6}-[0-9a-f]{8}\.json$")
RESEND = 60
HERMES_CANDIDATES = [
    "/Applications/Hermes Agent.app/Contents/Resources/agent-payload/bin/hermes",
    os.path.join(os.path.expanduser("~"), "AppData", "Local", "Microsoft",
                 "WindowsApps", "hermes.exe"),
]


class BridgeError(Exception):
    pass


def log(peer, op, outcome, ids=""):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    try:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(f"{stamp}\tpeer={peer}\top={op}\t{outcome}\t{ids}\n")
    except OSError:
        pass


def hermes_bin():
    for path in HERMES_CANDIDATES:
        if os.path.isfile(path):
            return path
    found = shutil.which("hermes")
    if found:
        return found
    raise BridgeError("hermes executable not found")


def no_window():
    """Creation flags that keep a console child (ssh, hermes) from opening a window.

    A pythonw.exe watcher has no console, so Windows gives every console child
    its own visible window unless CREATE_NO_WINDOW is set. Other systems: 0."""
    return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0


def run_hermes(args, stdin_text=None):
    proc = subprocess.run(
        [hermes_bin()] + args, input=stdin_text, capture_output=True,
        text=True, encoding="utf-8", timeout=120, shell=False,
        creationflags=no_window())
    if proc.returncode != 0:
        raise BridgeError(f"hermes {args[0]} {args[1]} failed "
                          f"(exit {proc.returncode}): {proc.stderr.strip()[-300:]}")
    return proc.stdout


def card_id(value, field):
    if not isinstance(value, str) or not CARD_RE.match(value):
        raise BridgeError(f"invalid {field}")
    return value


def text_field(value, field, limit, single_line=False):
    if not isinstance(value, str) or not value.strip():
        raise BridgeError(f"missing {field}")
    if len(value) > limit:
        raise BridgeError(f"{field} longer than {limit}")
    if single_line and any(ord(c) < 32 for c in value):
        raise BridgeError(f"{field} must be one line")
    return value


def created_id(stdout):
    data = json.loads(stdout)
    task = data.get("task", data) if isinstance(data, dict) else {}
    cid = task.get("id") if isinstance(task, dict) else None
    return card_id(cid, "created card id")


def op_file(peer, req):
    origin = card_id(req.get("origin"), "origin")
    title = text_field(req.get("title"), "title", MAX_TITLE, single_line=True)
    if title.strip().startswith("-"):
        # The title is a positional argument: never let it look like an option.
        raise BridgeError("invalid title")
    body = text_field(req.get("body", "-"), "body", MAX_TEXT)
    w_body = (f"Filed by the SSH bridge from {peer}, card {origin}.\n"
              f"Review and promote it; the result goes back to {peer}.\n\n{body}")
    w_id = created_id(run_hermes(
        ["kanban", "create", "--triage", "--body-file", "-",
         "--created-by", f"bridge-{peer}",
         "--idempotency-key", f"bridge:{peer}:{origin}", "--json", "--", title],
        stdin_text=w_body))
    r_body = (f"Bridge return card. When this card runs, report the result of "
              f"parent card {w_id} back to {peer}.\n"
              f"origin={origin}\npeer_card={w_id}\n")
    r_id = created_id(run_hermes(
        ["kanban", "create", "--assignee", peer, "--parent", w_id,
         "--body-file", "-", "--created-by", f"bridge-{peer}",
         "--idempotency-key", f"bridge:{peer}:{origin}:report", "--json",
         "--", f"Report back: {peer} {origin}"],
        stdin_text=r_body))
    return {"ok": True, "card": w_id, "report_card": r_id}


def op_report(peer, req):
    card = card_id(req.get("card"), "card")
    text = text_field(req.get("text"), "text", MAX_TEXT)
    task = json.loads(run_hermes(["kanban", "show", card, "--json"]))["task"]
    if task.get("assignee") != peer or task.get("status") not in ("blocked", "scheduled"):
        raise BridgeError("card is not a blocked bridge card of this peer")
    if task["status"] == "scheduled":
        # complete_task accepts no 'scheduled' card: release the park first.
        run_hermes(["kanban", "unblock", card, "--reason", f"report from {peer}"])
    run_hermes(["kanban", "complete", card, "--result",
                f"Result from {peer}:\n{text}",
                "--summary", f"Completed by the SSH bridge from {peer}"])
    return {"ok": True, "card": card, "status": "done"}


def op_poll(peer, req):
    """Hand queued outbox requests to the pulling peer (oldest first)."""
    if not os.path.isdir(OUTBOX):
        return {"ok": True, "items": []}
    items, size = [], 0
    for name in sorted(os.listdir(OUTBOX)):
        if not ENTRY_RE.match(name):
            continue
        with open(os.path.join(OUTBOX, name), encoding="utf-8") as fh:
            entry = json.load(fh)
        size += len(json.dumps(entry))
        if len(items) >= 20 or size > 512 * 1024:
            break
        items.append({"id": name[:-5], "request": entry})
    return {"ok": True, "items": items}


def op_watch(peer, req):
    """Stay open and stream each new outbox entry as one JSON line.

    An entry is sent again after RESEND seconds while it is not acked.
    A keepalive line goes out every 30 s; the loop ends when the reader
    disconnects (write fails) or after 12 hours.
    """
    sent, last_out, started = {}, time.time(), time.time()
    while time.time() - started < 12 * 3600:
        now = time.time()
        names = sorted(n for n in os.listdir(OUTBOX) if ENTRY_RE.match(n)) \
            if os.path.isdir(OUTBOX) else []
        for name in names:
            if now - sent.get(name, 0) < RESEND:
                continue
            try:
                with open(os.path.join(OUTBOX, name), encoding="utf-8") as fh:
                    entry = json.load(fh)
            except (OSError, ValueError):
                continue
            sys.stdout.write(json.dumps({"id": name[:-5], "request": entry}) + "\n")
            sent[name], last_out = now, now
        sent = {n: t for n, t in sent.items() if n in names}
        if now - last_out >= 30:
            sys.stdout.write('{"keepalive": true}\n')
            last_out = now
        sys.stdout.flush()
        time.sleep(0.5)
    return {"ok": True, "watch": "ended"}


def op_ack(peer, req):
    """Move handed-over outbox entries to outbox/acked (kept for audit)."""
    ids = req.get("ids")
    if not isinstance(ids, list) or len(ids) > 20:
        raise BridgeError("ids must be a list of at most 20")
    acked_dir = os.path.join(OUTBOX, "acked")
    os.makedirs(acked_dir, exist_ok=True)
    done = []
    for entry_id in ids:
        name = f"{entry_id}.json"
        if not isinstance(entry_id, str) or not ENTRY_RE.match(name):
            raise BridgeError("invalid entry id")
        src = os.path.join(OUTBOX, name)
        if os.path.isfile(src):
            os.replace(src, os.path.join(acked_dir, name))
        done.append(entry_id)
    return {"ok": True, "acked": done}


def main():
    if len(sys.argv) != 3 or sys.argv[1] != "--peer" or not PEER_RE.match(sys.argv[2]):
        print(json.dumps({"ok": False, "error": "usage: receive.py --peer <name>"}))
        return 2
    peer = sys.argv[2]
    op = "?"
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            raise BridgeError("request too large")
        req = json.loads(raw.decode("utf-8"))
        if not isinstance(req, dict):
            raise BridgeError("request must be an object")
        op = req.get("op")
        handlers = {"file": op_file, "report": op_report,
                    "poll": op_poll, "ack": op_ack, "watch": op_watch}
        if op not in handlers:
            raise BridgeError("unknown op")
        answer = handlers[op](peer, req)
        log(peer, op, "ok", " ".join(str(v) for k, v in answer.items() if k != "ok"))
        print(json.dumps(answer))
        return 0
    except (BrokenPipeError, ConnectionResetError):
        log(peer, op, "closed", "reader disconnected")
        return 0
    except (BridgeError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        log(peer, op, "error", str(exc)[:300].replace("\n", " "))
        print(json.dumps({"ok": False, "error": str(exc)[:500]}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
