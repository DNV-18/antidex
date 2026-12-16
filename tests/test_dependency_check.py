import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import dependency_check as probe


class DependencyCheckTests(unittest.TestCase):
    def test_missing_tools_do_not_require_accounts_or_open_logs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            home = root / "custom"
            archive = home / "archived_sessions/old/rollout-sample.jsonl.zst"
            log = root / ".gemini/antigravity-ide/brain/test/.system_generated/logs/transcript_full.jsonl"
            for path in (archive, log):
                path.parent.mkdir(parents=True)
                path.touch()
            with patch.dict(os.environ, HOME=folder, CODEX_HOME=str(home)), \
                    patch.object(probe.codex_resets, "_binary", return_value=None), \
                    patch.object(probe.antigravity, "_agy_binary", return_value=None), \
                    patch.object(subprocess, "run", side_effect=AssertionError), \
                    patch.object(Path, "open", side_effect=AssertionError):
                result = probe.check()
            self.assertFalse(result["codexCLI"])
            self.assertEqual((result["agy"], result["agyOK"]), ("missing", False))
            self.assertTrue(result["archives"] and result["codexLogs"] and result["antigravityLogs"])

    def test_uses_only_legacy_safe_version_query(self):
        with patch.object(probe.antigravity, "_agy_binary", return_value="/bin/agy"), \
                patch.object(subprocess, "run") as run:
            for output, expected in [(b"agy v1.5.21", ("1.5.21", False)),
                                     (b"1.5.22", ("1.5.22", True)),
                                     (b"1.10.0", ("1.10.0", True)),
                                     (b"unrecognized", ("unknown", False))]:
                run.return_value.stdout = output
                self.assertEqual(probe.agy_version(), expected)
            for call in run.call_args_list:
                self.assertEqual(call.args[0], ["/bin/agy", "--version"])
                self.assertEqual(call.kwargs["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")
                self.assertLessEqual(call.kwargs["timeout"], 3)

    def test_optional_tool_errors_do_not_hide_python(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, HOME=folder, CODEX_HOME=folder), \
                patch.object(probe.antigravity, "_agy_binary", return_value="/bin/agy"), \
                patch.object(probe.codex_resets, "_binary", side_effect=PermissionError), \
                patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("agy", 3)):
            result = probe.check()
            self.assertTrue(result["python"])
            self.assertEqual((result["agy"], result["agyOK"]), ("unknown", False))
            self.assertFalse(result["codexCLI"] or result["codexLogs"] or result["antigravityLogs"])

    def test_zstd_fallbacks(self):
        with patch.dict(sys.modules, compression=None), patch("shutil.which", return_value=None), \
                patch("os.access", return_value=False):
            self.assertEqual(probe.zstd_support(), "missing")
            with patch("shutil.which", return_value="/bin/zstd"):
                self.assertEqual(probe.zstd_support(), "command")
        from types import SimpleNamespace
        with patch.dict(sys.modules, compression=SimpleNamespace(zstd=object())):
            self.assertEqual(probe.zstd_support(), "builtin")

    def test_isolated_invocation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / ".codex/sessions/2026/01/01/rollout-test.jsonl"
            source.parent.mkdir(parents=True)
            source.touch()
            agy = root / "agy"
            agy.write_text('#!/bin/sh\necho "agy v2.0.0"\n')
            agy.chmod(0o755)
            output = subprocess.check_output(
                [sys.executable, "-B", "-I", "-S", str(Path(probe.__file__).resolve())],
                cwd=folder, env={"PATH": folder, "HOME": folder}, timeout=10)
            self.assertEqual(len(output.splitlines()), 1)
            result = json.loads(output)
            self.assertTrue(result["codexLogs"] and result["agyOK"])
            self.assertFalse(result["archives"] or result["antigravityLogs"])
            self.assertEqual(result["python"], ".".join(map(str, sys.version_info[:3])))
            self.assertEqual(result["agy"], "2.0.0")
