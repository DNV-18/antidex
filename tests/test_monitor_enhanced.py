import datetime as dt
import json
import math
import unittest
from unittest.mock import patch

import storage


class EnhancedMonitorTest(unittest.TestCase):
    def setUp(self):
        self.db = storage.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(storage.SCHEMA)
        storage.save_rate(self.db, 7)
        self.now = dt.datetime(2026, 12, 12, 11, 15).timestamp()
        clock = patch.object(storage.time, "time", return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def add(self, key, session, seconds=0, tokens=None, usd=None, provider="codex", model="m",
            inputs=None, cached=None, uncached=None):
        self.db.execute("""INSERT INTO events(provider,id,ts,session_id,total_tokens,usd,model,
                        input_tokens,cached_tokens,uncached_input_tokens) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (provider, key, self.now+seconds, session, tokens, usd, model, inputs, cached, uncached))

    def test_rank_sessions_by_total_with_ties_nulls_and_live_appends(self):
        for i in range(160):
            provider = storage.PROVIDERS[i % 2]
            self.add(str(i), str(i // 2), i % 3, i % 4 if i < 95 else None,
                     0.01 * (i % 5) if i < 81 else None, provider)
        self.add("again", "0", 1, 120, 1.1)
        self.add("unassigned", None, 1, 80, .5)
        for sort, column in [("tokens", "total_tokens"), ("cost", "usd")]:
            with self.subTest(sort=sort):
                expected = list(map(tuple, self.db.execute(f"""SELECT provider,session_id FROM events
                    WHERE session_id IS NOT NULL GROUP BY provider,session_id
                    ORDER BY sum({column}) DESC,max(ts) DESC,provider DESC,session_id DESC""")))
                params = dict(view="sessions", sort=sort)
                first = page = storage.monitor(self.db, **params)
                self.assertEqual(first["detail_summary"]["calls"], 162)
                self.assertEqual(first["unknown_calls"], 1)
                self.assertEqual(first["sessions"][0]["session_id"], "0")
                self.add("future", "new", 10, 300, 5)
                seen = []
                while True:
                    seen.extend((s["provider"], s["session_id"]) for s in page["sessions"])
                    if not page["next_cursor"]:
                        break
                    page = storage.monitor(self.db, **params, cursor=page["next_cursor"], limit=28)
                    self.assertEqual(set(page), {"sessions", "next_cursor"})
                self.assertEqual(seen, expected)
                self.db.execute("DELETE FROM events WHERE id='future'")
                with self.assertRaises(ValueError):
                    storage.monitor(self.db, view="sessions", cursor=first["next_cursor"])
                # A replay can change the sort order while all counts stay the same.
                self.db.execute(f"UPDATE events SET {column}=500 WHERE id='159'")
                with self.assertRaises(storage.SessionsChanged):
                    storage.monitor(self.db, **params, cursor=first["next_cursor"])
                self.db.execute(f"UPDATE events SET {column}=NULL WHERE id='159'")

    def test_family_and_search_scope_subtotals_pagination_and_export(self):
        self.add("a", "s", 1, 10, .25, "antigravity", "MODEL_GOOGLE_GEMINI_4")
        self.add("b", "s", 2, 7, None, "antigravity", "gemini-4")
        self.add("c", "other", 3, 2, 1, "antigravity", "google/gemini-4")
        self.add("d", "s", 4, 3, .5, "antigravity", "anthropic/claude-opus")
        self.add("e", "s", 5, 9, .5, "antigravity", "openai/gpt-oss")
        self.add("f", "s", 5, 30, .5, "codex", "gemini-4")
        self.add("g", "missing", 6, 80, 1, "antigravity", None)
        self.assertEqual(set(storage.session_keys(self.db)), {
            ("antigravity", "s"), ("antigravity", "other"), ("antigravity", "missing"), ("codex", "s")})
        keys = [("antigravity", "s")]
        cache = storage.HistoryCache()
        params = dict(provider="antigravity", family="gemini", session_keys=keys)
        events = storage.monitor(self.db, **params, cache=cache)
        self.assertEqual(events["summary"]["calls"], 3)
        self.assertEqual(events["detail_summary"], dict(calls=2, token_calls=2, priced_calls=1,
                                                        tokens=17, estimated_cny=1.75))
        groups = storage.monitor(self.db, view="sessions", **params, cache=cache)
        self.assertEqual(groups["detail_summary"], events["detail_summary"])
        self.assertEqual(groups["session_count"], 1)
        self.assertEqual(groups["sessions"], list(storage.export_rows(self.db, view="sessions", **params)))
        for family, matches in [("gemini", 3), ("third_party", 2), ("all", 6)]:
            result = storage.monitor(self.db, provider="antigravity", family=family, cache=cache)
            self.assertEqual(result["summary"]["calls"], matches)
        self.assertEqual(storage.monitor(self.db, session_keys=[])["detail_summary"]["calls"], 0)
        for invalid in [dict(family="bad"), dict(family="gemini", provider="codex"), dict(compare="year")]:
            with self.assertRaises(ValueError):
                storage.monitor(self.db, **invalid)

    def test_export_all_matching_records_beyond_both_list_limits(self):
        for i in range(2030):
            self.add(str(i), str(i), -i, i, .01 * i, model="m" if i > 5 else "x")
        self.add("other", None, -10, 10000, 100)
        args = dict(start=self.now-2026, end=self.now, bucket_start=self.now-2020, bucket_end=self.now-1,
                    group=json.dumps(["codex", "m", None]))
        for view in ("events", "sessions"):
            for sort in ("time", "tokens", "cost"):
                params = dict(**args, view=view, sort=sort)
                exported = list(storage.export_rows(self.db, **params))
                displayed = storage.monitor(self.db, **params)
                self.assertEqual(displayed[view], exported[:storage.PAGE_SIZE])
                self.assertEqual(len(exported), 2015 + (view == "events"))
                self.assertEqual(displayed["detail_summary"]["calls"], 2016)
                self.assertEqual(displayed["detail_summary"]["tokens"], sum(range(6, 2021))+10000)
                with self.assertRaises(ValueError):
                    list(storage.export_rows(self.db, cursor=displayed["next_cursor"], **params))

    def test_trend_uses_weighted_valid_input_and_retains_unknown_values(self):
        self.add("c", "s", 0, 150, 1, inputs=100, cached=20)
        self.add("a", "t", 1, 30, .25, provider="antigravity", inputs=20, cached=10, uncached=10)
        self.add("d", "a", 2, None, None, provider="antigravity", uncached=3)
        self.add("x", "x", 35, None, None, inputs=10, cached=20)
        result = storage.monitor(self.db, start=self.now, end=self.now+612)
        buckets = result["series"]
        one, two, empty = buckets[:3]
        self.assertEqual((one["cache_rate"], one["uncached"], one["cache_calls"], one["uncached_calls"]),
                         (25, 93, 2, 3))
        self.assertEqual(one["metrics_by_provider"], {
            "codex": dict(calls=1, tokens=150, cost=7, uncached=80, cache_rate=20),
            "antigravity": dict(calls=2, tokens=30, cost=1.75, uncached=13, cache_rate=50)})
        self.assertEqual((two["cache_rate"], two["uncached"], two["uncached_calls"]), (None, None, 0))
        self.assertEqual((empty["cache_rate"], empty["uncached"], empty["uncached_calls"]), (None, 0, 0))
        totals = result["metric_totals"]
        self.assertEqual((totals["all"]["uncached"], totals["all"]["cache_rate"]), (93, 25))
        self.assertEqual((totals["all"]["cache_calls"], totals["all"]["calls"]), (2, 4))
        self.assertEqual(totals["codex"]["uncached_calls"], 1)
        self.assertEqual(totals["antigravity"]["cache_rate"], 50)
        self.assertEqual(totals["antigravity"]["estimated_cny"], 1.75)
        empty = storage.monitor(self.db, start=self.now+100)["metric_totals"]
        self.assertIsNone(empty["all"]["cache_rate"])
        self.assertEqual(empty["codex"]["calls"], 0)

    def test_exact_quota_observation_bounds_include_only_the_newer_point(self):
        start = math.nextafter(self.now, math.inf)
        end = math.nextafter(self.now+300, math.inf)
        for name, ts in (("old", self.now), ("inside", start), ("new", self.now+300), ("outside", end)):
            self.add(name, name, ts-self.now, 10, .3, "antigravity", "gemini-4")
        params = dict(provider="antigravity", family="gemini", start=str(start), end=str(end))
        result = storage.monitor(self.db, **params)
        self.assertEqual([r["id"] for r in result["events"]], ["new", "inside"])
        self.assertEqual(sum(b["calls"] for b in result["series"]), 2)
        self.assertEqual(result["series"][-1]["end"], end)
        self.assertEqual(result["series"][-1]["calls"], 1)
        self.assertEqual(len(list(storage.export_rows(self.db, view="sessions", **params))), 2)

    def test_day_and_seven_complete_calendar_day_comparisons(self):
        self.add("today", "s", -1, 2, 1, inputs=50, cached=45)
        self.add("later", "s", 10, 8, 1)
        self.add("yesterday", "s", -86401, 5, .5)
        self.add("late", "s", -86000, 7, .5)
        self.add("other", "s", -86401, 46, .5, "antigravity")
        self.add("previous", "s", -86400*8, 9, .5)
        today = storage.monitor(self.db, provider="codex", compare="day")["comparison"]
        self.assertEqual((today["current"]["tokens"], today["previous"]["tokens"]), (2, 5))
        self.assertEqual(today["current"]["cache_rate"], 90)
        week = storage.monitor(self.db, provider="codex", compare="week")["comparison"]
        self.assertEqual((week["current"]["tokens"], week["previous"]["tokens"]), (12, 9))
        self.assertEqual(week["current"]["start"], dt.datetime(2026, 12, 5).timestamp())
        self.assertEqual(week["current"]["end"], dt.datetime(2026, 12, 12).timestamp())
        self.assertEqual(week["previous"]["end"], week["current"]["start"])
