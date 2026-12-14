import contextlib
import io
import json
import os
import sys
import types
from unittest import mock

from support import BridgeTestCase

PEER = "peer-a"
CFG = {"peer": PEER, "ssh_target": "user@192.0.2.20",
       "key": os.path.abspath("/keys/bridge"),
       "known_hosts": os.path.abspath("/keys/known_hosts")}


class StopWatch(Exception):
    pass


class ApplyTest(BridgeTestCase):
    def test_rejects_unsupported_requests(self):
        p = self.pull
        for request in (None, [], {"op": "poll"}, {"op": "watch"}):
            with self.assertRaisesRegex(self.receive.BridgeError, "unsupported queued op"):
                p.apply(PEER, request)

    def test_dispatches_file_and_report(self):
        p, r = self.pull, self.receive
        with mock.patch.object(r, "op_file", return_value="F") as op_file, \
                mock.patch.object(r, "op_report", return_value="R") as op_report:
            self.assertEqual(p.apply(PEER, {"op": "file"}), "F")
            self.assertEqual(p.apply(PEER, {"op": "report"}), "R")
        op_file.assert_called_once_with(PEER, {"op": "file"})
        op_report.assert_called_once_with(PEER, {"op": "report"})

    def test_handle_outcomes(self):
        p, r = self.pull, self.receive
        item = {"id": "e1", "request": {"op": "file"}}
        with mock.patch.object(p, "apply", return_value={"ok": True}):
            self.assertTrue(p.handle(PEER, item))
        for message in ("card is not a blocked bridge card of this peer",
                        "unsupported queued op", "invalid origin", "missing title"):
            with mock.patch.object(p, "apply", side_effect=r.BridgeError(message)):
                self.assertTrue(p.handle(PEER, item), message)
        with mock.patch.object(p, "apply",
                               side_effect=r.BridgeError("hermes executable not found")):
            self.assertFalse(p.handle(PEER, item))
        log = self.read_log()
        self.assertIn("op=pull\tok\te1", log)
        self.assertIn("op=pull\tfinal\te1 invalid origin", log)
        self.assertIn("op=pull\terror\te1 hermes executable not found", log)


class PollTest(BridgeTestCase):
    def test_nothing_queued(self):
        p = self.pull
        with mock.patch.object(p.send, "call_peer", return_value={"ok": True}) as call:
            self.assertEqual(p.poll_once(PEER), [])
        call.assert_called_once_with({"op": "poll"})

    def test_acks_in_order_until_first_retryable_failure(self):
        p = self.pull
        items = [{"id": "e1"}, {"id": "e2"}, {"id": "e3"}]
        with mock.patch.object(p.send, "call_peer",
                               side_effect=[{"ok": True, "items": items}, {"ok": True}]) \
                as call, mock.patch.object(p, "handle", side_effect=[True, False]):
            self.assertEqual(p.poll_once(PEER), ["e1"])
        self.assertEqual(call.call_args_list[1], mock.call({"op": "ack", "ids": ["e1"]}))


class WatchTest(BridgeTestCase):
    def test_streams_acks_and_reconnects_with_backoff(self):
        p = self.pull
        first = mock.Mock(returncode=0, stdout=iter([
            "not json\n",
            '{"keepalive": true}\n',
            '{"id": "e1", "request": {}}\n',
            '{"id": "e2", "request": {}}\n',
            '{"id": "e3", "request": {}}\n',
        ]))
        second = mock.Mock(returncode=255, stdout=iter([]))
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == 2:
                raise StopWatch

        with mock.patch.object(p.subprocess, "Popen", side_effect=[first, second]) as popen, \
                mock.patch.object(p.send, "ssh_command", return_value=["ssh"]), \
                mock.patch.object(p, "handle", side_effect=[True, True, False]) as handle, \
                mock.patch.object(p.send, "call_peer",
                                  side_effect=[{"ok": True}, p.send.BridgeError("down")]) \
                as call, \
                mock.patch.object(p.time, "time", side_effect=[0, 100, 200, 210]), \
                mock.patch.object(p.time, "sleep", fake_sleep):
            with self.assertRaises(StopWatch):
                p.watch(PEER, CFG)

        self.assertEqual(sleeps, [1, 2])
        self.assertEqual(popen.call_args.kwargs["shell"], False)
        self.assertEqual(popen.call_args.kwargs["creationflags"], self.pull.send.no_window())
        first.stdin.write.assert_called_once_with('{"op": "watch"}')
        first.stdin.close.assert_called_once_with()
        self.assertEqual(handle.call_count, 3)
        self.assertEqual(call.call_args_list, [mock.call({"op": "ack", "ids": ["e1"]}),
                                               mock.call({"op": "ack", "ids": ["e2"]})])
        log = self.read_log()
        self.assertIn("op=watch\terror\tack: down", log)
        self.assertIn("op=watch\tdisconnected\texit 255", log)


class SingleInstanceTest(BridgeTestCase):
    def run_lock(self, os_name, module_name, module):
        fh = mock.Mock()
        out = io.StringIO()
        with mock.patch.object(self.pull.os, "name", os_name), \
                mock.patch.dict(sys.modules, {module_name: module}), \
                mock.patch.object(self.pull, "open", create=True, return_value=fh) as opener, \
                contextlib.redirect_stdout(out):
            try:
                result = self.pull.single_instance()
            except SystemExit as exc:
                result = exc
        opener.assert_called_once_with(self.pull.LOCK, "a+")
        return fh, result, out.getvalue()

    def test_windows(self):
        msvcrt = types.SimpleNamespace(LK_NBLCK=2, locking=mock.Mock())
        fh, result, out = self.run_lock("nt", "msvcrt", msvcrt)
        self.assertIs(result, fh)
        msvcrt.locking.assert_called_once_with(fh.fileno(), 2, 1)
        self.assertEqual(out, "")
        msvcrt.locking.side_effect = OSError
        _, result, out = self.run_lock("nt", "msvcrt", msvcrt)
        self.assertEqual(result.code, 0)
        self.assertEqual(json.loads(out),
                         {"ok": False, "error": "another watcher is running"})

    def test_posix(self):
        fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=mock.Mock())
        fh, result, _ = self.run_lock("posix", "fcntl", fcntl)
        self.assertIs(result, fh)
        fcntl.flock.assert_called_once_with(fh, 6)
        fcntl.flock.side_effect = BlockingIOError
        _, result, out = self.run_lock("posix", "fcntl", fcntl)
        self.assertEqual(result.code, 0)
        self.assertIn("another watcher is running", out)

    def test_lock_lives_in_bridge_dir(self):
        self.assertEqual(self.pull.LOCK, self.send.BRIDGE_DIR + self.pull.os.sep + "pull.lock")


class MainTest(BridgeTestCase):
    def run_main(self, argv):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(self.pull.send, "load_config", return_value=CFG), \
                contextlib.redirect_stdout(out):
            code = self.pull.main()
        return code, out.getvalue()

    def test_watch_mode(self):
        p = self.pull
        with mock.patch.object(p, "single_instance") as lock, \
                mock.patch.object(p, "watch") as watch:
            self.assertEqual(self.run_main(["pull.py", "--watch"]), (0, ""))
        lock.assert_called_once_with()
        watch.assert_called_once_with(PEER, CFG)

    def test_one_poll(self):
        with mock.patch.object(self.pull, "poll_once", return_value=["e1"]):
            code, out = self.run_main(["pull.py"])
        self.assertEqual((code, json.loads(out)), (0, {"ok": True, "acked": ["e1"]}))

    def test_poll_errors(self):
        p = self.pull
        for exc in (p.send.BridgeError("refused"), OSError("io"), ValueError("bad")):
            with mock.patch.object(p, "poll_once", side_effect=exc):
                code, out = self.run_main(["pull.py"])
            self.assertEqual(code, 1)
            self.assertFalse(json.loads(out)["ok"])
        self.assertIn("op=pull\terror\tpoll: refused", self.read_log())
