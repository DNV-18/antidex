"""Reconstruct one Antigravity call or turn from its local transcript, on demand."""
import json
import re

from collectors import antigravity as ag


def _item(row, kind, content, name):
    item = dict(kind=kind, chars=len(content), text=content[:4096] if kind in ("user", "assistant") else None)
    if _shortened(row, "tool_calls" if kind == "tool_call" else "content"):
        item["truncated"] = True
    if name:
        item["name"] = name
        if kind == "tool_call":
            item["chars"] += len(name)
    return item


def _tools(row):
    calls = row.get("tool_calls")
    return [t for t in calls if isinstance(t, dict)] if isinstance(calls, list) else []


def _arguments(tool):
    args = tool.get("args")
    if args is None:
        return ""
    return args if isinstance(args, str) else json.dumps(args, ensure_ascii=False, separators=(",", ":"))


def _tool_name(tool):
    name = tool.get("name")
    return name if isinstance(name, str) and re.fullmatch(r"[\w.:-]{1,128}", name) else "工具"


def _result_kind(tool):
    # Parallel calls have no result IDs in the transcript. Don't assign their
    # outputs to a particular file based on position alone.
    if tool.get("name") == "read_file":
        args = tool.get("args")
        path = args.get("Path") if isinstance(args, dict) else None
        if isinstance(path, str) and path.rsplit("/", 1)[-1].lower() == "skill.md":
            return "skill"
        return "file"
    return "tool_result"


def _prompt(content):
    # Antigravity attaches IDE metadata, including local paths, to prompts.
    if content.startswith("<USER_REQUEST>"):
        content = content.removeprefix("<USER_REQUEST>").removeprefix("\n")
    content, closed, metadata = content.partition("</USER_REQUEST>")
    content, marker, extra = content.partition("<ADDITIONAL_METADATA>")
    if closed or marker:
        content = content.removesuffix("\n")
    return content, extra + metadata


def _shortened(row, field="content"):
    fields = row.get("truncated_fields")
    return isinstance(fields, list) and field in fields


def _parts(row, tools, previous_tool):
    kind, source = row.get("type"), row.get("source")
    content = row.get("content") if isinstance(row.get("content"), str) else ""
    if kind == "USER_INPUT" and source == "USER_EXPLICIT":
        content, metadata = _prompt(content)
        if content:
            yield "user", content, None
        if metadata.strip():
            yield "other", metadata, None
    elif kind == "PLANNER_RESPONSE" and source == "MODEL":
        if content:
            yield "assistant", content, None
        for tool in tools:
            yield "tool_call", _arguments(tool), _tool_name(tool)
    elif kind == "GENERIC":
        if content:
            ident = row.get("tool_call_id") or row.get("call_id")
            if ident and ident != _tool_id(previous_tool):
                previous_tool = {}
            category = _result_kind(previous_tool) if row.get("status") == "DONE" else "tool_result"
            yield category, content, _tool_name(previous_tool) if previous_tool else None
    elif content and kind in ("SYSTEM_MESSAGE", "CHECKPOINT", "USER_INPUT"):
        category = {"SYSTEM_MESSAGE": "instructions", "CHECKPOINT": "summary"}
        yield category.get(kind, "other"), content, None


def _detail(row, history, incomplete):
    context = []
    current = 0
    for _, kind, items, shortened in history:
        if kind == "CHECKPOINT":
            context.clear()
            current = 0
        context.extend(items)
        if kind == "PLANNER_RESPONSE":
            current = len(context)
        incomplete |= shortened
    for item in context[current:]:
        item["current"] = True
    is_response = row.get("type") == "PLANNER_RESPONSE" and row.get("source") == "MODEL"
    content = row.get("content") if isinstance(row.get("content"), str) else ""
    note = "按本地日志还原，未记录的系统提示和附件不计入。"
    if row.get("type") == "CHECKPOINT":
        note = "这是上下文压缩调用，没有面向用户的回答。"
    if incomplete:
        note += "部分上下文缺失或已截短。"
    return {
        "type": "compaction" if row.get("type") == "CHECKPOINT" else "response",
        "answer": content if is_response and content else None,
        "tools": [_tool_name(t) for t in _tools(row)] if is_response else [],
        "context": context, "context_window": None, "note": note,
        "truncated": is_response and _shortened(row),
    }


def _rows(stream):
    while True:
        line = stream.readline(ag.MAX_LINE + 1)
        if not line:
            return
        row = None
        if len(line) > ag.MAX_LINE:
            while line and not line.endswith(b"\n"):
                line = stream.readline(128 * 1024)
        else:
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                pass
        step = ag._count(row.get("step_index")) if isinstance(row, dict) else None
        yield row if step is not None else None


def _tool_id(tool):
    value = tool.get("tool_call_id") or tool.get("call_id") or tool.get("id")
    return value if isinstance(value, str) and value else None


def _tool_part(stream, row, part, index):
    tools = _tools(row)
    if row.get("type") != "PLANNER_RESPONSE" or row.get("source") != "MODEL" or index >= len(tools):
        return None
    if part == "arguments":
        text = _arguments(tools[index])
        return dict(text=text, truncated=_shortened(row, "tool_calls")) if text else None
    ident = _tool_id(tools[index])
    if len(tools) > 1 and (not ident or sum(_tool_id(tool) == ident for tool in tools) != 1):
        return None
    # Most transcripts have no tool IDs. Only an adjacent single result can
    # be attributed without an ID. Never scan past a gap, rewind or next turn.
    matched = None
    for i, result in enumerate(_rows(stream), 1):
        if (not result or result["step_index"] != row["step_index"] + i or result.get("type") != "GENERIC"):
            break
        if i > len(tools):
            return None
        result_id = result.get("tool_call_id") or result.get("call_id")
        if result_id == ident or (not result_id and len(tools) == 1):
            if matched or result.get("status") not in ("DONE", "ERROR"):
                return None
            text = result.get("content")
            if not isinstance(text, str) or not text:
                return None
            matched = dict(text=text, truncated=_shortened(result))
    return matched


def _context_part(stream, context, index):
    if index >= len(context):
        return None
    entry = context[index]
    stream.seek(entry["offset"])
    row = next(_rows(stream), None)
    if row and row["step_index"] == entry["step"] and row.get("created_at") == entry["created"]:
        for i, (_, text, _) in enumerate(_parts(row, _tools(row), {})):
            if i == entry["slot"] and text:
                field = "tool_calls" if entry["kind"] == "tool_call" else "content"
                return dict(text=text, kind=entry["kind"], truncated=_shortened(row, field))
    return None


def _read(stream, session, event_id, part=None, index=0):
    history = []
    previous_tool = {}
    incomplete = False
    end = 0
    for row in _rows(stream):
        if part == "context":
            offset, end = end, stream.tell()
        if row is None:
            # An unreadable row could have rewound or compacted the conversation.
            history.clear()
            incomplete = True
            previous_tool = {}
            continue
        step = row["step_index"]
        while history and history[-1][0] >= step:
            history.pop()
            previous_tool = {}
        if step != (history[-1][0] + 1 if history else 0):
            incomplete = True
            previous_tool = {}
        if event_id.startswith(f"{session}/{step}/"):
            record = ag._record(row, session)
            if record and record["id"] == event_id:
                if part in ("arguments", "result"):
                    return _tool_part(stream, row, part, index) or {}
                detail = _detail(row, history, incomplete)
                if part == "context":
                    return _context_part(stream, detail["context"], index) or {}
                return detail
        if part in ("arguments", "result"):
            continue
        kind = row.get("type")
        tools = _tools(row)
        parts = _parts(row, tools, previous_tool)
        if part == "context":
            # Keep only offsets until checkpoints and rewinds have established
            # the exact context of the selected response.
            items = [dict(kind=k, offset=offset, slot=i, step=step, created=row.get("created_at"))
                     for i, (k, _, _) in enumerate(parts)]
        else:
            items = [_item(row, *entry) for entry in parts]
        if kind == "CHECKPOINT" and row.get("status") != "DONE":
            kind = None
        history.append((step, kind, items, bool(row.get("truncated_fields"))))
        previous_tool = tools[0] if kind == "PLANNER_RESPONSE" and len(tools) == 1 else {}


def _session(event):
    ident = event.get("id")
    if not isinstance(ident, str):
        return None
    session = ident.partition("/")[0]
    if (not re.fullmatch(r"[\w-][\w.-]{0,254}", session)
            or event.get("session_id") not in (None, session)):
        return None
    return session


def _logs(session):
    for root in ag._roots():
        for name in ("transcript_full.jsonl", "transcript.jsonl"):
            try:
                path = root.resolve() / "brain" / session / ".system_generated" / "logs" / name
                if not path.is_file() or path.resolve(strict=True) != path:
                    continue
                with path.open("rb") as stream:
                    yield stream
            except (OSError, RuntimeError, ValueError):
                continue


def _lookup(event, part=None, index=0):
    """Read the matching step *and* creation time, never a later reply."""
    session = _session(event)
    if session:
        for stream in _logs(session):
            try:
                detail = _read(stream, session, event["id"], part, index)
            except (OSError, ValueError):
                continue
            if detail is not None:
                # Stay on the first matching event even if its requested part
                # is missing. Another transcript can have different indices.
                return detail or None
    return None


def read_call(event):
    return _lookup(event)


def read_part(event, part, index):
    if part not in ("context", "arguments", "result") or type(index) is not int or index < 0:
        return None
    return _lookup(event, part, index)


def _read_turn(stream, session, turn_id, ids):
    remaining = set(ids)
    state, inputs, progress = {}, [], []
    prompt, answer = None, None
    system = partial = False
    for row in _rows(stream):
        event = ag._record(row, session)
        ag._advance_turn(row, state, event)
        if row is None:
            prompt = None
            continue
        if row.get("type") == "USER_INPUT":
            prompt = None
            if state.get("id"):
                text = row.get("content")
                prompt = (_prompt(text)[0] if isinstance(text, str) else "", _shortened(row))
        if not event or event["id"] not in remaining or (turn_id and event["turn_id"] != turn_id):
            continue
        if len(remaining) == len(ids):
            system = bool(state.get("system"))
            if event["turn_id"].startswith("ag-user-") and prompt:
                inputs = [prompt[0]] if prompt[0] else []
                partial = prompt[1]
            partial |= not inputs
        remaining.remove(event["id"])
        if row.get("type") == "PLANNER_RESPONSE" and row.get("source") == "MODEL":
            if answer:
                progress.append(answer)
                answer = None
            if event.get("output_kind") == "message":
                partial |= _shortened(row)
                if row.get("tool_calls") or row.get("status") != "DONE":
                    progress.append(row["content"])
                else:
                    answer = row["content"]
        if not remaining:
            break
    if len(remaining) == len(ids):
        return None
    if remaining and answer:
        progress.append(answer)
        answer = None
    return len(remaining), dict(inputs=inputs, answer=answer, progress=progress, system=system,
                                partial=partial or bool(remaining))


def read_turn(events):
    """Read only metered responses belonging to one verified request."""
    if not events:
        return None
    session, turn_id = _session(events[0]), events[0].get("turn_id")
    if not session or (not turn_id and len(events) != 1) or any(
            _session(e) != session or e.get("turn_id") != turn_id for e in events):
        return None
    ids = {e["id"] for e in events}
    best = None
    for stream in _logs(session):
        try:
            result = _read_turn(stream, session, turn_id, ids)
        except (OSError, ValueError):
            continue
        if result and (not best or result[0] < best[0]):
            best = result
            if best[0] == 0:
                break
    return best[1] if best else None
