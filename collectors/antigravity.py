"""Read Antigravity transcripts, conversation names, and quota reports."""
from contextlib import closing
from datetime import datetime
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import threading
import time


CLI_MIN_VERSION = (1, 5, 22)
QUOTA_INTERVAL = 300
WINDOW_MINUTES = {"5h": 300, "weekly": 10080}
MAX_LINE = 8 * 1024 * 1024
SCAN_BYTES = 8 * 1024 * 1024
SCAN_SECONDS = 0.4


def _roots():
    base = Path.home() / ".gemini"
    return [base / name for name in ("antigravity", "antigravity-ide", "antigravity-cli")]


def session_names(ids):
    """Look up only named conversations from Antigravity's local title index."""
    pending = {ident for ident in ids if isinstance(ident, str) and ident}
    names = {}
    for root in _roots():
        if not pending:
            break
        path = root / "conversation_summaries.db"
        try:
            if not path.is_file():
                continue
            # Open a live WAL read-only with its existing sidecars. For a
            # checkpointed DB, immutable mode avoids creating new sidecars.
            live_wal = path.with_name(path.name + "-wal").is_file()
            shared_memory = path.with_name(path.name + "-shm").is_file()
            if live_wal and not shared_memory:
                continue
            mode = "?mode=ro" if live_wal else "?mode=ro&immutable=1"
            with closing(sqlite3.connect(path.as_uri() + mode, uri=True, timeout=0.05)) as db:
                ordered = sorted(pending)
                for offset in range(0, len(ordered), 250):
                    batch = ordered[offset:offset + 250]
                    slots = ",".join("?" for _ in batch)
                    rows = db.execute("SELECT conversation_id,title FROM conversation_summaries "
                                      f"WHERE conversation_id IN ({slots})", batch)
                    for ident, title in rows:
                        if isinstance(title, str) and title.strip():
                            names[ident] = title.strip()
                            pending.discard(ident)
        except (OSError, sqlite3.Error):
            continue
    return names


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        # Python 3.9 only accepts milliseconds or microseconds. The CLI
        # can emit an RFC 3339 timestamp with nanosecond precision.
        if "." in value:
            value = re.sub(r"\.\d+(?=Z|[+-]\d{2}:\d{2}$)",
                           lambda m: m[0][:7].ljust(7, "0"), value)
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def session_from_event_id(event_id, ts):
    """Reverse only the exact key written by the transcript collector."""
    parts = event_id.split("/")
    if (len(parts) == 3 and re.fullmatch(r"0|[1-9][0-9]{0,18}", parts[1])
            and int(parts[1]) < 2**63 and _timestamp(parts[2]) == ts):
        return parts[0]
    return None


def _record(row, session):
    if not isinstance(row, dict) or row.get("status") not in ("DONE", "ERROR"):
        return None
    raw_input = _count(row.get("input_tokens"))
    cached = _count(row.get("cache_read_tokens"))
    written = _count(row.get("cache_write_tokens"))
    output = _count(row.get("output_tokens"))
    total = _count(row.get("total_tokens"))
    has_usage = any(n is not None for n in (raw_input, cached, written, output, total))
    completed_response = (row.get("source") == "MODEL" and row.get("status") == "DONE"
                          and row.get("type") == "PLANNER_RESPONSE")
    if not has_usage and not completed_response:
        return None
    ts = _timestamp(row.get("created_at"))
    step = _count(row.get("step_index"))
    if ts is None or step is None:
        return None
    # The transcript reports uncached input and cache reads separately. In
    # real responses cache reads frequently exceed the entire uncached input.
    input_total = None
    if raw_input is not None and cached is not None and written in (None, 0):
        input_total = _count(raw_input + cached)
    model = row.get("model")
    event = {
        # Rewinding a conversation reuses step indices with new creation times.
        "id": f"{session}/{step}/{row['created_at']}",
        "ts": ts, "session_id": session, "model": model if isinstance(model, str) and model else None,
        "tier": None, "input_tokens": input_total, "uncached_input_tokens": raw_input,
        "cached_tokens": cached,
        "output_tokens": output, "reasoning_tokens": _count(row.get("thinking_tokens")),
        "cache_write_tokens": written, "total_tokens": total,
    }
    if row.get("type") == "CHECKPOINT":
        event["output_kind"] = "compaction"
    elif row.get("source") == "MODEL" and row.get("type") == "PLANNER_RESPONSE":
        text, tools = row.get("content"), row.get("tool_calls")
        if isinstance(text, str) and text.strip():
            event["output_kind"] = "message"
        elif isinstance(tools, list) and any(isinstance(tool, dict) for tool in tools):
            event["output_kind"] = "tool_call"
    return event


def _advance_turn(row, state, event):
    """Carry only step identity across polls, never prompt or reply text."""
    step = _count(row.get("step_index")) if isinstance(row, dict) else None
    if step is None:
        state.clear()
        return
    if step != state.get("step", -1) + 1:
        # A missing step or a rewind can replace the active user request.
        state.clear()
    state["step"] = step
    kind = row.get("type")

    def identity(prefix):
        stamp = hashlib.blake2b(row["created_at"].encode(), digest_size=12).hexdigest()
        return f"ag-{prefix}-{step}-{stamp}"

    if kind == "USER_INPUT":
        state.pop("id", None)
        state.pop("system", None)
        if row.get("source") == "USER_EXPLICIT" and _timestamp(row.get("created_at")) is not None:
            state["id"] = identity("user")
    elif step == 0 and kind == "SYSTEM_MESSAGE" and row.get("source") == "SYSTEM_SDK":
        state["system"] = True
    if not event:
        return
    if state.get("system") and "id" not in state:
        state["id"] = identity("task")
    event["turn_id"] = state.get("id") or identity("single")
    # An SDK-only transcript has no user requests. A text response with no
    # pending tools ends the current task; never merge later background work.
    if state.get("system") and event.get("output_kind") == "message" and not row.get("tool_calls"):
        state.pop("id", None)


def _anchor(stream, offset):
    start = max(0, offset - 96)
    stream.seek(start)
    return hashlib.blake2b(stream.read(offset - start), digest_size=12).hexdigest()


class _Budget:
    def __init__(self):
        self.remaining = SCAN_BYTES
        self.deadline = time.monotonic() + SCAN_SECONDS

    def available(self):
        return self.remaining > 0 and time.monotonic() < self.deadline


def _read_transcript(path, st, sink, budget):
    session = path.parents[2].name
    key = "transcript/" + str(path)
    previous = sink.get(key, {})
    signature = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]
    unchanged = signature == previous.get("signature")
    if unchanged and not previous.get("pending") and previous.get("turn_replay", True) is None:
        return previous.get("skipped", 0), False
    if not budget.available():
        return previous.get("skipped", 0), True
    with path.open("rb") as stream:
        offset = previous.get("offset", 0)
        old_sig = previous.get("signature", [])
        appended = (old_sig[:2] == signature[:2] and old_sig[2] < st.st_size and
                    offset <= st.st_size and previous.get("anchor") == _anchor(stream, offset))
        resume = unchanged or appended
        cursor = previous.copy() if resume else {}
        # Upgrade older cursors without re-emitting usage. Follow the live
        # tail first, then let a budgeted replay catch up to its exact offset.
        if "turn_replay" not in cursor:
            tag_limit = offset if cursor.pop("kind_replay", True) is not None else 0
            cursor["turn_replay"] = {"tag_limit": tag_limit} if resume and offset else None
        _read_rows(stream, session, sink, budget, cursor, st.st_size)
        cursor.update(signature=signature, anchor=_anchor(stream, cursor["offset"]))
        replay = cursor["turn_replay"]
        if replay and budget.available():
            _read_rows(stream, session, sink, budget, replay, cursor["offset"], metadata_only=True)
            if not replay["pending"]:
                cursor["turn"] = replay["turn"]
                cursor["turn_replay"] = None
        sink.set(key, cursor)
    return cursor["skipped"], cursor["pending"] or bool(cursor["turn_replay"])


def _read_rows(stream, session, sink, budget, cursor, limit, *, metadata_only=False):
    stream.seek(cursor.get("offset", 0))
    turn = cursor.setdefault("turn", {})
    skipped = cursor.get("skipped", 0)
    discarding = cursor.get("discarding", False)
    end = stream.tell()
    partial_line = False
    while end < limit and budget.available():
        # Finish a normal row even when it crosses the scan budget. For
        # oversized rows, resume discarding at the saved byte offset.
        line = stream.readline(128 * 1024 if discarding else MAX_LINE + 1)
        budget.remaining -= len(line)
        if not line:
            partial_line = True
            break
        if discarding or len(line) > MAX_LINE:
            turn.clear()
            if not discarding:
                skipped += 1
            discarding = not line.endswith(b"\n")
            end = stream.tell()
            continue
        if not line.endswith(b"\n"):
            # A writer can be between two writes to the same JSON line.
            partial_line = True
            break
        end = stream.tell()
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            skipped += 1
            turn.clear()
            continue
        event = _record(row, session)
        _advance_turn(row, turn, event)
        if event is not None:
            if metadata_only:
                sink.turn(event["id"], event["turn_id"])
                if end <= cursor["tag_limit"] and "output_kind" in event:
                    sink.tag(event["id"], event["output_kind"])
            else:
                # An in-flight request may have started before this upgrade.
                # Wait for its actual input instead of assigning a guessed ID.
                if cursor.get("turn_replay") and event["turn_id"].startswith("ag-single-"):
                    event.pop("turn_id")
                sink.event(event)
    pending = not partial_line and end < limit
    cursor.update(offset=end, pending=pending, discarding=discarding, skipped=skipped)


def _agy_binary():
    # A Finder-launched app normally has a shorter PATH than a login shell.
    candidates = (shutil.which("agy"), Path.home() / ".local/bin/agy",
                  Path("/opt/homebrew/bin/agy"), Path("/usr/local/bin/agy"))
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate).resolve()
        # An old IDE installed a launcher with the same name; invoking it opens a window.
        if path.is_file() and os.access(path, os.X_OK) and ".app/Contents/" not in str(path):
            return str(path)
    return None


def _desktop_hub():
    """Use only the desktop app's own local service registration."""
    for root in _roots():
        if root.name != "antigravity":
            continue
        try:
            return max((root / "daemon").glob("hub_*.json"), key=lambda p: p.lstat().st_mtime, default=None)
        except OSError:
            return None


def _hub_listening(pid, port):
    # A stale registration may point at a port since reused by a different app.
    info = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-iTCP:" + str(port), "-sTCP:LISTEN", "-Fcn"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2, check=True,
    ).stdout.splitlines()
    return b"clanguage_server" in info and f"n127.0.0.1:{port}".encode() in info


def _desktop_rows(hub, force):
    """Read quota groups only. The local handshake stays in this worker."""
    try:
        st = hub.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077 or st.st_size > 8192:
            return []
        config = json.loads(hub.read_bytes())
        pid, port, token = config["pid"], config["httpPort"], config["csrfToken"]
        if (type(pid) is not int or pid <= 0 or type(port) is not int or not 0 < port < 65536
                or hub.name != f"hub_{port}.json" or not isinstance(token, str) or not token
                or not _hub_listening(pid, port)):
            return []
        # Direct loopback only, no proxy or redirects.
        with closing(HTTPConnection("127.0.0.1", port, timeout=4)) as client:
            client.request("POST", "/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary",
                           b'{"forceRefresh":true}' if force else b"{}",
                           {"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                            "X-Codeium-Csrf-Token": token})
            reply = client.getresponse()
            if reply.status != 200:
                return []
            body = reply.read(262145)
            if len(body) > 262144:
                return []
        return list(_quota_rows(json.loads(body), time.time()))
    except (OSError, HTTPException, subprocess.SubprocessError, ValueError, KeyError, TypeError, RecursionError):
        return []


def _number(value):
    if type(value) is int and 0 <= value < 2**63:
        return value
    if type(value) is float and math.isfinite(value) and value >= 0:
        return value
    return None


def _quota_rows(payload, now):
    """Keep the same history keys for desktop Connect JSON and CLI command.data."""
    if not isinstance(payload, dict):
        return
    command = payload.get("command")
    data = command.get("data") if isinstance(command, dict) else payload.get("response")
    if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
        return
    for group in data["groups"]:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            continue
        group_name = group.get("displayName") or group.get("name") or group.get("label") or group.get("id")
        for bucket in group["buckets"]:
            if not isinstance(bucket, dict) or bucket.get("disabled") is True:
                continue
            name = bucket.get("displayName") or bucket.get("name") or bucket.get("window") or bucket.get("id")
            ident = bucket.get("bucketId") or bucket.get("id") or name
            if not isinstance(ident, str) or not isinstance(name, str):
                continue
            fraction = _number(bucket.get("remainingFraction", bucket.get("remaining_fraction")))
            if "remainingFraction" in bucket and fraction is not None and fraction <= 1:
                # Connect prints the shortest float32 decimal. Restore CLI precision so
                # switching sources doesn't create an artificial drop in the forecast.
                fraction = struct.unpack("f", struct.pack("f", fraction))[0]
            percent = fraction * 100 if fraction is not None and fraction <= 1 else None
            amount = bucket.get("remainingAmount", bucket.get("remaining_amount"))
            if isinstance(amount, str) and re.fullmatch(r"[0-9]{1,19}", amount):
                amount = int(amount)  # Connect JSON represents int64 as a decimal string.
            amount = _number(amount)
            if percent is None and amount is None:
                continue
            label = f"{group_name} · {name}" if group_name else name
            yield {"id": f"quota/{group.get('id') or group_name or ''}/{ident}",
                   "label": label, "remaining_percent": percent, "remaining_amount": amount,
                   "unit": bucket.get("unit") if isinstance(bucket.get("unit"), str) else None,
                   "ts": now, "reset_at": _timestamp(bucket.get("resetTime", bucket.get("reset_time"))),
                   "window_minutes": WINDOW_MINUTES.get(str(bucket.get("window")))}


def _run_agy(executable, *arguments):
    return subprocess.run(
        [executable, *arguments], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, cwd="/", timeout=12, check=True,
        env={**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"},
    ).stdout


def _fetch_quota(executable, results):
    rows = []
    try:
        # Legacy CLIs also accept bare text as an agent prompt. Verify support
        # before sending the 'usage' subcommand so our checks never start a turn.
        version = re.search(rb"\bv?(\d+)\.(\d+)\.(\d+)\b", _run_agy(executable, "--version"))
        if not version or tuple(map(int, version.groups())) < CLI_MIN_VERSION:
            detail = "额度需 agy CLI 1.5.22 或更高版本"
        else:
            payload = json.loads(_run_agy(executable, "usage", "--json"))
            rows = list(_quota_rows(payload, time.time()))
            detail = "额度每 5 分钟刷新" if rows else "agy 未返回可识别的额度桶"
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        detail = "额度读取失败，可在终端运行 agy usage --json 检查登录及网络"
    results.put((executable, rows, detail))


class _QuotaPoller:
    """Keep both quota lookups off the transcript collector and SQLite thread."""
    def __init__(self):
        self.pending = None
        self.pending_hub = None
        self.discard = False

    def pause(self):
        # A CLI query already in flight may finish while this source is paused.
        # Drain it on resume without committing its reply or starting two CLIs.
        self.discard = self.pending is not None

    def poll(self, sink, *, force=False, wake=None):
        hub = _desktop_hub()
        hub_name = hub.name if hub else None
        executable = _agy_binary()
        old = sink.get("agy_quota_check", {})
        self.success_at = old.get("success_at", old.get("at") if old.get("ok") else None)
        if self.pending is not None:
            try:
                binary, rows, detail = self.pending.get_nowait()
            except queue.Empty:
                return bool(old.get("ok")), "正在查询 Antigravity 账号额度"
            self.pending = None
            if executable == binary and hub == self.pending_hub and not self.discard:
                for row in rows:
                    sink.quota(row)
                ok = bool(rows)
                now = time.time()
                if ok:
                    self.success_at = now
                sink.set("agy_quota_check", {"at": now, "binary": binary, "hub": hub_name,
                                             "success_at": self.success_at, "ok": ok, "detail": detail})
                return ok, detail
            self.discard = False
        if not hub and not executable:
            return False, "请打开并登录 Antigravity 桌面版，或使用 agy CLI 1.5.22 及以上版本"
        if (not force and old.get("binary") == executable and old.get("hub") == hub_name
                and 0 <= time.time() - old["at"] < QUOTA_INTERVAL):
            return old["ok"], old["detail"]
        results = queue.Queue(maxsize=1)

        def query():
            try:
                rows = _desktop_rows(hub, force) if hub else []
                if rows:
                    results.put((executable, rows, "已通过 Antigravity 桌面版读取额度，每 5 分钟刷新"))
                elif executable:
                    _fetch_quota(executable, results)
                else:
                    results.put((None, [], "桌面版额度读取失败，请确认已登录 Antigravity 后点「同步」"))
            except Exception:
                # A malformed reply must not leave all later syncs waiting forever.
                results.put_nowait((executable, [], "额度查询异常，请重试"))
            finally:
                # Publish promptly even when the configured scan interval is 5 min.
                if wake is not None:
                    wake.set()

        threading.Thread(target=query, name="Antidex-agy-quota", daemon=True).start()
        self.pending, self.pending_hub = results, hub
        return bool(old.get("ok")), "正在查询 Antigravity 账号额度"


_QUOTA = _QuotaPoller()


def pause():
    _QUOTA.pause()


def collect(sink, *, force_quota=False, wake=None):
    roots = _roots()
    sources = []
    errors = 0
    for root in roots:
        try:
            for folder in (root / "brain").glob("*/.system_generated/logs"):
                # Prefer the truncated transcript; the full log is a parallel
                # copy with the same step metadata and much larger tool payloads.
                for name in ("transcript.jsonl", "transcript_full.jsonl"):
                    path = folder / name
                    if path.is_file():
                        sources.append((path.stat(), path))
                        break
        except OSError:
            errors += 1
    skipped = 0
    backlog = 0
    budget = _Budget()
    for st, path in sorted(sources, key=lambda entry: -entry[0].st_mtime_ns):
        try:
            count, pending = _read_transcript(path, st, sink, budget)
            skipped += count
            backlog += int(pending)
        except OSError:
            errors += 1
    quota_ok, detail = _QUOTA.poll(sink, force=force_quota, wake=wake)
    quota = dict(state="pending" if _QUOTA.pending is not None else "ok" if quota_ok else "error",
                 success_at=_QUOTA.success_at, detail=detail)
    if sources:
        detail = f"正在监测 {len(sources)} 份会话日志。{detail}"
    else:
        detail = f"等待含 token 用量的会话日志。{detail}"
    if backlog:
        detail += f"。{backlog} 份日志正在补录"
    if errors:
        detail += f"。{errors} 处日志暂时无法读取"
    if skipped:
        detail += f"。{skipped} 行日志损坏或超出大小限制"
    state = "ok" if sources and quota_ok and not (errors or skipped or backlog) else "partial"
    if not sources and not quota_ok and not any(root.is_dir() for root in roots) and not errors:
        state = "missing"
    return {"state": state, "detail": detail, "backlog": backlog, "quota": quota}
