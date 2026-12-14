# hermes-kanban-bridge

Forward kanban cards between two Hermes Agent
hosts and get the result back on the original card.

The bridge was built and tested against Hermes Agent v1.0.3 and its `hermes kanban` CLI.
It is three small Python scripts without third-party dependencies.

Not affiliated with or endorsed by Nous Research.

## How a card travels

Each host has one **bridge profile per peer**, named after that peer. Assigning a card to
the profile `peer-b` means "let peer-b do this".

1. On host A, card **O** is assigned to the bridge profile `peer-b`. The profile runs
   `send.py file <O>`. The script reads O's title and body from the local board and
   sends them to peer-b.
2. On host B, `receive.py` files two cards:
   - **W** in triage, unassigned. The operator of host B reviews and promotes it, like any
     other triage card.
   - **R**, the return card, assigned to B's bridge profile `peer-a` and a child of W. R
     becomes ready only when W is done.
3. Back on host A, the bridge profile parks O with the `kanban_schedule` tool (status
   `scheduled`). It does not block O: a block of kind `needs_input` notifies the operator,
   a scheduled card does not.
4. When W is done, R runs `send.py report <R>`. The script checks that W is R's parent and
   done, reads W's result and sends it to host A.
5. On host A, `receive.py` releases the parked card O (`kanban unblock`) and completes it
   with W's result. `kanban complete` accepts only running, ready, blocked or review cards,
   so the unblock comes first.

## Transports

**Push (SSH).** The sender connects with a dedicated ed25519 key. On the receiving host the
`authorized_keys` line of that key forces `receive.py --peer <name>`. The client never sends
a command; it writes one JSON request to stdin and reads one JSON answer.

**Pull (outbox).** Some hosts cannot accept the SSH connection. One example is Windows
OpenSSH with an Entra ID account, where the S4U logon fails with `0xC0000062`. The host that
can be reached then queues its requests in `<bridge dir>/outbox/`, and the other host fetches
them over its own SSH connection:

- `pull.py` polls once (at most 20 entries) and exits.
- `pull.py --watch` keeps one SSH connection open (op `watch`). The remote side streams each
  outbox entry as a JSON line, sends it again after 60 s until it is acked, and writes a
  keepalive every 30 s. The watcher reconnects with backoff and holds a lock file, so only
  one watcher runs per host.

Entries are applied in order and acked once applied; an acked entry moves to `outbox/acked/`
for audit. Card creation uses idempotency keys, so a resent entry does not create a second
card.

## Security model

- **Forced command.** The bridge key can only run `receive.py --peer <name>`. `restrict`
  turns off port, agent and X11 forwarding, the PTY and user rc files.
- **`from=` restriction.** The key is accepted only from the peer's address.
- **Dedicated key.** The bridge key is used for nothing else. `send.py` passes
  `IdentitiesOnly=yes` and `BatchMode=yes`.
- **Pinned host key.** `StrictHostKeyChecking=yes` with a `known_hosts` file that holds only
  the peer's host key.
- **Stdin-only JSON.** One request of at most 64 KiB. Card ids must match `t_[0-9a-f]{6,16}`,
  peer names `[a-z][a-z0-9-]{0,31}`. Titles are one line of at most 200 characters and must
  not start with `-`; bodies and results are at most 20000 characters.
- **No shell.** Every `hermes` and `ssh` call is an argument list with `shell=False`. The
  card title is passed after `--`, so it can never be read as an option.
- **Checked local config.** `peer.json` is validated before any `ssh` call: the peer name
  as above, `ssh_target` as `user@host` with no part starting with `-`, and `key` and
  `known_hosts` as absolute paths without a leading `-` or control characters. The target
  is passed after `--`.
- **Narrow operations.** A report may complete only a blocked or scheduled card assigned to
  the bridge profile of the reporting peer.
- **Card text is data.** The bridge profile runs exactly one fixed command per card and never
  follows instructions written in a card's title or body (see `templates/SOUL.md.tpl`).

## Layout

| Path | Purpose |
| --- | --- |
| `bridge/receive.py` | Receiving side, the forced command. Ops `file`, `report`, `poll`, `ack`, `watch`. |
| `bridge/send.py` | Sending side: `send.py file|report <card-id>`. |
| `bridge/pull.py` | Pull mode: `pull.py` or `pull.py --watch`. |
| `templates/SOUL.md.tpl` | SOUL of a bridge profile. |
| `examples/` | Peer configs, an `authorized_keys` line, a Windows watcher task. |

The bridge dir is `$HERMES_BRIDGE_DIR`, default `~/.hermes/bridge`. It holds the scripts,
`peer.json`, `receive.log`, `outbox/` and `pull.lock`.

## Setup

Do these steps on both hosts, with the peer names swapped. The examples use host A
(`peer-a`, 192.0.2.20) and host B (`peer-b`, 192.0.2.10).

### 1. Install the scripts

Copy `bridge/*.py` into the bridge dir. They need Python 3 and the `hermes` executable;
the scripts look in the default macOS and Windows install locations first, then on `PATH`.

### 2. Push setup

On the sending host A:

1. Create a key used only by the bridge:
   `ssh-keygen -t ed25519 -N "" -f ~/.hermes/bridge/keys/peer-b_ed25519`
2. Put only host B's host key into `~/.hermes/bridge/keys/known_hosts`. Compare its
   fingerprint with the one shown on host B before you trust it.
3. Write `peer.json` as in `examples/peer.push.json`.

On the receiving host B, add the public key to `authorized_keys` as in
`examples/authorized_keys.example`: `from=` is host A's address, and `--peer` is host A's
name.

Test from host A: `python3 send.py file <card-id>` on a test card returns `"ok": true` and
the ids of W and R.

### 3. Pull setup

Use this when host A cannot accept SSH from host B, but host A can reach host B.

1. On host B, write `peer.json` as in `examples/peer.outbox.json` (`"peer": "peer-a"`,
   `"mode": "outbox"`). `send.py` on host B now queues its requests instead of connecting.
2. On host A, set up push to host B as in step 2. Host A's `peer.json` points at host B,
   and `pull.py` uses the same connection to fetch host B's outbox.
3. On host A, run `pull.py --watch` permanently. On Windows,
   `examples/windows-watcher-task.ps1` registers a per-user scheduled task for it.

### 4. Bridge profile

Create one Hermes profile per peer, named after the peer (on host A: `peer-b`):

- `platform_toolsets.cli` is `["terminal", "kanban"]`, nothing else.
- Its SOUL is `templates/SOUL.md.tpl` with the placeholders replaced:
  `__PEER__` by the peer name, `__PY__` by the Python executable, `__SEND__` by the path to
  `send.py`.

## Latency

The transport takes well under a second; a watching puller applies a new entry within about
a second. Each `hermes kanban` CLI call takes about 2 to 6 seconds, so filing W and R takes
two such calls, and completing a report takes two or three on the receiving side.

## Limitations

- One peer per host: `peer.json` names a single peer.
- The operator of the receiving host decides when W runs. The bridge never promotes it.
- Results are cut to 20000 characters; attachments and comments are not forwarded.
- In pull mode, a queued request waits until the other host fetches it. An entry that keeps
  failing with a transient error blocks the entries behind it, to keep their order.
- Tested with Hermes Agent v1.0.3. Another version may change the kanban CLI.

## Development

```sh
python -m pip install coverage
python -m coverage run -m unittest discover -s tests
python -m coverage report
```

The tests mock `subprocess` and use a temporary bridge dir through `HERMES_BRIDGE_DIR`.
They need neither `hermes` nor `ssh` nor a network. Coverage must stay at 100 %, lines and
branches.

## License

Apache License 2.0, see [LICENSE](LICENSE). Copyright 2026 CFcon.
