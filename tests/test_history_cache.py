from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import ANY, patch

import antidex
import storage


class HistoryCacheTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.db"
        storage.initialize(self.path)
        self.db = storage.connect(self.path)
        self.addCleanup(self.db.close)
        self.cache = storage.HistoryCache()
        storage.save_rate(self.db, 7)
        with self.db:
            self.db.executemany(
                "INSERT INTO events(provider,id,ts,model,session_id,total_tokens,usd) VALUES (?,?,?,?,?,?,?)",
                [("codex", "a", 100, "m", "one", 30, 1), ("antigravity", "b", 200, "n", "two", 1, 2)])

    def read(self, **params):
        # Dashboard requests get separate connections and a single read snapshot.
        with closing(storage.connect(self.path)) as db:
            db.execute("BEGIN")
            return storage.monitor(db, cache=self.cache, **params)

    def test_overview_shared_across_sorts_and_detail_filters(self):
        with patch.object(storage, "range_series", wraps=storage.range_series) as series, \
                patch.object(storage, "model_breakdown", wraps=storage.model_breakdown) as models:
            first = self.read()
            self.assertEqual(first["events"][0]["id"], "b")
            self.assertEqual(self.read(sort="tokens")["events"][0]["id"], "a")
            for filters in ({"group": json.dumps(["codex", "m", None])},
                            {"session": json.dumps(["codex", "one"])},
                            {"bucket_start": 90, "bucket_end": 180}):
                result = self.read(**filters)
                self.assertEqual(result["summary"]["calls"], 2)
                self.assertEqual(result["detail_count"], 1)
                self.assertEqual([r["id"] for r in result["events"]], ["a"])
            self.assertEqual((series.call_count, models.call_count), (1, 1))
            self.assertEqual(self.read(provider="codex")["summary"]["calls"], 1)
            self.assertEqual(self.read(provider="antigravity")["summary"]["tokens"], 1)
            self.assertEqual(self.read(), first | {"generated_at": ANY})
            self.assertEqual((series.call_count, models.call_count), (3, 3))

    def test_snapshots_are_fresh_without_recomputing_for_non_usage_changes(self):
        with patch.object(storage, "monitor_page", wraps=storage.monitor_page) as pages, \
                patch.object(storage, "session_page", wraps=storage.session_page) as groups, \
                patch.object(storage, "range_series", wraps=storage.range_series) as series:
            with patch.object(storage.time, "time", return_value=1000):
                first = self.read()
                sessions = self.read(view="sessions")
            with patch.object(antidex.codex, "session_names", return_value={"one": "old title"}), \
                    patch.object(antidex.antigravity, "session_names", return_value={}):
                antidex.add_session_names(sessions)
            self.assertEqual(sessions["sessions"][-1]["session_name"], "old title")
            storage.save_panel_state(self.db, {"view": "monitor"}, 0)
            storage.update_settings(self.db, {"theme": "dark"})
            sink = storage.Sink(self.db, "codex")
            sink.quota(dict(id="primary", ts=1010, label="quota", remaining_percent=80))
            sink.set("cursor", 50)
            sink.commit({"state": "ok", "detail": ""})
            with patch.object(storage.time, "time", return_value=1020):
                again = self.read()
                renamed = self.read(view="sessions")
            self.assertEqual((first["generated_at"], again["generated_at"], renamed["generated_at"]),
                             (1000, 1020, 1020))
            self.assertNotIn("session_name", renamed["sessions"][-1])
            self.assertEqual((pages.call_count, groups.call_count, series.call_count), (1, 1, 1))
            self.assertEqual(self.read(view="sessions", bucket_start=0, bucket_end=150)["session_count"], 1)
            self.assertEqual(groups.call_count, 2)

    def test_invalidation_includes_rate_repricing_backfill_update_and_delete(self):
        def check(tokens, calls, sessions, amount):
            result = self.read()
            grouped = self.read(view="sessions")
            self.assertEqual((result["summary"]["tokens"], result["summary"]["calls"],
                              grouped["session_count"], result["summary"]["estimated_cny"]),
                             (tokens, calls, sessions, amount))
            self.assertEqual(sum(r["estimated_cny"] for r in grouped["sessions"]), amount)

        check(31, 2, 2, 21)
        storage.save_rate(self.db, 8)
        check(31, 2, 2, 24)
        with self.db:
            self.db.execute("INSERT INTO events(provider,id,ts,session_id,total_tokens,usd)"
                            " VALUES ('codex','c',50,'other',3,1)")
        check(34, 3, 3, 32)
        with self.db:
            self.db.execute("UPDATE events SET total_tokens=13,usd=4,session_id='one' WHERE id='c'")
        check(44, 3, 2, 56)
        with self.db:
            self.db.execute("DELETE FROM events WHERE id='b'")
        check(43, 2, 1, 40)

    def test_duplicate_and_rolled_back_writes_leave_cache_valid(self):
        with patch.object(storage, "monitor_overview", wraps=storage.monitor_overview) as overview:
            self.read()
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO events SELECT * FROM events")
            self.db.execute("DELETE FROM events")
            self.db.rollback()
            self.assertEqual(self.read()["summary"]["calls"], 2)
            self.assertEqual(overview.call_count, 1)

    def test_time_zone_switch_with_same_current_offset_updates_historical_labels(self):
        # Indiana did not observe summer time in 2005, unlike New York.
        with self.db:
            self.db.execute("UPDATE events SET ts=1120233600")  # 2005-07-01 16:00 UTC
        try:
            with patch.dict(os.environ, TZ="America/New_York"):
                time.tzset()
                self.assertEqual(self.read()["series"][0]["label"], "12:00:00")
                os.environ["TZ"] = "America/Indiana/Indianapolis"
                time.tzset()
                self.assertEqual(self.read()["series"][0]["label"], "11:00:00")
        finally:
            time.tzset()

    def test_concurrent_http_requests_share_one_calculation(self):
        server = antidex.DashboardServer(("127.0.0.1", 0), antidex.DashboardHandler)
        self.addCleanup(server.server_close)
        server.db_path = self.path
        worker = threading.Thread(target=server.serve_forever, args=(0.02,))
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        barrier = threading.Barrier(4, timeout=5)

        def fetch():
            with closing(HTTPConnection(*server.server_address, timeout=5)) as client:
                barrier.wait()
                client.request("GET", "/api/monitor?provider=all")
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                return json.loads(response.read())["summary"]["tokens"]

        with patch.object(storage, "monitor_overview", wraps=storage.monitor_overview) as overview, \
                ThreadPoolExecutor(max_workers=4) as pool:
            requests = [pool.submit(fetch) for _ in range(4)]
            self.assertEqual([request.result() for request in requests], [31] * 4)
            self.assertEqual(overview.call_count, 1)

    def test_only_unbounded_first_pages_use_cache(self):
        with self.db:
            self.db.executemany("INSERT INTO events(provider,id,ts,session_id) VALUES ('codex',?,?,?)",
                                [(str(i), 300+i, str(i)) for i in range(60)])
        for view, field in (("sessions", "sessions"), ("events", "events")):
            top = self.read(view=view)
            self.assertEqual(len(top[field]), storage.PAGE_SIZE)
            tail = self.read(view=view, cursor=top["next_cursor"])
            self.assertEqual(len(tail[field]), 12)
            self.assertNotIn("generated_at", tail)
            with self.assertRaises(ValueError):
                self.read(view=view, cursor="invalid")
            self.assertEqual(len(self.read(view=view)[field]), storage.PAGE_SIZE)
        with patch.object(storage, "range_series", wraps=storage.range_series) as series:
            for _ in range(2):
                self.assertEqual(self.read(start=100, end=200)["summary"]["calls"], 1)
                self.assertEqual(self.read(period="week")["summary"]["calls"], 0)
                self.assertEqual(self.read()["summary"]["calls"], 62)
            self.assertEqual(series.call_count, 4)
