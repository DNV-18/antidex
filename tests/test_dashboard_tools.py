"""HTTP tests for the monitor, export and rate controls, using a temporary ledger."""
from contextlib import closing
import csv
from http.client import HTTPConnection
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import antidex
import storage


class DashboardToolsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "db"
        storage.initialize(path)
        self.db = storage.connect(path)
        self.addCleanup(self.db.close)
        storage.save_rate(self.db, 7)
        self.server = antidex.DashboardServer(("127.0.0.1", 0), antidex.DashboardHandler)
        self.server.db_path = path
        self.addCleanup(self.server.server_close)
        worker = threading.Thread(target=self.server.serve_forever, args=(.01,))
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.server.shutdown)
        self.names = patch.object(antidex.codex, "session_names",
                                  return_value={"a": "  研发, 整理   ", "b": "=1+2", "c": "Hello"})
        self.names.start()
        self.addCleanup(self.names.stop)
        self.agnames = patch.object(antidex.antigravity, "session_names", return_value={"a": "资料"})
        self.agnames.start()
        self.addCleanup(self.agnames.stop)

    def request(self, path, body=None, guarded=True, reset_key=None, panel_key=None, detail_key=None):
        headers = {"Content-Type": "application/json"}
        if guarded:
            headers["X-Antidex-Request"] = "1"
        if reset_key:
            headers["X-Antidex-Reset"] = reset_key
        if panel_key:
            headers["X-Antidex-Panel"] = panel_key
        if detail_key:
            headers["X-Antidex-Detail"] = detail_key
        with closing(HTTPConnection(*self.server.server_address, timeout=5)) as client:
            client.request("GET" if body is None else "POST", path,
                           None if body is None else json.dumps(body), headers)
            response = client.getresponse()
            if path in ("/api/call-detail", "/api/call-part", "/api/turn-text", "/api/turn"):
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
            data = response.read()
            if response.getheader("Content-Type").startswith("text/csv"):
                self.assertIn("attachment", response.getheader("Content-Disposition"))
                self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
                data = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
            else:
                data = json.loads(data)
            return response.status, data

    def test_panel_time_is_shared_across_views_and_only_advances_on_successful_scans(self):
        sync = self.server.quota_sync = antidex.QuotaSync()
        with patch.object(sync.reset_credits, "read", return_value={"state": "ok"}) as credits:
            sync.record("codex", False, dict(state="ok", scanned_at=100))
            self.assertEqual(self.request("/api/monitor?view=turns")[1]["panel_updated_at"], 100)
            credits.assert_not_called()
            quotas = self.request("/api/quotas")[1]
            self.assertEqual(quotas["panel_updated_at"], 100)
            self.assertGreater(quotas["generated_at"], 100)
            sync.record("antigravity", False, dict(state="pending", scanned_at=110))
            sync.record("codex", False, dict(state="error", scanned_at=120))
            self.assertEqual(self.request("/api/monitor?provider=codex")[1]["panel_updated_at"], 100)
            sync.record("antigravity", False, dict(state="ok", scanned_at=130))
            self.assertEqual(self.request("/api/quotas")[1]["panel_updated_at"], 130)
            self.assertEqual(self.request("/api/monitor?view=sessions")[1]["panel_updated_at"], 130)
            self.assertNotIn("panel_updated_at", self.request("/api/quotas?date=2026-12-10")[1])

    def test_reset_cards_only_appear_in_live_enabled_codex_overview(self):
        self.server.quota_sync = antidex.QuotaSync()
        credits = dict(state="ok", available_count=1, expires_at=[1800000000], checked_at=1799000000)
        with patch.object(self.server.quota_sync.reset_credits, "read", return_value=credits) as read:
            self.assertEqual(self.request("/api/quotas")[1]["reset_credits"], credits)
            self.assertNotIn("reset_credits", self.request("/api/quotas?date=2026-12-10")[1])
            storage.update_settings(self.db, {"codex_enabled": False})
            self.assertNotIn("reset_credits", self.request("/api/quotas")[1])
            read.assert_called_once_with()

    def reset_action(self, step, body):
        return self.request("/api/quotas/reset/" + step, body, reset_key="menu")

    def test_reset_requires_native_panel_enabled_source_and_live_confirmation(self):
        self.server.quota_sync = antidex.QuotaSync()
        path = "/api/quotas/reset/preview"
        with patch.object(antidex.codex_resets, "preview", return_value=({"outcome": "ready"}, b"private")) as preview, \
                patch.object(antidex.codex_resets, "consume") as consume:
            self.assertEqual(self.reset_action("preview", {})[0], 403)
            self.server.reset_key = "menu"
            self.assertEqual(self.request(path, {})[0], 403)
            self.assertEqual(self.request(path, {}, guarded=False, reset_key="menu")[0], 403)
            self.assertEqual(self.request(path, {}, reset_key="wrong")[0], 403)
            self.assertEqual(self.reset_action("preview", {"creditId": "other"})[0], 400)
            self.assertEqual(self.reset_action("confirm", {"token": "forged"})[0], 409)
            preview.assert_not_called()
            code, checked = self.reset_action("preview", {})
            self.assertEqual(code, 200)
            self.assertEqual(set(checked), {"outcome", "token"})
            with patch.object(antidex.time, "monotonic", return_value=time.monotonic() + 61):
                self.assertEqual(self.reset_action("confirm", {"token": checked["token"]})[0], 409)
            code, checked = self.reset_action("preview", {})
            storage.update_settings(self.db, {"codex_enabled": False})
            self.assertEqual(self.reset_action("confirm", {"token": checked["token"]})[0], 409)
            self.assertEqual(self.reset_action("preview", {})[0], 409)
            consume.assert_not_called()

    def test_reset_single_use_updates_quota_from_cli_without_fabricating_a_turn(self):
        self.server.quota_sync = antidex.QuotaSync()
        self.server.reset_key = "menu"
        reader = self.server.quota_sync.reset_credits
        reader.snapshot = {"state": "ok", "available_count": 1, "checked_at": time.time()}
        snapshot = {"primary": {"usedPercent": 0, "windowDurationMins": 10080,
                                "resetsAt": int(time.time()) + 604800}}
        with patch.object(antidex.codex_resets, "preview", return_value=({"outcome": "ready"}, b"target")), \
                patch.object(antidex.codex_resets, "consume", return_value=("reset", snapshot)) as consume:
            first = self.reset_action("preview", {})[1]
            current = self.reset_action("preview", {})[1]
            self.assertEqual(self.reset_action("confirm", {"token": first["token"]})[0], 409)
            consume.assert_not_called()
            body = {"token": current["token"]}
            self.assertEqual(self.reset_action("confirm", body), (200, {"outcome": "reset", "refreshed": True}))
            self.assertEqual(self.reset_action("confirm", body)[0], 409)
            consume.assert_called_once_with(b"target", current["token"])
        self.assertIsNone(reader.snapshot)
        quota, = storage.latest_quotas(self.db, time.time())
        self.assertEqual((quota["id"], quota["remaining_percent"], quota["window_minutes"]),
                         ("codex/primary", 100, 10080))
        self.assertEqual(quota["reset_at"], snapshot["primary"]["resetsAt"])
        self.assertEqual(self.db.execute("SELECT count(*) FROM events").fetchone()[0], 0)

    def test_reset_ineligible_timeout_and_failed_refresh_never_submit_twice(self):
        self.server.quota_sync = antidex.QuotaSync()
        self.server.reset_key = "menu"
        with patch.object(antidex.codex_resets, "preview") as preview, \
                patch.object(antidex.codex_resets, "consume") as consume:
            preview.return_value = ({"outcome": "nothingToReset"}, None)
            self.assertEqual(self.reset_action("preview", {}), (200, {"outcome": "nothingToReset"}))
            consume.assert_not_called()
            preview.return_value = ({"outcome": "ready"}, b"target")
            for outcome in ("unknown", "reset"):
                consume.return_value = (outcome, None)
                body = {"token": self.reset_action("preview", {})[1]["token"]}
                self.assertEqual(self.reset_action("confirm", body), (200, {"outcome": outcome, "refreshed": False}))
                self.assertEqual(self.reset_action("confirm", body)[0], 409)
            self.assertEqual(consume.call_count, 2)

    def test_reset_rejects_parallel_confirmations_and_keeps_ledger_available(self):
        self.server.quota_sync = antidex.QuotaSync()
        self.server.reset_key = "menu"
        started, release = threading.Event(), threading.Event()
        replies = []

        def slow_consume(target, attempt):
            started.set()
            release.wait(3)
            return "reset", None

        with patch.object(antidex.codex_resets, "preview", return_value=({"outcome": "ready"}, b"target")), \
                patch.object(antidex.codex_resets, "consume", side_effect=slow_consume) as consume:
            body = {"token": self.reset_action("preview", {})[1]["token"]}
            worker = threading.Thread(target=lambda: replies.append(self.reset_action("confirm", body)))
            worker.start()
            try:
                self.assertTrue(started.wait(2))
                self.assertEqual(self.reset_action("confirm", body)[0], 409)
                self.assertEqual(self.reset_action("preview", {})[0], 409)
                storage.update_settings(self.db, {"theme": "dark"})
            finally:
                release.set()
                worker.join(3)
            self.assertEqual(replies, [(200, {"outcome": "reset", "refreshed": False})])
            consume.assert_called_once()

    def seed(self):
        with self.db:
            self.db.executemany("INSERT INTO events(provider,id,ts,session_id,model,total_tokens,usd) "
                                "VALUES (?,?,?,?,?,?,?)", [
                ("codex", "evt1", 100, "a", "m", 8, .25),
                ("codex", "evt2", 101, "a", "m", 2, .5),
                ("codex", "evt3", 102, "b", "@foo", 400, None),
                ("antigravity", "evt4", 103, "a", "gemini-test", 50, .125),
            ])

    def test_turn_usage_and_private_transcript_have_separate_access(self):
        sink = storage.Sink(self.db, "codex")
        for i, turn in enumerate(["first", "first", "last"]):
            sink.event(dict(id=str(i), ts=100+i, session_id="a", turn_id=turn,
                            total_tokens=40+i, output_kind="message" if i else "tool_call"))
        sink.commit(None)
        self.server.reset_key = "menu"
        self.server.detail_key = "detail"
        body = dict(provider="codex", id="1")
        url = "/api/monitor?" + urlencode(dict(view="turns", session='["codex","a"]', start=101))
        raw = dict(inputs=["  我的输入\n"], answer="最终回复", progress=["检查中"], partial=False, other="SECRET")
        with patch("collectors.codex_detail.read_turn", return_value=raw) as read:
            status, page = self.request(url)
            self.assertEqual((status, page["turn_count"], page["session_name"]), (200, 2, "研发, 整理"))
            status, usage = self.request("/api/turn", body)
            self.assertEqual((status, usage["turn_number"], usage["session_name"]), (200, 1, "研发, 整理"))
            self.assertEqual([e["output_kind"] for e in usage["events"]], ["tool_call", "message"])
            self.assertEqual(sum(e["total_tokens"] for e in usage["events"]), 81)
            for params in ({}, dict(body, session_id="b"), dict(body, id=[])):
                self.assertEqual(self.request("/api/turn", params)[0], 400)
            path = "/api/turn-text"
            for params in ({}, {"detail_key":"wrong"}, {"panel_key":"menu"}, {"reset_key":"menu"}):
                self.assertEqual(self.request(path, body, **params)[0], 403)
            self.assertEqual(self.request(path, dict(body, id="missing"), detail_key="detail")[0], 404)
            self.assertEqual(self.request(path, dict(body, path="/tmp"), detail_key="detail")[0], 400)
            self.assertEqual(self.request("/api/quotas/reset/preview", {}, reset_key="detail")[0], 403)
            read.assert_not_called()
            status, text = self.request(path, body, detail_key="detail")
            self.assertEqual(status, 200)
            self.assertEqual([e["id"] for e in read.call_args.args[0]], ["0", "1"])
            self.assertEqual((text["inputs"], text["progress"], text["answer"]),
                             (raw["inputs"], raw["progress"], raw["answer"]))
            self.assertNotIn("SECRET", str(text))
            self.assertNotIn("最终回复", str((page, usage)))
            read.return_value = dict(raw, answer="文" * 600000)
            limited = self.request(path, body, detail_key="detail")[1]
            self.assertTrue(limited["partial"])
            self.assertLess(len(limited["answer"]), 600000)
            read.side_effect = ValueError("secret log path")
            code, data = self.request(path, body, detail_key="detail")
            self.assertEqual(code, 503)
            self.assertNotIn("secret", str(data))
        with patch("collectors.codex_detail.read_call", return_value=dict(context=[], answer="回答")):
            self.assertEqual(self.request("/api/call-detail", body, detail_key="detail")[1]["answer"], "回答")

    def test_call_detail_requires_native_panel_and_an_exact_ledger_entry(self):
        self.seed()
        path = "/api/call-detail"
        body = dict(provider="codex", id="evt2")
        with patch("collectors.codex_detail.read_call", return_value=None) as read:
            self.assertEqual(self.request(path, body, panel_key="menu")[0], 403)
            self.server.reset_key = "menu"
            self.assertEqual(self.request(path)[0], 404)
            self.assertEqual(self.request(path, body, guarded=False, panel_key="menu")[0], 403)
            self.assertEqual(self.request(path, body, panel_key="wrong")[0], 403)
            self.assertEqual(self.request(path, body, reset_key="menu")[0], 403)
            for params in (dict(body, session_id="b"), dict(body, path="/tmp"), dict(body, id=[]),
                           dict(body, provider="all"), {}):
                self.assertEqual(self.request(path, params, panel_key="menu")[0], 400)
            self.assertEqual(self.request(path, dict(body, id="evt4"), panel_key="menu")[0], 404)
            read.assert_not_called()
            self.assertEqual(self.request(path, body, panel_key="menu")[0], 404)
            event, = read.call_args.args
            self.assertEqual((event["session_id"], event["id"], event["ts"]), ("a", "evt2", 101))
            read.side_effect = ValueError("private path")
            status, result = self.request(path, body, panel_key="menu")
            self.assertEqual(status, 503)
            self.assertNotIn("private", str(result))

    def test_call_context_counts_all_items_but_only_sends_bounded_visible_content(self):
        self.seed()
        self.server.reset_key = "menu"
        context = [dict(kind="assistant", text="x"*5000, chars=5000) for _ in range(100)]
        context += [dict(kind=kind, chars=6, text="SECRET") for kind in
                    ("instructions", "tool_result", "tool_call", "summary", "memory", "file", "skill")]
        context.append(dict(kind="user", text="hello", chars=5, current=True))
        raw = dict(context=context, answer="  <b>回复</b>\n", tools=["lookup"], context_window=200000,
                   path="SECRET", reasoning="SECRET")
        body = dict(provider="antigravity", id="evt4")
        with patch("collectors.antigravity_detail.read_call", return_value=raw) as read:
            status, result = self.request("/api/call-detail", body, panel_key="menu")
            self.assertEqual(status, 200)
            self.assertEqual(read.call_args.args[0]["id"], "evt4")
            self.assertNotIn("SECRET", str(result))
            self.assertEqual(result["answer"], raw["answer"])
            self.assertEqual(result["context_window"], 200000)
            groups = {g["kind"]: g for g in result["groups"]}
            self.assertEqual(groups["assistant"]["chars"], 500000)
            self.assertEqual(groups["assistant"]["count"], 100)
            self.assertLess(len(json.dumps(result)), 100000)
            self.assertTrue(groups["user"]["items"][0]["current"])
            self.assertEqual(groups["user"]["items"][0]["text"], "hello")
            for path, params in (("/api/monitor", None), ("/api/export", {}), ("/api/panel-state", None)):
                self.assertNotIn("回复", str(self.request(path, params)[1]))
            read.assert_called_once()

    def test_context_preserves_order_for_interleaved_and_older_items_without_bodies(self):
        self.seed()
        self.server.detail_key = "detail"
        context = [dict(kind="tool_result" if i % 2 else "tool_call", chars=i + 1,
                        name="exec", text="PRIVATE", current=i == 139) for i in range(140)]
        with patch("collectors.codex_detail.read_call", return_value=dict(context=context)):
            status, result = self.request("/api/call-detail", dict(provider="codex", id="evt2"), detail_key="detail")
        self.assertEqual(status, 200)
        self.assertNotIn("PRIVATE", str(result))
        results, calls = result["groups"]
        self.assertEqual((results["kind"], results["added"], calls["kind"]), ("tool_result", 1, "tool_call"))
        self.assertEqual([i["index"] for i in results["items"]], list(range(139, -1, -2)))
        self.assertEqual([i["index"] for i in calls["items"]], list(range(138, -1, -2)))
        self.assertTrue(results["items"][0]["current"])

    def test_call_part_is_on_demand_and_requires_detail_key_and_exact_ledger_event(self):
        self.seed()
        self.server.detail_key = "detail"
        self.server.reset_key = "menu"
        path = "/api/call-part"
        body = dict(provider="codex", id="evt2", part="context", index=1, offset=0)
        with patch("collectors.codex_detail.read_part", create=True) as read:
            for auth in ({}, dict(detail_key="wrong"), dict(panel_key="menu"), dict(reset_key="menu")):
                self.assertEqual(self.request(path, body, **auth)[0], 403)
            for bad in (dict(index=-1), dict(index=True), dict(index=1.2), dict(offset=-1),
                        dict(offset="0"), dict(part="raw"), dict(path="/tmp"), dict(session_id="other")):
                self.assertEqual(self.request(path, dict(body, **bad), detail_key="detail")[0], 400)
            self.assertEqual(self.request(path, dict(body, id="wrong"), detail_key="detail")[0], 404)
            read.assert_not_called()
            content = "示例😀" * 300000
            read.return_value = dict(text=content, truncated=True, extra="PRIVATE")
            chunks = []
            while True:
                status, result = self.request(path, body, detail_key="detail")
                self.assertEqual(status, 200)
                self.assertNotIn("extra", result)
                self.assertTrue(result["truncated"])
                chunks.append(result["text"])
                if result["next_offset"] is None:
                    break
                self.assertGreater(result["next_offset"], body["offset"])
                body["offset"] = result["next_offset"]
            self.assertGreater(len(chunks), 1)
            self.assertEqual("".join(chunks), content)
            event, part, index = read.call_args.args
            self.assertEqual((event["session_id"], event["id"], part, index), ("a", "evt2", "context", 1))
            read.side_effect = ValueError("PRIVATE")
            status, result = self.request(path, dict(body, part="arguments", offset=0), detail_key="detail")
            self.assertEqual(status, 503)
            self.assertNotIn("PRIVATE", str(result))
        with patch("collectors.antigravity_detail.read_part", create=True, return_value=None) as read:
            params = dict(body, id="evt4", provider="antigravity", part="result", offset=0)
            self.assertEqual(self.request(path, params, detail_key="detail")[0], 404)
            self.assertEqual(read.call_args.args[1:], ("result", 1))

    def test_search_uses_provider_and_named_sessions_without_changing_overview(self):
        self.seed()
        params = {"view": "sessions", "sort": "cost", "search": " 研发 "}
        code, data = self.request("/api/monitor?" + urlencode(params))
        self.assertEqual(code, 200)
        self.assertEqual(data["session_count"], 1)
        self.assertEqual(data["detail_summary"]["calls"], 2)
        self.assertEqual(data["sessions"][0]["session_name"], "研发, 整理")
        code, data = self.request("/api/monitor?" + urlencode(dict(params, search="missing")))
        self.assertEqual((code, data["session_count"]), (200, 0))
        code, data = self.request("/api/monitor?search=a&view=sessions&provider=antigravity")
        self.assertEqual((code, data["session_count"]), (200, 1))
        self.assertEqual(self.request("/api/monitor?search=foo")[0], 400)
        self.assertEqual(self.request("/api/monitor?view=sessions&search=" + "x"*121)[0], 400)
        self.assertEqual(self.request("/api/monitor?view=sessions&search=a&search=b")[0], 400)

    def test_export_preserves_complete_filters_order_and_formulas_are_inert(self):
        self.seed()
        code, rows = self.request("/api/export", {"view": "sessions", "sort": "cost", "provider": "codex"})
        self.assertEqual(code, 200)
        self.assertEqual([r["会话名称"] for r in rows], ["研发, 整理", "'=1+2"])
        self.assertEqual(rows[0]["调用次数"], "2")
        self.assertAlmostEqual(float(rows[0]["API 等价人民币"]), 5.25)
        self.assertEqual(rows[1]["API 等价人民币"], "")
        code, rows = self.request("/api/export", {"view": "sessions", "search": "整理"})
        self.assertEqual((code, len(rows)), (200, 1))
        self.assertEqual(rows[0]["会话 ID"], "a")
        code, rows = self.request("/api/export", {"provider": "codex", "start": "101", "end": "103",
                                                  "sort": "tokens"})
        self.assertEqual((code, len(rows)), (200, 2))
        self.assertEqual([r["模型"] for r in rows], ["'@foo", "m"])
        self.assertEqual(rows[0]["API 等价人民币"], "")
        self.assertAlmostEqual(float(rows[1]["API 等价人民币"]), 3.5)
        code, rows = self.request("/api/export", {"provider": "codex", "session": '["codex","a"]',
                                                  "bucket_start": "100", "bucket_end": "101"})
        self.assertEqual((code, len(rows)), (200, 1))
        self.assertEqual(rows[0]["总 Token"], "8")

    def test_csv_and_monitor_agree_on_missing_and_derived_uncached_inputs(self):
        with self.db:
            self.db.executemany("""INSERT INTO events(provider,id,ts,input_tokens,cached_tokens,uncached_input_tokens)
                VALUES ('codex',?,1,?,?,?)""", [
                    ("known", 1050, 850, None), ("zero", 0, None, None),
                    ("invalid", 10, 11, None), ("unknown", 10, None, None),
                    ("explicit", None, 150, 32)])
        expected = {"known": 200, "zero": 0, "invalid": None, "unknown": None, "explicit": 32}
        code, rows = self.request("/api/export", {})
        self.assertEqual(code, 200)
        self.assertEqual({row["调用 ID"]: row["未缓存输入"] for row in rows},
                         {key: "" if value is None else str(value) for key, value in expected.items()})
        code, page = self.request("/api/monitor")
        self.assertEqual(code, 200)
        self.assertEqual({row["id"]: row["uncached_input_tokens"] for row in page["events"]}, expected)
        self.assertEqual(page["metric_totals"]["all"]["uncached"], 232)

    def test_export_all_rows_beyond_visible_limit(self):
        with self.db:
            self.db.executemany("INSERT INTO events(provider,id,ts,session_id,total_tokens) "
                                "VALUES ('codex',?,?,?,?)", [(str(i), i, str(i), i) for i in range(2116)])
        for view in ("events", "sessions"):
            code, rows = self.request("/api/export", {"view": view, "sort": "tokens"})
            self.assertEqual((code, len(rows)), (200, 2116))
            self.assertEqual([int(r["总 Token"]) for r in rows], list(range(2115, -1, -1)))

    def test_export_and_actions_validate_inputs(self):
        for path in ("/api/export", "/api/pricing/check", "/api/pricing/apply", "/api/quotas/sync"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path, {}, guarded=False)[0], 403)
                self.assertEqual(self.request(path, {"extra": True})[0], 400)
                self.assertEqual(self.request(path, [0])[0], 400)
        for invalid in ({"start": "nan"}, {"sort": "price"}, {"limit": "30"}, {"cursor": "wrong"},
                        {"view": "test"}, {"provider": []}, {"session_keys": []}, {"group": ["bad"]}):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.request("/api/export", invalid)[0], 400)

    def test_pricing_reasons_and_consistent_components(self):
        sink = storage.Sink(self.db, "codex")
        for i, tier in enumerate(("standard", None, None)):
            sink.event(dict(id=str(i), ts=100+i, model="gpt-6.3-astra", tier=tier,
                            input_tokens=100000, cached_tokens=80000, output_tokens=500))
        sink.commit({"state": "ok", "detail": ""})
        code, result = self.request("/api/pricing")
        self.assertEqual(code, 200)
        self.assertEqual(result["unpriced"]["calls"], 2)
        self.assertEqual(len(result["unpriced"]["groups"]), 1)
        group = result["unpriced"]["groups"][0]
        self.assertEqual(group["tokens"], 201000)
        self.assertIn("速度档", group["reason"])
        code, result = self.request("/api/monitor?sort=cost")
        self.assertEqual(code, 200)
        event = result["events"][0]
        self.assertAlmostEqual(sum(event["breakdown"][k]["usd"] for k in ("input", "cached", "output"))
                               * event["usd_cny"], event["estimated_cny"])
        self.assertNotIn("breakdown", result["events"][1])

    def test_rate_and_sync_actions_are_independent_of_preferences(self):
        with patch.object(antidex.rate_updates, "check", return_value={"token": "test"}) as check, \
                patch.object(antidex.rate_updates, "apply", return_value={"success": True}) as apply, \
                patch.object(antidex, "sync_quotas", return_value={"running": True}) as sync:
            self.assertEqual(self.request("/api/pricing/check", {}), (200, {"token": "test"}))
            self.assertEqual(self.request("/api/pricing/apply", {"token": "test"}), (200, {"success": True}))
            self.assertEqual(self.request("/api/quotas/sync", {}), (200, {"running": True}))
            check.assert_called_once()
            self.assertEqual(apply.call_args.args[1], "test")
            sync.assert_called_once_with(self.server)
        self.assertEqual(self.request("/api/pricing/apply", {})[0], 400)
        with patch.object(antidex.rate_updates, "check", side_effect=OSError("网络不可用")):
            self.assertEqual(self.request("/api/pricing/check", {})[0], 502)
        self.assertEqual(storage.settings(self.db)["usd_cny"], 7)
