"""Read one Codex response and its preceding rollout history on demand."""
import json
import re
import time
from collections import deque
from contextlib import closing
from datetime import datetime, timedelta

from collectors import codex


_MAX_LINE = 16 * 1024 * 1024
_PREVIEW = 4096
_LEGACY_HISTORY = 12 * 1024 * 1024
_LEGACY_BYTES = 512 * 1024 * 1024


def _paths(session, ts):
    # A resumed thread may have multiple files: <session>_<segment>.jsonl[.zst].
    # Only match filenames, never interpret IDs or history pointers as paths.
    root = codex._codex_home().resolve()
    when = datetime.fromtimestamp(ts) if ts else None
    directories = [root / "sessions", root / "archived_sessions"]
    if session:
        pattern = re.compile(r"rollout-(?:.*-)?" + re.escape(session) + r"(?:_([\w-]+))?\.jsonl(?:\.zst)?$")
    else:
        # Old copied history has no reliable session ID. Try the event date,
        # the previous date (overnight chats), and archived files only.
        if not when:
            return [], {}
        directories = [directories[0] / (when - timedelta(days=n)).strftime("%Y/%m/%d")
                       for n in (0, 1)] + directories[1:]
        pattern = re.compile(r"rollout-.*\.jsonl(?:\.zst)?$")
    found = {}
    for directory in directories:
        for path in directory.rglob("rollout-*.jsonl*"):
            match = pattern.fullmatch(path.name)
            if match and path.is_file() and path.resolve() == path:
                found[path] = (match[1] or session) if session else None
    # Try the segment active at the event time first. The response ID, not the
    # date, ultimately identifies the call (a session can span months).
    stamp = when.strftime("rollout-%Y-%m-%dT%H-%M-%S") if when else ""
    ordered = sorted(found, key=lambda p: (p.name[:27] <= stamp, p.name), reverse=True)
    return ordered if session else ordered[:32], found


def _lines(stream, limit, budget):
    offset = 0
    while limit is None or offset < limit:
        line = stream.readline(_MAX_LINE)
        if not line:
            if limit is not None:
                yield b""
            break
        offset += len(line)
        if limit is not None and offset > limit:
            yield b""
            break
        if budget is not None:
            budget["bytes"] -= len(line)
            if budget["bytes"] < 0 or time.monotonic() > budget["deadline"]:
                break
        if len(line) == _MAX_LINE and not line.endswith(b"\n"):
            while line and not line.endswith(b"\n"):
                line = stream.readline(codex._LINE_CHUNK)
                offset += len(line)
                if budget is not None:
                    budget["bytes"] -= len(line)
                    if budget["bytes"] < 0 or time.monotonic() > budget["deadline"]:
                        return
            yield b""
            continue
        yield line


def _records(stream, limit, target, budget):
    # For large historical forks use the collector's fast marker filter to
    # locate an exact hash first. Decode only a bounded prefix near that call.
    state = {}
    pending = deque() if budget is not None else None
    size = 0
    omitted = False
    for line in _lines(stream, limit, budget):
        events = []
        if target is not None and len(line) <= codex._LINE_CHUNK:
            codex._record(line, state, events.append, {})
        event = events[0] if events else None
        if pending is None:
            yield line, event
            continue
        pending.append((line, event))
        size += len(line)
        while (size > _LEGACY_HISTORY or len(pending) > 12000) and len(pending) > 1:
            size -= len(pending.popleft()[0])
            omitted = True
        if event and event["id"] == target["id"] and event["session_id"] is None:
            if omitted:
                yield b"", None
            yield from pending
            pending = None


def _rows(stream, limit, target, budget, *, turn_only=False):
    for line, event in _records(stream, limit, target, budget):
        if (turn_only and event is None and line.startswith(b"{") and line.endswith((b"}\n", b"}"))
                and not codex._MARKERS.search(line, 0, 800)):
            # Tool results dominate many long sessions. Their bodies are never
            # needed to reconstruct a turn's visible input and output.
            continue
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError, RecursionError):
            yield None, {}, None
            continue
        if isinstance(row, dict) and isinstance(row.get("payload"), dict):
            yield row.get("type"), row["payload"], event
        else:
            yield None, {}, None


def _tool_text(item, tool):
    value = item.get("arguments", item.get("input", item.get("action"))) if tool else item.get("output")
    if isinstance(value, list) and not tool:
        parts = [part["text"] for part in value if isinstance(part, dict) and
                 part.get("type") in (None, "input_text", "output_text", "text") and
                 isinstance(part.get("text"), str)]
        return "".join(parts) if parts else None
    if value is None:
        return None
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _kind(role, tag, text):
    if tag == "compaction.summary":
        return "summary"
    if tag.startswith(("skills.", "host_skills.")):
        return "skill"
    if tag.startswith("tools."):
        return "tool_definition"
    if tag.startswith("memory."):
        return "memory"
    if role == "user" and tag in ("", "user.text"):
        # Older rollouts use role=user even for environment and project rules.
        prefix = text[:150].lstrip().lower()
        if prefix.startswith(("another language model started to solve this problem", "<context_summary>")):
            return "summary"
        if prefix.startswith(("# agents.md", "<environment_context>", "<instructions>", "<permissions ",
                              "<skills_instructions>", "<developer_instructions>", "<system_instructions>",
                              "<turn_aborted>", "<skill>", "<skill ", "<codex_apps_", "<app-context>",
                              "<collaboration_mode>", "<subagent_notification>")):
            return "instructions"
        return "user"
    return "instructions"


def _turn_message(item, turn):
    """Only user-authored text and visible assistant messages may leave the parser."""
    role = item.get("role")
    if role not in ("user", "assistant") or item.get("phase") not in (None, "commentary", "final_answer"):
        return None
    meta = item.get("internal_chat_message_metadata_passthrough") or {}
    if not isinstance(meta, dict) or (turn and meta.get("turn_id") not in (None, turn)):
        return None
    tags = meta.get("content_item_kinds") or []
    content = item.get("content", [])
    if isinstance(content, str):
        content = [dict(text=content)]
    if not isinstance(content, list) or not isinstance(tags, list):
        return None
    parts = []
    for i, part in enumerate(content):
        if not isinstance(part, dict) or not isinstance(part.get("text"), str):
            continue
        if role == "user":
            tag = tags[i] if i < len(tags) else (None if tags else "")
            if (part.get("type") not in (None, "text", "input_text") or not isinstance(tag, str) or
                    _kind(role, tag, part["text"]) != "user"):
                continue
        elif part.get("type") not in (None, "text", "output_text"):
            continue
        parts.append(part["text"])
    text = "".join(parts)
    return text if text.strip() else None


def _turn_segment(path, session, turn, target, wanted, found, budget):
    # A compaction can be logged after its usage and token_count snapshot.
    # Defer trusting its text until we have checked the following record.
    previous = active = None
    users, messages, fallback_user, fallback_answer = [], [], None, None
    tools = partial = False
    header = False
    source = codex._ArchiveStream(path) if path.suffix == ".zst" else path.open("rb")
    with closing(source):
        for kind, data, event in _rows(getattr(source, "file", source), None, target, budget, turn_only=True):
            item = data.get("type")
            if previous and not (kind == "event_msg" and item == "token_count" and not event):
                if kind is None or (kind == "compacted" and data.get("compaction_response_id") in (None, previous)):
                    found[previous]["messages"] = []
                    if kind is None:
                        found[previous]["partial"] = True
                if len(found) == len(wanted):
                    break
                previous = None
            if kind == "session_meta" and not header:
                if session and data.get("id") != session:
                    return
                header = True
            boundary = item if kind == "event_msg" else kind
            if boundary in (None, "session_meta", "thread_rolled_back", "task_started", "task_complete",
                            "turn_aborted", "compacted"):
                users, messages, fallback_user, fallback_answer = [], [], None, None
                tools, partial = False, boundary in (None, "thread_rolled_back")
                active = data.get("turn_id") if boundary == "task_started" else None
            elif kind == "turn_context":
                if active and data.get("turn_id") not in (None, active):
                    users, messages, fallback_user, fallback_answer = [], [], None, None
                    tools = False
                active = data.get("turn_id") or active
            elif kind == "response_item" and item == "message":
                text = _turn_message(data, turn)
                if text and data.get("role") == "user":
                    users.append(text)
                elif text:
                    messages.append((data.get("phase"), text))
            elif kind == "response_item" and item in ("function_call", "custom_tool_call",
                                                        "web_search_call", "local_shell_call"):
                tools = True
            elif (kind == "event_msg" and item in ("user_message", "agent_message")
                  and data.get("turn_id") in (None, turn)):
                role = "user" if item == "user_message" else "assistant"
                text = _turn_message(dict(role=role, phase=data.get("phase"), content=data.get("message")), turn)
                if text and role == "user":
                    fallback_user = text
                elif text:
                    fallback_answer = (data.get("phase"), text)
            if event:
                ident = event["id"]
                if (ident in wanted and ident not in found and event.get("session_id") == session
                        and (not turn or event.get("turn_id") == turn)):
                    if not users and fallback_user:
                        users.append(fallback_user)
                    if not messages and fallback_answer:
                        messages.append(fallback_answer)
                    if wanted[ident].get("output_kind") == "compaction":
                        messages = []
                    if turn and active and turn != active:
                        users, messages, partial = [], [], True
                    found[ident] = dict(inputs=users, messages=messages, tools=tools, partial=partial)
                    previous = ident
                users, messages, fallback_user, fallback_answer = [], [], None, None
                tools, partial = False, False


def read_turn(events):
    """Read each relevant rollout segment once, matching exact metered calls in order."""
    if not events:
        return None
    target = events[0]
    session, turn = target.get("session_id"), target.get("turn_id")
    if (not turn and len(events) != 1) or any(
            e.get("session_id") != session or e.get("turn_id") != turn for e in events):
        return None
    budget = None
    if session is None and re.fullmatch(r"legacy-[0-9a-f]{64}", target.get("id") or ""):
        budget = dict(bytes=_LEGACY_BYTES, deadline=time.monotonic() + 2.5)
    elif not isinstance(session, str) or not re.fullmatch(r"[\w-]{1,128}", session):
        return None
    try:
        candidates, _ = _paths(session, target.get("ts"))
    except (OSError, RuntimeError, ValueError, OverflowError):
        return None
    wanted, found = {e["id"]: e for e in events}, {}
    for path in candidates:
        if len(found) == len(wanted) or (budget and (budget["bytes"] <= 0 or time.monotonic() > budget["deadline"])):
            break
        try:
            _turn_segment(path, session, turn, target, wanted, found, budget)
        except (OSError, EOFError, ValueError, TypeError, AttributeError):
            continue
    if not found:
        return None
    inputs, answers, progress = [], [], []
    partial = not turn or turn.startswith("inferred-") or not session or len(found) != len(wanted)
    for ident in wanted:
        part = found.get(ident)
        if not part:
            continue
        inputs.extend(part["inputs"])
        partial |= part["partial"]
        for phase, text in part["messages"]:
            if phase == "final_answer" or (phase is None and not part["tools"] and ident == events[-1]["id"]):
                answers.append(text)
            else:
                progress.append(text)
    return dict(inputs=inputs, answer="\n\n".join(answers) or None, progress=progress, partial=partial)


class _Trace:
    def __init__(self, part=None, index=None):
        self.history = []
        self.part, self.index = part, index
        self.base = None
        self.instructions = None
        self.has_base = False
        self.names = {}
        self.window = None
        self.partial = False
        self.boundary()

    def boundary(self):
        self.start = len(self.history)
        self.output = None
        self.messages = []
        self.fallback = None
        self.tools = []
        self.turn = None
        self.call_id = self.tool_body = None

    def entry(self, kind, text, name=None):
        # Only an explicit disclosure request retains a full entry. A synthetic
        # base instruction may prepend one item when the scan completes.
        item = dict(kind=kind, chars=len(text or ""), text=text[:_PREVIEW] if kind in ("user", "assistant") else None)
        if isinstance(name, str) and re.fullmatch(r"[\w.:-]{1,120}", name):
            item["name"] = name
        if self.part == "context":
            position = len(self.history)
            item["position"] = position
            if self.index in (position, position + 1):
                item["body"] = text
        return item

    def next_call(self):
        if self.fallback and not self.messages:
            self.history.append(self.entry("assistant", self.fallback))
        output = self.output
        self.boundary()
        # Older clients record tool results *before* token_count. They belong
        # to the following request, just like newer post-usage results.
        while output is not None and self.start > output and self.history[self.start - 1]["kind"] == "tool_result":
            self.start -= 1

    def message(self, item):
        role = item.get("role")
        if role == "assistant" and item.get("phase") not in (None, "commentary", "final_answer"):
            return
        content = item.get("content", [])
        if isinstance(content, str):
            content = [dict(text=content)]
        meta = item.get("internal_chat_message_metadata_passthrough") or {}
        tags = meta.get("content_item_kinds") or []
        answer = []
        for index, part in enumerate(content):
            if not isinstance(part, dict):
                continue
            if part.get("type") in ("input_image", "input_file"):
                self.history.append(self.entry("file", None))
                continue
            text = part.get("text")
            if not isinstance(text, str) or not text:
                continue
            if role == "assistant":
                if part.get("type") in ("output_text", "text", None):
                    answer.append(text)
                    self.turn = meta.get("turn_id")
                continue
            tag = tags[index] if index < len(tags) and isinstance(tags[index], str) else ""
            if tag == "model.base_instructions":
                self.has_base = True
            self.history.append(self.entry(_kind(role, tag, text), text))
        if answer:
            self.messages.append("".join(answer))
            self.history.append(self.entry("assistant", self.messages[-1]))

    def append(self, item):
        kind = item.get("type")
        tool = kind in ("function_call", "custom_tool_call", "web_search_call", "local_shell_call")
        if self.output is None and (tool or (kind == "message" and item.get("role") == "assistant")):
            self.output = len(self.history)
        if kind == "message":
            self.message(item)
        elif tool or kind in ("function_call_output", "custom_tool_call_output"):
            call = item.get("call_id")
            if not isinstance(call, str) or not call:
                call = None
            name = item.get("name") or self.names.get(call)
            if tool:
                name = name or kind
            value = _tool_text(item, tool)
            entry = self.entry("tool_call" if tool else "tool_result", value, name)
            self.history.append(entry)
            if tool:
                if call and call == self.call_id:
                    self.call_id = self.tool_body = None  # ambiguous duplicate
                if entry.get("name"):
                    if self.index == len(self.tools):
                        if self.part == "arguments":
                            self.tool_body = value
                        elif self.part == "result" and call not in self.names:
                            self.call_id = call
                    self.tools.append(entry["name"])
                if call:
                    self.names[call] = name
            elif call and call == self.call_id:
                self.tool_body = value
        elif kind == "agent_message" and item.get("phase") in (None, "commentary", "final_answer"):
            self.history.append(self.entry("other", "".join(part.get("text", "") for part in item.get("content", [])
                                                           if isinstance(part, dict))))
        elif kind == "additional_tools":
            self.history.append(self.entry("tool_definition", json.dumps(item.get("tools"), ensure_ascii=False)))

    def clear(self):
        self.history.clear()
        self.names.clear()
        self.base = None
        self.has_base = False
        self.boundary()

    def compact(self, data):
        self.clear()
        for item in data.get("replacement_history") or []:
            if isinstance(item, dict):
                self.append(item)
        # Older versions embed the summary in a synthetic user message.
        summary = data.get("message")
        if summary and not any(e["kind"] == "summary" for e in self.history):
            if self.history and self.history[-1].get("text") == summary[:_PREVIEW]:
                self.history.pop()
            self.history.append(self.entry("summary", summary))
        self.boundary()

    def update(self, kind, data):
        if kind is None or kind == "thread_rolled_back" or (
                kind == "event_msg" and data.get("type") == "thread_rolled_back"):
            # A lost record may have been a rollback, compaction or usage
            # boundary. Never join unverified pre-fault text onto another call.
            self.partial = True
            self.clear()
        elif kind == "session_meta":
            if self.history:
                self.clear()
                self.partial = True
            base = data.get("history_base")
            self.base = base if isinstance(base, dict) else None
            base = data.get("base_instructions") or {}
            text = base.get("text") if isinstance(base, dict) else base
            if isinstance(text, str) and text:
                self.instructions = self.entry("instructions", text)
            self.boundary()
        elif kind == "compacted":
            self.compact(data)
        elif kind == "response_item":
            self.append(data)
        elif kind == "turn_context" and (self.output is not None or self.fallback):
            self.boundary()
        elif kind == "event_msg":
            event = data.get("type")
            if event in ("task_started", "task_complete", "turn_aborted"):
                self.boundary()
            if event in ("task_started", "token_count"):
                window = (data if event == "task_started" else data.get("info") or {}).get("model_context_window")
                if type(window) is int and window > 0:
                    self.window = window
            elif (event == "agent_message" and data.get("phase") in (None, "commentary", "final_answer")
                  and isinstance(data.get("message"), str)):
                self.fallback = data["message"]


def _scan(path, session, target=None, limit=None, budget=None, part=None, index=None):
    trace = _Trace(part, index)
    matched = compact = header = False
    source = codex._ArchiveStream(path) if path.suffix == ".zst" else path.open("rb")
    with closing(source):
        for kind, data, event in _rows(getattr(source, "file", source), limit, target, budget):
            if matched:
                # Usage precedes the token_count window and, for compaction
                # requests, the record identifying the generated summary.
                if not event and kind == "event_msg" and data.get("type") == "token_count":
                    trace.update(kind, data)
                    continue
                if not event and trace.call_id and trace.tool_body is None:
                    # Some clients emit results after usage. Wait only through
                    # the same batch of tool outputs; never visit a new call.
                    if kind == "response_item" and data.get("type") in ("function_call_output", "custom_tool_call_output"):
                        if trace.call_id != data.get("call_id"):
                            continue
                        trace.tool_body = _tool_text(data, False)
                    elif kind == "event_msg" and data.get("type") not in (
                            "task_started", "task_complete", "turn_aborted", "thread_rolled_back",
                            "agent_message", "user_message"):
                        continue
                if kind == "compacted":
                    compact = data.get("compaction_response_id") in (None, target["id"])
                if kind is None:
                    trace.partial = True
                    trace.messages.clear()
                    trace.fallback = None
                break
            if kind == "session_meta" and not header:
                if session and data.get("id") != session:
                    return None
                header = True
            trace.update(kind, data)
            if event:
                if event["id"] == target["id"] and event["session_id"] == session:
                    if part and target.get("turn_id") and event.get("turn_id") not in (None, target["turn_id"]):
                        return None
                    if trace.turn and data.get("turn_id") and data["turn_id"] != trace.turn:
                        trace.partial = True
                        trace.messages.clear()
                        trace.fallback = None
                        trace.call_id = trace.tool_body = None
                    matched = True
                else:
                    trace.next_call()
    if target is not None and not matched:
        return None
    return trace, compact


def _read(event, part=None, index=None):
    """Match collector identity, then stitch only the referenced history prefix."""
    session = event.get("session_id")
    ident = event.get("id")
    if not isinstance(ident, str) or not ident:
        return None
    budget = None
    if session is None and re.fullmatch(r"legacy-[0-9a-f]{64}", ident):
        budget = dict(bytes=_LEGACY_BYTES, deadline=time.monotonic() + 2.5)
    elif not isinstance(session, str) or not re.fullmatch(r"[\w-]{1,128}", session):
        return None
    try:
        candidates, segments = _paths(session, event.get("ts"))
    except (OSError, RuntimeError, ValueError, OverflowError):
        return None
    for path in candidates:
        if budget and (budget["bytes"] <= 0 or time.monotonic() > budget["deadline"]):
            break
        try:
            result = _scan(path, session, target=event, budget=budget, part=part, index=index)
        except (OSError, EOFError, ValueError, TypeError, AttributeError):
            continue
        if result is None:
            continue
        trace, compact = result
        if part in ("arguments", "result"):
            if compact or trace.tool_body is None:
                return None
            return dict(text=trace.tool_body, truncated=False)
        context = trace.history[:trace.output]
        for item in context[trace.start:]:
            item["current"] = True
        previous = trace.base
        by_id = {segment: p for p, segment in segments.items() if p != path}
        while previous:
            segment = previous.get("thread_id")
            parent = by_id.pop(segment, None) if isinstance(segment, str) else None
            end = previous.get("end_byte_offset")
            if parent is None or type(end) is not int or end < 0:
                trace.partial = True
                break
            try:
                result = _scan(parent, session, limit=end, part=part, index=index)
            except (OSError, EOFError, ValueError, TypeError, AttributeError):
                result = None
            if result is None:
                trace.partial = True
                break
            ancestor, _ = result
            context[:0] = ancestor.history
            trace.partial |= ancestor.partial
            trace.has_base |= ancestor.has_base
            previous = ancestor.base
        if trace.instructions and not trace.has_base:
            context.insert(0, trace.instructions)
        if part == "context":
            return context
        answer = "\n\n".join(trace.messages) or trace.fallback
        note = "本次为自动压缩上下文，没有面向用户的回答。" if compact else ""
        if budget:
            note += "这条旧记录可能来自会话复制，无法确定原始会话。"
        if trace.partial:
            note += "部分历史日志不可用，仅显示可还原的内容。"
        detail = dict(answer=None if compact else answer, context=context, context_window=trace.window,
                      note=note, tools=trace.tools, truncated=False)
        if compact:
            detail["type"] = "compaction"
        return detail
    return None


def read_call(event):
    """Return the usual metadata and bounded previews, never private tool text."""
    return _read(event)


def read_part(event, part, index):
    """Resolve only the selected entry, using the same trusted boundaries as read_call."""
    if part not in ("context", "arguments", "result") or type(index) is not int or index < 0:
        return None
    if part != "context":
        return _read(event, part, index)
    context = _read(event, part, index)
    if not context or index >= len(context):
        return None
    item = context[index]
    # A resumed rollout can prepend an entire parent segment. In this case
    # replay with the segment-local index, retaining no other full history.
    if "body" not in item:
        context = _read(event, part, item["position"])
        if not context or index >= len(context):
            return None
        replayed = context[index]
        if item != {k: v for k, v in replayed.items() if k != "body"}:
            return None
        item = replayed
    if item.get("body") is None:
        return None
    return dict(kind=item["kind"], text=item["body"], truncated=False)
