import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import storage


class QuotaHistoryTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "ledger.sqlite3"
        self.now = dt.datetime(2026, 12, 12, 2, 0).timestamp()
        clock = patch.object(storage.time, "time", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        storage.initialize(self.path)
        self.db = storage.connect(self.path)
        self.addCleanup(self.db.close)

    def record(self, provider, observations):
        sink = storage.Sink(self.db, provider)
        for ts, values in observations:
            sink.quota(dict({"id": "quota", "label": "窗口", "ts": ts}, **values))
        sink.commit({"state": "ok", "detail": ""})

    def test_preserves_real_observations_across_resets_and_units(self):
        start = self.now - 24 * 3600
        self.record("codex", [
            (start - 1, {"remaining_percent": 50}),
            (start, {"remaining_percent": 12, "reset_at": start + 3600}),
            (start + 65, {"remaining_percent": 2, "reset_at": start + 3600}),
            (start + 61, {"remaining_percent": 6, "reset_at": start + 3600}),
            (start + 3600, {"remaining_percent": 100, "reset_at": self.now + 3600}),
            (self.now, {"remaining_percent": 0, "reset_at": self.now}),
        ])
        self.record("antigravity", [
            (start + 900, {"remaining_amount": 5, "unit": "requests"}),
            (start + 1800, {"remaining_amount": 0, "unit": "requests"}),
            (self.now, {})
        ])
        result = {q["provider"]: q for q in storage.quota_overview(self.db)["quotas"]}
        samples = result["codex"]["history"]
        self.assertEqual([(p["ts"], p["remaining_percent"], p["reset_at"]) for p in samples], [
            (start, 12, start + 3600), (start + 65, 2, start + 3600),
            (start + 3600, 100, self.now + 3600), (self.now, 0, self.now)])
        self.assertEqual([(p["remaining_percent"], p["remaining_amount"], p["unit"])
                          for p in result["antigravity"]["history"]],
                         [(None, 5, "requests"), (None, 0, "requests"), (None, None, None)])
        self.assertEqual(result["codex"]["remaining_percent"], 0)
        past = storage.quota_overview(self.db, date="2026-12-11")
        midnight = self.now - 2 * 3600
        self.assertTrue(all(p["ts"] < midnight for q in past["quotas"] for p in q["history"]))

    def test_chart_covers_last_24_hours_and_keeps_older_points_for_calibration(self):
        ages = [36, 24, 16, 8, 2, 0]
        self.record("codex", [(self.now - age * 3600, {"remaining_percent": 60 + age}) for age in ages])
        history = storage.quota_overview(self.db)["quotas"][0]["history"]
        self.assertEqual([point["ts"] for point in history], [self.now - age * 3600 for age in ages[1:]])
        self.assertEqual(self.db.execute("SELECT count(*) FROM quota_history").fetchone()[0], len(ages))

    def test_retention_and_idempotent_upgrade_from_old_daily_rows(self):
        old = self.now - 49 * 3600
        self.record("codex", [(old, {"remaining_percent": 12}), (self.now, {"remaining_percent": 34})])
        with self.db:
            self.db.execute("DROP TABLE quota_history")
            self.db.execute("PRAGMA user_version=1")
        for _ in range(2):
            storage.initialize(self.path)
        quota = storage.quota_overview(self.db)["quotas"][0]
        self.assertEqual([p["ts"] for p in quota["history"]], [self.now])
        self.assertEqual(self.db.execute("SELECT count(*) FROM quotas").fetchone()[0], 2)
        self.clock.return_value = self.now + 49 * 3600
        self.record("codex", [(old, {"remaining_percent": 12})])
        self.assertEqual(storage.quota_overview(self.db)["quotas"][0]["history"], [])
        self.assertEqual(self.db.execute("SELECT count(*) FROM quota_history").fetchone()[0], 0)
