import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from collectors import antigravity as ag
from collectors.antigravity_detail import read_call, read_part, read_turn


def step(index, content="", kind="PLANNER_RESPONSE", source="MODEL", **extra):
    return dict({"type": kind, "source": source, "status": "DONE", "step_index": index,
                 "created_at": f"2026-12-09T05:09:{index:02}.123456789Z", "content": content}, **extra)


def event(row):
    return ag._record(row, "run")


class CallDetailTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        roots = patch.object(ag, "_roots", return_value=[self.root])
        roots.start()
        self.addCleanup(roots.stop)
        logs = self.root / "brain/run/.system_generated/logs"
        logs.mkdir(parents=True)
        self.full = logs / "transcript_full.jsonl"
        self.short = logs / "transcript.jsonl"

    @staticmethod
    def write(path, *rows):
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    @staticmethod
    def calls(*rows):
        cursor = {}
        events = []
        for row in rows:
            record = event(row)
            ag._advance_turn(row, cursor, record)
            if record:
                events.append(record)
        return events

    def test_turn_has_only_its_exact_prompt_progress_and_final_answer(self):
        request = step(0, "<USER_REQUEST>\n 我的提问 \n</USER_REQUEST>\n"
                       "<ADDITIONAL_METADATA>private</ADDITIONAL_METADATA>", "USER_INPUT", "USER_EXPLICIT")
        rows = [request, step(1, "private system", "SYSTEM_MESSAGE", "SYSTEM"),
                step(2, "progress", thinking="private", tool_calls=[{"name": "private"}]),
                step(3, "private result", "GENERIC"), step(4, "status"),
                step(5, "private summary", "CHECKPOINT", "SYSTEM", output_tokens=10),
                step(6, "  answer\n")]
        self.write(self.full, *rows, step(7, "private", "USER_INPUT", "USER_EXPLICIT"), step(8, "private"))
        detail = read_turn(self.calls(*rows))
        self.assertEqual(detail["inputs"], [" 我的提问 "])
        self.assertEqual(detail["progress"], ["progress", "status"])
        self.assertEqual(detail["answer"], "  answer\n")
        self.assertFalse(detail["partial"])
        self.assertNotIn("private", str(detail))
        ongoing = read_turn(self.calls(*rows[:3]))
        self.assertEqual(ongoing["progress"], ["progress"])
        self.assertIsNone(ongoing["answer"])

    def test_turn_uses_step_and_timestamp_and_never_borrows_other_replies(self):
        request = step(0, "first", "USER_INPUT", "USER_EXPLICIT")
        replacement = step(0, "second", "USER_INPUT", "USER_EXPLICIT", created_at="2026-12-09T05:11:00Z")
        first = step(1, "original")
        second = step(1, "new", created_at="2026-12-09T05:11:01Z")
        self.write(self.full, request, first, replacement, second)
        older, newer = self.calls(request, first, replacement, second)
        self.assertEqual(read_turn([older])["answer"], "original")
        self.assertEqual(read_turn([newer])["inputs"], ["second"])
        self.assertIsNone(read_turn([older, newer]))
        self.assertIsNone(read_turn([dict(older, turn_id=newer["turn_id"])]))
        self.assertIsNone(read_turn([dict(newer, session_id="other")]))
        self.assertIsNone(read_turn([]))
        self.write(self.full, replacement, second)
        self.assertIsNone(read_turn([older]))

    def test_sdk_tasks_group_tools_until_final_text_without_surfacing_system_input(self):
        rows = [step(0, "private", "SYSTEM_MESSAGE", "SYSTEM_SDK"), step(1, "private", "SYSTEM_MESSAGE", "SYSTEM"),
                step(2, tool_calls=[{"name": "private"}]), step(3, "private", "GENERIC"), step(4, "A"),
                step(5, "private", "SYSTEM_MESSAGE", "SYSTEM"), step(6, "B")]
        self.write(self.full, *rows)
        calls = self.calls(*rows)
        self.assertEqual(calls[0]["turn_id"], calls[1]["turn_id"])
        self.assertNotEqual(calls[1]["turn_id"], calls[2]["turn_id"])
        detail = read_turn(calls[:2])
        self.assertTrue(detail["system"])
        self.assertEqual((detail["inputs"], detail["answer"]), ([], "A"))
        self.assertNotIn("private", str(detail))

    def test_turn_prefers_full_copy_and_reports_truncation_and_missing_calls(self):
        request = step(0, "original" * 1024, "USER_INPUT", "USER_EXPLICIT")
        first, second = step(1, "first"), step(2, "complete")
        self.write(self.short, request, first, dict(second, content="excerpt", truncated_fields=["content"]))
        calls = self.calls(request, first, second)
        self.assertTrue(read_turn(calls)["partial"])
        self.write(self.full, request, first, second)
        detail = read_turn(calls)
        self.assertFalse(detail["partial"])
        self.assertEqual(detail["inputs"], [request["content"]])
        self.assertEqual(detail["answer"], "complete")
        self.write(self.full, request, first)
        self.assertEqual(read_turn(calls)["answer"], "excerpt")
        self.short.unlink()
        detail = read_turn(calls)
        self.assertTrue(detail["partial"])
        self.assertIsNone(detail["answer"])
        self.assertEqual(detail["progress"], ["first"])

    def test_exact_call_and_visible_fields_only(self):
        request = step(0, "<USER_REQUEST>\n提问\n</USER_REQUEST>\n"
                       "<ADDITIONAL_METADATA>private path</ADDITIONAL_METADATA>", "USER_INPUT", "USER_EXPLICIT")
        system = step(1, "private instructions", "SYSTEM_MESSAGE", "SYSTEM_SDK")
        call = step(2, thinking="private reasoning", tool_calls=[
            {"name": "read_file", "args": {"Path": "private/SKILL.md"}}])
        result = step(3, "private tool output", "GENERIC")
        answer = step(4, "  这一条\n<code>\n", thinking="private reasoning")
        self.write(self.full, request, system, call, result, answer, step(5, "private later answer"))
        tool_detail = read_call(event(call))
        self.assertIsNone(tool_detail["answer"])
        self.assertEqual(tool_detail["tools"], ["read_file"])
        self.assertTrue(all(item["current"] for item in tool_detail["context"]))
        self.assertNotIn("private", str(tool_detail))
        detail = read_call(event(answer))
        self.assertEqual(detail["answer"], answer["content"])
        self.assertEqual(detail["tools"], [])
        self.assertNotIn("private", str(detail))
        items = detail["context"]
        self.assertEqual([i["kind"] for i in items], ["user", "other", "instructions", "tool_call", "skill"])
        self.assertEqual(items[0]["text"], "提问")
        self.assertEqual(items[-1]["chars"], len(result["content"]))
        self.assertEqual([i["kind"] for i in items if i.get("current")], ["skill"])

    def test_rewound_branch_and_checkpoint(self):
        original = step(2, "superseded")
        question = step(1, "revised", "USER_INPUT", "USER_EXPLICIT")
        answer = step(2, "new", created_at="2026-12-09T05:09:02.123456790Z")
        summary = step(3, "private summary", "CHECKPOINT", "SYSTEM", output_tokens=10)
        next_call = step(4, "last")
        self.write(self.full, step(0, "before"), step(1, "old", "USER_INPUT", "USER_EXPLICIT"),
                   original, question, answer, summary, next_call)
        self.assertEqual(read_call(event(original))["answer"], "superseded")
        detail = read_call(event(answer))
        self.assertEqual(detail["answer"], "new")
        self.assertEqual([i["text"] for i in detail["context"]], ["before", "revised"])
        compressed = read_call(event(summary))
        self.assertEqual(compressed["type"], "compaction")
        self.assertIsNone(compressed["answer"])
        self.assertNotIn("private", str(compressed))
        after = read_call(event(next_call))
        self.assertEqual([i["kind"] for i in after["context"]], ["summary"])
        self.assertNotIn("private", str(after))
        self.assertIsNone(read_call(event(step(2, created_at="2026-12-09T05:09:02.123456791Z"))))

    def test_only_unambiguous_results_are_attributed(self):
        read = {"name": "read_file", "args": {"Path": "private/file.txt"}}
        search = {"name": "search"}
        answer = step(7, "answer")
        self.write(self.full, step(0, tool_calls=[read]), step(1, "private", "GENERIC"),
                   step(2, tool_calls=[search]), step(3, "private", "GENERIC"),
                   step(4, tool_calls=[read, search]), step(5, "private", "GENERIC"),
                   step(6, "private", "GENERIC"), answer)
        detail = read_call(event(answer))
        self.assertNotIn("private", str(detail))
        result_names = [(i["kind"], i.get("name")) for i in detail["context"] if i["kind"] != "tool_call"]
        self.assertEqual(result_names, [("file", "read_file"), ("tool_result", "search"),
                                        ("tool_result", None), ("tool_result", None)])

    def test_full_log_preferred_and_short_log_fallback(self):
        answer = step(2, "complete answer")
        partial = step(2, "partial", truncated_fields=["content"])
        self.write(self.full, step(0, "长" * 10000), step(1, "question", "USER_INPUT", "USER_EXPLICIT"), answer)
        self.write(self.short, partial)
        detail = read_call(event(partial))
        self.assertEqual(detail["answer"], "complete answer")
        self.assertFalse(detail["truncated"])
        self.assertEqual(detail["context"][0]["chars"], 10000)
        self.assertEqual(len(detail["context"][0]["text"]), 4096)
        self.write(self.full, step(0, "unrelated"))
        self.assertTrue(read_call(event(partial))["truncated"])

    def test_bad_lines_and_non_model_content_never_become_answers(self):
        row = step(3, "not an answer", "GENERIC", output_tokens=5)
        self.write(self.short, step(0, "earlier"), step(1, "x" * 500))
        with self.short.open("a") as stream:
            stream.write("{invalid\n" + json.dumps(row) + "\n")
        with patch.object(ag, "MAX_LINE", 320):
            detail = read_call(event(row))
        self.assertIsNone(detail["answer"])
        self.assertEqual(detail["context"], [])
        self.assertIn("缺失", detail["note"])

    def test_wrong_session_and_symlinks_rejected(self):
        answer = step(0, "secret")
        target = self.root / "other.jsonl"
        self.write(target, answer)
        self.full.symlink_to(target)
        self.assertIsNone(read_call(event(answer)))
        self.write(self.short, answer)
        self.assertIsNone(read_call({**event(answer), "session_id": "other"}))
        self.assertIsNone(read_call(ag._record(answer, "../run")))

    def test_part_matches_reconstructed_context_and_keeps_raw_fields_on_demand(self):
        request = step(0, "<USER_REQUEST>问题</USER_REQUEST><ADDITIONAL_METADATA>路径",
                       "USER_INPUT", "USER_EXPLICIT")
        call = step(2, "文字" * 3200, tool_calls=[{"name": "read_file", "args": {"Path": "项目/SKILL.md"}}],
                    thinking="secret", truncated_fields=["tool_calls"])
        output = step(3, "原始返回\n", "GENERIC", truncated_fields=["content"])
        answer = step(4, "answer")
        self.write(self.full, request, step(1, "项目规则", "SYSTEM_MESSAGE", "SYSTEM"),
                   call, output, answer, step(5, "future"))
        detail = read_call(event(answer))
        self.assertNotIn("项目规则", str(detail))
        self.assertNotIn("原始返回", str(detail))
        values = [read_part(event(answer), "context", i) for i in range(len(detail["context"]))]
        self.assertEqual([v["kind"] for v in values], [x["kind"] for x in detail["context"]])
        self.assertEqual([v["text"] for v in values],
                         ["问题", "<ADDITIONAL_METADATA>路径", "项目规则", call["content"],
                          '{"Path":"项目/SKILL.md"}', "原始返回\n"])
        self.assertEqual([v["truncated"] for v in values], [False] * 4 + [True, True])
        self.assertEqual([bool(i.get("truncated")) for i in detail["context"]], [False] * 4 + [True, True])
        self.assertEqual(read_part(event(call), "arguments", 0),
                         dict(text=values[4]["text"], truncated=True))
        self.assertEqual(read_part(event(call), "result", 0), dict(text=output["content"], truncated=True))
        for part, idx in [("context", 6), ("context", -1), ("arguments", True), ("result", 1),
                          ("thinking", 0)]:
            self.assertIsNone(read_part(event(answer), part, idx))

    def test_part_rewind_checkpoint_and_exact_log_identity(self):
        old = step(1, "old")
        revised = step(1, "new", created_at="2026-12-09T05:10:01Z")
        answer = step(2, "answer")
        self.write(self.full, step(0, "old prompt"), old, step(0, "new prompt"), revised,
                   step(2, "summary", "CHECKPOINT", "SYSTEM"), step(3, "next"))
        self.write(self.short, step(0, "stale"), revised, answer)
        self.assertEqual(read_part(event(old), "context", 0)["text"], "old prompt")
        self.assertEqual(read_part(event(revised), "context", 0)["text"], "new prompt")
        self.assertEqual(read_part(event(answer), "context", 0)["text"], "stale")
        self.assertEqual(read_part(event(step(3)), "context", 0)["text"], "summary")
        self.assertIsNone(read_part(event(step(3)), "context", 1))
        self.assertIsNone(read_part(dict(event(revised), session_id="../other"), "context", 0))
        self.assertIsNone(read_part(event(step(4)), "context", 0))

    def test_part_never_guesses_parallel_results_or_crosses_a_call_boundary(self):
        first = {"name": "first", "args": {"value": 1}}
        second = {"name": "second", "args": {"value": 2}}
        parallel = step(0, tool_calls=[first, second])
        self.write(self.full, parallel, step(1, "a", "GENERIC"), step(2, "b", "GENERIC"))
        self.assertEqual(read_part(event(parallel), "arguments", 1)["text"], '{"value":2}')
        for i in range(2):
            self.assertIsNone(read_part(event(parallel), "result", i))
        explicit = step(0, tool_calls=[dict(first, id="left"), dict(second, id="right")])
        self.write(self.full, explicit, step(1, "b", "GENERIC", tool_call_id="right"),
                   step(2, "a", "GENERIC", tool_call_id="left"))
        self.assertEqual(read_part(event(explicit), "result", 0)["text"], "a")
        self.assertEqual(read_part(event(explicit), "result", 1)["text"], "b")
        call = step(0, tool_calls=[dict(first, id="left")])
        for other in (step(1, "wrong", "GENERIC", tool_call_id="right"), step(2, "gap", "GENERIC"),
                      step(1, "next"), step(1, "pending", "GENERIC", status="RUNNING")):
            self.write(self.full, call, other, step(2, "wrong", "GENERIC", tool_call_id="left"))
            self.assertIsNone(read_part(event(call), "result", 0))
        singleton = step(0, tool_calls=[first])
        self.write(self.full, singleton, step(1, "a", "GENERIC"), step(2, "b", "GENERIC"))
        self.assertIsNone(read_part(event(singleton), "result", 0))

    def test_part_reports_source_truncation_and_omits_unreadable_content(self):
        answer = step(4, "answer")
        self.write(self.short, step(0, "user preview", "USER_INPUT", "USER_EXPLICIT",
                                    truncated_fields=["content"]),
                   step(1, "assistant preview", truncated_fields=["content"]),
                   step(2, "private", "THINKING"), step(3, "private", "REASONING"), answer)
        detail = read_call(event(answer))
        self.assertEqual([item["truncated"] for item in detail["context"]], [True, True])
        self.assertTrue(read_part(event(answer), "context", 1)["truncated"])
        self.assertIsNone(read_part(event(answer), "context", 2))


if __name__ == "__main__":
    unittest.main()
