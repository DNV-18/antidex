from contextlib import closing
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import storage


class TurnStorageTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "usage.db"
        storage.initialize(self.path)
        self.db = storage.connect(self.path)
        self.addCleanup(self.db.close)
        storage.save_rate(self.db, 7)
        self.start = dt.datetime(2026, 12, 7).timestamp()

    def add(self, event, turn, offset, tokens=1, usd=.25, session="s", provider="codex",
            model="m", tier="fast", kind="tool_call"):
        self.db.execute("""INSERT INTO events(provider,id,ts,session_id,turn_id,model,tier,
            output_kind,total_tokens,usd) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (provider, event, self.start+offset, session, turn, model, tier, kind, tokens, usd))

    def page(self, **params):
        return storage.monitor(self.db, view="turns", **params)

    def test_turns_are_scoped_to_provider_and_session_and_missing_ids_stay_separate(self):
        self.add("c1", "t", 3, 5)
        self.add("c2", "t", 4, 7, None, model="new", tier="standard", kind="message")
        self.add("c3", "t", 5, None, None, model=None, tier=None, kind="compaction")
        self.add("c1", "t", 2, provider="antigravity")
        self.add("elsewhere", "t", 1, session="s2")
        for i in range(2):
            self.add("missing-turn" + str(i), None, 0)
            self.add("missing-session" + str(i), "t", 0, session=None)
        page = self.page()
        self.assertEqual((page["turn_count"], page["detail_count"], page["summary"]["calls"]), (7, 9, 9))
        first = page["turns"][0]
        self.assertEqual((first["provider"], first["id"], first["session_id"], first["turn_id"],
                          first["turn_number"], first["model"], first["tier"], first["has_message"]),
                         ("codex", "c1", "s", "t", 1, "new", "standard", True))
        self.assertEqual((first["first_ts"], first["last_ts"], first["calls"], first["tokens"],
                          first["token_calls"], first["priced_calls"], first["estimated_cny"]),
                         (self.start+3, self.start+5, 3, 12, 2, 1, 1.75))
        self.assertTrue(all(not row["has_message"] for row in page["turns"][1:]))
        for row in page["turns"][3:]:
            self.assertIsNone(row["turn_number"])
            events = storage.turn_events(self.db, row["provider"], row["id"])
            self.assertEqual([event["id"] for event in events], [row["id"]])
        self.assertEqual(storage.turn_events(self.db, "codex", "absent"), [])

    def test_filtered_rows_preserve_global_order_number_and_open_entire_turn(self):
        self.add("prior", "older", -1)
        self.add("z", "b", 1, model="before")
        self.add("other", "a", 1)
        self.add("a", "b", 2, 5, model="filtered")
        self.add("b", "b", 2, 6, model="filtered")
        self.add("last", "b", 3, 9, model="after", kind="message")
        self.add("elsewhere", "b", 2, session="diff", model="filtered")
        params = dict(start=self.start+1, end=self.start+3, bucket_start=self.start+2,
                      bucket_end=self.start+3, group=json.dumps(["codex", "filtered", "fast"]),
                      session=json.dumps(["codex", "s"]))
        page = self.page(**params)
        calls = storage.monitor(self.db, **params)
        self.assertEqual(page["summary"], calls["summary"])
        self.assertEqual(page["detail_summary"], calls["detail_summary"])
        self.assertEqual((page["turn_count"], page["detail_count"]), (1, 2))
        turn, = page["turns"]
        self.assertEqual((turn["id"], turn["turn_number"], turn["model"], turn["tokens"],
                          turn["first_ts"], turn["has_message"]), ("z", 3, "filtered", 11, self.start+2, False))
        self.assertEqual(storage.turn_number(self.db, "codex", "s", "b"), 3)
        self.assertIsNone(storage.turn_number(self.db, "codex", "s", None))
        self.assertIsNone(storage.turn_number(self.db, "codex", "s", "missing"))
        events = storage.turn_events(self.db, "codex", "b")
        self.assertEqual([event["id"] for event in events], ["z", "a", "b", "last"])
        self.assertEqual((events[-1]["output_kind"], events[-1]["estimated_cny"]), ("message", 1.75))
        self.assertEqual([r["id"] for r in storage.export_rows(self.db, **params)], ["b", "a"])

    def test_codex_forks_without_session_use_only_native_turn_uuids(self):
        turn = "019ab264-c2a0-7b17-8ed0-fa541b68494d"
        self.add("first", turn, 1, session=None, model="early")
        self.add("second", turn, 2, session=None, model="late", kind="message")
        self.add("known", turn, 3, session="other")
        for i in range(2):
            self.add("invalid" + str(i), turn[:-1] + "x", 0, session=None)
            self.add("foreign" + str(i), turn, 0, session=None, provider="antigravity")
        page = self.page()
        self.assertEqual((page["turn_count"], page["detail_count"]), (6, 7))
        row = page["turns"][1]
        self.assertEqual((row["id"], row["calls"], row["model"], row["turn_number"], row["has_message"]),
                         ("first", 2, "late", None, True))
        filtered, = self.page(group=json.dumps(["codex", "late", "fast"]))["turns"]
        self.assertEqual((filtered["id"], filtered["calls"]), ("first", 1))
        self.assertEqual([e["id"] for e in storage.turn_events(self.db, "codex", "second")],
                         ["first", "second"])
        for other in page["turns"][:1] + page["turns"][2:]:
            self.assertEqual(len(storage.turn_events(self.db, other["provider"], other["id"])), 1)

    def test_migration_replay_cache_and_rollbacks_do_not_change_billing(self):
        legacy = self.path.with_name("legacy.db")
        with closing(storage.connect(legacy)) as db:
            db.executescript(storage.SCHEMA.replace(", turn_id TEXT", ""))
            with db:
                db.executemany("""INSERT INTO events(provider,id,session_id,ts,total_tokens,usd)
                                  VALUES (?,?,'s',?,3,.25)""",
                               [(p, i, self.start) for p in storage.PROVIDERS for i in ("b", "a")])
            storage.initialize(legacy)
            cache = storage.HistoryCache()
            before = storage.monitor(db, view="turns", cache=cache)
            self.assertEqual(before["turn_count"], 4)
            sink = storage.Sink(db, "codex")
            sink.turn("a", "t")
            sink.turn("b", "t")
            sink.set("offset", 3)
            with self.assertRaises(KeyError):
                sink.commit({"state": "ok"})
            self.assertIsNone(storage.Sink(db, "codex").get("offset"))
            self.assertEqual(storage.monitor(db, view="turns", cache=cache)["turn_count"], 4)
            sink.commit(None)
            after = storage.monitor(db, view="turns", cache=cache)
            self.assertEqual(after["turn_count"], 3)
            self.assertEqual(after["summary"], before["summary"])
            self.assertEqual(after["turns"][0]["id"], "a")
            self.assertEqual([r["turn_id"] for r in after["turns"]], ["t", None, None])
            storage.initialize(legacy)
            self.assertEqual(len(storage.turn_events(db, "codex", "b")), 2)

    def test_new_events_and_duplicate_ingestion_preserve_turn_attribution(self):
        sink = storage.Sink(self.db, "codex")
        base = dict(ts=self.start, session_id="s", total_tokens=32)
        sink.event(dict(base, id="a", turn_id="t"))
        sink.event(dict(base, id="b"))
        sink.turn("b", "t")
        sink.event(dict(base, id="c", turn_id="\n"))
        sink.commit(None)
        replay = storage.Sink(self.db, "codex")
        replay.event(dict(base, id="a"))
        replay.event(dict(base, id="b", turn_id="different"))
        replay.event(dict(base, id="c", turn_id="t"))
        replay.commit(None)
        self.assertEqual([(r["turn_id"], r["calls"], r["tokens"]) for r in self.page()["turns"]],
                         [("t", 3, 96)])

    def test_paging_sorts_and_rejects_backfilled_groups(self):
        for i in range(123):
            self.add(f"e{i:03}", str(i), i % 4, i % 3 if i < 118 else None, i / 10 if i < 99 else None)
        for sort, column in (("tokens", "total_tokens DESC,"), ("cost", "usd DESC,"), ("time", "")):
            with self.subTest(sort=sort):
                expected = [r[0] for r in self.db.execute(f"SELECT id FROM events ORDER BY {column}ts DESC,id DESC")]
                page = self.page(sort=sort)
                cursor = page["next_cursor"]
                self.add("newer", "7", 10, 1000)
                seen = []
                while True:
                    seen.extend(r["id"] for r in page["turns"])
                    if not page["next_cursor"]:
                        break
                    page = self.page(sort=sort, cursor=page["next_cursor"], limit=39)
                    self.assertEqual(set(page), {"turns", "next_cursor"})
                self.assertEqual(seen, expected)
                self.db.execute("DELETE FROM events WHERE id='newer'")
                with self.assertRaises(ValueError):
                    storage.monitor(self.db, view="sessions", sort=sort, cursor=cursor)
                self.add("backfill", "7", 1)
                with self.assertRaises(storage.SessionsChanged):
                    self.page(sort=sort, cursor=cursor)
                self.db.execute("DELETE FROM events WHERE id='backfill'")

    def test_weekly_bounds_and_list_cap_apply_to_turns(self):
        now = self.start+86400
        sink = storage.Sink(self.db, "codex")
        sink.quota(dict(id="codex/primary", label="7 天", window_minutes=10080,
                        reset_at=self.start+7*86400, ts=now, remaining_percent=22))
        sink.commit(None)
        self.add("before", "0", -1)
        for i in range(2012):
            self.add(str(i), str(i), i)
        with patch.object(storage.time, "time", return_value=now):
            head = self.page(period="week")
            self.assertEqual((head["turn_count"], head["summary"]["calls"]), (2012, 2012))
            tail = self.page(period="week", cursor=head["next_cursor"], limit=2000)
            self.assertEqual(len(head["turns"])+len(tail["turns"]), 2000)
            self.assertIsNone(tail["next_cursor"])
