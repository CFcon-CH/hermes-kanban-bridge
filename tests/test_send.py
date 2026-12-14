import contextlib
import io
import json
import os
import subprocess
import sys
from unittest import mock

from support import BridgeTestCase, Recorder, completed

CARD = "t_abc123"
ORIGIN = "t_0a1b2c"
W_ID = "t_def456"
KEY = os.path.abspath("/keys/bridge")
KNOWN_HOSTS = os.path.abspath("/keys/known_hosts")
PUSH_CFG = {"peer": "peer-b", "ssh_target": "user@192.0.2.10",
            "key": KEY, "known_hosts": KNOWN_HOSTS}


class SendTestCase(BridgeTestCase):
    def write_config(self, cfg):
        with open(os.path.join(self.dir, "peer.json"), "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)


class LookupTest(SendTestCase):
    def test_first_existing_prefers_candidates(self):
        s = self.send
        with mock.patch.object(s.os.path, "isfile", side_effect=[False, True]):
            self.assertEqual(s.first_existing(["a", "b"], "ssh"), "b")

    def test_first_existing_falls_back_to_path(self):
        s = self.send
        with mock.patch.object(s.os.path, "isfile", return_value=False), \
                mock.patch.object(s.shutil, "which", return_value="/usr/local/bin/ssh"):
            self.assertEqual(s.first_existing(["a"], "ssh"), "/usr/local/bin/ssh")

    def test_first_existing_not_found(self):
        s = self.send
        with mock.patch.object(s.os.path, "isfile", return_value=False), \
                mock.patch.object(s.shutil, "which", return_value=None):
            with self.assertRaisesRegex(s.BridgeError, "ssh executable not found"):
                s.first_existing(["a"], "ssh")

    def test_show(self):
        s = self.send
        rec = Recorder(completed('{"task": {"id": "t_abc123"}}'), completed("", 1, "nope"))
        with mock.patch.object(s, "first_existing", return_value="hermes"), \
                mock.patch.object(s.subprocess, "run", rec):
            self.assertEqual(s.show(CARD), {"task": {"id": CARD}})
            with self.assertRaisesRegex(s.BridgeError, f"kanban show {CARD} failed: nope"):
                s.show(CARD)
        argv, kwargs = rec.calls[0]
        self.assertEqual(argv, ["hermes", "kanban", "show", CARD, "--json"])
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["creationflags"], s.no_window())

    def test_no_window_hides_console_children_on_windows_only(self):
        s = self.send
        with mock.patch.object(s.os, "name", "nt"):
            self.assertEqual(s.no_window(), 0x08000000)
        with mock.patch.object(s.os, "name", "posix"):
            self.assertEqual(s.no_window(), 0)


class TransportTest(SendTestCase):
    def test_queue_outbox_writes_entry_atomically(self):
        s = self.send
        answer = s.queue_outbox("peer-a", {"op": "file"})
        self.assertEqual(answer["peer"], "peer-a")
        names = os.listdir(self.outbox)
        self.assertEqual(names, [answer["queued"] + ".json"])
        self.assertTrue(self.receive.ENTRY_RE.match(names[0]))
        with open(os.path.join(self.outbox, names[0]), encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"op": "file"})

    def test_load_config(self):
        self.write_config(PUSH_CFG)
        self.assertEqual(self.send.load_config(), PUSH_CFG)

    def test_ssh_command(self):
        s = self.send
        with mock.patch.object(s, "first_existing", return_value="ssh"):
            self.assertEqual(s.ssh_command(PUSH_CFG), [
                "ssh", "-i", KEY, "-o", "IdentitiesOnly=yes",
                "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
                "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
                "-o", "ServerAliveCountMax=3", "-T", "--", "user@192.0.2.10"])

    def test_load_config_rejects_bad_peer(self):
        for cfg in ({"peer": "-x"}, {"peer": "Peer B"}, {"peer": "a;b"}, {"peer": 3},
                    {}, ["peer-b"]):
            with self.subTest(cfg=cfg):
                self.write_config(cfg)
                with self.assertRaisesRegex(self.send.BridgeError, "invalid peer"):
                    self.send.load_config()

    def test_call_peer_rejects_bad_peer_before_ssh(self):
        self.write_config(dict(PUSH_CFG, peer="-oProxyCommand=x"))
        with mock.patch.object(self.send.subprocess, "run") as run:
            with self.assertRaisesRegex(self.send.BridgeError, "invalid peer"):
                self.send.call_peer({"op": "poll"})
        run.assert_not_called()

    def test_ssh_command_accepts_bracketed_ipv6_host(self):
        s = self.send
        cfg = dict(PUSH_CFG, ssh_target="bridge@[2001:db8::10]")
        with mock.patch.object(s, "first_existing", return_value="ssh"):
            self.assertEqual(s.ssh_command(cfg)[-2:], ["--", "bridge@[2001:db8::10]"])

    def test_ssh_command_rejects_option_like_target(self):
        for target in ("-oProxyCommand=x", "user@-oProxyCommand=x", "-user@host",
                       "user@host x", "host", None, 7):
            with self.subTest(target=target):
                with self.assertRaisesRegex(self.send.BridgeError, "invalid ssh_target"):
                    self.send.ssh_command(dict(PUSH_CFG, ssh_target=target))

    def test_ssh_command_rejects_bad_paths(self):
        for field in ("key", "known_hosts"):
            for value in ("relative/key", "-oProxyCommand=x", KEY + "\nx", None):
                with self.subTest(field=field, value=value):
                    with self.assertRaisesRegex(self.send.BridgeError, f"invalid {field}"):
                        self.send.ssh_command(dict(PUSH_CFG, **{field: value}))

    def test_call_peer_outbox_mode_queues(self):
        self.write_config({"peer": "peer-a", "mode": "outbox"})
        answer = self.send.call_peer({"op": "report"})
        self.assertTrue(answer["ok"])
        self.assertEqual(len(os.listdir(self.outbox)), 1)

    def call_push(self, *answers):
        self.write_config(PUSH_CFG)
        rec = Recorder(*answers)
        with mock.patch.object(self.send, "first_existing", return_value="ssh"), \
                mock.patch.object(self.send.subprocess, "run", rec):
            return self.send.call_peer({"op": "poll"}), rec

    def test_call_peer_push_sends_only_stdin_json(self):
        answer, rec = self.call_push(completed('banner\n{"ok": true, "items": []}\n'))
        self.assertEqual(answer, {"ok": True, "items": []})
        argv, kwargs = rec.calls[0]
        self.assertEqual(argv[-1], "user@192.0.2.10")
        self.assertEqual(kwargs["input"], '{"op": "poll"}')
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["timeout"], 180)
        self.assertEqual(kwargs["creationflags"], self.send.no_window())

    def test_call_peer_push_errors(self):
        s = self.send
        with self.assertRaisesRegex(s.BridgeError,
                                    r"no answer from peer-b \(ssh exit 255\): denied"):
            self.call_push(completed("", 255, "denied"))
        with self.assertRaisesRegex(s.BridgeError, "no answer from peer-b"):
            self.call_push(completed("garbage"))
        with self.assertRaisesRegex(s.BridgeError, "peer-b refused: unknown op"):
            self.call_push(completed('{"ok": false, "error": "unknown op"}'))


class CommandTest(SendTestCase):
    def test_cmd_file_normalizes_title_and_body(self):
        s = self.send
        task = {"task": {"title": "  Fix\n the   thing ", "body": None}}
        with mock.patch.object(s, "show", return_value=task), \
                mock.patch.object(s, "call_peer", return_value={"ok": True}) as call:
            self.assertEqual(s.cmd_file(CARD), {"ok": True})
        call.assert_called_once_with({"op": "file", "origin": CARD,
                                      "title": "Fix the thing", "body": "-"})

    def test_cmd_file_truncates(self):
        s = self.send
        task = {"task": {"title": "t" * 300, "body": "b" * 30000}}
        with mock.patch.object(s, "show", return_value=task), \
                mock.patch.object(s, "call_peer", return_value={"ok": True}) as call:
            s.cmd_file(CARD)
        request = call.call_args[0][0]
        self.assertEqual((len(request["title"]), len(request["body"])), (200, 20000))

    def return_card(self, body=None, parents=None):
        body = f"Bridge return card.\norigin={ORIGIN}\npeer_card={W_ID}\n" \
            if body is None else body
        return {"task": {"body": body},
                "parents": [{"id": W_ID}] if parents is None else parents}

    def run_report(self, r_card, w_card):
        s = self.send
        with mock.patch.object(s, "show", side_effect=[r_card, w_card]), \
                mock.patch.object(s, "call_peer", return_value={"ok": True}) as call:
            s.cmd_report(CARD)
        return call.call_args[0][0]

    def test_cmd_report_sends_result(self):
        cases = [
            ({"task": {"status": "done", "result": "R" * 30000}}, "R" * 20000),
            ({"task": {"status": "done"}, "latest_summary": "summary"}, "summary"),
            ({"task": {"status": "done"}}, "(no result text)"),
        ]
        for w_card, text in cases:
            self.assertEqual(self.run_report(self.return_card(), w_card),
                             {"op": "report", "card": ORIGIN, "text": text})

    def test_cmd_report_refuses(self):
        s = self.send
        with self.assertRaisesRegex(s.BridgeError, "card is not a bridge return card"):
            self.run_report(self.return_card(body=f"origin={ORIGIN}\n"), None)
        with self.assertRaisesRegex(s.BridgeError, "card is not a bridge return card"):
            self.run_report({"task": {"body": None}}, None)
        with self.assertRaisesRegex(s.BridgeError, "peer_card is not a parent"):
            self.run_report(self.return_card(parents=[]), None)
        with self.assertRaisesRegex(s.BridgeError, f"{W_ID} is not done"):
            self.run_report(self.return_card(), {"task": {"status": "running"}})


class MainTest(SendTestCase):
    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.send.main()
        return code, out.getvalue(), err.getvalue()

    def test_bad_usage(self):
        for argv in (["send.py"], ["send.py", "push", CARD], ["send.py", "file", "x"]):
            code, out, err = self.run_main(argv)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("usage: send.py file|report <card-id>", err)

    def test_dispatch(self):
        s = self.send
        with mock.patch.object(s, "cmd_file", return_value={"ok": True, "card": W_ID}), \
                mock.patch.object(s, "cmd_report", return_value={"ok": True, "r": 1}):
            self.assertEqual(self.run_main(["send.py", "file", CARD])[:2],
                             (0, json.dumps({"ok": True, "card": W_ID}) + "\n"))
            self.assertEqual(self.run_main(["send.py", "report", CARD])[:2],
                             (0, json.dumps({"ok": True, "r": 1}) + "\n"))

    def test_errors_become_json(self):
        s = self.send
        for exc in (s.BridgeError("refused"), OSError("no config"), ValueError("bad"),
                    KeyError("task"), subprocess.TimeoutExpired("ssh", 180)):
            with mock.patch.object(s, "cmd_file", side_effect=exc):
                code, out, _ = self.run_main(["send.py", "file", CARD])
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(out)["ok"])
