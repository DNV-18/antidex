import datetime as dt
from http.client import HTTPConnection
import json
from pathlib import Path
import socket
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import antidex
import storage


def december(day, hour=0):
    return dt.datetime(2026, 12, day, hour).timestamp()


class MonitorWeekTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "usage.db"
        storage.initialize(self.path)
        self.db = storage.connect(self.path)
        self.addCleanup(self.db.close)
        self.now = december(12, 12)
        clock = patch.object(storage.time, "time", return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def quota(self, provider, ident, group, reset, remaining=80, observed=None):
        sink = storage.Sink(self.db, provider)
        sink.quota(dict(id=ident, label=group, reset_at=reset, ts=self.now if observed is None else observed,
                        window_minutes=10080, remaining_percent=remaining))
        sink.commit({"state": "ok", "detail": ""})

    def quotas(self):
        self.quota("codex", "codex/primary", "Codex · 7 天", december(17, 18))
        self.quota("antigravity", "quota/Gemini Models/gemini-weekly",
                   "Gemini Models · Weekly Limit Remaining", december(14, 10))
        self.quota("antigravity", "quota/Claude and GPT models/3p-weekly",
                   "Claude and GPT models · Weekly Limit Remaining", december(13, 10))

    def add_calls(self, provider, model, entries):
        sink = storage.Sink(self.db, provider)
        for event_id, when, tokens in entries:
            sink.event(dict(id=event_id, ts=when, model=model, total_tokens=tokens, session_id=event_id))
        sink.commit({"state": "ok", "detail": ""})

    def request(self, **params):
        server = SimpleNamespace(server_port=8765, db_path=self.path)
        client = HTTPConnection("127.0.0.1", 8765, timeout=2)
        local, peer = socket.socketpair()
        with local, peer:
            client.sock = local
            client.request("GET", "/api/monitor?" + urlencode(params))
            worker = threading.Thread(target=antidex.DashboardHandler,
                                      args=(peer, ("127.0.0.1", 12345), server))
            worker.start()
            try:
                response = client.getresponse()
                return response.status, json.loads(response.read())
            finally:
                client.close()
                worker.join(2)

    def test_each_source_and_model_group_uses_its_own_window_for_every_summary(self):
        self.quotas()
        self.add_calls("codex", "gpt-example", [
            ("early-c", december(10, 18) - 0.0001, 99), ("c", december(10, 18), 2),
            ("late-c", december(17, 18), 99)])
        self.add_calls("antigravity", "gemini-4-neon-medium", [
            ("early-g", december(7, 10) - 0.0001, 99), ("g", december(7, 10), 3),
            ("late-g", december(14, 10), 99)])
        self.add_calls("antigravity", "claude-opus-4-6", [
            ("early-a", december(6, 10) - 0.0001, 99), ("a", december(6, 10), 5),
            ("late-a", december(13, 10), 99)])
        self.add_calls("antigravity", "gpt-oss-120b", [("third-party", december(6, 11), 7)])
        self.add_calls("antigravity", None, [("ambiguous-model", december(10), 99)])
        with self.db:
            self.db.execute("UPDATE events SET usd=total_tokens")
        storage.save_rate(self.db, 7)
        status, result = self.request(period="week")
        self.assertEqual(status, 200)
        self.assertEqual(len(result["cycles"]), 3)
        self.assertEqual({e["id"] for e in result["events"]}, {"c", "g", "a", "third-party"})
        self.assertEqual(result["summary"], dict(calls=4, tokens=17, token_calls=4,
                                                 estimated_cny=119, priced_calls=4))
        self.assertEqual(sum(b["tokens"] for b in result["breakdown"]), 17)
        self.assertEqual([b["label"] for b in result["series"]],
                         [f"2026-12-{d:02}" for d in range(6, 18)])
        self.assertEqual([(b["label"], b["by_provider"]) for b in result["series"] if b["calls"]], [
            ("2026-12-06", {"codex": 0, "antigravity": 12}),
            ("2026-12-07", {"codex": 0, "antigravity": 3}),
            ("2026-12-10", {"codex": 2, "antigravity": 0})])
        codex = storage.monitor(self.db, provider="codex", period="week")
        self.assertEqual([e["id"] for e in codex["events"]], ["c"])
        self.assertEqual(len(codex["series"]), 8)
        self.assertEqual(len(codex["cycles"]), 1)

    def test_week_cursor_handles_ties_and_conflicts_only_when_selection_changes(self):
        self.quotas()
        for provider in storage.PROVIDERS:
            self.add_calls(provider, "gemini-4-neon-medium" if provider == "antigravity" else "gpt-example",
                           [(str(i), self.now - 60, 1) for i in range(58)])
        original = storage.monitor(self.db, period="week")
        cursor = original["next_cursor"]
        detail_params = dict(period="week", sort="tokens", group='["codex","gpt-example",null]',
                             bucket_start=december(12), bucket_end=december(13))
        status, detail = self.request(**detail_params)
        self.assertEqual(status, 200)
        self.assertEqual((detail["summary"]["calls"], detail["detail_count"]), (116, 58))
        self.assertEqual(self.request(**detail_params, cursor=detail["next_cursor"])[0], 200)
        self.quota("codex", "codex/primary", "Codex · 7 天", december(17, 18), remaining=29)
        self.assertEqual(storage.monitor(self.db, period="week")["cycle_key"], original["cycle_key"])
        self.quota("codex", "codex/primary", "Codex · 7 天", december(17, 18) + 1)
        self.assertEqual(storage.monitor(self.db, period="week")["cycle_key"], original["cycle_key"])
        whole = list(original["events"])
        page = original
        while page["next_cursor"]:
            page = storage.monitor(self.db, period="week", cursor=page["next_cursor"])
            self.assertEqual(set(page), {"events", "next_cursor"})
            whole.extend(page["events"])
        self.assertEqual(len({(r["provider"], r["id"]) for r in whole}), len(whole))
        self.assertEqual(len(whole), 116)
        self.quota("codex", "codex/primary", "Codex · 7 天", december(17, 19))
        self.assertEqual(self.request(period="week", cursor=cursor)[0], 409)
        self.assertEqual(self.request(**detail_params, cursor=detail["next_cursor"])[0], 409)
        self.assertNotEqual(storage.monitor(self.db, period="week")["cycle_key"], original["cycle_key"])
        self.assertEqual(self.request(provider="codex", period="week", cursor=cursor)[0], 400)
        self.assertEqual(self.request(cursor=cursor)[0], 400)

    def test_no_known_reset_and_mixed_range_requests(self):
        self.add_calls("codex", "gpt-example", [("one", self.now - 60, 3)])
        status, weekly = self.request(period="week")
        self.assertEqual(status, 200)
        self.assertEqual((weekly["events"], weekly["series"], weekly["summary"]["calls"]), ([], [], 0))
        self.assertTrue(all(c["start"] is None for c in weekly["cycles"]))
        self.assertEqual(self.request(period="week", start=1)[0], 400)
        self.assertEqual(self.request(period="week", end=2)[0], 400)
        self.assertEqual(self.request(period="month")[0], 400)
        self.assertEqual(self.request(start=self.now-3600, end=self.now)[1]["summary"]["calls"], 1)

    def test_cleared_countdown_keeps_exact_end_after_same_day_overwrite_and_restart(self):
        gemini = ("antigravity", "quota/Gemini Models/gemini-weekly", "Gemini Models · Weekly Limit Remaining")
        third_party = ("antigravity", "quota/Claude and GPT models/3p-weekly", "Claude and GPT models · Weekly Limit Remaining")
        self.quota(*gemini, december(12, 10), observed=december(12, 8))
        self.quota(*gemini, None, remaining=100)
        self.quota(*third_party, None)
        self.add_calls("antigravity", "gemini-4-neon-medium", [
            ("previous", december(5, 10) - 1, 40), ("first", december(5, 10), 2),
            ("last", december(12, 10) - 1, 3), ("outside", december(12, 10), 40)])
        self.add_calls("antigravity", "claude-opus-4-6", [("other", self.now, 40)])
        storage.initialize(self.path)
        home = storage.quota_overview(self.db)
        self.assertTrue(all(q["reset_at"] is None for q in home["quotas"]))
        weekly = storage.monitor(self.db, period="week", provider="antigravity")
        self.assertEqual(weekly["summary"]["tokens"], 5)
        self.assertEqual(len(weekly["series"]), 8)
        end_by_group = {c["group"]: c["end"] for c in weekly["cycles"]}
        self.assertEqual(end_by_group, {"Gemini": december(12, 10), "Claude 和 GPT": None})
        with patch.object(storage.time, "time", return_value=december(13)):
            self.assertEqual(storage.monitor(self.db, period="week")["summary"]["calls"], 0)
        self.quota(*gemini, december(16, 14))
        upcoming = storage.monitor(self.db, period="week", provider="antigravity")["cycles"]
        self.assertEqual(next(c["end"] for c in upcoming if c["group"] == "Gemini"), december(16, 14))

    def test_old_database_recovers_previous_days_confirmed_reset(self):
        self.quota("codex", "codex/primary", "Codex · 7 天", december(12, 9), observed=december(11, 9))
        self.quota("codex", "codex/primary", "Codex · 7 天", None)
        # The old schema had only daily snapshots, including yesterday's report.
        with self.db:
            self.db.execute("DROP TABLE weekly_reset_days")
            self.db.execute("PRAGMA user_version=0")
        storage.initialize(self.path)
        self.assertIsNone(storage.quota_overview(self.db)["quotas"][0]["reset_at"])
        cycle, = storage.monitor(self.db, provider="codex", period="week")["cycles"]
        self.assertEqual((cycle["start"], cycle["end"]), (december(5, 9), december(12, 9)))

    def test_codex_replacement_reset_starts_new_week_immediately(self):
        for previous_reset in (december(17, 16), december(12, 3)):
            with self.subTest(previous_reset=previous_reset):
                with self.db:
                    self.db.execute("DELETE FROM weekly_reset_days")
                codex = ("codex", "codex/primary", "Codex · 7 天")
                self.quota(*codex, previous_reset, observed=december(12, 2))
                self.quota(*codex, december(19, 3))
                self.add_calls("codex", "gpt-example", [("today", december(12, 4), 5)])
                status, result = self.request(period="week", provider="codex")
                self.assertEqual(status, 200)
                cycle, = result["cycles"]
                self.assertEqual((cycle["start"], cycle["end"]), (december(12, 3), december(19, 3)))
                self.assertEqual(result["summary"]["tokens"], 5)
                self.assertEqual(len(result["series"]), 8)

    def test_first_and_last_bars_clip_calls_and_sessions_to_the_second(self):
        start, end = december(12, 3) + 315, december(19, 3) + 315
        self.quota("codex", "codex/primary", "Codex · 7 天", end, observed=start+10)
        self.add_calls("codex", "gpt-example", [
            ("outside-first", start - 0.001, 99), ("included-first", start, 2),
            ("included-last", end - 0.001, 3), ("outside-last", end, 99)])
        status, week = self.request(period="week", provider="codex")
        self.assertEqual(status, 200)
        self.assertEqual(week["summary"]["tokens"], 5)
        series = week["series"]
        self.assertEqual([bar["label"] for bar in series], [f"2026-12-{day}" for day in range(12, 20)])
        for bar, label, tokens in [(series[0], "included-first", 2), (series[-1], "included-last", 3)]:
            self.assertEqual(bar["tokens"], tokens)
            params = dict(period="week", provider="codex", bucket_start=bar["ts"], bucket_end=bar["end"])
            self.assertEqual([row["id"] for row in self.request(**params)[1]["events"]], [label])
            self.assertEqual([row["session_id"] for row in self.request(**params, view="sessions")[1]["sessions"]], [label])
        self.assertEqual((series[0]["ts"], series[-1]["end"]), (start, end))
        self.quota("codex", "codex/primary", "Codex · 7 天", december(19))
        midnight_week = storage.monitor(self.db, provider="codex", period="week")
        self.assertEqual([bar["label"] for bar in midnight_week["series"]], [f"2026-12-{day}" for day in range(12, 19)])
