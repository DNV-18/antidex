from contextlib import closing
import json
import os
from pathlib import Path
import queue
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from collectors import antigravity as ag


class Sink:
    def __init__(self):
        self.state = {}
        self.events = {}
        self.attempts = 0
        self.tags = []
        self.turns = []
        self.quotas = {}

    def get(self, key, default=None):
        return self.state.get(key, default)

    def set(self, key, data):
        self.state[key] = data

    def event(self, data):
        self.attempts += 1
        self.events[data["id"]] = data

    def tag(self, event_id, output_kind):
        self.tags.append((event_id, output_kind))

    def turn(self, event_id, turn_id):
        self.turns.append((event_id, turn_id))

    def quota(self, data):
        self.quotas[data["id"]] = data


def step(index, timestamp, **values):
    row = dict(source="MODEL", type="PLANNER_RESPONSE", status="DONE",
               model="gemini-4-neon-medium", step_index=index, created_at=timestamp)
    return json.dumps({**row, **values}).encode() + b"\n"


EARLY = "2026-12-09T05:09:37Z"
LATER = "2026-12-09T05:13:51Z"
USAGE = dict(input_tokens=37, cache_read_tokens=501, output_tokens=22)


class SessionNameTests(unittest.TestCase):
    def test_reads_checkpointed_and_live_titles_without_preview(self):
        with tempfile.TemporaryDirectory() as d, patch.object(Path, "home", return_value=Path(d)):
            desktop, _, cli = ag._roots()
            desktop.mkdir(parents=True)
            cli.mkdir()
            for root, rows in ((desktop, [("a", "  名字  ", "private"), ("b", " ", "private")]),
                               (cli, [("a", "Other copy", "private"), ("b", "CLI title", "private")])):
                path = root / "conversation_summaries.db"
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, preview TEXT)")
                    db.executemany("INSERT INTO conversation_summaries VALUES (?, ?, ?)", rows)
            expected = {"a": "名字", "b": "CLI title"}
            self.assertEqual(ag.session_names(["a", "b", "a", "unknown"]), expected)
            self.assertEqual(list(desktop.iterdir()), [desktop / "conversation_summaries.db"])
            with closing(sqlite3.connect(desktop / "conversation_summaries.db")) as db:
                db.execute("PRAGMA journal_mode=WAL").fetchone()
                with db:
                    db.execute("UPDATE conversation_summaries SET title='Renamed' WHERE conversation_id='a'")
                expected["a"] = "Renamed"
                self.assertEqual(ag.session_names(["a", "b"]), expected)


class TranscriptTests(unittest.TestCase):
    def test_turns_follow_explicit_requests_across_polls_checkpoints_and_rewinds(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "brain/sample/.system_generated/logs"
            folder.mkdir(parents=True)
            path = folder / "transcript.jsonl"
            prompt = dict(source="USER_EXPLICIT", type="USER_INPUT", content="private prompt")
            path.write_bytes(step(0, EARLY, **prompt) +
                             step(1, EARLY, tool_calls=[{"name": "tool"}]) +
                             step(2, EARLY, type="CHECKPOINT", source="SYSTEM", output_tokens=10) +
                             step(3, EARLY, content="private answer") +
                             step(4, EARLY, type="SYSTEM_MESSAGE", source="SYSTEM") +
                             step(5, EARLY, content="private answer") +
                             step(0, LATER, **prompt) + step(1, LATER, content="second") +
                             b"{invalid}\n" + step(3, LATER, content="unverified"))
            sink = Sink()
            with patch.object(ag, "SCAN_BYTES", 1):
                for _ in range(10):
                    ag._read_transcript(path, path.stat(), sink, ag._Budget())
            ids = [event["turn_id"] for event in sink.events.values()]
            self.assertEqual(len(ids), 6)
            self.assertEqual(len(set(ids[:4])), 1)
            self.assertEqual(len(set(ids)), 3)
            self.assertNotIn("private", str(vars(sink)))
            self.assertFalse(sink.turns)

    def test_turn_replay_keeps_new_calls_live_and_carries_inflight_user_input(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "brain/sample/.system_generated/logs"
            folder.mkdir(parents=True)
            path = folder / "transcript.jsonl"
            path.write_bytes(step(0, EARLY, source="USER_EXPLICIT", type="USER_INPUT", content="private") +
                             step(1, EARLY, content="step"))
            st = path.stat()
            sink = Sink()
            key = "transcript/" + str(path)
            with path.open("rb") as stream:
                sink.set(key, {"signature": [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns],
                               "offset": st.st_size, "anchor": ag._anchor(stream, st.st_size),
                               "kind_replay": None})
            with patch.object(ag, "SCAN_BYTES", 1):
                self.assertTrue(ag._read_transcript(path, path.stat(), sink, ag._Budget())[1])
                with path.open("ab") as stream:
                    stream.write(step(2, EARLY, content="also in first turn"))
                self.assertTrue(ag._read_transcript(path, path.stat(), sink, ag._Budget())[1])
                self.assertEqual(sink.attempts, 1)
                for _ in range(4):
                    if not ag._read_transcript(path, path.stat(), sink, ag._Budget())[1]:
                        break
                with path.open("ab") as stream:
                    stream.write(step(3, EARLY, content="last"))
                self.assertFalse(ag._read_transcript(path, path.stat(), sink, ag._Budget())[1])
            self.assertEqual(sink.attempts, 2)
            self.assertFalse(sink.tags)
            self.assertNotIn("private", str(vars(sink)))
            ids = dict(sink.turns)
            ids.update({k: v["turn_id"] for k, v in sink.events.items() if v.get("turn_id")})
            self.assertEqual(len(ids), 3)
            self.assertEqual(len(set(ids.values())), 1)

    def test_output_kind_prefers_visible_reply_and_excludes_other_step_content(self):
        def kind(**fields):
            return ag._record(json.loads(step(2, EARLY, **USAGE, **fields)), "a").get("output_kind")
        tools = [{"name": "search"}]
        self.assertEqual(kind(content="answer"), "message")
        self.assertEqual(kind(content="answer", tool_calls=tools), "message")
        self.assertEqual(kind(content=" \n", tool_calls=tools), "tool_call")
        self.assertEqual(kind(type="CHECKPOINT", source="SYSTEM", content="summary"), "compaction")
        self.assertIsNone(kind(type="GENERIC", content="tool response"))
        self.assertIsNone(kind(content="  ", thinking="reasoning", tool_calls=[None]))

    def test_existing_transcript_tags_once_without_replaying_metering_or_delaying_new_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / "brain/sample/.system_generated/logs"
            folder.mkdir(parents=True)
            path = folder / "transcript.jsonl"
            first = step(1, EARLY, content="first", **USAGE)
            second = step(1, LATER, tool_calls=[{"name":"search"}], **USAGE)
            path.write_bytes(first + second)
            st = path.stat()
            sink = Sink()
            key = "transcript/" + str(path)
            with path.open("rb") as stream:
                sink.set(key, {"signature": [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns],
                               "offset": st.st_size, "anchor": ag._anchor(stream, st.st_size)})
            with patch.object(ag, "_roots", return_value=[Path(directory)]), patch.object(
                    ag, "_agy_binary", return_value=None), patch.object(ag, "SCAN_BYTES", 1):
                self.assertEqual(ag.collect(sink)["backlog"], 1)
                self.assertEqual(sink.tags, [(f"sample/1/{EARLY}", "message")])
                with path.open("ab") as stream:
                    stream.write(step(2, LATER, content="new", **USAGE))
                self.assertEqual(ag.collect(sink)["backlog"], 1)
                self.assertEqual(sink.events[f"sample/2/{LATER}"]["output_kind"], "message")
                # With a one-byte budget the appended step also takes one
                # replay poll to verify the turn that was in flight on upgrade.
                self.assertEqual(ag.collect(sink)["backlog"], 1)
                self.assertEqual(ag.collect(sink)["backlog"], 0)
                ag.collect(sink)
                self.assertEqual(sink.attempts, 1)
                self.assertEqual(sink.tags, [(f"sample/1/{EARLY}", "message"), (f"sample/1/{LATER}", "tool_call")])

    def test_backfill_resumes_across_polls_and_prioritizes_recent_file(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            for session, mtime in (("old", 1000), ("recent", 2000)):
                folder = home / ".gemini/antigravity/brain" / session / ".system_generated/logs"
                folder.mkdir(parents=True)
                log = folder / "transcript.jsonl"
                log.write_bytes(b"".join(step(idx, EARLY, **USAGE) for idx in range(3)))
                os.utime(log, (mtime, mtime))
            sink = Sink()
            with patch.object(Path, "home", return_value=home), patch.object(
                ag, "_agy_binary", return_value=None
            ), patch.object(ag, "SCAN_BYTES", 1):
                self.assertIn("补录", ag.collect(sink)["detail"])
                self.assertEqual(list(sink.events), [f"recent/0/{EARLY}"])
                for _ in range(5):
                    status = ag.collect(sink)
                self.assertNotIn("补录", status["detail"])
                self.assertEqual((len(sink.events), sink.attempts), (6, 6))

    def test_append_partial_branch_replay_and_metadata_only(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            folder = home / ".gemini/antigravity/brain/test-run/.system_generated/logs"
            folder.mkdir(parents=True)
            path = folder / "transcript.jsonl"
            first = step(2, EARLY, content="private example", **USAGE)
            rewind = step(2, LATER, **USAGE)
            tool = step(3, LATER, type="GENERIC", content="private example")
            path.write_bytes(first + tool + rewind[:-5])
            (folder / "transcript_full.jsonl").write_bytes(first + tool + rewind)
            sink = Sink()
            with patch.object(Path, "home", return_value=home), patch.object(ag, "_agy_binary", return_value=None):
                self.assertEqual(ag.collect(sink)["state"], "partial")
                self.assertEqual(len(sink.events), 1)
                event = next(iter(sink.events.values()))
                self.assertEqual((event["input_tokens"], event["uncached_input_tokens"],
                                  event["cached_tokens"], event["output_tokens"]), (538, 37, 501, 22))
                self.assertIsNone(event["tier"])
                with path.open("ab") as f:
                    f.write(rewind[-5:])
                ag.collect(sink)
                ag.collect(sink)
                self.assertEqual((len(sink.events), sink.attempts), (2, 2))
                # In-place truncation and re-export must preserve the same call IDs.
                path.write_bytes(first)
                ag.collect(sink)
                path.unlink()
                ag.collect(sink)
                self.assertEqual(len(sink.events), 2)
            self.assertNotIn("private example", str(vars(sink)))

    def test_unknown_fields_zero_and_checkpoint(self):
        logged = lambda **kw: ag._record(json.loads(step(2, EARLY, **kw)), "a")
        self.assertIsNone(logged(type="GENERIC"))
        missing = logged()
        self.assertIsNone(missing["input_tokens"])
        self.assertIsNone(missing["output_tokens"])
        partial = logged(input_tokens=81, output_tokens=0)
        self.assertEqual(partial["uncached_input_tokens"], 81)
        self.assertIsNone(partial["cached_tokens"])
        self.assertIsNone(partial["input_tokens"])
        self.assertEqual(partial["output_tokens"], 0)
        self.assertIsNone(logged(**USAGE, cache_write_tokens=5)["input_tokens"])
        checkpoint = logged(source="SYSTEM", type="CHECKPOINT", model=None,
                            input_tokens=0, cache_read_tokens=0, output_tokens=0)
        self.assertEqual(checkpoint["input_tokens"], 0)
        self.assertIsNone(checkpoint["model"])


class QuotaTests(unittest.TestCase):
    def test_failed_desktop_refresh_is_throttled_but_manual_retry_is_immediate(self):
        hub = Path("hub_12345.json")
        poller, sink, wake = ag._QuotaPoller(), Sink(), threading.Event()
        sink.set("agy_quota_check", {"at": 100, "binary": None, "hub": hub.name, "ok": True, "detail": "可用"})
        with patch.object(ag, "_desktop_hub", return_value=hub), patch.object(ag, "_agy_binary", return_value=None), \
                patch.object(ag, "_desktop_rows", return_value=[]) as desktop, patch.object(ag.time, "time", return_value=120):
            poller.poll(sink, force=True, wake=wake)
            self.assertTrue(wake.wait(2))
            failed = poller.poll(sink)
            self.assertFalse(failed[0])
            self.assertEqual(poller.poll(sink), failed)
            self.assertIsNone(poller.pending)
            self.assertEqual(poller.success_at, 100)
            desktop.assert_called_once_with(hub, True)
            wake.clear()
            poller.poll(sink, force=True, wake=wake)
            self.assertTrue(wake.wait(2))
            self.assertEqual(desktop.call_count, 2)

    def test_desktop_matches_cli_windows_without_invoking_cli(self):
        group = {"displayName": "Gemini Models", "buckets": [
            {"bucketId": "gemini-weekly", "displayName": "Weekly Limit Remaining",
             "window": "weekly", "remainingFraction": 0.9116017, "resetTime": LATER},
            {"bucketId": "gemini-5h", "displayName": "Five Hour Limit Remaining",
             "window": "5h", "remainingFraction": 0}]}
        with tempfile.TemporaryDirectory() as folder, patch.object(Path, "home", return_value=Path(folder)):
            hub = Path(folder) / ".gemini/antigravity/daemon/hub_12345.json"
            hub.parent.mkdir(parents=True)
            hub.write_text(json.dumps(dict(pid=123, httpPort=12345, csrfToken="private")))
            hub.chmod(0o600)
            with patch.object(ag, "_agy_binary", return_value=None), patch.object(ag, "_run_agy") as cli, \
                    patch.object(ag, "_hub_listening", return_value=True), patch.object(ag, "HTTPConnection") as http:
                reply = http.return_value.getresponse.return_value
                reply.status = 200
                reply.read.return_value = json.dumps({"response": {"groups": [group]}}).encode()
                poller, sink, wake = ag._QuotaPoller(), Sink(), threading.Event()
                poller.poll(sink, wake=wake)
                self.assertTrue(wake.wait(2))
                self.assertTrue(poller.poll(sink)[0])
                self.assertTrue(poller.poll(sink)[0])
                http.assert_called_once_with("127.0.0.1", 12345, timeout=4)
                self.assertTrue(http.return_value.request.call_args.args[1].endswith("/RetrieveUserQuotaSummary"))
                cli.assert_not_called()
                self.assertNotIn("private", str(sink.state))
                week = sink.quotas["quota/Gemini Models/gemini-weekly"]
                self.assertEqual((week["remaining_percent"], week["window_minutes"], week["reset_at"]),
                                 (91.1601722240448, 10080, ag._timestamp(LATER)))
                short = sink.quotas["quota/Gemini Models/gemini-5h"]
                self.assertEqual((short["remaining_percent"], short["window_minutes"], short["reset_at"]),
                                 (0, 300, None))
                wake.clear()
                poller.poll(sink, force=True, wake=wake)
                self.assertTrue(wake.wait(2))
                self.assertTrue(poller.poll(sink)[0])
                self.assertTrue(json.loads(http.return_value.request.call_args.args[2])["forceRefresh"])
                hub.unlink()
                self.assertFalse(poller.poll(sink)[0])

    def test_stale_or_shared_registration_never_receives_local_handshake(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(ag, "HTTPConnection") as http, \
                patch.object(ag, "_hub_listening", return_value=False) as listening:
            hub = Path(folder) / "hub_12345.json"
            hub.write_text(json.dumps(dict(pid=123, httpPort=12345, csrfToken="private")))
            hub.chmod(0o644)
            self.assertFalse(ag._desktop_rows(hub, False))
            listening.assert_not_called()
            hub.chmod(0o600)
            self.assertFalse(ag._desktop_rows(hub, False))
            listening.assert_called_once_with(123, 12345)
            http.assert_not_called()

    def test_unavailable_desktop_falls_back_to_compatible_cli(self):
        payload = {"command": {"data": {"groups": [{"name": "Gemini", "buckets": [
            {"id": "g-5h", "window": "5h", "remaining_fraction": 1}]}]}}}
        with patch.object(ag, "_desktop_hub", return_value=Path("hub_12345.json")), \
                patch.object(ag, "_agy_binary", return_value="/test/agy"), \
                patch.object(ag, "_run_agy", side_effect=[b"1.5.22", json.dumps(payload).encode()]) as cli:
            poller, sink, wake = ag._QuotaPoller(), Sink(), threading.Event()
            poller.poll(sink, wake=wake)
            self.assertTrue(wake.wait(2))
            self.assertTrue(poller.poll(sink)[0])
            self.assertEqual(cli.call_count, 2)
            self.assertEqual(sink.quotas["quota/Gemini/g-5h"]["remaining_percent"], 100)

    def test_grouped_remaining_and_amount_only_with_throttle(self):
        payload = {"command": {"data": {"groups": [{"name": "Gemini", "buckets": [
            {"id": "g-5h", "window": "5h", "name": "5 Hour Remaining",
             "remaining_fraction": 0, "reset_time": LATER},
            {"id": "g-week", "window": "weekly", "name": "Weekly Remaining",
             "remaining_fraction": 0.58},
            {"id": "count", "remaining_amount": 31, "unit": "requests"},
            {"id": "invalid", "remaining_fraction": -1},
        ]}]}}}
        sink = Sink()
        poller = ag._QuotaPoller()
        finished = threading.Event()
        release = threading.Event()
        original = ag._fetch_quota

        def delayed(executable, results):
            if release.wait(timeout=2):
                original(executable, results)
            finished.set()

        with patch.object(ag, "_desktop_hub", return_value=None), patch.object(ag, "_agy_binary", return_value="/test/agy"), patch.object(
            ag, "_run_agy", side_effect=[b"agy v1.5.23\n", json.dumps(payload).encode()]
        ) as cli, patch.object(ag, "_fetch_quota", side_effect=delayed):
            self.assertFalse(poller.poll(sink)[0])
            self.assertFalse(poller.poll(sink)[0])
            self.assertEqual(cli.call_count, 0)
            release.set()
            self.assertTrue(finished.wait(timeout=2))
            self.assertTrue(poller.poll(sink)[0])
            self.assertTrue(poller.poll(sink)[0])
            self.assertEqual(cli.call_count, 2)
        self.assertEqual(len(sink.quotas), 3)
        zero = sink.quotas["quota/Gemini/g-5h"]
        self.assertEqual((zero["remaining_percent"], zero["window_minutes"], zero["reset_at"]),
                         (0, 300, ag._timestamp(LATER)))
        self.assertAlmostEqual(sink.quotas["quota/Gemini/g-week"]["remaining_percent"], 58)
        counted = sink.quotas["quota/Gemini/count"]
        self.assertEqual(counted["remaining_amount"], 31)
        self.assertIsNone(counted["remaining_percent"])

    def test_unsupported_cli_never_receives_usage_as_prompt(self):
        with patch.object(ag, "_run_agy", return_value=b"1.5.21") as cli:
            results = queue.Queue()
            ag._fetch_quota("/test/agy", results)
            self.assertFalse(results.get_nowait()[1])
            cli.assert_called_once_with("/test/agy", "--version")


if __name__ == "__main__":
    unittest.main()
