from contextlib import closing
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import unittest

import antidex
import storage


# Allow the same startup window as the menu while the machine is busy.
STARTUP_TIMEOUT = 20


class ParentLifetimeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.runtime = self.home / "runtime.json"
        path = self.home / "usage.sqlite3"
        storage.initialize(path)
        with closing(storage.connect(path)) as db:
            storage.update_settings(db, {"codex_enabled": False, "antigravity_enabled": False})
        self.env = dict(os.environ, ANTIDEX_HOME=temp.name, HOME=temp.name, CODEX_HOME=temp.name)
        self.env.pop("ANTIDEX_PARENT_PID", None)
        self.command = [sys.executable, "-B", antidex.__file__, "serve"]

    def start(self, command):
        proc = subprocess.Popen(command, env=self.env, stdout=subprocess.PIPE, start_new_session=True)
        self.addCleanup(self.stop, proc)
        self.assertTrue(select.select([proc.stdout], [], [], STARTUP_TIMEOUT)[0], "service did not start")
        self.assertTrue(proc.stdout.readline().startswith(b"http://127.0.0.1:"))
        return proc

    def stop(self, proc):
        # A failed regression can leave the service behind its simulated menu owner.
        if not proc.stdout.closed:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            proc.communicate(timeout=5)

    def test_killing_the_menu_releases_the_service_and_allows_restart(self):
        owner = self.start([sys.executable, "-B", "-c", """
import os, subprocess, sys
os.environ["ANTIDEX_PARENT_PID"] = str(os.getpid())
subprocess.run(sys.argv[1:])
""", *self.command])
        descriptor = json.loads(self.runtime.read_text())
        owner.kill()
        # Relaunch immediately, while the old service may still own service.lock.
        self.env["ANTIDEX_PARENT_PID"] = str(os.getpid())
        replacement = self.start(self.command)
        # The service inherits stdout. EOF means it also exited, not just the owner.
        owner.communicate(timeout=5)
        self.assertEqual(descriptor["owner_pid"], owner.pid)
        current = json.loads(self.runtime.read_text())
        self.assertEqual(current["pid"], replacement.pid)
        self.assertEqual(current["owner_pid"], os.getpid())
        replacement.terminate()
        replacement.communicate(timeout=5)
        self.assertFalse(self.runtime.exists())

    def test_parent_already_gone_does_not_start_collectors(self):
        env = dict(self.env, ANTIDEX_PARENT_PID="1")
        result = subprocess.run(self.command, env=env, stdout=subprocess.PIPE, check=True, timeout=STARTUP_TIMEOUT)
        self.assertEqual(result.stdout, b"")
        self.assertFalse(self.runtime.exists())

    def test_standalone_service_can_be_reused_without_adopting_it(self):
        service = self.start(self.command)
        before = json.loads(self.runtime.read_text())
        self.assertNotIn("owner_pid", before)
        duplicate = subprocess.run(self.command, env=self.env, check=True, stdout=subprocess.PIPE, timeout=STARTUP_TIMEOUT)
        self.assertIn(str(before["port"]).encode(), duplicate.stdout)
        self.assertIsNone(service.poll())
        self.assertEqual(json.loads(self.runtime.read_text()), before)
        service.terminate()
        service.communicate(timeout=5)
        self.assertFalse(self.runtime.exists())
