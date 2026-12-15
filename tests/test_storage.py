import datetime as dt
from http.client import HTTPConnection
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import storage
import antidex


class LocalLedgerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "test.db"
        storage.initialize(self.path)
        self.db = storage.connect(self.path)
        self.addCleanup(self.db.close)
        self.monday = dt.datetime(2026, 12, 7).timestamp()
        self.status = dict(state="ok", detail="测试")

    def test_partial_records_are_enriched_without_counting_twice(self):
        sink = storage.Sink(self.db, "codex")
        base = dict(id="a", ts=self.monday, model="test", tier="standard")
        def estimate(row):
            return {"usd": None if row["total_tokens"] is None else 0.25, "reason": None}
        with patch.object(storage.pricing, "estimate", side_effect=estimate):
            sink.event(dict(base, input_tokens=8))
            sink.event(dict(base, input_tokens=8, cached_tokens=3, output_tokens=4, reasoning_tokens=2))
            sink.event(dict(base, input_tokens=8))
            sink.commit(self.status)
        storage.save_rate(self.db, 7)
        view = storage.dashboard(self.db, date="2026-12-07")
        self.assertEqual(view["summary"], dict(calls=1,tokens=12,token_calls=1,priced_calls=1,estimated_cny=1.75))
        self.assertEqual(view["events"][0]["cached_tokens"], 3)
        self.assertEqual(view["series"][0]["calls"], 1)

    def test_call_kind_enrichment_preserves_usage_price_and_provider(self):
        cache = storage.HistoryCache()
        event = dict(id="a", ts=self.monday, total_tokens=102)
        for provider in storage.PROVIDERS:
            sink = storage.Sink(self.db, provider)
            sink.event(dict(event, output_kind="tool_call"))
            sink.commit(self.status)
        with self.db:
            self.db.execute("UPDATE events SET usd=0.5")
        before = storage.monitor(self.db, cache=cache)
        self.assertEqual([r["output_kind"] for r in before["events"]], ["tool_call"] * 2)
        sink = storage.Sink(self.db, "codex")
        sink.tag("a", "message")
        sink.commit(self.status)
        after = storage.monitor(self.db, cache=cache)
        self.assertEqual({r["provider"]: r["output_kind"] for r in after["events"]},
                         {"codex": "message", "antigravity": "tool_call"})
        self.assertEqual(after["summary"], before["summary"])
        self.assertEqual(after["summary"]["tokens"], 204)
        self.assertEqual([r[0] for r in self.db.execute("SELECT usd FROM events")], [0.5, 0.5])

    def test_output_kind_survives_replays_and_late_compaction_markers(self):
        sink = storage.Sink(self.db, "codex")
        base = dict(id="a", ts=self.monday)
        sink.event(dict(base, output_kind="message"))
        sink.tag("a", "compaction")
        sink.event(dict(base, id="b", output_kind="tool_call"))
        sink.event(dict(base, id="b", output_kind="message"))
        sink.event(dict(base, id="c", output_kind="private text"))
        sink.tag("c", "private text")
        sink.commit(self.status)
        revision = self.db.execute("SELECT revision FROM event_revision").fetchone()[0]
        replay = storage.Sink(self.db, "codex")
        replay.event(dict(base, output_kind="message"))
        replay.event(dict(base, id="b"))
        replay.tag("b", "tool_call")
        replay.tag("b", "message")
        replay.commit(self.status)
        self.assertEqual(self.db.execute("SELECT revision FROM event_revision").fetchone()[0], revision)
        self.assertEqual({r["id"]: r["output_kind"] for r in storage.monitor(self.db)["events"]},
                         {"a": "compaction", "b": "message", "c": None})

    def test_output_kind_migrates_existing_ledger_in_place(self):
        old_path = self.path.with_name("legacy.db")
        old = storage.connect(old_path)
        self.addCleanup(old.close)
        old.executescript(storage.SCHEMA.replace(", output_kind TEXT", ""))
        with old:
            old.execute("INSERT INTO events(provider,id,ts,total_tokens) VALUES ('codex','a',?,37)",
                        (self.monday,))
        storage.initialize(old_path)
        self.assertIsNone(storage.monitor(old)["events"][0]["output_kind"])
        sink = storage.Sink(old, "codex")
        sink.tag("a", "tool_call")
        sink.commit(self.status)
        storage.initialize(old_path)
        row = storage.monitor(old)["events"][0]
        self.assertEqual((row["output_kind"], row["total_tokens"]), ("tool_call", 37))

    def test_daily_quota_is_latest_as_of_period_end_even_during_backfill(self):
        sink = storage.Sink(self.db, "codex")
        quota = dict(id="weekly", label="周额度")
        for day, percent in [(2, 0), (0, 65), (1, 25)]:
            sink.quota(dict(quota, ts=self.monday + day * 86400, remaining_percent=percent))
        sink.quota(dict(quota, ts=self.monday + 3600, remaining_percent=60))
        sink.commit(self.status)
        for date, expected in [("2026-12-07", 60), ("2026-12-08", 25), ("2026-12-09", 0)]:
            self.assertEqual(storage.dashboard(self.db, date=date)["quotas"][0]["remaining_percent"], expected)
        self.assertEqual(storage.dashboard(self.db, date="2026-12-06")["quotas"], [])

    def test_unknown_usage_and_date_boundaries(self):
        sink = storage.Sink(self.db, "antigravity")
        sink.event(dict(id="m", ts=self.monday))
        sink.event(dict(id="s", ts=self.monday - 1, total_tokens=9))
        sink.commit(self.status)
        view = storage.dashboard(self.db, "week", "antigravity", date="2026-12-08")
        self.assertEqual(view["start_date"], "2026-12-07")
        self.assertEqual(view["summary"]["calls"], 1)
        self.assertIsNone(view["summary"]["tokens"])
        self.assertIsNone(view["summary"]["estimated_cny"])
        self.assertEqual(view["series"][0]["calls"], 1)
        self.assertEqual(view["series"][1]["tokens"], 0)
        self.assertEqual(storage.dashboard(self.db, "week", "codex", date="2026-12-07")["summary"]["calls"], 0)

    def test_failure_rolls_back_events_and_offsets(self):
        sink = storage.Sink(self.db, "codex")
        sink.event(dict(id="a", ts=self.monday))
        sink.set("offset", 4096)
        with self.assertRaises(KeyError):
            sink.commit(dict(state="ok"))
        retry = storage.Sink(self.db, "codex")
        self.assertIsNone(retry.get("offset"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM events").fetchone()[0], 0)

    def test_chart_splits_known_tokens_by_source_in_each_day_or_week_bucket(self):
        for source, events in {
            "codex": [(0, 9), (0, 4), (0, None), (1, None)],
            "antigravity": [(0, 7), (1, 3), (2, 0)]
        }.items():
            sink = storage.Sink(self.db, source)
            for index, (hour, tokens) in enumerate(events):
                sink.event(dict(id=str(index), ts=self.monday + 3600 * hour, total_tokens=tokens))
            sink.commit(self.status)

        def series(period="day", source="all"):
            return storage.dashboard(self.db, period, source, "2026-12-07")["series"]

        hours = series()
        self.assertEqual([(h["tokens"], h["by_provider"]) for h in hours[:4]], [
            (20, {"codex": 13, "antigravity": 7}), (3, {"codex": None, "antigravity": 3}),
            (0, {"codex": 0, "antigravity": 0}), (0, {"codex": 0, "antigravity": 0})])
        self.assertEqual(series("week")[0]["by_provider"], {"codex": 13, "antigravity": 10})
        self.assertEqual(series("day", "antigravity")[0]["by_provider"], {"codex": 0, "antigravity": 7})

    def test_quota_overview_is_independent_of_calls_and_has_a_local_day_cutoff(self):
        sink = storage.Sink(self.db, "codex")
        for ts, value in [(self.monday - 1, 30), (self.monday, 80)]:
            sink.quota(dict(id="primary", label="5h", ts=ts, remaining_percent=value))
        sink.commit(self.status)
        storage.update_settings(self.db, {"antigravity_enabled": False})
        with patch.object(storage.time, "time", return_value=self.monday):
            result = storage.quota_overview(self.db)
            self.assertEqual(result["quotas"][0]["remaining_percent"], 80)
            self.assertEqual(result["sources"]["antigravity"]["state"], "paused")
            self.assertEqual(storage.quota_overview(self.db, "2026-12-06")["quotas"][0]["remaining_percent"], 30)
            self.assertEqual(storage.quota_overview(self.db, "2026-12-05")["quotas"], [])
        self.assertEqual(set(result), {"generated_at", "quotas", "sources"})

    def test_monitor_range_and_provider_apply_to_all_usage_fields(self):
        start = self.monday + 2700.25
        end = start + 900
        for provider, records in [("codex", [(start - .001, 6), (start, 8), (end - .001, 4), (end, 10)]),
                                  ("antigravity", [(start, None)])]:
            sink = storage.Sink(self.db, provider)
            for i, (ts, tokens) in enumerate(records):
                sink.event(dict(id=str(i), ts=ts, model="test", total_tokens=tokens))
            sink.commit(self.status)
        with self.db:
            self.db.execute("UPDATE events SET usd=0.5 WHERE provider='codex'")
        storage.save_rate(self.db, 7)
        all_sources = storage.monitor(self.db, start=start, end=end)
        self.assertEqual(all_sources["summary"], dict(calls=3, tokens=12, token_calls=2,
                                                       priced_calls=2, estimated_cny=7.0))
        self.assertEqual(all_sources["series"][0]["by_provider"], {"codex": 8, "antigravity": None})
        self.assertEqual(sum(b["calls"] for b in all_sources["series"]), 3)
        self.assertEqual(sum(b["calls"] for b in all_sources["breakdown"]), 3)
        self.assertEqual(len(all_sources["events"]), 3)
        one = storage.monitor(self.db, "antigravity", start, end)
        self.assertIsNone(one["summary"]["tokens"])
        self.assertEqual(one["series"][0]["by_provider"], {"codex": 0, "antigravity": None})
        self.assertEqual([e["provider"] for e in one["events"]], ["antigravity"])
        self.assertEqual(storage.monitor(self.db, start=end)["summary"]["tokens"], 10)
        self.assertEqual(storage.monitor(self.db, end=start)["summary"]["tokens"], 6)
        self.assertEqual(storage.monitor(self.db, start=end + 1)["events"], [])

    def test_monitor_pagination_seeks_past_ties_and_recent_inserts(self):
        for provider in storage.PROVIDERS:
            sink = storage.Sink(self.db, provider)
            for i in range(72):
                sink.event(dict(id=f"{i:03}", ts=self.monday))
            sink.commit(self.status)
        for source in ["all", "codex"]:
            page = storage.monitor(self.db, source)
            original_total = page["summary"]["calls"]
            self.assertEqual(len(page["events"]), 50)
            with self.assertRaises(ValueError):
                storage.monitor(self.db, source, start=self.monday, cursor=page["next_cursor"])
            newer = storage.Sink(self.db, "codex")
            newer.event(dict(id=source, ts=self.monday + 20))
            newer.commit(self.status)
            seen = []
            while True:
                seen += [(e["provider"], e["id"]) for e in page["events"]]
                if not page["next_cursor"]:
                    break
                page = storage.monitor(self.db, source, cursor=page["next_cursor"])
                self.assertEqual(set(page), {"events", "next_cursor"})
            self.assertEqual(len(set(seen)), original_total)
            self.assertEqual(len(seen), original_total)
            self.assertNotIn(("codex", source), seen)

    def test_monitor_long_range_has_bounded_calendar_buckets(self):
        sink = storage.Sink(self.db, "codex")
        for i in (1, 300, 1000):
            sink.event(dict(id=str(i), ts=self.monday + i * 86400, total_tokens=i))
        sink.commit(self.status)
        timeline = storage.monitor(self.db)["series"]
        self.assertLessEqual(len(timeline), 25)
        self.assertEqual(sum(b["tokens"] for b in timeline), 1301)
        self.assertEqual(sum(b["calls"] for b in timeline), 3)

    def test_legacy_rate_and_partial_preferences_survive_restart(self):
        with self.db:
            self.db.execute("INSERT INTO settings VALUES ('usd_cny','7.15')")
        prefs = storage.update_settings(self.db, {"refresh_seconds": 30, "codex_enabled": False})
        self.assertEqual(prefs["usd_cny"], 7.15)
        self.assertNotIn("catalog", prefs)
        for invalid in ({"refresh_seconds": 5.0}, {"codex_enabled": 0}, {"usd_cny": float("nan")},
                        {"quota_alerts": 1}, {"quota_threshold": 0}, {"quota_threshold": 100},
                        {"quota_threshold": 1.0},
                        {"usd_cny": True}, {"menu_display": "none"}, {"catalog": "changed"}, []):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                changes = {"theme": "dark", **invalid} if isinstance(invalid, dict) else invalid
                storage.update_settings(self.db, changes)
        storage.initialize(self.path)
        self.assertEqual(storage.settings(self.db), prefs)
        self.assertEqual(storage.dashboard(self.db)["sources"]["codex"]["state"], "paused")

    def test_pause_cannot_commit_an_inflight_batch_or_skip_a_cursor(self):
        active = storage.Sink(self.db, "codex")
        active.set("offset", 100)
        active.commit(self.status, require_enabled=True)
        midway = storage.Sink(self.db, "codex")
        midway.event(dict(id="response", ts=self.monday, total_tokens=12))
        midway.set("offset", 200)
        storage.update_settings(self.db, {"codex_enabled": False})
        self.assertFalse(midway.commit(self.status, require_enabled=True))
        self.assertEqual(storage.Sink(self.db, "codex").get("offset"), 100)
        storage.update_settings(self.db, {"codex_enabled": True})
        self.assertTrue(midway.commit(self.status, require_enabled=True))
        self.assertEqual(storage.dashboard(self.db, date="2026-12-07")["summary"]["tokens"], 12)

    def test_menu_cache_follows_new_usage_and_exchange_rate(self):
        reader = antidex.MenuStatusReader(self.path)
        self.addCleanup(reader.close)
        self.assertEqual(reader.read()["text"], "")
        storage.update_settings(self.db, {"menu_display": "tokens"})
        self.assertEqual(reader.read()["text"], "0")
        sink = storage.Sink(self.db, "codex")
        ts = dt.datetime.now().timestamp()
        sink.event(dict(id="unknown", ts=ts))
        sink.commit(self.status)
        self.assertEqual(reader.read()["text"], "—")
        with patch.object(storage.pricing, "estimate", return_value={"usd": 1.25}):
            sink = storage.Sink(self.db, "codex")
            sink.event(dict(id="known", ts=ts, total_tokens=20000))
            sink.commit(self.status)
        self.assertEqual(reader.read()["text"], "≥20K")
        with patch.object(storage, "menu_status", side_effect=AssertionError("cache miss")):
            self.assertEqual(reader.read()["text"], "≥20K")
        storage.update_settings(self.db, {"menu_display": "cost", "usd_cny": 8})
        self.assertEqual(reader.read()["text"], "≥¥10.00")

    def test_menu_shows_latest_valid_account_quota_and_expires_without_writes(self):
        storage.update_settings(self.db, {"menu_display": "quota"})
        reader = antidex.MenuStatusReader(self.path)
        self.addCleanup(reader.close)
        sink = storage.Sink(self.db, "codex")
        for slot, remaining, duration in [("codex/primary", 0, 10), ("codex/secondary", 82, 25),
                                          ("other/primary", 95, 35)]:
            sink.quota(dict(id=slot, ts=self.monday, reset_at=self.monday+duration,
                            remaining_percent=remaining, label=slot))
        sink.commit(self.status)
        for elapsed, text in [(0, "Codex 0%"), (10, "Codex 82%"), (31, "Codex —")]:
            with patch.object(storage.time, "time", return_value=self.monday+elapsed):
                self.assertEqual(reader.read()["text"], text)
        with patch.object(storage.time, "time", return_value=self.monday):
            storage.update_settings(self.db, {"codex_enabled": False})
            self.assertEqual(reader.read()["text"], "Codex 已暂停")
            storage.update_settings(self.db, {"codex_enabled": True})
            self.assertEqual(reader.read()["text"], "Codex 0%")

    def test_alerts_only_include_latest_fresh_percentage_for_enabled_sources(self):
        now = self.monday + 100
        sink = storage.Sink(self.db, "codex")
        good = dict(id="weekly", reset_at=now+200, label="周额度", window_minutes=10080)
        for ts, p in [(self.monday-10, 22), (now, 8)]:
            sink.quota(dict(good, ts=ts, remaining_percent=p))
        sink.quota(dict(good, id="old", ts=now-86401, remaining_percent=6))
        sink.quota(dict(good, id="no-reset", ts=now, reset_at=None, remaining_percent=3))
        sink.quota(dict(good, id="unknown", ts=now, remaining_amount=5))
        sink.quota(dict(good, id="expired", ts=now, reset_at=now, remaining_percent=2))
        sink.quota(dict(good, id="short", ts=now-3700, window_minutes=60, remaining_percent=2))
        sink.commit(self.status)
        reader = antidex.MenuStatusReader(self.path)
        self.addCleanup(reader.close)
        with patch.object(storage.time, "time", return_value=now):
            self.assertNotIn("alerts", reader.read())
            storage.update_settings(self.db, {"quota_alerts": True, "quota_threshold": 8})
            status = reader.read()
            self.assertEqual(status["quota_threshold"], 8)
            self.assertEqual([(r["id"],r["remaining_percent"]) for r in status["alerts"]], [("weekly", 8)])
            storage.update_settings(self.db, {"codex_enabled": False})
            self.assertEqual(reader.read()["alerts"], [])

    def test_enabling_a_paused_collector_wakes_it_without_waiting_for_interval(self):
        storage.update_settings(self.db, {"refresh_seconds": 300, "codex_enabled": False})
        stop, wake, scanned, waiting = (threading.Event() for _ in range(4))
        def collect(sink):
            scanned.set()
            return self.status
        with patch.dict(antidex.COLLECTORS, {"codex": collect}), patch.object(
                antidex.codex, "reset", side_effect=waiting.set):
            thread = threading.Thread(target=antidex.scan_loop, args=("codex", self.path, stop, wake))
            thread.start()
            try:
                self.assertTrue(waiting.wait(2))
                self.assertFalse(scanned.is_set())
                storage.update_settings(self.db, {"codex_enabled": True})
                wake.set()
                self.assertTrue(scanned.wait(2))
            finally:
                stop.set()
                wake.set()
                thread.join(2)
            self.assertFalse(thread.is_alive())

    def test_panel_position_survives_restart_and_old_writes_cannot_restore_it(self):
        initial = storage.panel_state(self.db)
        self.assertEqual(initial, {"state": None, "generation": 0, "enabled": True})
        state = {"view": "monitor", "quotaScroll": 44, "quotaExpanded": ["codex"],
                 "monitor": {"period": "custom", "provider": "all", "scroll": 183.75,
                             "anchor": {"id": "row-2", "offset": 14}}}
        storage.save_panel_state(self.db, state, 0)
        storage.initialize(self.path)
        with storage.connect(self.path) as other:
            self.assertEqual(storage.panel_state(other)["state"], state)
            storage.update_settings(other, {"remember_panel_position": False})
            disabled = storage.panel_state(other)
            self.assertFalse(disabled["enabled"])
            self.assertIsNone(disabled["state"])
            with self.assertRaises(storage.PanelStateConflict):
                storage.save_panel_state(self.db, state, 0)
            storage.update_settings(other, {"remember_panel_position": True})
            for stale in (0, disabled["generation"]):
                with self.assertRaises(storage.PanelStateConflict):
                    storage.save_panel_state(self.db, state, stale)
            current = storage.panel_state(other)
            self.assertIsNone(current["state"])
            storage.save_panel_state(self.db, {"view": "quotas", "monitor": None}, current["generation"])
            self.assertEqual(storage.panel_state(other)["state"]["view"], "quotas")
        other.close()

    def test_invalid_panel_state_keeps_valid_position(self):
        state = {"view": "quotas", "monitor": None}
        storage.save_panel_state(self.db, state, 0)
        deep = {}
        for _ in range(10):
            deep = {"a": deep}
        for invalid in (dict(view="unknown"), dict(state, monitor=[]), dict(state, quotaScroll=-1),
                        dict(state, monitor={"s": "A" * storage.PANEL_STATE_LIMIT}), dict(state, monitor=deep),
                        dict(state, monitor={"s": float("inf")}), dict(state, quotaExpanded="codex")):
            with self.assertRaises(ValueError):
                storage.save_panel_state(self.db, invalid, 0)
        self.assertEqual(storage.panel_state(self.db)["state"], state)

    def test_http_filters_settings_permissions_and_collector_wakeup(self):
        server = SimpleNamespace(server_port=8765, db_path=self.path,
                                 wake={p: threading.Event() for p in storage.PROVIDERS},
                                 menu_status=antidex.MenuStatusReader(self.path))
        self.addCleanup(server.menu_status.close)
        def request(method, path, body=None, guarded=False, generation=None):
            client = HTTPConnection("127.0.0.1", 8765, timeout=2)
            headers = {"Content-Type": "application/json"}
            if guarded:
                headers["X-Antidex-Request"] = "1"
            if generation is not None:
                headers["X-Antidex-Panel-Generation"] = str(generation)
            local, peer = socket.socketpair()
            with local, peer:
                client.sock = local
                client.request(method, path, None if body is None else json.dumps(body), headers)
                antidex.DashboardHandler(peer, ("127.0.0.1", 12345), server)
                response = client.getresponse()
                try:
                    return response.status, json.loads(response.read())
                finally:
                    client.close()
        self.assertEqual(request("GET", "/api/settings"), (200, storage.DEFAULT_SETTINGS))
        doc = request("GET", "/api/panel-state")[1]
        state = {"view": "quotas"}
        self.assertTrue(doc["enabled"])
        self.assertEqual(request("POST", "/api/panel-state", state, generation=0)[0], 403)
        self.assertEqual(request("POST", "/api/panel-state", state, guarded=True)[0], 400)
        self.assertEqual(request("POST", "/api/panel-state", state, True, doc["generation"])[0], 200)
        self.assertEqual(request("GET", "/api/panel-state")[1]["state"], state)
        self.assertEqual(request("POST", "/api/settings", {"remember_panel_position": False}, True)[0], 200)
        self.assertEqual(request("POST", "/api/panel-state", state, True, doc["generation"])[0], 409)
        self.assertEqual(request("GET", "/api/monitor?provider=all")[1]["summary"]["calls"], 0)
        self.assertEqual(request("GET", "/api/quotas")[1]["quotas"], [])
        for query in ["start=2&end=1", "start=nan", "end=Infinity", "start=", "provider=other",
                      "cursor=e30=", "provider=codex&provider=all", "offset=10"]:
            with self.subTest(query=query):
                self.assertEqual(request("GET", "/api/monitor?" + query)[0], 400)
        self.assertEqual(request("GET", "/api/quotas?date=2026-02-31")[0], 400)
        self.assertEqual(request("POST", "/api/settings", {"codex_enabled": False})[0], 403)
        status, body = request("POST", "/api/settings", {"codex_enabled": False}, guarded=True)
        self.assertEqual(status, 200)
        self.assertFalse(body["settings"]["codex_enabled"])
        self.assertTrue(server.wake["codex"].is_set())
        self.assertFalse(server.wake["antigravity"].is_set())
        self.assertEqual(request("GET", "/api/status")[1]["menu_display"], "icon")

        with patch.object(antidex.pricing, "fetch_exchange_rate", return_value=(6.82, "2026-12-11")) as fetch_rate:
            self.assertEqual(request("POST", "/api/exchange-rate", {})[0], 403)
            self.assertEqual(request("POST", "/api/exchange-rate", {"usd_cny": 9}, True)[0], 400)
            status, body = request("POST", "/api/exchange-rate", {}, True)
            self.assertEqual(status, 200)
            self.assertEqual(body["settings"]["usd_cny"], 6.82)
            self.assertEqual(body["settings"]["usd_cny_date"], "2026-12-11")
            fetch_rate.assert_called_once_with()
        with patch.object(antidex.pricing, "fetch_exchange_rate", side_effect=OSError("暂时无法获取")):
            self.assertEqual(request("POST", "/api/exchange-rate", {}, True)[0], 502)
            self.assertEqual(request("GET", "/api/settings")[1], body["settings"])
        self.assertEqual(request("POST", "/api/settings", {"usd_cny_date": "2026-12-10"}, True)[0], 400)
        status, body = request("POST", "/api/settings", {"usd_cny": 6.82}, True)
        self.assertEqual(status, 200)
        self.assertEqual(body["settings"]["usd_cny"], 6.82)
        self.assertIsNone(body["settings"]["usd_cny_date"])
