import datetime as dt
import json
import unittest

import storage


class MonitorDetailTest(unittest.TestCase):
    def setUp(self):
        self.db = storage.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(storage.SCHEMA)
        storage.save_rate(self.db, 7)
        self.start = dt.datetime(2026, 12, 7).timestamp()

    def event(self, name, seconds, provider, model, tier, tokens, usd):
        self.db.execute("""INSERT INTO events (provider,id,ts,model,tier,total_tokens,usd)
                        VALUES (?,?,?,?,?,?,?)""", (provider, name, self.start + seconds, model, tier, tokens, usd))

    def test_chart_and_model_filters_only_change_detail_rows_and_count(self):
        model = 'm + ?&/%*"中'
        self.event("a", 0, "codex", model, None, 4, 0.02)
        self.event("b", 10, "codex", model, None, None, None)
        self.event("c", 30, "codex", model, None, 1, None)
        self.event("d", 10, "codex", model, "", 0, 0)
        self.event("e", 10, "antigravity", model, None, 8, 0.03)
        self.event("f", 609, "codex", None, None, None, None)
        bounds = dict(start=self.start, end=self.start + 612)
        all_rows = storage.monitor(self.db, **bounds)
        early, last = all_rows["series"][0], all_rows["series"][-1]
        self.assertEqual((early["ts"], early["end"]), (self.start, self.start + 30))
        self.assertEqual((early["calls"], early["token_calls"], early["priced_calls"]), (4, 3, 3))
        self.assertEqual(early["tokens"], 12)
        self.assertAlmostEqual(early["estimated_cny"], .35)
        self.assertEqual(last["end"], bounds["end"])
        self.assertEqual((last["tokens"], last["estimated_cny"]), (None, None))
        self.assertEqual(all_rows["series"][2]["estimated_cny"], 0)
        detail = storage.monitor(self.db, **bounds, bucket_start=early["ts"], bucket_end=early["end"],
                                 group=json.dumps(["codex", model, None]), sort="cost")
        for field in ("series", "breakdown", "summary"):
            self.assertEqual(detail[field], all_rows[field])
        self.assertEqual([e["id"] for e in detail["events"]], ["a", "b"])
        self.assertEqual((all_rows["detail_count"], detail["detail_count"]), (6, 2))
        missing = storage.monitor(self.db, **bounds, group='["codex",null,null]')
        self.assertEqual([e["id"] for e in missing["events"]], ["f"])

    def test_score_cursors_keep_precision_ties_unknowns_and_range(self):
        for i in range(176):
            source = storage.PROVIDERS[i % 2]
            # The largest adjacent integers differ below double precision. Most
            # known prices round to the same displayed yuan value.
            tokens = None if i >= 110 else (2**53 + (i % 3))
            usd = None if i >= 97 else .000010001 + (i % 3) * 1e-13
            self.event(f"{i:03}", i % 2, source, None, "t", tokens, usd)
        self.event("past", -1, "codex", None, "t", 5, 0.01)
        self.event("future", 60, "codex", None, "t", None, None)
        for sort, column in (("tokens", "total_tokens"), ("cost", "usd")):
            options = dict(sort=sort, start=self.start, end=self.start + 60)
            expected = [r[0] for r in self.db.execute("SELECT id FROM events WHERE ts>=? AND ts<? "
                        f"ORDER BY {column} DESC,ts DESC,provider DESC,id DESC", [self.start, self.start+60])]
            head = page = storage.monitor(self.db, **options)
            self.assertEqual(head["detail_count"], len(expected))
            with self.assertRaises(ValueError):
                storage.monitor(self.db, **options, bucket_start=self.start, bucket_end=self.start+60,
                                cursor=page["next_cursor"])
            with self.assertRaises(ValueError):
                storage.monitor(self.db, **{**options, "sort": "time"}, cursor=page["next_cursor"])
            seen = []
            while True:
                seen.extend(event["id"] for event in page["events"])
                if page["next_cursor"] is None:
                    break
                page = storage.monitor(self.db, **options, cursor=page["next_cursor"])
                self.assertEqual(set(page), {"events", "next_cursor"})
            self.assertEqual(seen, expected)

    def test_call_list_stops_at_two_thousand_and_keeps_full_totals(self):
        for i in range(2051):
            self.event(str(i), 2051 - i, "codex", "m", None, i, 0)
        options = dict(sort="tokens", group='["codex","m",null]')
        head = page = storage.monitor(self.db, **options)
        self.assertEqual((head["list_limit"], head["detail_count"], head["summary"]["calls"]),
                         (2000, 2051, 2051))
        seen = [int(event["id"]) for event in page["events"]]
        while page["next_cursor"]:
            page = storage.monitor(self.db, **options, cursor=page["next_cursor"])
            seen.extend(int(event["id"]) for event in page["events"])
        self.assertEqual(seen, list(range(2050, 50, -1)))

    def test_all_history_tail_respects_grid_as_newer_calls_arrive(self):
        self.event("a", 0, "codex", None, None, 2, 0)
        for name, seconds in [("b", 100), ("c", 102)]:
            self.event(name, seconds, "codex", None, None, 2, 0)
            tail = storage.monitor(self.db)["series"][-1]
            self.assertEqual((tail["ts"], tail["end"]), (self.start + 100, self.start + 105))
            details = storage.monitor(self.db, bucket_start=tail["ts"], bucket_end=tail["end"])
            self.assertEqual(details["detail_count"], tail["calls"])

    def test_unknown_group_and_invalid_bucket_or_sort_are_rejected(self):
        for query in [{"group": "not JSON"}, {"group": '["all",null,null]'},
                      {"group": '["codex",0,"t"]'}, {"group": '["codex",null]'},
                      {"bucket_start": 1}, {"bucket_end": 2}, {"bucket_start": 2, "bucket_end": 1},
                      {"sort": "unknown"}]:
            with self.subTest(query=query), self.assertRaises(ValueError):
                storage.monitor(self.db, **query)
