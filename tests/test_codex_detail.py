import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from collectors import codex, codex_detail


def line(kind, **payload):
    return json.dumps(dict(type=kind, payload=payload, timestamp=1234567890)).encode() + b"\n"


def message(role, text, tag=None):
    fields = dict(type="message", role=role,
                  content=[dict(type="output_text" if role == "assistant" else "input_text", text=text)])
    if tag:
        fields["internal_chat_message_metadata_passthrough"] = dict(content_item_kinds=[tag])
    return fields


def user(text):
    return line("response_item", **message("user", text))


def answer(text):
    return line("response_item", **message("assistant", text))


def usage(ident, **kwargs):
    return line("token_usage_record", response_id=ident, usage=dict(input_tokens=200, output_tokens=40), **kwargs)


class CodexDetailTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.root = Path(home.name)
        self.path = self.root / "sessions" / "2026/12/12" / "rollout-2026-12-12T09-01-04-chat.jsonl"
        self.path.parent.mkdir(parents=True)
        patcher = patch.object(codex, "_codex_home", return_value=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def read(self, ident):
        return codex_detail.read_call(dict(id=ident, session_id="chat"))

    def part(self, ident, part, index=0):
        return codex_detail.read_part(dict(id=ident, session_id="chat"), part, index)

    def write(self, *rows):
        self.path.write_bytes(line("session_meta", id="chat") + b"".join(rows))

    def turn_events(self):
        state, events = {}, []
        for record in self.path.read_bytes().splitlines():
            codex._record(record, state, events.append, {})
        return events

    def test_turn_reads_all_calls_once_and_only_returns_user_and_visible_text(self):
        def assistant(text, phase):
            return line("response_item", **message("assistant", text), phase=phase)

        self.write(line("event_msg", type="task_started", turn_id="first"), user("private"),
                   answer("private"), usage("a"), line("event_msg", type="task_complete"),
                   line("event_msg", type="task_started", turn_id="second"),
                   line("response_item", **message("developer", "private")),
                   line("response_item", **message("user", "private", "agents_md.instructions")),
                   user("<environment_context>private"), user("  actual question\n"),
                   line("response_item", type="message", role="user", content=[
                       dict(type="input_image", image_url="private")]),
                   line("turn_context", turn_id="second"),
                   assistant("progress", "commentary"), assistant("private", "analysis"),
                   line("response_item", type="custom_tool_call", name="exec", input="private"),
                   usage("b"), line("response_item", type="custom_tool_call_output", output="private"),
                   assistant("private", "final_answer"), usage("compressed"),
                   line("event_msg", type="token_count"), line("compacted", compaction_response_id="compressed",
                        replacement_history=[message("user", "private")]),
                   user("follow-up"), assistant("  result\n", "final_answer"), usage("c"),
                   line("event_msg", type="task_complete"),
                   line("event_msg", type="task_started", turn_id="third"), user("private"), usage("d"))
        events = self.turn_events()
        with patch.object(codex_detail, "_lines", wraps=codex_detail._lines) as scans:
            result = codex_detail.read_turn(events[1:4])
            self.assertEqual(scans.call_count, 1)
        self.assertEqual(result, dict(inputs=["  actual question\n", "follow-up"], answer="  result\n",
                                      progress=["progress"], partial=False))
        self.assertIsNone(codex_detail.read_turn(events))
        self.assertIsNone(codex_detail.read_turn([dict(events[1], id="absent")]))

    def test_turn_protects_against_wrong_session_wrong_turn_and_missing_calls(self):
        self.write(line("event_msg", type="task_started", turn_id="turn"), user("selected"),
                   line("response_item", type="message", role="assistant", phase="commentary",
                        content="checking"), usage("one"))
        event, = self.turn_events()
        self.assertIsNone(codex_detail.read_turn([dict(event, turn_id="other")]))
        self.assertIsNone(codex_detail.read_turn([dict(event, session_id="../chat")]))
        self.assertIsNone(codex_detail.read_turn([dict(event, session_id=None)]))
        result = codex_detail.read_turn([event, dict(event, id="absent")])
        self.assertEqual(result, dict(inputs=["selected"], answer=None, progress=["checking"], partial=True))

    def test_turn_legacy_fallback_disambiguates_two_user_boundaries_and_deduplicates_text(self):
        self.write(user("private"), answer("private"), usage("first"),
                   user("prompt"), line("event_msg", type="user_message", message="prompt"),
                   line("response_item", type="function_call", name="exec", arguments="private"),
                   usage("second"), line("event_msg", type="agent_message", message="result"),
                   answer("result"), usage("third"))
        part = codex_detail.read_turn(self.turn_events()[1:])
        self.assertEqual(part, dict(inputs=["prompt"], answer="result", progress=[], partial=True))

    def test_legacy_task_protects_boundaries_and_omits_injected_messages(self):
        self.write(line("event_msg", type="task_started"), user("<turn_aborted>private"),
                   user("<skill>private"), user("<codex_apps_context>private"), user("one"),
                   line("response_item", type="function_call", name="exec"), usage("a"), user("two"),
                   answer("answer"), usage("b"), line("event_msg", type="task_complete"),
                   line("event_msg", type="task_started"), user("private"), usage("c"))
        first, second, other = self.turn_events()
        self.assertEqual(first["turn_id"], second["turn_id"])
        self.assertNotEqual(first["turn_id"], other["turn_id"])
        self.assertEqual(codex_detail.read_turn([first, second]),
                         dict(inputs=["one", "two"], answer="answer", progress=[], partial=True))
        self.write(line("event_msg", type="task_started", turn_id="t"), user("private"),
                   answer("private"), b"corrupt\n", usage("a", turn_id="t"))
        self.assertEqual(codex_detail.read_turn(self.turn_events()),
                         dict(inputs=[], answer=None, progress=[], partial=True))

    def test_turn_in_segments_hides_private_context_and_reassembles_exact_calls(self):
        self.write(line("event_msg", type="task_started", turn_id="turn"), user("question"),
                   line("response_item", type="message", role="assistant", phase="commentary",
                        content="checking"), usage("one"))
        first, = self.turn_events()
        self.path.rename(self.path.with_name("rollout-chat_1.jsonl"))
        self.write(line("turn_context", turn_id="turn"), answer("current"), usage("two"))
        second, = self.turn_events()
        self.assertEqual(codex_detail.read_turn([first, second]),
                         dict(inputs=["question"], answer="current", progress=["checking"], partial=False))

    def test_responses_in_one_turn_have_distinct_inputs_and_exact_original_text(self):
        raw = "  你好，\n\n`<b>`  \n"
        self.write(line("event_msg", type="task_started", model_context_window=237500),
                   user("question"), answer(raw),
                   line("response_item", type="custom_tool_call", name="exec", input="private", call_id="tool"),
                   usage("one"), line("response_item", type="custom_tool_call_output", call_id="tool", output="private"),
                   line("event_msg", type="token_count", info=dict(last_token_usage=dict(input_tokens=200))),
                   line("response_item", type="reasoning", summary="private", encrypted_content="private"),
                   line("response_item", type="function_call", name="next", arguments="private"),
                   usage("two"), answer("future"), usage("three"))
        first = self.read("one")
        self.assertEqual(first["answer"], raw)
        self.assertEqual(first["tools"], ["exec"])
        self.assertEqual(first["context_window"], 237500)
        self.assertEqual([item["text"] for item in first["context"]], ["question"])
        self.assertTrue(first["context"][0]["current"])
        second = self.read("two")
        self.assertIsNone(second["answer"])
        self.assertEqual(second["tools"], ["next"])
        self.assertEqual([item["kind"] for item in second["context"]], ["user", "assistant", "tool_call", "tool_result"])
        self.assertEqual([item["kind"] for item in second["context"] if item.get("current")], ["tool_result"])
        self.assertEqual(second["context"][-1]["name"], "exec")
        self.assertNotIn("private", json.dumps(second))
        self.assertNotIn("future", json.dumps(second))
        self.assertIsNone(self.read("unknown"))

    def test_instructions_attachments_and_summaries_are_counted_without_raw_text(self):
        self.path.write_bytes(line("session_meta", id="chat", base_instructions=dict(text="secret")) +
                              line("response_item", **message("developer", "secret", "model.base_instructions")) +
                              line("response_item", **message("user", "secret", "agents_md.instructions")) +
                              line("response_item", **message("developer", "secret", "skills.instructions")) +
                              user("# AGENTS.md instructions\nsecret") + user("<environment_context>secret") +
                              line("response_item", type="additional_tools", tools=[{"name": "secret"}]) +
                              line("response_item", type="message", role="user",
                                   content=[dict(type="input_image", image_url="secret")]) +
                              user("q" * 7000) + answer("a" * 7000) + usage("one"))
        result = self.read("one")
        self.assertNotIn("secret", json.dumps(result))
        self.assertEqual([item["kind"] for item in result["context"]],
                         ["instructions", "instructions", "skill", "instructions", "instructions",
                          "tool_definition", "file", "user"])
        self.assertEqual(result["context"][-1]["chars"], 7000)
        self.assertEqual(len(result["context"][-1]["text"]), 4096)
        self.assertEqual(result["answer"], "a" * 7000)

    def test_compaction_is_not_an_answer_and_replaces_old_context(self):
        self.write(user("old"), answer("private summary"), usage("compact"),
                   line("event_msg", type="token_count", info=dict(model_context_window=90000)),
                   line("compacted", compaction_response_id="compact", message="private summary",
                        replacement_history=[message("user", "private summary", "compaction.summary")]),
                   user("new question"), answer("new answer"), usage("next"))
        result = self.read("compact")
        self.assertEqual(result["type"], "compaction")
        self.assertIsNone(result["answer"])
        self.assertEqual(result["context_window"], 90000)
        self.assertEqual([item["text"] for item in result["context"]], ["old"])
        following = self.read("next")
        self.assertNotIn("private", json.dumps(following))
        self.assertEqual([item["kind"] for item in following["context"]], ["summary", "user"])
        self.assertEqual(following["answer"], "new answer")

    def test_legacy_duplicate_counts_and_missing_response_ids_follow_collector(self):
        def count(n):
            return line("event_msg", type="token_count", info=dict(
                total_token_usage=dict(input_tokens=n), last_token_usage=dict(input_tokens=1)))
        self.write(line("turn_context", turn_id="turn"), user("first"), answer("a"), count(1),
                   user("second"), count(1), line("event_msg", type="agent_message", message="b"), count(2),
                   user("third"), answer("c"), usage(None))
        state, events = {}, []
        for record in self.path.read_bytes().splitlines():
            codex._record(record, state, events.append, {})
        self.assertEqual([codex_detail.read_call(e)["answer"] for e in events], ["a", "b", "c"])
        self.assertEqual([item["text"] for item in codex_detail.read_call(events[-1])["context"]],
                         ["first", "a", "second", "b", "third"])

    def test_early_tool_result_belongs_only_to_next_input(self):
        self.write(user("prompt"),
                   line("response_item", type="function_call", name="exec", arguments="private", call_id="a"),
                   line("response_item", type="function_call_output", call_id="a", output="private"),
                   usage("first"), answer("answer"), usage("second"))
        self.assertEqual([item["kind"] for item in self.read("first")["context"]], ["user"])
        self.assertEqual([item["kind"] for item in self.read("second")["context"] if item.get("current")],
                         ["tool_result"])

    def test_on_demand_context_matches_order_and_excludes_hidden_content(self):
        prompt = "你好" * 4096
        self.path.write_bytes(line("session_meta", id="chat", base_instructions={"text": "base"}) +
                              line("response_item", **message("developer", "rules")) +
                              line("response_item", **message("user", "skill text", "skills.instructions")) +
                              line("response_item", type="additional_tools", tools=[{"name": "test"}]) +
                              user(prompt) + answer("reply") +
                              line("response_item", type="function_call", name="exec", arguments="run", call_id="a") +
                              usage("one") + line("response_item", type="function_call_output", call_id="a",
                                                  output=[{"type": "input_text", "text": "result"},
                                                          {"type": "input_image", "image_url": "hidden"}]) +
                              line("response_item", type="reasoning", encrypted_content="hidden") +
                              line("response_item", **message("assistant", "hidden"), phase="analysis") +
                              line("response_item", type="message", role="user",
                                   content=[{"type": "input_image", "image_url": "hidden"}]) +
                              answer("now") + usage("two"))
        detail = self.read("two")
        self.assertNotIn("skill text", str(detail))
        self.assertNotIn("hidden", str(detail))
        expected = ["base", "rules", "skill text", '[{"name": "test"}]', prompt, "reply", "run", "result"]
        for i, text in enumerate(expected):
            with self.subTest(i=i):
                self.assertEqual(self.part("two", "context", i),
                                 dict(text=text, kind=detail["context"][i]["kind"], truncated=False))
        for idx in (-1, True, len(expected), len(expected)+1):
            self.assertIsNone(self.part("two", "context", idx))
        self.assertIsNone(self.part("one", "context", 5))
        self.assertIsNone(self.part("other", "context", 0))
        self.assertIsNone(self.part("two", "unverified"))

    def test_tool_parts_match_ids_on_either_side_of_usage(self):
        self.write(user("q"), answer("working"),
                   line("response_item", type="function_call", name="exec", arguments="a", call_id="id-a"),
                   line("response_item", type="custom_tool_call", name="exec", input="b", call_id="id-b"),
                   line("response_item", type="custom_tool_call_output", call_id="id-b", output="early"),
                   usage("selected"), line("event_msg", type="token_count"),
                   line("response_item", type="function_call_output", call_id="id-unknown", output="wrong"),
                   line("response_item", type="function_call_output", call_id="id-a", output="late"),
                   answer("finished"), usage("next"))
        self.assertEqual(self.read("selected")["tools"], ["exec", "exec"])
        for part, expected in [("arguments", ["a", "b"]), ("result", ["late", "early"])]:
            for i, text in enumerate(expected):
                self.assertEqual(self.part("selected", part, i), dict(text=text, truncated=False))
            self.assertIsNone(self.part("selected", part, 2))
            self.assertIsNone(self.part("next", part, 0))

    def test_tool_results_never_cross_a_boundary_or_guess_by_position(self):
        tool = line("response_item", type="function_call", name="exec", call_id="a", arguments="input")
        result = line("response_item", type="function_call_output", call_id="a", output="wrong")
        for barrier in (line("event_msg", type="task_complete"), line("event_msg", type="task_started"),
                        line("event_msg", type="thread_rolled_back"), line("turn_context", turn_id="next"),
                        b"bad\n", user("new"), answer("new"), usage("next"), tool):
            with self.subTest(barrier=barrier):
                self.write(tool, usage("selected"), barrier, result)
                self.assertIsNone(self.part("selected", "result"))
        self.write(line("response_item", type="function_call", name="exec", arguments="arg"),
                   usage("selected"), result)
        self.assertIsNone(self.part("selected", "result"))
        self.assertEqual(self.part("selected", "arguments")["text"], "arg")
        self.write(tool, tool, usage("selected"), result)
        self.assertIsNone(self.part("selected", "result"))
        self.assertIsNone(self.part("selected", "result", 1))

    def test_empty_recorded_result_is_distinct_from_a_missing_or_image_only_result(self):
        for data, expected in [({"output": ""}, ""), ({}, None),
                               ({"output": [{"type": "input_image", "image_url": "hidden"}]}, None)]:
            with self.subTest(data=data):
                self.write(line("response_item", type="function_call", name="exec", call_id="a"),
                           usage("selected"),
                           line("response_item", type="function_call_output", call_id="a", **data),
                           answer("done"), usage("next"))
                self.assertIsNone(self.part("selected", "arguments"))
                for result in (self.part("selected", "result"), self.part("next", "context", 1)):
                    if expected is None:
                        self.assertIsNone(result)
                    else:
                        self.assertEqual(result["text"], expected)

    def test_context_part_uses_replacement_history_after_compaction(self):
        self.write(user("old"), usage("first"),
                   line("compacted", message="summary", replacement_history=[message("user", "summary")]),
                   user("fresh"), answer("reply"), usage("selected"))
        self.assertEqual(self.part("selected", "context", 0),
                         dict(kind="summary", text="summary", truncated=False))
        self.assertEqual(self.part("selected", "context", 1)["text"], "fresh")
        self.assertIsNone(self.part("selected", "context", 2))

    def test_mixed_legacy_history_matches_hash_even_when_timestamps_are_identical(self):
        day = datetime.fromtimestamp(1234567890)
        yesterday = self.root / "sessions" / (day - timedelta(days=1)).strftime("%Y/%m/%d")
        today = self.root / "sessions" / day.strftime("%Y/%m/%d")
        yesterday.mkdir(parents=True)
        today.mkdir(parents=True)
        header = line("session_meta", id="fork", forked_from_id="parent")
        first = line("event_msg", type="token_count", info=dict(
            last_token_usage=dict(input_tokens=1), total_token_usage=dict(input_tokens=1)))
        second = line("event_msg", type="token_count", info=dict(
            last_token_usage=dict(input_tokens=2), total_token_usage=dict(input_tokens=3)))
        other = header + answer("same timestamp") + first
        original = other + user("second") + answer("selected") + second
        (today / "rollout-other.jsonl").write_bytes(other)
        prior = yesterday / "rollout-fork.jsonl"
        prior.write_bytes(original)
        state, events = {}, []
        for record in original.splitlines():
            codex._record(record, state, events.append, {})
        target = events[-1]
        self.assertIsNone(target["session_id"])
        result = codex_detail.read_call(target)
        self.assertEqual(result["answer"], "selected")
        self.assertTrue(result["note"])
        self.assertEqual(result["context"][-1]["text"], "second")
        archived = self.root / "archived_sessions"
        archived.mkdir()
        prior.rename(archived / prior.name)
        self.assertEqual(codex_detail.read_call(target)["answer"], "selected")
        with patch.object(codex_detail, "_LEGACY_BYTES", 1):
            self.assertIsNone(codex_detail.read_call(target))
        self.assertIsNone(codex_detail.read_call(dict(target, id="legacy-" + "0" * 64)))

    def test_fork_turn_text_requires_matching_call_hashes_and_turn(self):
        turn = "4f13c5ab-c13b-42ae-a99b-a5cf8e956224"
        def count(n):
            return line("event_msg", type="token_count", info=dict(
                last_token_usage=dict(input_tokens=n), total_token_usage=dict(input_tokens=n)))

        archive = self.root / "archived_sessions"
        archive.mkdir()
        self.path = archive / "rollout-fork.jsonl"
        self.path.write_bytes(line("session_meta", id="fork", forked_from_id="parent") +
                              line("turn_context", turn_id="previous") + user("outside") + count(1) +
                              line("turn_context", turn_id=turn) + user("question") +
                              line("response_item", type="function_call", name="check") + count(2) +
                              answer("reply") + count(3))
        _, first, last = self.turn_events()
        self.assertIsNone(first["session_id"])
        self.assertEqual(codex_detail.read_turn([first, last]),
                         dict(inputs=["question"], answer="reply", progress=[], partial=True))
        self.assertIsNone(codex_detail.read_turn([dict(first, turn_id="other")]))
        self.assertIsNone(codex_detail.read_turn([dict(last, id="legacy-" + "0" * 64)]))

    def test_untrusted_boundaries_and_turn_changes_never_replay_an_answer(self):
        for barrier in (line("event_msg", type="thread_rolled_back", num_turns=1),
                        line("event_msg", type="turn_aborted"), line("turn_context", turn_id="new"),
                        b"corrupt\n", answer("x" * 2000)):
            with self.subTest(barrier=barrier[:45]), patch.object(codex_detail, "_MAX_LINE", 1000):
                self.write(user("removed"), answer("stale"), barrier, usage("selected"))
                result = self.read("selected")
                self.assertIsNone(result["answer"])
                self.assertFalse(result["truncated"])
        self.write(user("removed"), answer("stale"), usage("old"),
                   line("event_msg", type="thread_rolled_back", num_turns=1),
                   user("kept"), answer("current"), usage("selected"))
        result = self.read("selected")
        self.assertEqual(result["answer"], "current")
        self.assertEqual([item["text"] for item in result["context"]], ["kept"])
        self.assertTrue(result["note"])

    def test_archive_and_replayed_segment_stop_at_exact_parent_offset(self):
        original = line("session_meta", id="chat") + user("parent") + answer("old answer") + usage("old")
        archive = self.root / "archived_sessions" / "rollout-chat.jsonl.zst"
        archive.parent.mkdir()
        data = original + user("excluded") + answer("excluded") + usage("excluded")
        try:
            from compression import zstd
        except ImportError:
            if not shutil.which("zstd"):
                self.skipTest("zstd unavailable")
            packed = subprocess.check_output(["zstd", "-qc"], input=data)
        else:
            packed = zstd.compress(data)
        archive.write_bytes(packed)
        child = self.path.with_name("rollout-chat_resume.jsonl")
        child.write_bytes(line("session_meta", id="chat", history_base=dict(
            thread_id="chat", end_byte_offset=len(original))) + user("new") + answer("selected") + usage("one"))
        result = self.read("one")
        self.assertEqual([item["text"] for item in result["context"]], ["parent", "old answer", "new"])
        self.assertEqual([self.part("one", "context", i)["text"] for i in range(3)],
                         ["parent", "old answer", "new"])
        self.assertIsNone(self.part("one", "context", 3))
        self.assertEqual(self.read("old")["answer"], "old answer")
        archive.unlink()
        result = self.read("one")
        self.assertTrue(result["note"])
        self.assertFalse(result["truncated"])
        self.assertEqual(result["answer"], "selected")

    def test_rejects_wrong_session_and_out_of_tree_symlinks(self):
        self.write(answer("wrong"), usage("a", thread_id="another"))
        self.assertIsNone(self.read("a"))
        self.assertIsNone(codex_detail.read_call(dict(session_id="../another", id="a")))
        self.write(answer("private"), usage("a"))
        elsewhere = self.root / "elsewhere"
        self.path.rename(elsewhere)
        self.path.symlink_to(elsewhere)
        self.assertIsNone(self.read("a"))
