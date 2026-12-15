import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import storage


class QuotaCostForecastTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "usage.sqlite3"
        self.now = dt.datetime(2026, 12, 12, 14).timestamp()
        clock = patch.object(storage.time, "time", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        storage.initialize(self.path)
        self.db = storage.connect(self.path)
        self.addCleanup(self.db.close)

    def record(self, samples=(), calls=(), key="codex/secondary", minutes=10080, reset=None):
        # Output-only fixtures use the bundled USD rates for these three models.
        provider, model, tokens_per_usd = {
            "codex": ("codex", "gpt-6.3-astra", 25000),
            "gemini": ("antigravity", "gemini-4-carbon", 50000),
            "3p": ("antigravity", "claude-opus-5-5", 50000),
        }[key.split("/")[1] if key.startswith("quota/") else "codex"]
        sink = storage.Sink(self.db, provider)
        for ago, remaining in samples:
            sink.quota(dict(id=key, label=key, ts=self.now - ago * 60,
                            remaining_percent=remaining, window_minutes=minutes,
                            reset_at=reset or self.now + min(120, minutes) * 60))
        for ago, dollars in calls:
            ts = self.now - ago * 60
            sink.event(dict(id=f"{model}-{ts}", ts=ts, model=model, tier="standard",
                            input_tokens=0, cached_tokens=0,
                            output_tokens=None if dollars is None else int(dollars * tokens_per_usd)))
        sink.commit(None)

    def forecast(self, key="codex_week", date=None):
        return next(q["forecast"] for q in storage.quota_overview(self.db, date)["quotas"]
                    if q["window_key"] == key)

    def test_weighted_complete_drops_and_natural_hour_ending_at_last_call(self):
        self.record([(180, 99), (170, 98), (160, 98), (150, 97), (130, 94), (70, 94), (10, 94)],
                    [(170, 55), (160, 2), (150, 4), (130, 10), (70, 99), (12, .25), (10, .75)])
        # The first drop establishes the baseline. $6/1pt and $10/3pt give $16/4pt.
        result = self.forecast()
        self.assertEqual((result["usd_per_point"], result["hour_usd"]), (4, 1))
        self.assertEqual((result["hour_used"], result["daily_use"]), (.25, 2))
        self.assertEqual((result["days_left"], result["today_used"]), (47, 5))
        self.clock.return_value += 75 * 60
        self.assertEqual(self.forecast()["days_left"], 47)

    def test_hour_and_calibration_are_isolated_by_source_family_and_duration(self):
        self.record([(120, 99), (110, 98), (100, 96), (10, 96)], [(100, 12), (10, 3)])
        self.record([(120, 90), (110, 88), (100, 87), (15, 87)], [(100, 8), (15, 2)],
                    key="quota/gemini/week")
        self.record([(120, 90), (110, 89), (100, 85), (15, 85)], key="quota/gemini/short", minutes=300)
        self.record([(120, 85), (110, 82), (100, 81), (0, 81)], [(100, 20), (0, 7)],
                    key="quota/3p/week")
        for key, rate, hour in [("codex_week", 6, 3), ("gemini_week", 8, 2),
                                ("gemini_5h", 2, 2), ("third_week", 20, 7)]:
            with self.subTest(key=key):
                result = self.forecast(key)
                self.assertEqual((result["usd_per_point"], result["hour_usd"]), (rate, hour))
        self.assertEqual(self.forecast("gemini_5h")["hours_left"], 85)

    def test_skip_partial_pricing_missing_calls_refill_and_reset(self):
        self.record([(180, 80), (170, 78), (160, 77), (150, 75), (140, 74), (135, 90), (130, 87)],
                    [(160, 15), (156, None), (150, 7), (130, 28)], reset=self.now - 125 * 60)
        self.record([(120, 100), (110, 98), (100, 96), (10, 96), (0, 96)],
                    [(110, 30), (100, 6), (0, 1)])
        # Only the $15 / 1pt and $6 / 2pt spans were fully observed and priced.
        self.assertEqual(self.forecast()["usd_per_point"], 7)
        self.assertEqual(self.forecast()["today_used"], 4)

    def test_incomplete_recent_cost_uses_a_real_drop_or_unknown_not_zero(self):
        self.record([(120, 90), (110, 89), (100, 88), (20, 88), (5, 88), (0, 88)],
                    [(100, 10), (5, None), (0, 1)])
        result = self.forecast()
        self.assertNotIn("days_left", result)
        self.assertNotEqual(result["state"], "steady")
        self.record([(0, 87)])
        self.assertEqual(self.forecast()["days_left"], 87 / 8)

    def test_calibration_survives_pruning_replay_and_restart_without_double_counting(self):
        self.record([(30, 95), (20, 94), (10, 93)], [(10, 6)])
        self.clock.return_value = self.now = self.now + 49 * 3600
        storage.initialize(self.path)
        self.assertEqual(self.db.execute("SELECT count(*) FROM quota_history").fetchone()[0], 0)
        for _ in range(2):
            self.record([(120, 88), (110, 87), (100, 85), (20, 85), (0, 85)],
                        [(100, 6), (0, 1)])
            storage.initialize(self.path)
            self.assertEqual(self.forecast()["usd_per_point"], 4)

    def test_archived_anchor_joins_live_drop_then_counts_exactly_once(self):
        self.record([(50, 95), (40, 94), (30, 94), (20, 93)], [(37, 2), (20, 4)])
        # The retention boundary now falls between the two drops, splitting $2 + $4.
        self.now += 48 * 3600 - 35 * 60
        self.clock.return_value = self.now
        self.record([(120, 88), (110, 87), (100, 85), (0, 85)], [(100, 6), (0, 1)])
        self.assertEqual(self.forecast()["usd_per_point"], 4)
        self.clock.return_value += 20 * 60
        storage.initialize(self.path)
        self.assertEqual(self.forecast()["usd_per_point"], 4)

    def test_archived_price_refreshes_after_repricing_and_late_call(self):
        self.record([(30, 95), (20, 94), (10, 93)], [(10, 6)])
        original = self.now - 10 * 60
        self.clock.return_value = self.now = self.now + 49 * 3600
        self.record([(10, 90), (0, 90)], [(0, 1)])
        self.assertEqual(self.forecast()["usd_per_point"], 6)
        with self.db:
            self.db.execute("UPDATE events SET usd=9 WHERE ts=?", (original,))
        self.assertEqual(self.forecast()["usd_per_point"], 9)
        self.record(calls=[(49 * 60 + 15, 3)])
        storage.initialize(self.path)
        self.assertEqual(self.forecast()["usd_per_point"], 12)

    def test_late_event_and_repricing_update_the_same_interval_once(self):
        self.record([(120, 90), (110, 89), (100, 88), (10, 88), (0, 88)], [(100, 2), (0, 1)])
        self.assertEqual(self.forecast()["usd_per_point"], 2)
        for _ in range(2):
            self.record(calls=[(105, 4)])
            self.assertEqual(self.forecast()["usd_per_point"], 6)
        with self.db:
            self.db.execute("UPDATE events SET usd=8 WHERE ts=?", (self.now - 105 * 60,))
        self.assertEqual(self.forecast()["usd_per_point"], 10)

    def test_past_day_ignores_later_calibration_and_calls(self):
        self.record([(960, 90), (950, 89), (940, 88), (860, 88), (850, 88)], [(940, 6), (850, 1)])
        self.record([(120, 85), (110, 84), (100, 83), (10, 83), (0, 83)], [(100, 2), (0, 3)])
        past = self.forecast(date="2026-12-11")
        self.assertEqual((past["usd_per_point"], past["hour_usd"]), (6, 1))

    def test_weekly_calibration_follows_codex_when_slots_swap(self):
        self.record([(140, 95), (120, 94), (100, 92)], [(100, 10)], key="codex/primary")
        self.record([(30, 100), (0, 100)], minutes=300, key="codex/primary")
        self.record([(30, 92), (0, 92)], [(0, 1)])
        self.assertEqual(self.forecast()["usd_per_point"], 5)
        self.assertIsNone(self.forecast("codex_5h")["usd_per_point"])

    def test_idle_weekly_meter_keeps_priced_hour_after_chart_expires(self):
        self.record([(140, 95), (120, 94), (100, 92), (10, 92), (0, 92)],
                    [(100, 10), (0, 1)], reset=self.now + 6 * 86400)
        before = self.forecast()
        self.clock.return_value += 49 * 3600
        storage.initialize(self.path)
        self.assertEqual(self.forecast()["days_left"], before["days_left"])
