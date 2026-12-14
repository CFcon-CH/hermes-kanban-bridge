import contextlib
import io
import json
import os
import subprocess
import sys
from unittest import mock

from support import BridgeTestCase, Recorder, completed

PEER = "peer-a"
CARD = "t_abc123"
W_ID = "t_def456"
R_ID = "t_0a1b2c"


def created(card):
    return completed(json.dumps({"task": {"id": card}}))


def shown(assignee=PEER, status="blocked"):
    return completed(json.dumps({"task": {"id": CARD, "assignee": assignee,
                                          "status": status}}))


class ValidationTest(BridgeTestCase):
    def test_card_id(self):
        r = self.receive
        self.assertEqual(r.card_id(CARD, "card"), CARD)
        for bad in (None, 5, "t_XYZ123", "t_12345", "t_" + "a" * 17, "x" + CARD):
            with self.assertRaisesRegex(r.BridgeError, "invalid card"):
                r.card_id(bad, "card")

    def test_text_field(self):
        r = self.receive
        self.assertEqual(r.text_field("hello", "title", 10), "hello")
        self.assertEqual(r.text_field("a\nb", "body", 10), "a\nb")
        for bad in (None, 7, "", "   "):
            with self.assertRaisesRegex(r.BridgeError, "missing title"):
                r.text_field(bad, "title", 10)
        with self.assertRaisesRegex(r.BridgeError, "title longer than 3"):
            r.text_field("abcd", "title", 3)
        with self.assertRaisesRegex(r.BridgeError, "title must be one line"):
            r.text_field("a\nb", "title", 10, single_line=True)

    def test_created_id(self):
        r = self.receive
        self.assertEqual(r.created_id(json.dumps({"task": {"id": CARD}})), CARD)
        self.assertEqual(r.created_id(json.dumps({"id": CARD})), CARD)
        for bad in ("[1]", '{"task": "x"}', '{"task": {"id": "nope"}}'):
            with self.assertRaisesRegex(r.BridgeError, "invalid created card id"):
                r.created_id(bad)
        with self.assertRaises(ValueError):
            r.created_id("not json")


class LogTest(BridgeTestCase):
    def test_log_appends_tab_separated_line(self):
        self.receive.log(PEER, "file", "ok", "a b")
        line = self.read_log()
        self.assertTrue(line.endswith("\tpeer=peer-a\top=file\tok\ta b\n"))

    def test_log_ignores_unwritable_file(self):
        self.receive.LOG = os.path.join(self.dir, "missing", "receive.log")
        self.receive.log(PEER, "file", "ok")
        self.assertFalse(os.path.exists(self.receive.LOG))


class HermesTest(BridgeTestCase):
    def test_hermes_bin_prefers_candidates(self):
        r = self.receive
        with mock.patch.object(r.os.path, "isfile", return_value=True):
            self.assertEqual(r.hermes_bin(), r.HERMES_CANDIDATES[0])

    def test_hermes_bin_falls_back_to_path(self):
        r = self.receive
        with mock.patch.object(r.os.path, "isfile", return_value=False), \
                mock.patch.object(r.shutil, "which", return_value="/opt/bin/hermes"):
            self.assertEqual(r.hermes_bin(), "/opt/bin/hermes")

    def test_hermes_bin_not_found(self):
        r = self.receive
        with mock.patch.object(r.os.path, "isfile", return_value=False), \
                mock.patch.object(r.shutil, "which", return_value=None):
            with self.assertRaisesRegex(r.BridgeError, "hermes executable not found"):
                r.hermes_bin()

    def test_run_hermes_success_uses_argument_list(self):
        r = self.receive
        rec = Recorder(completed("out"))
        with mock.patch.object(r, "hermes_bin", return_value="hermes"), \
                mock.patch.object(r.subprocess, "run", rec):
            self.assertEqual(r.run_hermes(["kanban", "show"], stdin_text="in"), "out")
        argv, kwargs = rec.calls[0]
        self.assertEqual(argv, ["hermes", "kanban", "show"])
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["input"], "in")
        self.assertEqual(kwargs["timeout"], 120)
        self.assertEqual(kwargs["creationflags"], r.no_window())

    def test_no_window_hides_console_children_on_windows_only(self):
        r = self.receive
        with mock.patch.object(r.os, "name", "nt"):
            self.assertEqual(r.no_window(), 0x08000000)
        with mock.patch.object(r.os, "name", "posix"):
            self.assertEqual(r.no_window(), 0)

    def test_run_hermes_failure(self):
        r = self.receive
        rec = Recorder(completed("", 3, "boom\n"))
        with mock.patch.object(r, "hermes_bin", return_value="hermes"), \
                mock.patch.object(r.subprocess, "run", rec):
            with self.assertRaisesRegex(r.BridgeError,
                                        r"hermes kanban show failed \(exit 3\): boom"):
                r.run_hermes(["kanban", "show"])


class OpFileTest(BridgeTestCase):
    def run_file(self, req, *answers):
        rec = Recorder(*answers)
        with mock.patch.object(self.receive, "hermes_bin", return_value="hermes"), \
                mock.patch.object(self.receive.subprocess, "run", rec):
            return self.receive.op_file(PEER, req), rec

    def test_files_work_card_and_return_card(self):
        answer, rec = self.run_file(
            {"origin": CARD, "title": "Fix it", "body": "Details"},
            created(W_ID), created(R_ID))
        self.assertEqual(answer, {"ok": True, "card": W_ID, "report_card": R_ID})
        (w_argv, w_kw), (r_argv, r_kw) = rec.calls
        self.assertEqual(w_argv, [
            "hermes", "kanban", "create", "--triage", "--body-file", "-",
            "--created-by", "bridge-peer-a",
            "--idempotency-key", f"bridge:peer-a:{CARD}", "--json", "--", "Fix it"])
        self.assertEqual(w_argv[-2:], ["--", "Fix it"])
        self.assertTrue(w_kw["input"].startswith(
            f"Filed by the SSH bridge from peer-a, card {CARD}.\n"))
        self.assertTrue(w_kw["input"].endswith("\n\nDetails"))
        self.assertEqual(r_argv, [
            "hermes", "kanban", "create", "--assignee", PEER, "--parent", W_ID,
            "--body-file", "-", "--created-by", "bridge-peer-a",
            "--idempotency-key", f"bridge:peer-a:{CARD}:report", "--json",
            "--", f"Report back: peer-a {CARD}"])
        self.assertIn(f"origin={CARD}\npeer_card={W_ID}\n", r_kw["input"])

    def test_missing_body_defaults_to_dash(self):
        _, rec = self.run_file({"origin": CARD, "title": "T"},
                               created(W_ID), created(R_ID))
        self.assertTrue(rec.calls[0][1]["input"].endswith("\n\n-"))

    def test_rejects_invalid_input_before_any_call(self):
        r = self.receive
        cases = [
            ({"origin": "bad", "title": "T"}, "invalid origin"),
            ({"origin": CARD}, "missing title"),
            ({"origin": CARD, "title": "x" * 201}, "title longer than 200"),
            ({"origin": CARD, "title": "a\tb"}, "title must be one line"),
            ({"origin": CARD, "title": "--assignee=x"}, "invalid title"),
            ({"origin": CARD, "title": f"  --parent={W_ID}"}, "invalid title"),
            ({"origin": CARD, "title": "-x"}, "invalid title"),
            ({"origin": CARD, "title": "T", "body": "x" * 20001},
             "body longer than 20000"),
        ]
        for req, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(r.BridgeError, message):
                    self.run_file(req)


class OpReportTest(BridgeTestCase):
    def run_report(self, req, *answers):
        rec = Recorder(*answers)
        with mock.patch.object(self.receive, "hermes_bin", return_value="hermes"), \
                mock.patch.object(self.receive.subprocess, "run", rec):
            return self.receive.op_report(PEER, req), rec

    def test_completes_blocked_card(self):
        answer, rec = self.run_report({"card": CARD, "text": "Done."},
                                      shown(status="blocked"), completed())
        self.assertEqual(answer, {"ok": True, "card": CARD, "status": "done"})
        self.assertEqual([c[0] for c in rec.calls], [
            ["hermes", "kanban", "show", CARD, "--json"],
            ["hermes", "kanban", "complete", CARD, "--result",
             "Result from peer-a:\nDone.",
             "--summary", "Completed by the SSH bridge from peer-a"]])

    def test_unblocks_scheduled_card_before_completing(self):
        _, rec = self.run_report({"card": CARD, "text": "Done."},
                                 shown(status="scheduled"), completed(), completed())
        self.assertEqual([c[0][2] for c in rec.calls], ["show", "unblock", "complete"])
        self.assertEqual(rec.calls[1][0], [
            "hermes", "kanban", "unblock", CARD, "--reason", "report from peer-a"])

    def test_refuses_foreign_or_running_card(self):
        r = self.receive
        for card in (shown(assignee="other"), shown(status="running")):
            with self.assertRaisesRegex(r.BridgeError,
                                        "card is not a blocked bridge card of this peer"):
                self.run_report({"card": CARD, "text": "x"}, card)

    def test_validates_input(self):
        r = self.receive
        with self.assertRaisesRegex(r.BridgeError, "invalid card"):
            self.run_report({"card": "x", "text": "y"})
        with self.assertRaisesRegex(r.BridgeError, "missing text"):
            self.run_report({"card": CARD})
        with self.assertRaisesRegex(r.BridgeError, "text longer than 20000"):
            self.run_report({"card": CARD, "text": "x" * 20001})


ENTRY_A = "20260101T000000-0000000a.json"
ENTRY_B = "20260101T000001-0000000b.json"


class OutboxTest(BridgeTestCase):
    def test_poll_without_outbox(self):
        self.assertEqual(self.receive.op_poll(PEER, {}), {"ok": True, "items": []})

    def test_poll_returns_entries_oldest_first(self):
        self.write_entry(ENTRY_B, json.dumps({"op": "report"}))
        self.write_entry(ENTRY_A, json.dumps({"op": "file"}))
        self.write_entry("notes.txt", "ignored")
        os.makedirs(os.path.join(self.outbox, "acked"))
        answer = self.receive.op_poll(PEER, {})
        self.assertEqual(answer["items"], [
            {"id": ENTRY_A[:-5], "request": {"op": "file"}},
            {"id": ENTRY_B[:-5], "request": {"op": "report"}}])

    def test_poll_returns_at_most_20(self):
        for i in range(21):
            self.write_entry(f"20260101T0000{i:02d}-{i:08x}.json", "{}")
        self.assertEqual(len(self.receive.op_poll(PEER, {})["items"]), 20)

    def test_poll_stops_at_size_limit(self):
        self.write_entry(ENTRY_A, json.dumps({"body": "x" * (512 * 1024)}))
        self.assertEqual(self.receive.op_poll(PEER, {})["items"], [])

    def test_ack_moves_entries_and_accepts_missing_ones(self):
        self.write_entry(ENTRY_A, "{}")
        answer = self.receive.op_ack(PEER, {"ids": [ENTRY_A[:-5], ENTRY_B[:-5]]})
        self.assertEqual(answer, {"ok": True, "acked": [ENTRY_A[:-5], ENTRY_B[:-5]]})
        self.assertFalse(os.path.exists(os.path.join(self.outbox, ENTRY_A)))
        self.assertTrue(os.path.isfile(os.path.join(self.outbox, "acked", ENTRY_A)))

    def test_ack_validates_ids(self):
        r = self.receive
        for ids in (None, "x", ["a"] * 21):
            with self.assertRaisesRegex(r.BridgeError, "ids must be a list of at most 20"):
                r.op_ack(PEER, {"ids": ids})
        for ids in ([5], ["../x"], ["20260101T000000-0000000A"]):
            with self.assertRaisesRegex(r.BridgeError, "invalid entry id"):
                r.op_ack(PEER, {"ids": ids})


class WatchTest(BridgeTestCase):
    def run_watch(self, on_sleep):
        clock = {"t": 1000.0, "sleeps": 0}

        def fake_sleep(seconds):
            clock["sleeps"] += 1
            clock["t"] += 20
            on_sleep(clock)

        out = io.StringIO()
        with mock.patch.object(self.receive.time, "time", lambda: clock["t"]), \
                mock.patch.object(self.receive.time, "sleep", fake_sleep), \
                mock.patch.object(sys, "stdout", out):
            answer = self.receive.op_watch(PEER, {})
        self.assertEqual(answer, {"ok": True, "watch": "ended"})
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_streams_resends_keeps_alive_and_forgets_acked(self):
        path_a = self.write_entry(ENTRY_A, json.dumps({"op": "file"}))
        self.write_entry(ENTRY_B, "{corrupt")
        self.write_entry("notes.txt", "ignored")

        def on_sleep(clock):
            if clock["sleeps"] == 4:
                os.remove(path_a)
            if clock["sleeps"] == 5:
                clock["t"] += 12 * 3600

        lines = self.run_watch(on_sleep)
        entry = {"id": ENTRY_A[:-5], "request": {"op": "file"}}
        # t=1000 sent, t=1040 keepalive, t=1060 resent (60 s without ack)
        self.assertEqual(lines, [entry, {"keepalive": True}, entry])

    def test_without_outbox(self):
        def on_sleep(clock):
            clock["t"] += 12 * 3600

        self.assertEqual(self.run_watch(on_sleep), [])


class MainTest(BridgeTestCase):
    def run_main(self, argv, data=b""):
        out = io.StringIO()
        stdin = io.TextIOWrapper(io.BytesIO(data))
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(sys, "stdin", stdin), \
                contextlib.redirect_stdout(out):
            code = self.receive.main()
        return code, json.loads(out.getvalue()) if out.getvalue() else None

    def test_bad_usage(self):
        for argv in (["receive.py"], ["receive.py", "--peer"],
                     ["receive.py", "--host", PEER], ["receive.py", "--peer", "Bad!"]):
            code, answer = self.run_main(argv)
            self.assertEqual(code, 2)
            self.assertEqual(answer, {"ok": False,
                                      "error": "usage: receive.py --peer <name>"})

    def test_dispatches_and_logs(self):
        code, answer = self.run_main(["receive.py", "--peer", PEER], b'{"op": "poll"}')
        self.assertEqual((code, answer), (0, {"ok": True, "items": []}))
        self.assertIn("op=poll\tok\t[]", self.read_log())

    def test_rejects_bad_requests(self):
        cases = [
            (b"x" * (64 * 1024 + 1), "request too large"),
            (b"not json", "Expecting value"),
            (b"[1]", "request must be an object"),
            (b'{"op": "shell"}', "unknown op"),
            (b'{"op": "report", "card": "t_abc123", "text": "x"}', "hermes"),
        ]
        for data, message in cases:
            with self.subTest(message=message), \
                    mock.patch.object(self.receive, "hermes_bin",
                                      side_effect=self.receive.BridgeError(
                                          "hermes executable not found")):
                code, answer = self.run_main(["receive.py", "--peer", PEER], data)
                self.assertEqual(code, 1)
                self.assertFalse(answer["ok"])
                self.assertIn(message, answer["error"])
        self.assertIn("\terror\t", self.read_log())

    def test_timeout_is_reported(self):
        with mock.patch.object(self.receive, "op_poll",
                               side_effect=subprocess.TimeoutExpired("hermes", 120)):
            code, answer = self.run_main(["receive.py", "--peer", PEER], b'{"op": "poll"}')
        self.assertEqual(code, 1)
        self.assertIn("timed out", answer["error"])

    def test_disconnected_reader_is_not_an_error(self):
        for exc in (BrokenPipeError, ConnectionResetError):
            with mock.patch.object(self.receive, "op_watch", side_effect=exc):
                code, answer = self.run_main(["receive.py", "--peer", PEER],
                                             b'{"op": "watch"}')
            self.assertEqual((code, answer), (0, None))
        self.assertIn("op=watch\tclosed\treader disconnected", self.read_log())
