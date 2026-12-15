import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import storage


class QuotaForecastTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = dt.datetime(2026, 12, 12, 3, 0).timestamp()
        clock = patch.object(storage.time, "time", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        path = Path(directory.name) / "usage.sqlite3"
        storage.initialize(path)
        self.db = storage.connect(path)
        self.addCleanup(self.db.close)
        self.sink = storage.Sink(self.db, "antigravity")

    def sample(self, ago, value, **extra):
        window = dict(id="quota/gemini/weekly", label="Gemini Models · Weekly Limit Remaining",
                      window_minutes=10080, reset_at=self.now + 2 * 86400,
                      ts=self.now - ago * 60, remaining_percent=value)
        self.sink.quota(window | extra)

    def call(self, ago=0, model="gemini-test"):
        self.sink.event(dict(id=f"{model}-{ago}", ts=self.now - ago * 60,
                             model=model, total_tokens=1))

    def fetch(self):
        self.sink.commit({"state": "ok", "detail": ""})
        return storage.quota_overview(self.db)["quotas"][0]

    def test_weekly_only_counts_real_drops_in_the_past_hour_and_local_day(self):
        self.call()
        for minute in range(48 * 60, -1, -15):
            self.sample(minute, 24 + minute / 60)
        q = self.fetch()
        self.assertEqual((q["window_key"], q["family"]), ("gemini_week", "gemini"))
        self.assertEqual(q["history"][0]["ts"], self.now - 24 * 3600)
        result = q["forecast"]
        self.assertEqual(result["hour_used"], 1)
        self.assertEqual(result["today_used"], 3)
        self.assertEqual((result["daily_use"], result["days_left"]), (8, 3))
        self.assertEqual(result["state"], "projected")

    def test_partial_hour_and_one_drop_do_not_get_scaled_up(self):
        self.call()
        self.sample(32, 100)
        self.sample(21, 99)
        self.sample(0, 99)
        result = self.fetch()["forecast"]
        self.assertEqual(result["hour_used"], 1)
        self.assertEqual(result["days_left"], 99 / 8)
        self.assertEqual(result["today_used"], 1)
        self.clock.return_value = self.now + 39 * 60
        result = self.fetch()["forecast"]
        self.assertEqual((result["hour_used"], result["days_left"]), (1, 99 / 8))

    def test_only_today_restarts_at_each_recovery_not_at_deadline_corrections(self):
        self.call()
        self.sample(165, 90, reset_at=self.now - 60 * 60)
        self.sample(160, 86, reset_at=self.now - 60 * 60)
        self.sample(50, 100)
        self.assertEqual(self.fetch()["forecast"]["today_used"], 0)
        self.sample(45, 96)
        self.assertEqual(self.fetch()["forecast"]["today_used"], 4)
        self.sample(30, 98)
        self.assertEqual(self.fetch()["forecast"]["today_used"], 0)
        self.sample(15, 95)
        self.sample(0, 90, reset_at=self.now + 86400)
        result = self.fetch()["forecast"]
        self.assertEqual((result["today_used"], result["hour_used"]), (3, 7))
        self.assertAlmostEqual(result["days_left"], 90 / 56)

    def test_early_weekly_recovery_does_not_change_other_windows(self):
        self.sink = storage.Sink(self.db, "codex")
        for ago, weekly, short in [(125, 75, 96), (105, 30, 92), (65, 100, 91), (0, 96, 90)]:
            self.sample(ago, weekly, id="codex/secondary",
                        reset_at=self.now + (7 * 86400 - 65 * 60 if ago <= 65 else 2 * 86400))
            self.sample(ago, short, id="codex/primary", window_minutes=300, reset_at=self.now + 3600)
        self.sink.commit(None)
        quotas = storage.quota_overview(self.db)["quotas"]
        self.assertEqual({q["id"]: q["forecast"]["today_used"] for q in quotas},
                         {"codex/secondary": 4, "codex/primary": 6})

    def test_first_reading_after_scheduled_reset_can_already_include_usage(self):
        self.sample(85, 95, reset_at=self.now - 3600)
        self.sample(75, 79, reset_at=self.now - 3600)
        self.sample(55, 97)
        self.sample(0, 94)
        result = self.fetch()["forecast"]
        self.assertEqual(result["today_used"], 6)

    def test_early_reset_between_samples_does_not_carry_past_midnight(self):
        self.sample(165, 65)
        self.sample(140, 50)
        reset = self.now - 120 * 60 + 7 * 86400
        self.sample(110, 98, reset_at=reset)
        self.assertEqual(self.fetch()["forecast"]["today_used"], 2)
        self.clock.return_value = self.now + 22 * 3600
        self.sample(-21 * 60, 95, reset_at=reset)
        self.sample(-22 * 60, 94, reset_at=reset)
        self.assertEqual(self.fetch()["forecast"]["today_used"], 1)

    def test_restored_amount_restarts_at_zero_in_its_own_unit(self):
        for ago, left in [(50, 60), (30, 35), (20, 50), (0, 46)]:
            self.sample(ago, None, remaining_amount=left, unit="requests")
        self.assertEqual(self.fetch()["forecast"]["today_used"], 4)

    def test_first_debit_fixes_a_previously_sliding_five_hour_reset(self):
        self.call(2)
        # While full the service moves the deadline with each poll. It becomes
        # fixed when the first request starts the five-hour window.
        for ago, left, start in [(10, 100, -10), (5, 100, -5), (0, 98.75, -2)]:
            self.sample(ago, left, window_minutes=300, reset_at=self.now + (300 + start) * 60)
        q = self.fetch()
        self.assertEqual(q["forecast"]["hour_used"], 1.25)
        self.assertEqual(q["forecast"]["today_used"], 1.25)
        self.assertIn("drop_range", q["history"][-1])
        self.assertNotIn("break_before", q["history"][-1])

    def test_unrelated_reset_never_looks_like_first_debit(self):
        self.call()
        self.sample(10, 100, window_minutes=300, reset_at=self.now + 290 * 60)
        self.sample(0, 80, window_minutes=300, reset_at=self.now + 90 * 60)
        q = self.fetch()
        self.assertIsNone(q["forecast"]["hour_used"])
        self.assertNotIn("drop_range", q["history"][-1])

    def test_first_reading_is_not_a_full_hour_of_usage(self):
        self.call(5)
        self.sample(5, 62)
        result = self.fetch()["forecast"]
        self.assertIsNone(result["hour_used"])
        self.assertIsNone(result["today_used"])
        self.assertNotIn("days_left", result)

    def test_only_a_new_call_moves_the_hour_and_start_is_exclusive(self):
        self.call(10)
        self.sample(80, 95)
        self.sample(70, 84)
        self.sample(45, 83)
        self.sample(20, 83)
        self.sample(10, 82)
        result = self.fetch()["forecast"]
        self.assertEqual((result["hour_used"], result["today_used"]), (2, 13))
        self.clock.return_value = self.now + 16 * 60
        self.assertEqual(self.fetch()["forecast"]["hour_used"], 2)
        self.call(-16)
        self.sample(-16, 82)
        self.assertEqual(self.fetch()["forecast"]["hour_used"], 1)

    def test_overnight_idle_hour_is_independent_of_today_and_chart_range(self):
        self.call(25 * 60)
        self.sample(25 * 60 + 35, 98)
        self.sample(25 * 60 + 20, 96)
        self.sample(25 * 60, 94)
        self.sample(15, 94)
        self.sample(0, 93)
        q = self.fetch()
        f = q["forecast"]
        self.assertEqual((f["hour_used"], f["daily_use"], f["days_left"]), (4, 32, 93 / 32))
        self.assertEqual(f["today_used"], 1)
        self.assertEqual(len(q["history"]), 2)

    def test_forecast_requires_matching_source_family_and_nonfuture_call(self):
        self.sample(95, 80)
        self.sample(75, 76)
        self.sample(15, 76)
        self.sample(0, 75)
        self.assertIsNone(self.fetch()["forecast"]["hour_used"])
        self.call(0, "claude-opus-5-5")
        self.call(-1)
        codex = storage.Sink(self.db, "codex")
        codex.event(dict(id="other", ts=self.now, model="gpt-6.3-astra", total_tokens=1))
        codex.commit(None)
        q = self.fetch()
        self.assertIsNone(q["forecast"]["hour_used"])
        self.assertNotIn("days_left", q["forecast"])
        self.assertEqual(q["forecast"]["today_used"], 5)
        self.assertIn("drop_range", q["history"][-1])
        self.call(75, "models/gemini-4-neon")
        self.assertEqual(self.fetch()["forecast"]["days_left"], 75 / 32)

    def test_only_first_delayed_reading_can_capture_last_call(self):
        self.call(15)
        self.sample(30, 90)
        self.sample(12, 88)
        self.sample(11, 81)
        result = self.fetch()["forecast"]
        self.assertEqual((result["hour_used"], result["today_used"]), (2, 9))

    def test_codex_minute_bucket_includes_report_just_after_call(self):
        self.sink = storage.Sink(self.db, "codex")
        self.call(10.5, "gpt-6.3-astra")
        for ago, value in [(25, 92), (10.75, 91), (10.25, 89), (5, 80)]:
            self.sample(ago, value, id="codex/primary", label="Codex · 7 天")
        result = self.fetch()["forecast"]
        self.assertEqual((result["hour_used"], result["today_used"]), (3, 12))

    def test_call_outside_history_retention_cannot_anchor_estimate(self):
        self.call(49 * 60)
        self.sample(49 * 60 + 10, 90)
        self.sample(49 * 60, 83)
        self.sample(10, 76)
        self.sample(0, 75)
        result = self.fetch()["forecast"]
        self.assertIsNone(result["hour_used"])
        self.assertNotIn("days_left", result)

    def test_historical_day_excludes_calls_at_next_midnight(self):
        self.call(270)
        self.call(180)
        self.sample(280, 91)
        self.sample(270, 89)
        self.sample(200, 89)
        self.sample(190, 83)
        self.fetch()
        result = storage.quota_overview(self.db, date="2026-12-11")["quotas"][0]["forecast"]
        self.assertEqual((result["hour_used"], result["today_used"]), (2, 8))

    def test_midnight_and_hour_are_independent(self):
        self.now = dt.datetime(2026, 12, 12, 0, 10).timestamp()
        self.clock.return_value = self.now
        self.call()
        for minute, value in [(50, 70), (30, 69), (10, 69), (0, 65)]:
            self.sample(minute, value)
        result = self.fetch()["forecast"]
        self.assertEqual((result["hour_used"], result["today_used"]), (5, 4))
        self.assertEqual(result["days_left"], 65 / 40)
        last = storage.quota_overview(self.db, date="2026-12-11")["quotas"][0]
        self.assertEqual(last["forecast"]["today_used"], 1)

    def test_chart_joins_sparse_observations_without_filling_gaps_or_linking_sessions(self):
        for minutes, left in [(23 * 60, 96), (7 * 60, 96), (110, 92), (5, 92)]:
            self.sample(minutes, left)
        history = self.fetch()["history"]
        self.assertEqual([p["remaining_percent"] for p in history], [96, 96, 92, 92])
        self.assertFalse(any("break_before" in p or "drop_range" in p for p in history))

    def test_equal_window_endpoints_measure_a_sparse_hour_without_linking_sessions(self):
        self.call()
        self.sample(60, 97)
        self.sample(0, 93)
        q = self.fetch()
        self.assertNotIn("break_before", q["history"][-1])
        self.assertNotIn("drop_range", q["history"][-1])
        self.assertEqual(q["forecast"]["hour_used"], 4)
        self.assertEqual(q["forecast"]["days_left"], 93 / 32)

    def test_sparse_drop_outside_hour_only_counts_toward_today(self):
        self.call(5)
        self.sample(125, 92)
        self.sample(5, 80)
        result = self.fetch()["forecast"]
        self.assertEqual(result["today_used"], 12)
        self.assertIsNone(result["hour_used"])
        self.assertNotIn("days_left", result)

    def test_consumption_projection_keeps_amount_units(self):
        self.call()
        for minute in (60, 40, 20, 0):
            self.sample(minute, None, unit="requests", remaining_amount=60 + minute / 10,
                        window_minutes=300, reset_at=self.now + 2 * 3600)
        result = self.fetch()["forecast"]
        self.assertEqual((result["state"], result["hours_left"]), ("projected", 10))
        self.assertEqual((result["hour_used"], result["today_used"]), (6, 6))

    def test_link_counts_new_sample_call_not_the_previous_one(self):
        self.sample(4, 78)
        self.sample(0, 77)
        for identifier, offset in (("old", -240), ("new", 0), ("outside", .001)):
            self.sink.event(dict(id=identifier, ts=self.now + offset, model="gemini-test", total_tokens=1))
        q = self.fetch()
        self.assertEqual(q["forecast"]["days_left"], 77 / 8)
        start, end = q["history"][-1]["drop_range"]
        records = storage.monitor(self.db, start=start, end=end)
        self.assertEqual([event["id"] for event in records["events"]], ["new"])

    def test_cannot_link_or_forecast_across_boundary(self):
        cases = [
            {"window_minutes": 300},
            {"reset_at": self.now - 300},
            {"reset_at": self.now + 86400},
            {"reset_at": None},
            {"remaining_percent": None, "unit": "credits", "remaining_amount": 100},
            {"remaining_percent": 5},
            {"remaining_percent": None},
        ]
        for previous in cases:
            with self.subTest(previous=previous):
                with self.db:
                    self.db.execute("DELETE FROM quotas")
                    self.db.execute("DELETE FROM quota_history")
                self.sink = storage.Sink(self.db, "antigravity")
                self.call()
                self.sample(15, 80, **previous)
                self.sample(0, 78)
                q = self.fetch()
                self.assertIn("break_before", q["history"][-1])
                self.assertNotIn("drop_range", q["history"][-1])
                self.assertIsNone(q["forecast"]["hour_used"])
                self.assertNotIn("days_left", q["forecast"])

    def test_single_burst_counts_and_flat_unpriced_calls_do_not_imply_zero_cost(self):
        self.call()
        self.sample(60, 75)
        self.sample(40, 64)
        self.sample(20, 64)
        self.sample(0, 64)
        result = self.fetch()["forecast"]
        self.assertEqual(result["days_left"], 64 / 88)
        self.sample(60, 64)
        result = self.fetch()["forecast"]
        self.assertEqual(result["state"], "unobserved")
        self.assertIsNone(result["hour_used"])
        self.assertNotIn("days_left", result)

    def test_stale_paused_or_no_reset(self):
        self.call()
        for minute in (60, 40, 20, 0):
            self.sample(minute, 70 + minute / 10, reset_at=None)
        self.assertEqual(self.fetch()["forecast"]["days_left"], 70 / 48)
        self.call(-61)
        self.clock.return_value = self.now + 61 * 60
        self.assertEqual(self.fetch()["forecast"]["state"], "stale")
        self.clock.return_value = self.now
        storage.update_settings(self.db, {"antigravity_enabled": False})
        self.assertEqual(self.fetch()["forecast"]["state"], "paused")

    def test_codex_rounding_jitter_and_nearly_empty_window(self):
        self.sink = storage.Sink(self.db, "codex")
        self.call(0, "gpt-6.3-astra")
        for minute, jitter in ((30, 0), (15, 2), (0, -1)):
            self.sample(minute, 1 + minute, id="codex/secondary", label="Codex · 7 天",
                        reset_at=self.now + 86400 + jitter)
        q = self.fetch()
        self.assertEqual((q["window_key"], q["family"]), ("codex_week", "all"))
        self.assertEqual(q["forecast"]["days_left"], 1 / 240)
        self.assertEqual(q["forecast"]["hour_used"], 30)

    def test_empty_and_expired_are_distinct_from_missing(self):
        self.call()
        self.sample(30, 12)
        self.sample(15, 3)
        self.sample(0, 0)
        result = self.fetch()["forecast"]
        self.assertEqual(result["state"], "empty")
        self.assertEqual(result["today_used"], 12)
        self.sample(0, None)
        self.assertEqual(self.fetch()["forecast"]["state"], "missing")
        self.sample(0, 83, reset_at=self.now)
        self.assertEqual(self.fetch()["forecast"]["state"], "expired")
