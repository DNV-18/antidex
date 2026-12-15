"""Selectable quota windows, freshness and notification preferences."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import antidex
import storage


class MenuOptionsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "usage.sqlite3"
        self.now = 1_800_000_000
        clock = patch.object(storage.time, "time", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        storage.initialize(self.path)
        self.db = storage.connect(self.path)
        self.addCleanup(self.db.close)
        self.reader = antidex.MenuStatusReader(self.path)
        self.addCleanup(self.reader.close)

    def quota(self, key, percent, minutes=10080, age=0, reset=600, label=None):
        sink = storage.Sink(self.db, "antigravity" if key.startswith("quota/") else "codex")
        sink.quota(dict(id=key, label=label or key, remaining_percent=percent, ts=self.now-age,
                        reset_at=None if reset is None else self.now+reset, window_minutes=minutes))
        sink.commit(dict(state="ok", detail=""))

    def status(self, **changes):
        if changes:
            storage.update_settings(self.db, changes)
        return self.reader.read()

    def test_pair_uses_duration_and_model_group_not_slot_order(self):
        self.quota("codex/primary", 4, minutes=300)
        self.quota("codex/secondary", 93)
        self.quota("codex_bengalfox/secondary", 2)
        self.quota("quota/opaque/week", 29.9, label="Gemini Models · Weekly Limit Remaining")
        self.quota("quota/3p/week", 6)
        self.quota("quota/Gemini/short", 80, minutes=300)
        result = self.status(menu_display="quota_pair")
        self.assertEqual(result["text"], "C 93% G 30%")
        self.assertIn("Gemini", result["quota_hint"])
        self.assertIn("周", result["quota_hint"])
        self.assertEqual(self.status(menu_quota_pair=["gemini_5h", "codex_5h"])["text"], "G 80% C 4%")
        self.assertEqual(self.status(menu_quota_pair=["gemini_5h", "gemini_week"])["text"], "G5h 80% G周 30%")
        self.assertEqual(self.status(menu_display="quota_pin", menu_quota_pin="third_week")["text"],
                         "Claude/GPT 周 6%")

    def test_expired_paused_and_unavailable_are_not_zero(self):
        self.quota("codex/primary", 0, reset=20)
        self.quota("quota/Gemini/weekly", 100, reset=None)
        self.assertEqual(self.status(menu_display="quota_pair")["text"], "C 0% G 100%")
        self.clock.return_value = self.now + 20
        self.assertEqual(self.status()["text"], "C — G 100%")
        self.assertEqual(self.status(antigravity_enabled=False)["text"], "C — G —")
        self.assertIn("已暂停", self.status()["quota_hint"])
        self.assertEqual(self.status(menu_display="quota_lowest")["text"], "额度 —")

    def test_lowest_only_considers_favorites_and_uses_latest_per_group(self):
        self.quota("codex/primary", 12)
        self.quota("codex/secondary", 2, minutes=300)
        self.quota("quota/Gemini/retired", 3, age=30)
        self.quota("quota/Gemini/current", 30)
        self.quota("quota/3p/short", 0.4, minutes=300)
        self.assertEqual(self.status(menu_display="quota_lowest",
                                     menu_quota_favorites=["codex_week", "gemini_week"])["text"], "Codex 周 12%")
        self.assertEqual(self.status(menu_quota_favorites=["gemini_week", "third_5h"])["text"],
                         "Claude/GPT 5h <1%")
        self.quota("quota/Gemini/current", None)
        self.assertEqual(self.status(menu_quota_favorites=["gemini_week"])["text"], "额度 —")

    def test_thresholds_follow_logical_window_and_ignore_missing_reset_for_low(self):
        self.quota("codex/secondary", 20, minutes=300)
        self.quota("codex/primary", 12)
        self.quota("quota/Gemini/weekly", 100, reset=None)
        self.quota("quota/Gemini/short", 3, minutes=300, reset=None)
        status = self.status(quota_alerts=True, quota_threshold=7, quota_thresholds={"codex_week": 16})
        self.assertEqual({q["window_key"]: q["threshold"] for q in status["alerts"]},
                         {"codex_5h": 7, "codex_week": 16})
        self.assertFalse(status["quota_recovery"])
        status = self.status(quota_recovery=True)
        self.assertTrue(status["quota_recovery"])
        self.assertEqual({q["window_key"] for q in status["alerts"]}, {"codex_5h", "codex_week", "gemini_week"})
        self.assertEqual(self.status(quota_thresholds={})["alerts"][0]["threshold"], 7)

    def test_invalid_windows_and_overrides_cannot_partially_save(self):
        previous = storage.settings(self.db)
        for invalid in [{"menu_quota_pin": "wrong"}, {"menu_quota_pair": ["gemini_week"]},
                        {"menu_quota_pair": ["codex_week", "codex_week"]},
                        {"menu_quota_pair": [[], {}]}, {"menu_quota_favorites": []},
                        {"menu_quota_favorites": "codex_week"}, {"menu_quota_favorites": [True]},
                        {"quota_thresholds": []}, {"quota_thresholds": {"invalid": 5}},
                        {"quota_thresholds": {"codex_week": True}}, {"quota_thresholds": {"codex_week": 100}},
                        {"quota_recovery": 1}]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.status(menu_display="quota_pair", **invalid)
        self.assertEqual(storage.settings(self.db), previous)
