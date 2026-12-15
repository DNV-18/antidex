"""Manual refresh uses the existing collectors and never starts a model turn."""
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import antidex
from collectors import antigravity as ag
import storage


def report(remaining):
    group = {"id": "gemini", "buckets": [
        {"id": "week", "window": "weekly", "remaining_fraction": remaining}]}
    return json.dumps({"command": {"data": {"groups": [group]}}}).encode()


class QuotaSyncTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.path = Path(home.name) / "usage.sqlite3"
        storage.initialize(self.path)
        self.db = storage.connect(self.path)
        self.addCleanup(self.db.close)
        storage.update_settings(self.db, {"refresh_seconds": 300})
        self.wake = {p: threading.Event() for p in storage.PROVIDERS}
        self.sync = antidex.QuotaSync()
        credits = patch.object(self.sync.reset_credits, "read")
        self.read_credits = credits.start()
        self.addCleanup(credits.stop)
        self.server = SimpleNamespace(db_path=self.path, quota_sync=self.sync, wake=self.wake)
        self.stop = threading.Event()
        self.threads = []
        self.scanned = threading.Event()
        self.calls = []
        self.release = threading.Event()
        self.started = threading.Event()
        self.response = report(0.4)
        for obj, key, value in (
                (ag, "_roots", lambda: []),
                (ag, "_agy_binary", lambda: "/test/agy"),
                (ag, "_QUOTA", ag._QuotaPoller()),
                (ag, "_run_agy", self.cli)):
            mock = patch.object(obj, key, value)
            mock.start()
            self.addCleanup(mock.stop)
        collector = patch.dict(antidex.COLLECTORS, {"codex": self.codex})
        collector.start()
        self.addCleanup(collector.stop)
        self.addCleanup(self.stop_scans)

    def cli(self, binary, *args):
        self.calls.append(args)
        if args == ("--version",):
            return b"agy 1.5.22"
        self.started.set()
        if not self.release.wait(3):
            raise TimeoutError()
        return self.response

    def codex(self, sink):
        self.scanned.set()
        return {"state": "ok", "detail": "日志读取完成"}

    def cached(self):
        ts = time.time() - 80
        sink = storage.Sink(self.db, "antigravity")
        sink.set("agy_quota_check", {"at": ts, "binary": "/test/agy", "ok": True, "detail": "可用"})
        sink.quota(dict(id="quota/gemini/week", label="Gemini", ts=ts, remaining_percent=77))
        sink.commit({"state": "ok", "detail": ""})
        return ts

    def start(self):
        for p in storage.PROVIDERS:
            worker = threading.Thread(target=antidex.scan_loop,
                                      args=(p, self.path, self.stop, self.wake[p], self.sync))
            worker.start()
            self.threads.append(worker)
        self.until(lambda: len(self.sync.status()["sources"]) == 2)

    def stop_scans(self):
        self.stop.set()
        self.release.set()
        for wake in self.wake.values():
            wake.set()
        for worker in self.threads:
            worker.join(2)
            self.assertFalse(worker.is_alive())

    def until(self, condition):
        deadline = time.monotonic() + 2
        while not condition():
            if time.monotonic() > deadline:
                self.fail(f"Timed out with state {self.sync.status()}")
            time.sleep(.01)

    def test_manual_bypasses_cache_scans_codex_and_publishes_on_completion(self):
        self.cached()
        self.start()
        self.assertFalse(self.calls)
        self.scanned.clear()
        first = antidex.sync_quotas(self.server)
        self.assertTrue(self.started.wait(1))
        self.assertTrue(self.scanned.wait(1))
        # Multiple request threads and new log scans share the single in-flight query.
        self.assertEqual(antidex.sync_quotas(self.server)["requested_at"], first["requested_at"])
        self.read_credits.assert_called_once_with(force=True)
        self.wake["antigravity"].set()
        self.until(lambda: self.sync.status()["pending"] == ["antigravity"])
        self.assertEqual(storage.quota_overview(self.db)["quotas"][0]["remaining_percent"], 77)
        # A network wait must not keep a write lock.
        storage.update_settings(self.db, {"theme": "dark"})
        self.release.set()
        self.until(lambda: not self.sync.status()["pending"])
        self.assertEqual(self.calls, [("--version",), ("usage", "--json")])
        self.assertEqual(storage.quota_overview(self.db)["quotas"][0]["remaining_percent"], 40)
        status = self.sync.status()["sources"]
        self.assertEqual(status["antigravity"]["state"], "ok")
        self.assertGreaterEqual(status["antigravity"]["success_at"], first["requested_at"])
        self.assertGreaterEqual(status["codex"]["scanned_at"], first["requested_at"])

    def test_bad_reply_keeps_previous_snapshot_and_success_timestamp(self):
        previous = self.cached()
        self.start()
        self.response = b"bad json"
        self.release.set()
        antidex.sync_quotas(self.server)
        self.until(lambda: not self.sync.status()["pending"])
        status = self.sync.status()["sources"]["antigravity"]
        self.assertEqual(status["state"], "error")
        self.assertEqual(status["success_at"], previous)
        self.assertNotIn("bad json", str(status))
        self.assertEqual(storage.quota_overview(self.db)["quotas"][0]["ts"], previous)
        # A second manual retry after failure must not wait five minutes either.
        self.response = report(0.51)
        antidex.sync_quotas(self.server)
        self.until(lambda: not self.sync.status()["pending"])
        self.assertEqual(storage.quota_overview(self.db)["quotas"][0]["remaining_percent"], 51)

    def test_disabled_collectors_are_never_invoked(self):
        storage.update_settings(self.db, {"codex_enabled": False, "antigravity_enabled": False})
        self.start()
        self.assertEqual(antidex.sync_quotas(self.server)["pending"], [])
        self.read_credits.assert_not_called()
        self.assertFalse(self.calls)
        self.assertFalse(self.scanned.is_set())

    def test_only_regular_unchanged_codex_polls_count_toward_idle_check(self):
        storage.update_settings(self.db, {"refresh_seconds": 15})
        wake = self.wake["codex"]
        polls, queries = [], []

        def collect(sink):
            i = len(polls)
            polls.append(i)
            return dict(state="ok", detail="", logs_changed=i == 120, backlog=int(i == 240))

        def wait(delay):
            # Initial scan 0, changes at 120 and backlog at 240 both reset 119 samples.
            # Poll 241 drains that backlog, 242 is an early wakeup. Start counting at 243.
            if len(polls) == 483:
                self.stop.set()
            return len(polls) == 242

        self.read_credits.side_effect = lambda **kw: queries.append((polls[-1], kw))
        with patch.dict(antidex.COLLECTORS, codex=collect), patch.object(wake, "wait", wait):
            antidex.scan_loop("codex", self.path, self.stop, wake, self.sync)
        self.assertEqual(queries, [(i, dict(idle_wake=wake)) for i in (362, 482)])

    def test_idle_result_uses_one_read_for_both_windows_and_no_usage_event(self):
        # The 5-minute option needs six scheduled polls. Complete the worker before
        # its wakeup scan, without waiting on real time or running the installed CLI.
        self.sync = antidex.QuotaSync()
        wake = self.wake["codex"]
        wait_for_reply = wake.wait
        waits = []
        limits = dict(primary=dict(usedPercent=23, windowDurationMins=300),
                      secondary=dict(usedPercent=45, windowDurationMins=10080))
        reply = dict(rateLimitsByLimitId={"codex": limits}, accountId="private")
        with patch.object(antidex.codex_resets, "_session") as session:
            session.return_value.__enter__.return_value = (None, reply)

            def wait(delay):
                waits.append(delay)
                if len(waits) == 7:
                    self.assertTrue(wait_for_reply(2))
                    return True
                if len(waits) == 8:
                    self.stop.set()
                return False

            with patch.object(wake, "wait", wait):
                antidex.scan_loop("codex", self.path, self.stop, wake, self.sync)
            session.assert_called_once()
        quotas = storage.latest_quotas(self.db, time.time())
        self.assertEqual([q["remaining_percent"] for q in quotas], [77, 55])
        self.assertEqual(self.db.execute("SELECT count(*) FROM events").fetchone()[0], 0)
        self.assertNotIn("private", str(self.sync.status()))

    def test_idle_failure_keeps_previous_quota_and_waits_another_120_samples(self):
        storage.update_settings(self.db, {"refresh_seconds": 15})
        sink = storage.Sink(self.db, "codex")
        sink.quota(dict(id="codex/primary", label="Codex", remaining_percent=80, ts=time.time()-60))
        sink.commit(None)
        sync, wake = antidex.QuotaSync(), self.wake["codex"]
        polls = 0

        with patch.object(antidex.codex_resets, "fetch", side_effect=TimeoutError("private")) as fetch:
            def wait(delay):
                nonlocal polls
                self.assertEqual(delay, 15)
                worker = sync.reset_credits.worker
                if worker:
                    worker.join(2)
                    self.assertFalse(worker.is_alive())
                self.assertEqual(fetch.call_count, polls // 120)
                if polls == 240:
                    self.stop.set()
                polls += 1
                return False

            with patch.object(wake, "wait", wait):
                antidex.scan_loop("codex", self.path, self.stop, wake, sync)
            self.assertEqual(sync.reset_credits.read()["state"], "error")
            self.assertEqual(fetch.call_count, 2)
        self.assertEqual(storage.latest_quotas(self.db, time.time())[0]["remaining_percent"], 80)

    def test_missing_cli_finishes_without_reporting_success(self):
        with patch.object(ag, "_agy_binary", return_value=None):
            self.start()
            antidex.sync_quotas(self.server)
            self.until(lambda: not self.sync.status()["pending"])
            status = self.sync.status()["sources"]["antigravity"]
            self.assertEqual(status["state"], "error")
            self.assertIsNone(status["success_at"])
            self.assertIn("agy", status["detail"])
            self.assertFalse(self.calls)

    def test_worker_error_does_not_leave_pending_or_expose_raw_error(self):
        self.cached()
        self.start()
        with patch.object(ag, "_fetch_quota", side_effect=RuntimeError("private data")):
            antidex.sync_quotas(self.server)
            self.until(lambda: not self.sync.status()["pending"])
        status = self.sync.status()["sources"]["antigravity"]
        self.assertEqual(status["state"], "error")
        self.assertNotIn("private data", str(status))

    def test_manual_joins_automatic_lookup_and_pause_discards_its_result(self):
        self.start()
        self.assertTrue(self.started.wait(1))
        antidex.sync_quotas(self.server)
        storage.update_settings(self.db, {"antigravity_enabled": False})
        self.wake["antigravity"].set()
        self.until(lambda: not self.sync.status()["pending"])
        self.assertEqual(self.sync.status()["sources"]["antigravity"]["state"], "paused")
        self.assertEqual(len(self.calls), 2)
        self.release.set()
        self.until(lambda: ag._QUOTA.pending is not None and not ag._QUOTA.pending.empty())
        storage.update_settings(self.db, {"antigravity_enabled": True})
        self.wake["antigravity"].set()
        self.until(lambda: self.sync.status()["sources"]["antigravity"]["state"] == "ok")
        self.assertEqual(len(self.calls), 4)


if __name__ == "__main__":
    unittest.main()
