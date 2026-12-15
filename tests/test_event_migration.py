from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import storage


LEGACY_EVENTS = """
CREATE TABLE events (
    provider TEXT NOT NULL, id TEXT NOT NULL, ts REAL NOT NULL, model TEXT, tier TEXT,
    input_tokens INTEGER, cached_tokens INTEGER, output_tokens INTEGER,
    reasoning_tokens INTEGER, cache_write_tokens INTEGER, uncached_input_tokens INTEGER, total_tokens INTEGER,
    usd REAL, price_reason TEXT, session_id TEXT, output_kind TEXT, turn_id TEXT,
    PRIMARY KEY (provider,id)
) WITHOUT ROWID;
CREATE INDEX events_time ON events(ts);
CREATE INDEX events_source_time ON events(provider,ts);
CREATE INDEX events_turn ON events(provider,session_id,turn_id,ts);
PRAGMA user_version=2;
"""


class EventMigrationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "usage.db"
        # Keep a current price catalog so repricing cannot mask migration errors.
        storage.initialize(self.path)
        with closing(storage.connect(self.path)) as db, db:
            triggers = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name='events'").fetchall()
            db.executescript("DROP TABLE events;" + LEGACY_EVENTS)
            for trigger in triggers:
                db.execute(trigger[0])
            db.execute("""INSERT INTO events VALUES ('codex','same',100.5,'gpt-5','fast',
                          100,20,30,4,5,80,130,.25,NULL,'session','message','turn')""")
            db.execute("""INSERT INTO events(provider,id,ts,price_reason)
                          VALUES ('antigravity','same',100.5,'unknown')""")
            db.execute("INSERT INTO quota_calibration VALUES ('codex','Codex',10080,90,110,2,3.5)")
            self.original = [dict(row) for row in db.execute("SELECT * FROM events ORDER BY provider")]
            self.revision = db.execute("SELECT revision FROM event_revision").fetchone()[0]

    def test_upgrade_preserves_history_and_business_ids_across_restarts(self):
        storage.initialize(self.path)
        with closing(storage.connect(self.path)) as db:
            primary = [(r["name"], r["type"]) for r in db.execute("PRAGMA table_info(events)") if r["pk"]]
            self.assertEqual(primary, [("event_pk", "INTEGER")])
            rows = [dict(row) for row in db.execute("SELECT * FROM events ORDER BY provider")]
            keys = [row.pop("event_pk") for row in rows]
            self.assertEqual(len(set(keys)), 2)
            self.assertEqual(rows, self.original)
            self.assertEqual(db.execute("SELECT revision FROM event_revision").fetchone()[0], self.revision)
            self.assertEqual(db.execute("SELECT usd FROM quota_calibration").fetchone()[0], 3.5)
            storage.initialize(self.path)
            self.assertEqual([r[0] for r in db.execute("SELECT event_pk FROM events ORDER BY provider")], keys)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            for events, count in ((storage.monitor(db)["events"], 2),
                                  (list(storage.export_rows(db)), 2),
                                  (storage.turn_events(db, "codex", "same"), 1)):
                self.assertEqual(len(events), count)
                for event in events:
                    self.assertEqual(event["id"], "same")
                    self.assertNotIn("event_pk", event)

    def test_time_indexes_merge_and_only_deduplication_index_stores_the_long_id(self):
        storage.initialize(self.path)
        with closing(storage.connect(self.path)) as db:
            indexes = []
            for index in db.execute("PRAGMA index_list(events)"):
                # Include SQLite's implicit payload columns as well as declared keys.
                columns = db.execute("SELECT name FROM pragma_index_xinfo(?) WHERE name IS NOT NULL ORDER BY seqno",
                                     (index["name"],))
                indexes.append((index["unique"], tuple(row[0] for row in columns)))
            self.assertCountEqual(indexes, [(1, ("id", "provider")), (0, ("ts", "provider")),
                                            (0, ("session_id", "provider", "turn_id"))])

    def test_older_ledger_without_session_or_turn_columns(self):
        old = LEGACY_EVENTS.split("CREATE INDEX events_turn")[0].replace(
            ", session_id TEXT, output_kind TEXT, turn_id TEXT", "")
        with closing(storage.connect(self.path)) as db, db:
            db.executescript("DROP TABLE events;" + old + "PRAGMA user_version=0;")
            db.execute("INSERT INTO events(provider,id,ts,total_tokens) VALUES ('codex','early',1,35)")
        storage.initialize(self.path)
        with closing(storage.connect(self.path)) as db:
            row = db.execute("SELECT event_pk,id,total_tokens,session_id,turn_id,output_kind FROM events").fetchone()
            self.assertEqual(tuple(row), (1, "early", 35, None, None, None))
            self.assertGreaterEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)

    def test_unrecognized_columns_are_not_silently_discarded(self):
        with closing(storage.connect(self.path)) as db, db:
            db.execute("ALTER TABLE events ADD COLUMN extra TEXT DEFAULT 'keep'")
        with self.assertRaisesRegex(sqlite3.DatabaseError, "已取消迁移"):
            storage.initialize(self.path)
        with closing(storage.connect(self.path)) as db:
            self.assertEqual([r[0] for r in db.execute("SELECT extra FROM events")], ["keep", "keep"])

    def test_replay_enriches_in_place_and_new_calls_get_fresh_keys(self):
        storage.initialize(self.path)
        with closing(storage.connect(self.path)) as db:
            query = "SELECT event_pk,total_tokens FROM events WHERE provider='codex' AND id='same'"
            original = db.execute(query).fetchone()[0]
            highest = db.execute("SELECT max(event_pk) FROM events").fetchone()[0]
            sink = storage.Sink(db, "codex")
            sink.event(dict(id="same", ts=100.5, total_tokens=130))
            sink.event(dict(id="same", ts=100.5, total_tokens=140))
            sink.event(dict(id="new", ts=120, total_tokens=20))
            sink.commit(None)
            self.assertEqual(tuple(db.execute(query).fetchone()), (original, 140))
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 3)
            self.assertGreater(db.execute("SELECT event_pk FROM events WHERE id='new'").fetchone()[0], highest)

    def test_triggers_still_invalidate_history_and_archived_costs(self):
        storage.initialize(self.path)
        with closing(storage.connect(self.path)) as db:
            for offset, sql in enumerate((
                    "INSERT INTO events(provider,id,ts) VALUES ('codex','new',101)",
                    "UPDATE events SET usd=1 WHERE id='new'",
                    "DELETE FROM events WHERE id='new'"), 1):
                db.execute("UPDATE quota_calibration SET usd=3.5")
                db.execute(sql)
                self.assertEqual(db.execute("SELECT revision FROM event_revision").fetchone()[0], self.revision + offset)
                self.assertIsNone(db.execute("SELECT usd FROM quota_calibration").fetchone()[0])

    def test_failed_table_rebuild_rolls_back_and_can_be_retried(self):
        db = storage.connect(self.path)
        db.set_authorizer(lambda op, *_: sqlite3.SQLITE_DENY if op == sqlite3.SQLITE_DROP_TABLE else sqlite3.SQLITE_OK)
        with patch.object(storage, "connect", return_value=db), self.assertRaises(sqlite3.DatabaseError):
            storage.initialize(self.path)
        with closing(storage.connect(self.path)) as db:
            self.assertEqual([dict(row) for row in db.execute("SELECT * FROM events ORDER BY provider")], self.original)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 2)
        storage.initialize(self.path)
        with closing(storage.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(event_pk) FROM events").fetchone()[0], 2)
