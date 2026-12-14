"""Shared test setup: a temporary bridge dir and freshly imported modules.

No test touches the network, a real hermes executable or a real ssh client:
subprocess.run and subprocess.Popen are always mocked.
"""
import importlib
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE = os.path.join(ROOT, "bridge")
if BRIDGE not in sys.path:
    sys.path.insert(0, BRIDGE)


def completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class Recorder:
    """Stands in for subprocess.run: records each call, returns queued answers."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


class BridgeTestCase(unittest.TestCase):
    """Each test gets its own HERMES_BRIDGE_DIR and reloaded bridge modules."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        env = mock.patch.dict(os.environ, {"HERMES_BRIDGE_DIR": self.dir})
        env.start()
        self.addCleanup(env.stop)
        import receive
        import send
        import pull
        self.receive = importlib.reload(receive)
        self.send = importlib.reload(send)
        self.pull = importlib.reload(pull)
        self.outbox = os.path.join(self.dir, "outbox")

    def write_entry(self, name, content):
        os.makedirs(self.outbox, exist_ok=True)
        path = os.path.join(self.outbox, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(content)
        return path

    def read_log(self):
        with open(os.path.join(self.dir, "receive.log"), encoding="utf-8") as fh:
            return fh.read()
