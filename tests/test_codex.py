import copy
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from collectors import codex


class Sink:
    def __init__(self):
        self.saved = {}
        self.events = {}
        self.quotas = {}
        self.raw_events = 0

    def get(self, key, default=None):
        return copy.deepcopy(self.saved.get(key, default))

    def set(self, key, value):
        self.saved[key] = copy.deepcopy(value)

    def event(self, value):
        self.raw_events += 1
        self.events.setdefault(value["id"], value)

    def tag(self, event_id, kind):
        if event_id in self.events:
            self.events[event_id]["output_kind"] = kind

    def turn(self, event_id, turn_id):
        if event_id in self.events:
            self.events[event_id]["turn_id"] = turn_id

    def quota(self, value):
        self.quotas[value["id"]] = value


def row(kind, payload, ts=1760000000):
    return json.dumps(dict(timestamp=ts, type=kind, payload=payload)).encode() + b"\n"


USAGE = dict(input_tokens=123, cached_input_tokens=100, output_tokens=12,
             total_tokens=135, reasoning_output_tokens=10)
LIMIT = dict(limit_id="codex", primary=dict(used_percent=35, window_minutes=300,
                                             resets_at=1760000100))
EXPLICIT = row("token_usage_record", dict(response_id="resp_1", model="response-model",
                                          thread_id="thread1", usage=USAGE))
SNAPSHOT = row("event_msg", dict(type="token_count", rate_limits=LIMIT, info=dict(
    total_token_usage=USAGE, last_token_usage=USAGE)))


def write_archive(path, data):
    try:
        from compression import zstd
    except ImportError:
        if not shutil.which("zstd"):
            raise unittest.SkipTest("zstd archive writer unavailable")
        packed = subprocess.check_output(["zstd", "-qc"], input=data)
    else:
        packed = zstd.compress(data)
    path.write_bytes(packed)


class TestCodex(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.directory = self.root / "sessions" / date.today().strftime("%Y/%m/%d")
        self.directory.mkdir(parents=True)
        self.file = self.directory / "rollout-test.jsonl"
        self.sink = Sink()
        self.watcher = codex._Watcher(self.root)

    def tearDown(self):
        self.watcher._close_archive()
        self.temp.cleanup()

    def test_session_names_follow_renames_and_use_only_explicit_metadata(self):
        index = self.root / "session_index.jsonl"
        index.write_bytes(b'{"id":"named","thread_name":"Original"}\n{invalid\n')
        state = sqlite3.connect(self.root / "state_5.sqlite")
        try:
            state.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, name TEXT, agent_nickname TEXT, title TEXT)")
            state.executemany("INSERT INTO threads VALUES (?,?,?,?)", [
                ("named", "Stale", None, None),
                ("state", "Named in SQLite", None, None),
                ("helper", None, "Helper", None),
                ("unknown", None, None, "A conversation prompt"),
            ])
            state.commit()
        finally:
            state.close()
        with patch.dict(os.environ, CODEX_HOME=str(self.root)):
            wanted = {"named", "state", "helper", "unknown"}
            self.assertEqual(codex.session_names(wanted), {
                "named": "Original", "state": "Named in SQLite", "helper": "子代理 · Helper",
            })
            with index.open("ab") as sink:
                sink.write(b'{"id":"named","thread_name":" Renamed "}\n')
            self.assertEqual(codex.session_names(wanted)["named"], "Renamed")

    def test_log_change_tracks_files_even_without_tokens_or_complete_lines(self):
        def changed():
            return self.watcher.poll(self.sink)["logs_changed"]

        self.file.write_bytes(b'{"type":"other"}\n')
        self.assertTrue(changed())
        self.assertFalse(changed())  # Committed cursor confirmation is not activity.
        with self.file.open("ab") as output:
            output.write(b'{"type":')
        self.assertTrue(changed())
        self.assertFalse(changed())
        self.file.write_bytes(b'{}\n')
        self.assertTrue(changed())
        self.file.unlink()
        self.assertTrue(changed())
        self.assertFalse(changed())
        self.assertFalse(self.sink.events or self.sink.quotas)

    def test_incremental_tier_quota_partial_write_and_restart(self):
        self.file.write_bytes(row("event_msg", dict(type="thread_settings_applied",
                                                    thread_settings=dict(service_tier="priority"))) +
                              row("turn_context", dict(model="context-model")) + EXPLICIT + SNAPSHOT[:-3])
        self.watcher.poll(self.sink)
        e = self.sink.events["resp_1"]
        self.assertEqual((e["tier"], e["model"], e["input_tokens"], e["cached_tokens"],
                          e["output_tokens"], e["reasoning_tokens"], e["total_tokens"]),
                         ("priority", "response-model", 123, 100, 12, 10, 135))
        self.assertEqual(self.sink.quotas, {})
        with self.file.open("ab") as written:
            written.write(SNAPSHOT[-3:])
        self.watcher = codex._Watcher(self.root)
        self.watcher.poll(self.sink)
        quota = self.sink.quotas["codex/primary"]
        self.assertEqual((quota["used_percent"], quota["window_minutes"], quota["reset_at"]),
                         (35, 300, 1760000100))
        self.watcher.poll(self.sink)
        self.assertEqual(self.sink.raw_events, 1)

    def test_replay_legacy_with_reasoning_effort_and_equal_size_calls(self):
        self.file.write_bytes(row("turn_context", dict(model="m", effort="high")) + SNAPSHOT +
                              SNAPSHOT + row("event_msg", dict(type="token_count", info=dict(
                                  last_token_usage=USAGE, total_token_usage={
                                      k: v * 2 for k, v in USAGE.items()}))))
        self.watcher.poll(self.sink)
        self.assertEqual(len(self.sink.events), 2)
        self.assertTrue(all(e["tier"] == "unknown" for e in self.sink.events.values()))
        self.assertTrue(all(e["input_tokens"] == 123 for e in self.sink.events.values()))

    def test_output_tags_follow_single_usage_boundaries_and_do_not_store_text(self):
        def usage(ident):
            return row("token_usage_record", dict(response_id=ident, usage=USAGE))

        def message(role, phase="final_answer"):
            return row("response_item", dict(type="message", role=role, phase=phase,
                       content=[dict(type="output_text", text="private")]))

        tool = row("response_item", dict(type="custom_tool_call", input="private"))
        self.file.write_bytes(message("user") + tool + usage("tool") + SNAPSHOT
                              + row("response_item", dict(type="function_call_output", output="private"))
                              + row("response_item", dict(type="reasoning", summary="private"))
                              + message("assistant", "analysis") + usage("unknown")
                              + tool + message("assistant", "commentary") + tool + usage("mixed")
                              + message("assistant") + usage("answer")
                              + message("assistant") + row("event_msg", dict(type="turn_aborted"))
                              + usage("after-abort") + message("assistant"))
        self.watcher.poll(self.sink)
        self.assertNotIn("private", json.dumps([self.sink.events, self.sink.saved]))
        with self.file.open("ab") as out:
            out.write(usage("after-restart"))
        self.watcher = codex._Watcher(self.root)
        self.watcher.poll(self.sink)
        self.assertEqual({k: e.get("output_kind") for k, e in self.sink.events.items()},
                         {"tool": "tool_call", "unknown": None, "mixed": "message", "answer": "message",
                          "after-abort": None, "after-restart": "message"})

    def test_compaction_overrides_preceding_message_across_polls_and_large_lines(self):
        message = row("event_msg", dict(type="agent_message", message="private"))
        self.file.write_bytes(message + EXPLICIT + SNAPSHOT)
        self.watcher.poll(self.sink)
        self.assertEqual(self.sink.events["resp_1"]["output_kind"], "message")
        with self.file.open("ab") as out:
            out.write(row("compacted", dict(message="x" * (codex._LINE_CHUNK + 100),
                                            compaction_response_id="resp_1")) +
                      message + row("token_usage_record", dict(response_id="normal", usage=USAGE)) +
                      row("compacted", dict(compaction_response_id="unrelated")))
        self.watcher = codex._Watcher(self.root)
        self.watcher.poll(self.sink)
        self.assertEqual(self.sink.events["resp_1"]["output_kind"], "compaction")
        self.assertEqual(self.sink.events["normal"]["output_kind"], "message")
        self.assertLess(len(json.dumps(self.sink.saved)), 2000)

    def test_output_replay_is_resumable_and_does_not_emit_usage_or_quota_again(self):
        data = (row("event_msg", dict(type="agent_message", message="private")) + SNAPSHOT +
                row("response_item", dict(type="function_call", name="test")) + SNAPSHOT +
                row("event_msg", dict(type="token_count", info=dict(
                    total_token_usage={"input_tokens": 1000}, last_token_usage=USAGE))))
        self.file.write_bytes(data)
        self.watcher.poll(self.sink)
        cursor, = self.sink.saved.values()
        cursor.pop("output_v1")
        for event in self.sink.events.values():
            event.pop("output_kind", None)
        self.sink.quotas.clear()
        with patch.object(codex, "_REPLAY_BYTES", 1):
            for _ in range(10):
                self.watcher = codex._Watcher(self.root)
                if not self.watcher.poll(self.sink).get("backlog"):
                    break
        self.assertEqual(self.sink.raw_events, 2)
        self.assertFalse(self.sink.quotas)
        self.assertEqual([e.get("output_kind") for e in self.sink.events.values()], ["message", "tool_call"])
        self.assertNotIn("identity_replay", next(iter(self.sink.saved.values())))

    def test_explicit_zero_token_call_and_raw_tier(self):
        self.file.write_bytes(row("event_msg", dict(type="thread_settings_applied",
                                                    thread_settings=dict(service_tier="ultrafast"))) +
                              row("token_usage_record", dict(response_id="zero", usage={
                                  key: 0 for key in USAGE})))
        self.watcher.poll(self.sink)
        self.assertEqual(self.sink.events["zero"]["total_tokens"], 0)
        self.assertEqual(self.sink.events["zero"]["tier"], "ultrafast")

    def test_turn_boundaries_and_explicit_turn_precedence_across_polls(self):
        def usage(ident, **extra):
            return row("token_usage_record", dict(response_id=ident, usage=USAGE, **extra))

        user = row("response_item", dict(type="message", role="user", content="private"))
        self.file.write_bytes(row("session_meta", dict(id="test")) +
                              row("event_msg", dict(type="task_started", turn_id="t1")) +
                              user + usage("a") + row("compacted", dict(compaction_response_id="a")))
        self.watcher.poll(self.sink)
        with self.file.open("ab") as out:
            out.write(user + usage("b") + row("event_msg", dict(type="task_complete")) + usage("c") +
                      row("turn_context", dict(turn_id="t2")) + usage("d") + usage("e", turn_id="t3") +
                      row("event_msg", dict(type="turn_aborted")) + user + usage("f") + usage("g") +
                      user + usage("h") + row("event_msg", dict(type="thread_rolled_back")) + usage("i"))
        self.watcher = codex._Watcher(self.root)
        self.watcher.poll(self.sink)
        turns = {k: e.get("turn_id") for k, e in self.sink.events.items()}
        self.assertEqual([turns[k] for k in "abcdei"], ["t1", "t1", None, "t2", "t3", None])
        self.assertTrue(turns["f"] and turns["h"])
        self.assertEqual(turns["f"], turns["g"])
        self.assertNotEqual(turns["f"], turns["h"])
        self.assertNotIn("private", json.dumps([self.sink.saved, self.sink.events]))

    def test_turn_upgrade_replays_only_identifiers_and_keeps_legacy_hashes(self):
        self.file.write_bytes(row("session_meta", dict(id="test")) +
                              row("event_msg", dict(type="task_started", turn_id="one")) + SNAPSHOT +
                              row("event_msg", dict(type="task_started", turn_id="two")) +
                              row("turn_context", dict(turn_id="two")) +
                              row("event_msg", dict(type="token_count", info=dict(
                                  total_token_usage={"input_tokens": 1000}, last_token_usage=USAGE))))
        self.watcher.poll(self.sink)
        keys = list(self.sink.events)
        self.assertEqual(keys[0], "legacy-" + codex._digest([1760000000, None, codex._usage(USAGE),
                                                            codex._usage(USAGE)]))
        cursor, = self.sink.saved.values()
        cursor.pop("turn_v1")
        cursor.pop("active_turn", None)
        for event in self.sink.events.values():
            event.pop("turn_id", None)
        self.sink.quotas.clear()
        self.sink.tag = lambda *a: self.fail("replayed output tag")
        with patch.object(codex, "_REPLAY_BYTES", 1):
            for _ in range(10):
                self.watcher = codex._Watcher(self.root)
                if not self.watcher.poll(self.sink).get("backlog"):
                    break
        self.assertEqual(self.sink.raw_events, 2)
        self.assertFalse(self.sink.quotas)
        self.assertEqual([self.sink.events[k]["turn_id"] for k in keys], ["one", "two"])
        self.assertNotIn("identity_replay", next(iter(self.sink.saved.values())))

    def test_failed_commit_reprocesses_unchanged_file(self):
        self.file.write_bytes(EXPLICIT)
        self.watcher.poll(self.sink)
        self.sink = Sink()  # Discard the pending transaction.
        self.watcher.poll(self.sink)
        self.assertIn("resp_1", self.sink.events)

    def test_quota_snapshots_keep_latest_sample_of_each_day(self):
        snapshots = []
        self.sink.quota = snapshots.append
        self.file.write_bytes(b"".join(row("event_msg", {
            "type": "token_count", "rate_limits": LIMIT
        }, ts) for ts in (1760000000, 1760000010, 1760086400)))
        self.watcher.poll(self.sink)
        self.assertEqual([q["ts"] for q in snapshots], [1760000010, 1760086400])

    def test_weekly_reset_evidence_survives_a_batch_ending_in_a_cleared_countdown(self):
        ts, reset = 1760000000, 1760000100
        snapshots = []
        self.sink.quota = snapshots.append
        samples = [(ts, reset - 1), (ts + 1, None), (ts + 2, reset), (ts + 2, None)]
        self.file.write_bytes(b"".join(row("event_msg", dict(
            type="token_count",
            rate_limits=dict(primary=dict(used_percent=10, window_minutes=10080, resets_at=reported))
        ), observed) for observed, reported in samples))
        self.watcher.poll(self.sink)
        self.assertEqual([(q["ts"], q["reset_at"]) for q in snapshots], [(ts + 2, reset), (ts + 2, None)])

    def test_rotation_and_copied_response(self):
        self.file.write_bytes(EXPLICIT + SNAPSHOT)
        self.watcher.poll(self.sink)
        self.file.rename(self.directory / "rollout-copy.jsonl")
        self.file.write_bytes(row("token_usage_record", dict(response_id="new", usage=USAGE)))
        self.watcher.poll(self.sink)
        self.assertEqual(set(self.sink.events), {"resp_1", "new"})

    def test_upgrade_fills_only_existing_response_ids_and_keeps_live_appends(self):
        start = int(time.time() // 60) * 60 - 180
        samples = [row("event_msg", dict(type="token_count", rate_limits=LIMIT), start + n)
                   for n in (2, 10, 65)]
        self.file.write_bytes(row("session_meta", dict(id="聊天一")) +
                              row("token_usage_record", dict(response_id="old", usage=USAGE)) + b"".join(samples))
        self.watcher.poll(self.sink)
        cursor, = self.sink.saved.values()
        cursor.pop("identity_v1")  # Simulate the checkpoint written before session attribution.
        self.sink.events.clear()
        identities, snapshots = {}, []
        self.sink.identify = lambda e: identities.update({e["id"]: e["session_id"]})
        self.sink.quota = snapshots.append
        self.watcher = codex._Watcher(self.root)
        with self.file.open("ab") as out:
            out.write(row("token_usage_record", dict(response_id="new", thread_id="explicit", usage=USAGE)))
        self.watcher.poll(self.sink)
        self.assertEqual(list(self.sink.events), ["new"])
        self.assertEqual(identities, {"old": "聊天一", "new": "explicit"})
        self.assertEqual([q["ts"] for q in snapshots], [start + 10, start + 65])
        self.assertNotIn("identity_replay", next(iter(self.sink.saved.values())))

    def test_archive_import_and_complete_cursor(self):
        archive = self.directory / "rollout-test.jsonl.zst"
        write_archive(archive, EXPLICIT + SNAPSHOT)
        self.assertEqual(self.watcher.poll(self.sink)["state"], "ok")
        self.assertEqual(self.sink.raw_events, 1)
        self.watcher = codex._Watcher(self.root)
        self.watcher.poll(self.sink)
        self.assertEqual(self.sink.raw_events, 1)

    def _pause_archive_and_replay(self):
        archive = self.root / "archived_sessions" / "old" / "rollout-test.jsonl.zst"
        archive.parent.mkdir(parents=True)
        write_archive(archive, EXPLICIT * 4096)  # More than a subprocess pipe can buffer.
        self.sink.identify = lambda event: None
        with patch.object(codex, "_READ_BUDGET", 1), patch.object(codex, "_REPLAY_BYTES", 1):
            self.watcher.poll(self.sink)
            live = self.watcher.archive
            cursor, = self.sink.saved.values()
            cursor.pop("identity_v1")  # Also start a historical identity replay.
            self.watcher.poll(self.sink)
        self.assertIsNotNone(live)
        self.assertIs(self.watcher.archive, live)
        self.assertIsNotNone(self.watcher.history_archive)
        return archive, (live, self.watcher.history_archive)

    def _assert_archives_closed(self, streams):
        self.assertIsNone(self.watcher.archive)
        self.assertIsNone(self.watcher.history_archive)
        for stream in streams:
            self.assertTrue(stream.file.closed)
            if stream.process is not None:
                self.assertIsNotNone(stream.process.returncode)

    def test_full_scan_closes_removed_archive_and_replay(self):
        archive, streams = self._pause_archive_and_replay()
        archive.unlink()
        self.watcher.last_full = None
        self.assertEqual(self.watcher.poll(self.sink)["state"], "missing")
        self._assert_archives_closed(streams)

    def test_quick_scan_detects_replacement_of_active_old_archive(self):
        archive, streams = self._pause_archive_and_replay()
        write_archive(self.file, row("token_usage_record", dict(response_id="new", usage=USAGE)))
        self.file.replace(archive)
        self.assertEqual(self.watcher.poll(self.sink)["state"], "ok")
        self.assertIn("new", self.sink.events)
        self._assert_archives_closed(streams)
