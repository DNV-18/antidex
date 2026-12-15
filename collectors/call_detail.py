"""Build a bounded, transient view of a single logged request for the native panel."""

_KINDS = {"user", "assistant", "tool_call", "tool_result", "instructions", "summary",
          "file", "skill", "memory", "tool_definition", "other"}
_ANSWER_LIMIT = 512 * 1024
_TEXT_BUDGET = 32 * 1024
_PART_SIZE = 128 * 1024


def read_turn(events):
    """Only visible user and assistant text crosses the native detail boundary."""
    if events[0]["provider"] == "codex":
        from collectors.codex_detail import read_turn as read_source
    else:
        from collectors.antigravity_detail import read_turn as read_source
    raw = read_source(events)
    if not raw:
        return None
    partial = bool(raw.get("partial"))

    def bounded(messages):
        nonlocal partial
        result, remaining = [], _ANSWER_LIMIT
        for message in messages:
            if not isinstance(message, str) or not message.strip():
                continue
            if not remaining or len(result) >= 512:
                partial = True
                break
            partial |= len(message) > remaining
            result.append(message[:remaining])
            remaining -= len(result[-1])
        return result

    inputs = bounded(raw.get("inputs") or [])
    progress = bounded(raw.get("progress") or [])
    answer = bounded([raw.get("answer")])
    return dict(inputs=inputs, progress=progress, answer=answer[0] if answer else None,
                partial=partial, system=bool(raw.get("system")))


def _groups(context):
    # Keep one index per entry. The chart lists recent items first, while the
    # sequence view reassembles the same entries in their original order.
    groups, remaining = {}, {}
    for index in range(len(context) - 1, -1, -1):
        entry = context[index]
        kind = entry["kind"] if entry["kind"] in _KINDS else "other"
        if kind not in groups:
            groups[kind] = dict(kind=kind, chars=0, count=0, added=0, items=[])
            remaining[kind] = _TEXT_BUDGET
        group = groups[kind]
        group["count"] += 1
        group["added"] += bool(entry.get("current"))
        group["chars"] += entry["chars"]
        item = dict(index=index, chars=entry["chars"], current=bool(entry.get("current")))
        if entry.get("truncated"):
            item["truncated"] = True
        if kind in ("tool_call", "tool_result", "file", "skill") and entry.get("name"):
            item["name"] = entry["name"][:160]
        if kind in ("user", "assistant") and entry.get("text") and remaining[kind]:
            item["text"] = entry["text"][:min(8192, remaining[kind])]
            remaining[kind] -= len(item["text"])
        group["items"].append(item)
    return sorted(groups.values(), key=lambda group: group["chars"], reverse=True)


def read_part(event, part, index, offset):
    """Only the selected log text crosses the native window boundary, one page at a time."""
    if event["provider"] == "codex":
        from collectors.codex_detail import read_part as read_source
    elif event["provider"] == "antigravity":
        from collectors.antigravity_detail import read_part as read_source
    else:
        return None
    item = read_source(event, part, index)
    if item is None or not isinstance(item.get("text"), str) or offset > len(item["text"]):
        return None
    end = offset + _PART_SIZE
    page = dict(text=item["text"][offset:end], truncated=bool(item.get("truncated")),
                next_offset=end if end < len(item["text"]) else None)
    if part == "context" and item.get("kind") in _KINDS:
        page["kind"] = item["kind"]
    return page


def read(event):
    if event["provider"] == "codex":
        from collectors.codex_detail import read_call
    elif event["provider"] == "antigravity":
        from collectors.antigravity_detail import read_call
    else:
        return None
    detail = read_call(event)
    if detail is None:
        return None
    answer = detail.get("answer") or ""
    return dict(groups=_groups(detail["context"]), context_window=detail.get("context_window"),
                answer=answer[:_ANSWER_LIMIT] or None, note=detail.get("note") or "",
                truncated=bool(detail.get("truncated") or len(answer) > _ANSWER_LIMIT),
                compaction=detail.get("type") == "compaction",
                tools=[tool[:160] for tool in detail.get("tools", [])[:256]])
