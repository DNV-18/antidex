from contextlib import closing
import datetime as dt
import os
import sqlite3
import time
import unittest
from unittest.mock import patch

from quota_week import predicate, resolve


def at(text):
    return dt.datetime.fromisoformat(text).timestamp()


NOW = at("2026-12-12T12:00")


def quota(source, key, reset, *, observed=NOW, minutes=10080, label=""):
    return dict(provider=source, id=key, ts=observed, reset_at=at(reset) if reset else None,
                window_minutes=minutes, label=label)


class QuotaWeekTest(unittest.TestCase):
    def test_only_weekly_account_windows_set_codex_dates(self):
        rows = [
            quota("codex", "codex/primary", "2026-12-17T15:34"),
            quota("codex", "codex/secondary", "2026-12-15T16:00", observed=NOW-3600),
            quota("codex", "codex_bengalfox/secondary", "2026-12-18T18:00"),
            quota("codex", "codex/primary", "2026-12-12T18:00", minutes=300),
        ]
        self.assertEqual(resolve(rows, "codex", NOW), [
            dict(provider="codex", group="Codex", start=at("2026-12-10T15:34"), end=at("2026-12-17T15:34"))])

    def test_new_report_advances_to_the_new_week_on_reset_day(self):
        old = quota("codex", "codex/primary", "2026-12-12T08:00", observed=at("2026-12-12T07:00"))
        previous, = resolve([old], "codex", at("2026-12-12T07:30"))
        self.assertEqual((previous["start"], previous["end"]), (at("2026-12-05T08:00"), at("2026-12-12T08:00")))
        upcoming = quota("codex", "codex/primary", "2026-12-19T08:00")
        cycle, = resolve([old, upcoming], "codex", NOW)
        self.assertEqual((cycle["start"], cycle["end"]), (at("2026-12-12T08:00"), at("2026-12-19T08:00")))

    def test_replacement_countdown_keeps_seconds(self):
        observed = at("2026-12-12T03:06:00")
        upcoming = quota("codex", "codex/primary", "2026-12-19T03:05:15", observed=observed)
        old = quota("codex", "codex/primary", "2026-12-17T15:34", observed=observed-60)
        cycle, = resolve([old, upcoming], "codex", NOW)
        self.assertEqual((cycle["start"], cycle["end"]), (at("2026-12-12T03:05:15"), at("2026-12-19T03:05:15")))

    def test_absent_stale_and_implausible_observations_do_not_create_a_week(self):
        groups = [[], [quota("codex", "codex/secondary", None)],
                  [quota("codex", "codex/primary", "2026-12-11")],
                  [quota("codex", "codex/primary", "2026-12-29")],
                  [quota("codex", "codex/primary", "2026-12-15", observed=at("2026-10-01"))],
                  [quota("codex", "codex/primary", "2026-12-15", observed=at("2026-12-13"))],
                  [quota("codex", "codex_bengalfox/secondary", "2026-12-15")]]
        for rows in groups:
            with self.subTest(rows=rows):
                self.assertEqual(resolve(rows, "codex", NOW)[0]["start"], None)
                self.assertEqual(resolve(rows, "codex", NOW)[0]["end"], None)

    def test_end_day_survives_cleared_weekly_reset_only_for_its_original_bucket(self):
        group_id = "quota/Gemini Models/gemini-weekly"
        latest = quota("antigravity", group_id, None)
        confirmed = quota("antigravity", group_id, "2026-12-12T08:00", observed=at("2026-12-11T22:00"))
        for rows in ([latest, confirmed], [confirmed, latest]):
            cycle, = resolve(rows, "antigravity", NOW)
            self.assertEqual((cycle["start"], cycle["end"]), (at("2026-12-05T08:00"), at("2026-12-12T08:00")))
            self.assertIsNone(resolve(rows, "antigravity", at("2026-12-13"))[0]["start"])
        for old in [dict(confirmed, id="quota/Gemini Models/retired"),
                    dict(confirmed, reset_at=at("2026-12-16")), dict(confirmed, window_minutes=300)]:
            self.assertIsNone(resolve([old, latest], "antigravity", NOW)[0]["start"])
        self.assertIsNone(resolve([confirmed, dict(latest, window_minutes=300)], "antigravity", NOW)[0]["start"])

    def test_predicate_filters_the_provider_window_and_model_together(self):
        rows = [quota("codex", "codex/secondary", "2026-12-17T15:34"),
                quota("antigravity", "quota/Gemini Models/gemini-weekly", "2026-12-14T02:54"),
                quota("antigravity", "quota/3p/3p-weekly", "2026-12-13T02:00",
                      label="Claude and GPT models · Weekly Limit Remaining")]
        cycles = resolve(rows, "all", NOW)
        self.assertEqual([(x["group"], x["start"], x["end"]) for x in cycles], [
            ("Codex", at("2026-12-10T15:34"), at("2026-12-17T15:34")),
            ("Gemini", at("2026-12-07T02:54"), at("2026-12-14T02:54")),
            ("Claude 和 GPT", at("2026-12-06T02:00"), at("2026-12-13T02:00"))])
        events = [
            ("codex", "gpt-6", at("2026-12-10"), 0),
            ("codex", None, at("2026-12-11"), 1),
            ("antigravity", "gemini-4-neon-medium", at("2026-12-08"), 1),
            ("antigravity", "MODEL_GOOGLE_GEMINI_3_PRO", at("2026-12-14T02:53:59"), 1),
            ("antigravity", "models/gemini-3", at("2026-12-07T02:53:59"), 0),
            ("antigravity", "claude-opus-5-5", at("2026-12-07"), 1),
            ("antigravity", "MODEL_OPENAI_GPT_OSS_120B", at("2026-12-14"), 0),
            ("antigravity", "openai/gpt-oss-120b", at("2026-12-13T01:59"), 1),
            ("antigravity", "chat-gemini-lookalike", NOW, 0),
            ("antigravity", None, NOW, 0)]
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE events (provider TEXT, model TEXT, ts REAL, expected INTEGER)")
        db.executemany("INSERT INTO events VALUES (?,?,?,?)", events)
        sql, args = predicate(cycles)
        self.assertEqual(db.execute("SELECT count(*) FROM events WHERE expected != (" + sql + ")", args).fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT count(*) FROM events WHERE " + sql, args).fetchone()[0], 5)

    def test_missing_group_never_uses_another_reset(self):
        rows = [quota("antigravity", "quota/Gemini Models/gemini-weekly", "2026-12-14"),
                quota("antigravity", "quota/Claude and GPT models/3p-weekly", None),
                quota("antigravity", "quota/3p/old-weekly", "2026-12-16", observed=NOW-7200)]
        codex, gemini, external = resolve(rows, "all", NOW)
        self.assertIsNone(codex["start"])
        self.assertEqual(gemini["start"], at("2026-12-07"))
        self.assertIsNone(external["start"])
        self.assertIsNone(resolve([], "antigravity", NOW)[0]["start"])
        common, = resolve([quota("antigravity", "quota/All Models/global-weekly", "2026-12-16")],
                          "antigravity", NOW)
        sql, args = predicate([common])
        with closing(sqlite3.connect(":memory:")) as db:
            self.assertEqual(db.execute("SELECT " + sql + " FROM (SELECT 'antigravity' AS provider, "
                                        "NULL AS model, ? AS ts)", [*args, NOW]).fetchone()[0], 1)

    def test_seven_days_stay_168_hours_across_daylight_saving_transitions(self):
        try:
            with patch.dict(os.environ, TZ="America/New_York"):
                time.tzset()
                for now, reset, start in [
                    ("2026-03-07T12:00", "2026-03-09T08:00", "2026-03-02T07:00"),
                    ("2026-10-30T12:00", "2026-11-02T08:00", "2026-10-26T09:00"),
                ]:
                    observed = at(now)
                    cycle, = resolve([quota("codex", "codex/primary", reset, observed=observed)],
                                     "codex", observed)
                    self.assertEqual((cycle["start"], cycle["end"]), (at(start), at(reset)))
                    self.assertEqual((cycle["end"] - cycle["start"])/3600, 168)
        finally:
            time.tzset()
