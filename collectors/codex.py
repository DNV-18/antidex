"""Follow local Codex rollout files. Persist offsets and accounting metadata only."""
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path


_FIELDS = {
    "input_tokens": "input_tokens",
    "cached_input_tokens": "cached_tokens",
    "cache_write_input_tokens": "cache_write_tokens",
    "output_tokens": "output_tokens",
    "reasoning_output_tokens": "reasoning_tokens",
    "total_tokens": "total_tokens",
}
_MARKERS = re.compile(
    br'"(?:session_meta|turn_context|thread_settings_applied|token_usage_record|token_count|'
    br'assistant|agent_message|function_call|custom_tool_call|web_search_call|local_shell_call|'
    br'user|user_message|task_started|task_complete|turn_aborted|thread_rolled_back|compacted)"')
_COMPACT_HEADER = re.compile(br'^\s*\{[^{}]{0,200}"type"\s*:\s*"compacted"')
_COMPACT_ID = re.compile(br'(?<!\\)"compaction_response_id"\s*:\s*"([^"\\]+)"')
_OUTPUT_STATE = ("pending_kind", "pending_turn", "last_event_id", "compact_id")
_TURN_STATE = ("active_turn", "implicit_turn", "implicit_task")
_READ_BUDGET = 32 * 1024 * 1024
_LINE_CHUNK = 1024 * 1024
_LOOP_SECONDS = 0.45
_REPLAY_BYTES = 12 * 1024 * 1024
_REPLAY_SECONDS = 0.16
_ARCHIVE_SLOTS = ("archive", "history_archive")
_SESSION_INDEX_BYTES = 1024 * 1024
_WATCHER = None


def _codex_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()


def _session_name(value):
    if not isinstance(value, str):
        return None
    name = " ".join(value.split())[:240]
    try:
        name.encode("utf-8")
    except UnicodeError:
        return None
    return name or None


@lru_cache(maxsize=1)
def _index_names(path, signature):
    # The session index appends explicit names and later renames in order.
    with path.open("rb") as index:
        offset = max(0, signature[2] - _SESSION_INDEX_BYTES)
        index.seek(offset)
        records = index.read(_SESSION_INDEX_BYTES)
    if offset:
        records = records.partition(b"\n")[2]
    names = {}
    for line in records.splitlines():
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        name = _session_name(row.get("thread_name"))
        if name:
            names[row["id"]] = name
    return names


def _state_names(path, ids):
    names = {}
    try:
        if not path.is_file():
            return names
        uri = path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.05)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            if "id" not in columns or not columns.intersection(("name", "agent_nickname")):
                return {}
            # The separate title and preview columns can contain the first prompt.
            fields = ", ".join(field if field in columns else "NULL" for field in ("name", "agent_nickname"))
            for start in range(0, len(ids), 400):
                batch = ids[start:start + 400]
                placeholders = ",".join("?" for _ in batch)
                for ident, value, nickname in db.execute(
                        f"SELECT id,{fields} FROM threads WHERE id IN ({placeholders})", batch):
                    name, agent = _session_name(value), _session_name(nickname)
                    if name or agent:
                        names[ident] = name or f"子代理 · {agent}"
    except (OSError, sqlite3.Error):
        return names
    return names


def session_names(ids):
    """Resolve UI names and agent nicknames from local metadata only."""
    wanted = set(ids)
    if not wanted:
        return {}
    root = _codex_home()
    index = root / "session_index.jsonl"
    try:
        stat = index.stat()
        signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        indexed = _index_names(index, signature)
    except OSError:
        indexed = {}
    names = {ident: indexed[ident] for ident in wanted & indexed.keys()}
    for location in (root, root / "sqlite"):
        missing = wanted - names.keys()
        if not missing:
            break
        names.update(_state_names(location / "state_5.sqlite", list(missing)))
    return names


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _ts(value):
    if _number(value):
        try:
            datetime.fromtimestamp(value)
        except (ValueError, OverflowError, OSError):
            return None
        return value
    if not isinstance(value, str):
        return None
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _usage(raw):
    if not isinstance(raw, dict):
        return {}
    return {target: raw[key] for key, target in _FIELDS.items()
            if type(raw.get(key)) is int and raw[key] >= 0}


def _tier(value):
    if not isinstance(value, str) or not value.strip():
        return "unknown"
    value = value.strip().lower()
    return "standard" if value == "default" else value


def _snapshots(limits, ts, quotas):
    if not isinstance(limits, dict):
        return
    bucket = limits.get("limit_id") or "codex"
    name = limits.get("limit_name") or ("Codex" if bucket == "codex" else bucket)
    for slot in ("primary", "secondary"):
        window = limits.get(slot)
        if not isinstance(window, dict):
            continue
        used = window.get("used_percent")
        if not _number(used) or not 0 <= used <= 100:
            continue
        minutes = window.get("window_minutes")
        if type(minutes) is not int or minutes <= 0:
            minutes = None
        label = {"primary": "主窗口", "secondary": "次窗口"}[slot]
        if minutes:
            if minutes % 1440 == 0:
                label = f"{minutes // 1440} 天"
            elif minutes % 60 == 0:
                label = f"{minutes // 60} 小时"
            else:
                label = f"{minutes} 分钟"
        key = f"{bucket}/{slot}"
        # Preserve the latest reported observation in every recent minute.
        # Older reports only contribute daily snapshots and weekly reset dates.
        daily = (key, int(ts // 60)) if ts >= time.time() - 48 * 3600 else (key, datetime.fromtimestamp(ts).date())
        reset = _ts(window.get("resets_at"))
        if minutes == 10080 and reset is not None:
            # A subsequent sample may clear the countdown in the same poll.
            # Keep one observation per reported weekly reset date as evidence.
            daily += (datetime.fromtimestamp(reset).date(),)
        if daily not in quotas or quotas[daily]["ts"] <= ts:
            # Emit the last sample last when distinct snapshots share a timestamp.
            quotas.pop(daily, None)
            quotas[daily] = dict(id=key, label=f"{name} · {label}", ts=ts,
                                 used_percent=used, window_minutes=minutes, reset_at=reset)


def account_snapshots(limits, ts):
    """Normalize CLI account windows through the same path as local logs."""
    windows = {}
    for slot in ("primary", "secondary"):
        window = limits.get(slot)
        if isinstance(window, dict):
            windows[slot] = dict(used_percent=window.get("usedPercent"),
                                 window_minutes=window.get("windowDurationMins"),
                                 resets_at=window.get("resetsAt"))
    quotas = {}
    _snapshots(windows, ts, quotas)
    return quotas.values()


def _has_text(content):
    if isinstance(content, str):
        return bool(content.strip())
    return isinstance(content, list) and any(
        isinstance(part, dict) and part.get("type") in ("output_text", "text", None)
        and isinstance(part.get("text"), str) and part["text"].strip() for part in content)


def _turn_id(value):
    if isinstance(value, str) and re.fullmatch(r"[\w.:-]{1,256}", value):
        return value
    return None


def _record(line, ctx, emit, quotas, tag=None):
    if not _MARKERS.search(line, 0, 800):
        ctx.pop("last_event_id", None)
        return
    try:
        row = json.loads(line)
    except (UnicodeError, ValueError, RecursionError):
        for key in _OUTPUT_STATE + _TURN_STATE:
            ctx.pop(key, None)
        return
    if not isinstance(row, dict):
        return
    data = row.get("payload")
    if not isinstance(data, dict):
        return
    kind = row.get("type")
    if kind == "event_msg":
        kind = data.get("type")
    if kind != "token_count":
        last = ctx.pop("last_event_id", None)
        if kind == "compacted" and tag and last and data.get("compaction_response_id") in (None, last):
            tag(last, "compaction")
    if kind in ("turn_context", "session_meta", "compacted", "thread_rolled_back",
                "task_started", "task_complete", "turn_aborted"):
        ctx.pop("pending_kind", None)
        ctx.pop("pending_turn", None)
    # Keep the new grouping state separate from ctx["turn"], which is part
    # of the stable legacy usage hash. Compaction does not end a user turn.
    if kind in ("task_started", "session_meta", "thread_rolled_back", "task_complete", "turn_aborted"):
        for key in _TURN_STATE:
            ctx.pop(key, None)
    if kind in ("task_started", "user_message") or (
            kind == "response_item" and data.get("type") == "message" and data.get("role") == "user"):
        meta = data.get("internal_chat_message_metadata_passthrough")
        ident = _turn_id(data.get("turn_id")) or (_turn_id(meta.get("turn_id")) if isinstance(meta, dict) else None)
        if ident:
            ctx["active_turn"] = ident
        elif not ctx.get("active_turn") and not ctx.get("implicit_task"):
            # Without a native turn ID, anchor to the next metered response.
            # Neither message text nor a fingerprint of the prompt is persisted.
            ctx["implicit_turn"] = True
            if kind == "task_started":
                ctx["implicit_task"] = True  # Steering messages belong to this task.
    if kind == "response_item":
        item = data.get("type")
        if item in ("function_call", "custom_tool_call", "web_search_call", "local_shell_call"):
            ctx.setdefault("pending_kind", "tool_call")
        elif (item == "message" and data.get("role") == "assistant"
              and data.get("phase") in (None, "commentary", "final_answer") and _has_text(data.get("content"))):
            ctx["pending_kind"] = "message"
            meta = data.get("internal_chat_message_metadata_passthrough")
            if isinstance(meta, dict) and isinstance(meta.get("turn_id"), str):
                ctx["pending_turn"] = meta["turn_id"]
        return
    if (row.get("type") == "event_msg" and kind == "agent_message"
            and data.get("phase") in (None, "commentary", "final_answer") and _has_text(data.get("message"))):
        ctx["pending_kind"] = "message"
        return
    if kind == "session_meta":
        # Fork files can contain more than one session header, including the parent's.
        header = data.get("id")
        if isinstance(header, str):
            if "session" not in ctx:
                ctx["session"] = header
            elif ctx["session"] != header:
                ctx["mixed_history"] = True
        if data.get("forked_from_id") or data.get("parent_thread_id"):
            ctx["mixed_history"] = True
        return
    if kind in ("thread_settings_applied", "turn_context"):
        settings = data.get("thread_settings") if kind == "thread_settings_applied" else data
        if not isinstance(settings, dict):
            return
        if isinstance(settings.get("model"), str):
            ctx["model"] = settings["model"]
        if "service_tier" in settings or kind == "thread_settings_applied":
            ctx["tier"] = _tier(settings.get("service_tier"))
        if isinstance(settings.get("turn_id"), str):
            ctx["turn"] = settings["turn_id"]
            if _turn_id(settings["turn_id"]):
                ctx["active_turn"] = settings["turn_id"]
        return
    if kind not in ("token_usage_record", "token_count"):
        return
    ts = _ts(row.get("timestamp"))
    if ts is None:
        return
    model = data.get("model") or ctx.get("model") or "unknown"
    session = data.get("thread_id") or ctx.get("session")
    # Keep the original session input in the legacy deduplication hash below.
    # In copied history only an explicit response thread can identify its owner.
    session_id = data.get("thread_id") or (None if ctx.get("mixed_history") else ctx.get("session"))
    tier = _tier(data["service_tier"]) if "service_tier" in data else ctx.get("tier", "unknown")
    if kind == "token_usage_record":
        usage = _usage(data.get("usage"))
        if not usage:
            return
        # On these clients token_count repeats the usage record and can replay stale
        # totals on turn changes. Continue using it only for quota observations.
        ctx["has_records"] = True
        event_id = data.get("response_id")
        if not event_id:
            parts = [session, data.get("turn_id"), ts, usage, _usage(data.get("thread_token_usage"))]
            event_id = "record-" + _digest(parts)
    else:
        if quotas is not None:
            _snapshots(data.get("rate_limits"), ts, quotas)
        if ctx.get("has_records"):
            return
        info = data.get("info") or {}
        if not isinstance(info, dict):
            return
        totals = _usage(info.get("total_token_usage"))
        usage = _usage(info.get("last_token_usage"))
        previous = ctx.get("totals")
        if totals:
            if totals == previous:
                return
            ctx["totals"] = totals
        if not usage:
            # A cumulative total by itself cannot establish the first response size.
            if not totals or not previous:
                return
            usage = {k: v - previous[k] for k, v in totals.items() if k in previous}
            if any(v < 0 for v in usage.values()):
                return
        # Some older files copy the previous thread's history into a fork. Copied
        # records retain the original timestamp, turn, and usage.
        event_id = "legacy-" + _digest([ts, ctx.get("turn"), totals, usage])
    output = ctx.pop("pending_kind", None)
    turn = ctx.pop("pending_turn", None)
    if not any(usage.values()) and not (kind == "token_usage_record" and data.get("response_id")):
        return
    event = dict(id=event_id, ts=ts, model=model, session_id=session_id, tier=tier, **usage)
    ident = _turn_id(data.get("turn_id")) or ctx.get("active_turn") or _turn_id(turn)
    if ident:
        event["turn_id"] = ctx["active_turn"] = ident
        ctx.pop("implicit_turn", None)
    elif ctx.get("implicit_turn"):
        if ctx["implicit_turn"] is True:
            ctx["implicit_turn"] = "inferred-" + _digest(event_id)
        event["turn_id"] = ctx["implicit_turn"]
    if output and (not turn or not data.get("turn_id") or turn == data["turn_id"]):
        event["output_kind"] = output
    emit(event)
    ctx["last_event_id"] = event_id


def _digest(parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _zstd_support():
    """Select the same decompressor for the setup check and the log reader."""
    try:
        from compression import zstd
    except (ImportError, OSError):
        binary = shutil.which("zstd") or next((p for p in ("/opt/homebrew/bin/zstd", "/usr/local/bin/zstd")
                                               if os.path.isfile(p) and os.access(p, os.X_OK)), None)
        return None, binary
    return zstd, None


class _ArchiveStream:
    """Keep a partially read archive alive across polls, with bounded restart seeks."""
    def __init__(self, path):
        self.path = path
        self.offset = 0
        self.process = None
        zstd, binary = _zstd_support()
        if zstd is None:
            if not binary:
                raise OSError("zstd unavailable")
            self.process = subprocess.Popen([binary, "-dqc", "--", str(path)], stdout=subprocess.PIPE,
                                            stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.file = self.process.stdout
        else:
            self.file = zstd.open(path, "rb")

    def close(self):
        self.file.close()
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
            self.process.wait()

    def check_eof(self):
        if self.process is not None and self.process.wait() != 0:
            raise OSError("archive decompression failed")


class _Watcher:
    def __init__(self, root):
        self.root = root
        self.inventory = {}
        self.finished = {}
        self.errors = set()
        self.last_full = None
        self.archive = None
        self.history_archive = None
        self.replays = set()

    def _refresh(self):
        now = time.monotonic()
        changed = self.last_full is None
        full = self.last_full is None or now - self.last_full >= 45
        paths = {}
        today = datetime.now().date()
        roots = [self.root / "sessions", self.root / "archived_sessions"]
        if full:
            self.last_full = now
            pattern = "**/rollout-*.jsonl*"
        else:
            roots = [roots[0] / (today - timedelta(days=d)).strftime("%Y/%m/%d") for d in (0, 1)] + roots[1:]
            pattern = "rollout-*.jsonl*"
        candidates = {p for directory in roots for p in directory.glob(pattern)
                      if p.suffix in (".jsonl", ".zst")}
        active = {slot: stream.path for slot in _ARCHIVE_SLOTS
                  if (stream := getattr(self, slot)) is not None}
        if not full:
            # A resumed chat can append to a rollout created months ago.
            candidates.update(p for p in self.inventory if p.suffix == ".jsonl")
            # A paused decompressor can still be reading an older archive.
            candidates.update(active.values())
        for path in candidates:
            try:
                st = path.stat()
            except OSError:
                if self.inventory.pop(path, None) is not None:
                    changed = True
                self.finished.pop(path, None)
                self.errors.discard(path)
                self.replays.discard(path)
                continue
            paths[path] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            if self.inventory.get(path) != paths[path]:
                changed = True
        for slot, path in active.items():
            if path not in paths or paths[path] != self.inventory.get(path):
                self._close_archive(slot)
        if full:
            changed = changed or len(paths) != len(self.inventory)
            self.inventory = paths
            self.errors.intersection_update(paths)
            self.finished = {p: sig for p, sig in self.finished.items() if p in paths}
            self.replays.intersection_update(paths)
        else:
            self.inventory.update(paths)
        return changed

    def _close_archive(self, slot=None):
        for name in (slot,) if slot else _ARCHIVE_SLOTS:
            stream = getattr(self, name)
            if stream:
                stream.close()
                setattr(self, name, None)

    def _read(self, path, state, budget, deadline, emit, quotas, *, until=None, tag=None):
        packed = path.suffix == ".zst"
        slot = "archive" if until is None else "history_archive"
        archive = getattr(self, slot)
        file = None
        spent = 0
        try:
            if packed:
                if not archive or archive.path != path or archive.offset > state["offset"]:
                    self._close_archive(slot)
                    archive = _ArchiveStream(path)
                    setattr(self, slot, archive)
                file = archive.file
                while archive.offset < state["offset"]:
                    block = file.read(min(state["offset"] - archive.offset, _LINE_CHUNK))
                    if not block:
                        raise OSError("incomplete archive")
                    archive.offset += len(block)
                    spent += len(block)
                    if spent >= budget or time.monotonic() >= deadline:
                        return spent, False
            else:
                file = path.open("rb")
                file.seek(state["offset"])
            while spent < budget and time.monotonic() < deadline:
                if until is not None and state["offset"] >= until:
                    if packed:
                        self._close_archive(slot)
                    return spent, True
                line = file.readline(_LINE_CHUNK)
                if not line:
                    if packed:
                        archive.check_eof()
                        self._close_archive(slot)
                    if until is not None and state["offset"] < until:
                        raise OSError("rollout changed during identity replay")
                    return spent, True
                spent += len(line)
                ends = line.endswith(b"\n")
                if not packed and not ends and len(line) < _LINE_CHUNK:
                    # A writer may be in the middle of appending a JSON line.
                    return spent, True
                state["offset"] += len(line)
                if packed:
                    archive.offset += len(line)
                if not state.get("skip") and (ends or len(line) < _LINE_CHUNK):
                    _record(line, state, emit, quotas, tag)
                else:
                    # Compaction records can contain megabytes of replacement
                    # history. Match only their response ID, never buffer the body.
                    if not state.get("skip"):
                        last = state.pop("last_event_id", None)
                        if _COMPACT_HEADER.match(line):
                            state.pop("pending_kind", None)
                            state.pop("pending_turn", None)
                            if tag and last:
                                state["compact_id"] = last
                    if state.get("compact_id"):
                        match = _COMPACT_ID.search(line)
                        if match and match[1].decode("utf-8", "replace") == state["compact_id"] and tag:
                            tag(state.pop("compact_id"), "compaction")
                        elif ends:
                            state.pop("compact_id")
                state["skip"] = not ends
            return spent, False
        finally:
            if not packed and file is not None:
                file.close()

    def _backfill_sessions(self, sink, quotas):
        # Keep the committed live cursor intact. An archive replay has its own
        # decompressor and checkpoint; ordinary appends always run first.
        budget = _REPLAY_BYTES
        deadline = time.monotonic() + _REPLAY_SECONDS
        ready = 0
        for path in sorted(self.replays, key=lambda p: self.inventory[p][3], reverse=True):
            if budget <= 0 or time.monotonic() >= deadline:
                return True
            key = "rollout/" + str(path.relative_to(self.root))
            state = sink.get(key) or {}
            replay = state.get("identity_replay")
            if replay is None:
                self.replays.discard(path)
                continue
            if state.get("signature") != list(self.inventory[path]):
                # The live parser must handle replacement/truncation before a
                # replay may consume the updated file.
                continue
            if replay.get("retry_at", 0) > time.time():
                continue

            def restore(event):
                if not replay.get("tags_only"):
                    sink.identify(event)
                if "output_kind" in event and not replay.get("turns_only"):
                    sink.tag(event["id"], event["output_kind"])
                if "turn_id" in event:
                    sink.turn(event["id"], event["turn_id"])

            try:
                used, done = self._read(path, replay, budget, deadline, restore,
                                        None if replay.get("tags_only") else quotas,
                                        until=state["offset"], tag=None if replay.get("turns_only") else sink.tag)
                budget -= used
            except (OSError, EOFError):
                self._close_archive("history_archive")
                replay["retry_at"] = time.time() + 60
                done = False
            else:
                replay.pop("retry_at", None)
                ready += not done
            if done:
                del state["identity_replay"]
                state["mixed_history"] = bool(replay.get("mixed_history"))
                # The upgrade may have interrupted a call before its usage record.
                for field in _OUTPUT_STATE + _TURN_STATE:
                    if field in replay:
                        state[field] = replay[field]
                    else:
                        state.pop(field, None)
            sink.set(key, state)
        return bool(ready)

    def poll(self, sink):
        changed = self._refresh()
        quotas = {}
        start = time.monotonic()
        budget = _READ_BUDGET
        pending = [p for p, sig in self.inventory.items() if self.finished.get(p) != sig]
        pending.sort(key=lambda p: self.inventory[p][3], reverse=True)
        completed = set()
        for path in pending:
            if budget <= 0 or time.monotonic() >= start + _LOOP_SECONDS:
                break
            sig = self.inventory[path]
            key = "rollout/" + str(path.relative_to(self.root))
            state = sink.get(key) or {}
            # Reset on rotation, truncation, or same-size replacement. Archive byte
            # offsets are uncompressed and do not correspond to its on-disk size.
            prev = state.get("signature", [])
            if (list(sig[:2]) != prev[:2] or sig[2] < prev[2] or
                    (list(sig[3:]) != prev[3:] and (sig[2] == prev[2] or path.suffix == ".zst"))):
                state = {"offset": 0}
            initializing = not state.get("identity_v1") or not state.get("output_v1") or not state.get("turn_v1")
            if initializing:
                if state["offset"]:
                    tags_only = bool(state.get("identity_v1") and "identity_replay" not in state)
                    state["identity_replay"] = {"offset": 0, "tags_only": tags_only,
                                                "turns_only": bool(tags_only and state.get("output_v1"))}
                    if not tags_only:
                        state["mixed_history"] = True
                state["identity_v1"] = True
                state["output_v1"] = True
                state["turn_v1"] = True
                sink.set(key, state)
            if "identity_replay" in state:
                self.replays.add(path)
            if state.get("done") and prev == list(sig):
                if not state.get("error"):
                    if initializing:
                        completed.add(path)
                    else:
                        self.finished[path] = sig
                    continue
                if state.get("retry_at", 0) > time.time():
                    self.errors.add(path)
                    completed.add(path)
                    continue
            try:
                used, done = self._read(path, state, budget, start + _LOOP_SECONDS, sink.event, quotas,
                                        tag=sink.tag)
                budget -= used
                self.errors.discard(path)
                state.pop("error", None)
                state.pop("retry_at", None)
            except (OSError, EOFError):
                if self.archive and self.archive.path == path:
                    self._close_archive("archive")
                self.errors.add(path)
                state["error"] = True
                state["retry_at"] = time.time() + 60
                done = True
            state.update(signature=list(sig), done=done)
            sink.set(key, state)
            if done:
                # Trust the in-memory completion cache only after the next poll
                # observes this checkpoint in the committed database.
                completed.add(path)
        replaying = self._backfill_sessions(sink, quotas)
        for snapshot in quotas.values():
            sink.quota(snapshot)
        if not self.inventory:
            return dict(state="missing", detail="未发现 Codex 会话日志", logs_changed=changed)
        remaining = sum(self.finished.get(p) != sig and p not in completed
                        for p, sig in self.inventory.items())
        detail = []
        if remaining:
            detail.append(f"正在补录 {remaining} 个日志")
        if replaying:
            detail.append("正在补录历史调用信息")
        if self.errors:
            detail.append(f"{len(self.errors)} 个日志未能读取（压缩历史需要 zstd）")
        return dict(state="partial" if detail else "ok", backlog=remaining or int(replaying), logs_changed=changed,
                    detail="，".join(detail) or "正在跟踪 Codex 会话日志")


def reset():
    global _WATCHER
    if _WATCHER is not None:
        _WATCHER._close_archive()
        _WATCHER = None


def collect(sink):
    global _WATCHER
    root = _codex_home()
    if _WATCHER is None or _WATCHER.root != root:
        reset()
        _WATCHER = _Watcher(root)
    return _WATCHER.poll(sink)
