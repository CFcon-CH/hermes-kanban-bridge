#!/usr/bin/env python3
"""Hermes kanban SSH bridge: sending side.

    send.py file <card-id>     forward a local card to the peer's triage
    send.py report <card-id>   report a peer card's result back (return card R)

The only input is a card id; title, body and result are read from the local
board. The peer is reached with the bridge key over SSH; the peer's
authorized_keys forces receive.py, so no remote command is sent.
Config: <bridge dir>/peer.json, bridge dir $HERMES_BRIDGE_DIR (default
~/.hermes/bridge)
  {"peer": "peer-b", "ssh_target": "user@192.0.2.10",
   "key": "<private key path>", "known_hosts": "<known_hosts path>"}
  or {"peer": "peer-a", "mode": "outbox"}: the request is queued in
  <bridge dir>/outbox and the peer fetches it with pull.py.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid

CARD_RE = re.compile(r"^t_[0-9a-f]{6,16}$")
BRIDGE_DIR = os.environ.get("HERMES_BRIDGE_DIR") or os.path.join(
    os.path.expanduser("~"), ".hermes", "bridge")
MAX_TEXT = 20000
PEER_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")
TARGET_RE = re.compile(r"(?P<user>[A-Za-z0-9_][A-Za-z0-9._-]{0,63})"
                       r"@(?P<host>[A-Za-z0-9][A-Za-z0-9.-]{0,252}|\[[0-9A-Fa-f:.]{2,45}\])")
HERMES_CANDIDATES = [
    "/Applications/Hermes Agent.app/Contents/Resources/agent-payload/bin/hermes",
    os.path.join(os.path.expanduser("~"), "AppData", "Local", "Microsoft",
                 "WindowsApps", "hermes.exe"),
]
SSH_CANDIDATES = [r"C:\Windows\System32\OpenSSH\ssh.exe", "/usr/bin/ssh"]


class BridgeError(Exception):
    pass


def first_existing(candidates, name):
    for path in candidates:
        if os.path.isfile(path):
            return path
    found = shutil.which(name)
    if found:
        return found
    raise BridgeError(f"{name} executable not found")


def no_window():
    """Creation flags that keep a console child (ssh, hermes) from opening a window.

    A pythonw.exe watcher has no console, so Windows gives every console child
    its own visible window unless CREATE_NO_WINDOW is set. Other systems: 0."""
    return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0


def show(card):
    proc = subprocess.run(
        [first_existing(HERMES_CANDIDATES, "hermes"), "kanban", "show", card, "--json"],
        capture_output=True, text=True, encoding="utf-8", timeout=60, shell=False,
        creationflags=no_window())
    if proc.returncode != 0:
        raise BridgeError(f"kanban show {card} failed: {proc.stderr.strip()[-300:]}")
    return json.loads(proc.stdout)


def queue_outbox(peer, request):
    """Pull mode: leave the request for the peer to fetch (op poll)."""
    outbox = os.path.join(BRIDGE_DIR, "outbox")
    os.makedirs(outbox, exist_ok=True)
    entry_id = time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
    tmp = os.path.join(outbox, f".{entry_id}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(request, fh)
    os.replace(tmp, os.path.join(outbox, f"{entry_id}.json"))
    return {"ok": True, "queued": entry_id, "peer": peer}


def load_config():
    """Read peer.json; the peer name must be a plain profile name."""
    with open(os.path.join(BRIDGE_DIR, "peer.json"), encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict) or not isinstance(cfg.get("peer"), str) \
            or not PEER_RE.fullmatch(cfg["peer"]):
        raise BridgeError("invalid peer in peer.json")
    return cfg


def config_path(cfg, field):
    """An absolute file path from peer.json; never an option or a second line."""
    value = cfg.get(field)
    if not isinstance(value, str) or not os.path.isabs(value) \
            or value.startswith("-") or any(ord(c) < 32 for c in value):
        raise BridgeError(f"invalid {field} in peer.json")
    return value


def ssh_target(cfg):
    """user@host from peer.json; neither part may look like an ssh option."""
    value = cfg.get("ssh_target")
    match = TARGET_RE.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise BridgeError("invalid ssh_target in peer.json")
    return f"{match.group('user')}@{match.group('host')}"


def ssh_command(cfg):
    """SSH to the peer with the bridge key only; the peer forces receive.py."""
    return [first_existing(SSH_CANDIDATES, "ssh"),
            "-i", config_path(cfg, "key"), "-o", "IdentitiesOnly=yes",
            "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={config_path(cfg, 'known_hosts')}",
            "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3", "-T", "--", ssh_target(cfg)]


def call_peer(request):
    cfg = load_config()
    if cfg.get("mode") == "outbox":
        return queue_outbox(cfg["peer"], request)
    proc = subprocess.run(ssh_command(cfg), input=json.dumps(request), capture_output=True,
                          text=True, encoding="utf-8", timeout=180, shell=False,
                          creationflags=no_window())
    try:
        answer = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise BridgeError(f"no answer from {cfg['peer']} (ssh exit {proc.returncode}): "
                          f"{proc.stderr.strip()[-300:]}")
    if not answer.get("ok"):
        raise BridgeError(f"{cfg['peer']} refused: {answer.get('error')}")
    return answer


def cmd_file(card):
    task = show(card)["task"]
    body = (task.get("body") or "-")[:MAX_TEXT]
    title = " ".join((task.get("title") or "").split())[:200]
    return call_peer({"op": "file", "origin": card, "title": title, "body": body})


def cmd_report(card):
    data = show(card)
    body = data["task"].get("body") or ""
    fields = dict(re.findall(r"^(origin|peer_card)=(t_[0-9a-f]{6,16})$", body, re.M))
    origin, w_id = fields.get("origin"), fields.get("peer_card")
    if not origin or not w_id:
        raise BridgeError("card is not a bridge return card")
    if w_id not in json.dumps(data.get("parents", [])):
        raise BridgeError("peer_card is not a parent of this card")
    w = show(w_id)
    if w["task"].get("status") != "done":
        raise BridgeError(f"{w_id} is not done")
    result = w["task"].get("result") or w.get("latest_summary") or "(no result text)"
    return call_peer({"op": "report", "card": origin, "text": result[:MAX_TEXT]})


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ("file", "report") \
            or not CARD_RE.match(sys.argv[2]):
        print("usage: send.py file|report <card-id>", file=sys.stderr)
        return 2
    try:
        handler = cmd_file if sys.argv[1] == "file" else cmd_report
        print(json.dumps(handler(sys.argv[2])))
        return 0
    except (BridgeError, OSError, ValueError, KeyError,
            subprocess.TimeoutExpired) as exc:
        print(json.dumps({"ok": False, "error": str(exc)[:500]}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
