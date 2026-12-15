import datetime as dt
import json
import unittest
from unittest.mock import patch

import antidex
import storage


class MonitorSessionTest(unittest.TestCase):
    def setUp(self):
        self.db = storage.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(storage.SCHEMA)
        storage.save_rate(self.db, 7)
        self.start = dt.datetime(2026, 12, 7).timestamp()

    def event(self, provider, session, event, ts, tokens, usd=None, model="m", tier=None):
        self.db.execute("""INSERT INTO events(provider,session_id,id,ts,total_tokens,usd,model,tier)
                        VALUES (?,?,?,?,?,?,?,?)""", (provider, session, event, self.start+ts, tokens, usd, model, tier))

    def test_session_names_follow_provider_identity_and_drilldown(self):
        self.event("codex", "shared", "c", 3, 3)
        self.event("antigravity", "shared", "a", 2, 2)
        self.event("codex", "unnamed", "u", 1, 1)
        with patch.object(antidex.codex, "session_names", return_value={"shared": "  项目 <研发>\n周报 "}) as codex_names, \
                patch.object(antidex.antigravity, "session_names", return_value={"shared": "AG 查资料"}) as agy_names:
            result = storage.monitor(self.db, view="sessions")
            antidex.add_session_names(result)
            self.assertEqual([(row["session_id"], row.get("session_name")) for row in result["sessions"]],
                             [("shared", "项目 <研发> 周报"), ("shared", "AG 查资料"), ("unnamed", None)])
            codex_names.assert_called_once_with({"shared", "unnamed"})
            agy_names.assert_called_once_with({"shared"})
            detail = storage.monitor(self.db, session=json.dumps(["codex", "shared"]))
            antidex.add_session_names(detail, selected_session=True)
        self.assertEqual(detail["session_name"], "项目 <研发> 周报")
        self.assertEqual([row["id"] for row in detail["events"]], ["c"])

    def test_scoped_session_aggregates_and_drill_match_without_changing_overview(self):
        special = '同名/🌙&"?'
        self.event("codex", special, "before", -1, 12)
        self.event("codex", special, "a", 1, 10, .25)
        self.event("codex", special, "b", 2, None)
        self.event("codex", special, "speed", 3, 4, 1, tier="fast")
        self.event("codex", "free", "free", 2, 0, 0)
        self.event("antigravity", special, "other", 3, None)
        self.event("antigravity", None, "unknown", 3, 20, .5)
        self.event("antigravity", None, "unknown2", 4, 3, .5)
        self.event("codex", special, "end", 5, 20)
        scope = dict(start=self.start, end=self.start+5)
        sessions = storage.monitor(self.db, view="sessions", **scope)
        self.assertEqual((sessions["session_count"], sessions["unknown_calls"]), (3, 2))
        self.assertNotIn("series", sessions)
        self.assertEqual([(s["provider"], s["session_id"], s["tokens"]) for s in sessions["sessions"]],
                         [("codex", special, 14), ("antigravity", special, None), ("codex", "free", 0)])
        selected = dict(**scope, group=json.dumps(["codex", "m", None]),
                        bucket_start=self.start+1, bucket_end=self.start+3)
        codex = storage.monitor(self.db, view="sessions", **selected)
        self.assertEqual(codex["unknown_calls"], 0)
        item = next(s for s in codex["sessions"] if s["session_id"] == special)
        self.assertEqual(item, dict(provider="codex", session_id=special, calls=2, tokens=10, token_calls=1,
                                    estimated_cny=1.75, priced_calls=1, first_ts=self.start+1, last_ts=self.start+2))
        calls = storage.monitor(self.db, session=json.dumps(["codex", special]), **selected)
        self.assertEqual((calls["detail_count"], calls["summary"]["calls"]), (2, 7))
        self.assertEqual([e["id"] for e in calls["events"]], ["b", "a"])
        self.assertEqual(storage.monitor(self.db, **scope)["series"], calls["series"])

    def test_empty_and_unassigned_calls_never_create_a_pseudo_session(self):
        for step in range(3):
            info = storage.monitor(self.db, view="sessions", provider="codex", sort="tokens")
            self.assertEqual((info["sessions"], info["session_count"], info["unknown_calls"], info["next_cursor"]),
                             ([], 0, step, None))
            self.event("codex", None if step == 0 else "", str(step), 0, 2)
        for params in [dict(view="bad"), dict(session="bad"), dict(session='["all","s"]'),
                       dict(session='["codex",null]'), dict(session='["codex",""]')]:
            with self.subTest(params=params), self.assertRaises(ValueError):
                storage.monitor(self.db, **params)

    def test_tied_latest_times_paginate_consistently_with_live_appends_and_backfill(self):
        expected = []
        for name in storage.PROVIDERS:
            for i in range(65):
                sid = f"s-{i:02}"
                expected.append((name, sid))
                self.event(name, sid, f"e-{i}", 1, 0)
        first = page = storage.monitor(self.db, view="sessions")
        cursor = page["next_cursor"]
        self.event("antigravity", "s-00", "later", 4, 8)
        self.event("codex", "new", "later", 5, 8)
        got = []
        while True:
            got.extend((s["provider"], s["session_id"]) for s in page["sessions"])
            if page["next_cursor"] is None:
                break
            page = storage.monitor(self.db, view="sessions", cursor=page["next_cursor"])
            self.assertEqual(set(page), {"sessions", "next_cursor"})
        self.assertEqual(got, sorted(expected, reverse=True))
        self.assertEqual(first["session_count"], 130)
        self.assertEqual(storage.monitor(self.db, view="sessions")["session_count"], 131)
        with self.assertRaises(ValueError):
            storage.monitor(self.db, cursor=cursor)
        with self.assertRaises(ValueError):
            storage.monitor(self.db, view="sessions", cursor=cursor, provider="codex")
        self.event("codex", "backfill", "old", 0, 4)
        with self.assertRaises(storage.SessionsChanged):
            storage.monitor(self.db, view="sessions", cursor=cursor)

    def test_session_list_stops_at_two_thousand_and_keeps_full_totals(self):
        for i in range(2051):
            self.event("codex", str(i), str(i), i, 1)
        self.event("codex", None, "unknown", 2051, 1)
        head = page = storage.monitor(self.db, view="sessions")
        self.assertEqual((head["list_limit"], head["session_count"], head["unknown_calls"]),
                         (2000, 2051, 1))
        seen = [int(session["session_id"]) for session in page["sessions"]]
        while page["next_cursor"]:
            page = storage.monitor(self.db, view="sessions", cursor=page["next_cursor"])
            seen.extend(int(session["session_id"]) for session in page["sessions"])
        self.assertEqual(seen, list(range(2050, 50, -1)))

    def test_bulk_continuations_accept_mixed_page_sizes_and_stop_at_cap(self):
        for i in range(2051):
            self.event("codex", str(i), str(i), i, 1)
        for view, field, key in (("events", "events", "id"), ("sessions", "sessions", "session_id")):
            with self.subTest(view=view):
                first = storage.monitor(self.db, view=view)
                with self.assertRaises(ValueError):
                    storage.monitor(self.db, view=view, limit=15)
                for invalid in ("", "1.5", True, 0, 2001):
                    with self.assertRaises(ValueError):
                        storage.monitor(self.db, view=view, cursor=first["next_cursor"], limit=invalid)
                bulk = storage.monitor(self.db, view=view, cursor=first["next_cursor"], limit="125")
                normal = storage.monitor(self.db, view=view, cursor=bulk["next_cursor"])
                tail = storage.monitor(self.db, view=view, cursor=normal["next_cursor"], limit=2000)
                self.assertEqual([len(p[field]) for p in (first, bulk, normal, tail)], [50, 125, 50, 1775])
                self.assertIsNone(tail["next_cursor"])
                seen = [int(item[key]) for page in (first, bulk, normal, tail) for item in page[field]]
                self.assertEqual(seen, list(range(2050, 50, -1)))

    def test_weekly_sessions_respect_provider_windows_and_stale_cursors(self):
        now = self.start + 5*86400
        sink = storage.Sink(self.db, "codex")
        def snapshot(reset_day):
            sink.quota(dict(id="codex/primary", label="Codex · 7 天", window_minutes=10080,
                            reset_at=self.start+reset_day*86400, ts=now, remaining_percent=50))
            sink.commit(dict(state="ok", detail=""))
        with patch.object(storage.time, "time", return_value=now):
            snapshot(8)  # December 15 inclusive, starts on December 9.
            self.event("codex", "old", "old", 0, 4)
            self.event("antigravity", "undated", "no-reset", 3*86400, 7)
            for i in range(65):
                self.event("codex", str(i), str(i), 3*86400, 10)
            result = storage.monitor(self.db, period="week", view="sessions")
            self.assertEqual(result["session_count"], 65)
            snapshot(9)
            with self.assertRaises(storage.WeekChanged):
                storage.monitor(self.db, period="week", view="sessions", cursor=result["next_cursor"])
