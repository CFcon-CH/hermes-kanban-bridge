import contextlib
import importlib
import io
import os
import runpy
import sys
from unittest import mock

from support import BRIDGE, BridgeTestCase


class EntrypointTest(BridgeTestCase):
    def run_script(self, name, argv):
        out, err = io.StringIO(), io.StringIO()
        saved_path = list(sys.path)
        try:
            with mock.patch.object(sys, "argv", argv), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                runpy.run_path(os.path.join(BRIDGE, name), run_name="__main__")
        finally:
            sys.path[:] = saved_path
        return out.getvalue(), err.getvalue()

    def test_receive_exits_with_main_code(self):
        with self.assertRaises(SystemExit) as ctx:
            self.run_script("receive.py", ["receive.py"])
        self.assertEqual(ctx.exception.code, 2)

    def test_send_exits_with_main_code(self):
        with self.assertRaises(SystemExit) as ctx:
            self.run_script("send.py", ["send.py"])
        self.assertEqual(ctx.exception.code, 2)

    def test_pull_needs_peer_config(self):
        with self.assertRaises(FileNotFoundError):
            self.run_script("pull.py", ["pull.py"])


class BridgeDirTest(BridgeTestCase):
    def test_env_var_sets_all_paths(self):
        self.assertEqual(self.receive.BRIDGE_DIR, self.dir)
        self.assertEqual(self.send.BRIDGE_DIR, self.dir)
        self.assertEqual(self.receive.OUTBOX, os.path.join(self.dir, "outbox"))
        self.assertEqual(self.receive.LOG, os.path.join(self.dir, "receive.log"))

    def test_default_is_home_hermes_bridge(self):
        default = os.path.join(os.path.expanduser("~"), ".hermes", "bridge")
        for value in (None, ""):
            env = {k: v for k, v in os.environ.items() if k != "HERMES_BRIDGE_DIR"}
            if value is not None:
                env["HERMES_BRIDGE_DIR"] = value
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(importlib.reload(self.receive).BRIDGE_DIR, default)
                self.assertEqual(importlib.reload(self.send).BRIDGE_DIR, default)
