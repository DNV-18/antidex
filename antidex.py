#!/usr/bin/env python3
"""Antidex local dashboard and background collector."""
import argparse
import codecs
import csv
from contextlib import closing
from datetime import date, datetime
import fcntl
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import islice
import json
import math
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
import uuid
import webbrowser

from collectors import antigravity, call_detail, codex, codex_resets
import pricing
import rate_updates
import storage


ROOT = Path(__file__).resolve().parent
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/turn": ("turn.html", "text/html; charset=utf-8"),
          "/turn.css": ("turn.css", "text/css; charset=utf-8"),
          "/turn.js": ("turn.js", "text/javascript; charset=utf-8"),
          "/markdown.js": ("markdown.js", "text/javascript; charset=utf-8"),
          "/format.js": ("format.js", "text/javascript; charset=utf-8"),
          "/settings": ("settings.html", "text/html; charset=utf-8"),
          "/style.css": ("style.css", "text/css; charset=utf-8"),
          "/dropdown.css": ("dropdown.css", "text/css; charset=utf-8"),
          "/dropdown.js": ("dropdown.js", "text/javascript; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/virtual-list.js": ("virtual-list.js", "text/javascript; charset=utf-8"),
          "/call-detail.js": ("call-detail.js", "text/javascript; charset=utf-8"),
          "/monitor.js": ("monitor.js", "text/javascript; charset=utf-8"),
          "/settings.css": ("settings.css", "text/css; charset=utf-8"),
          "/settings.js": ("settings.js", "text/javascript; charset=utf-8"),
          "/logo.svg": ("logo.svg", "image/svg+xml"),
          "/codex.svg": ("codex.svg", "image/svg+xml"),
          "/antigravity.svg": ("antigravity.svg", "image/svg+xml"),
          "/favicon.ico": ("logo.svg", "image/svg+xml")}
COLLECTORS = {"codex": codex.collect, "antigravity": antigravity.collect}
CODEX_IDLE_SECONDS = 30 * 60
RESET_PREVIEW = "/api/quotas/reset/preview"
RESET_CONFIRM = "/api/quotas/reset/confirm"
CALL_DETAIL = "/api/call-detail"
CALL_PART = "/api/call-part"
TURN_USAGE = "/api/turn"
TURN_TEXT = "/api/turn-text"
MONITOR_FIELDS = {"provider", "start", "end", "period", "group", "bucket_start", "bucket_end",
                  "sort", "view", "session", "family", "search"}


def add_session_names(result, selected_session=False):
    sessions = result.get("sessions", result.get("turns"))
    if sessions is None:
        # The first detail page describes a single session. Use a row from
        # the ledger so the lookup always corresponds to a visible call.
        if not selected_session or "summary" not in result or not result["events"]:
            return
        sessions = result["events"][:1]
    for provider, source in (("codex", codex), ("antigravity", antigravity)):
        rows = [row for row in sessions if row["provider"] == provider and row.get("session_id")]
        if not rows:
            continue
        try:
            names = source.session_names({row["session_id"] for row in rows})
        except (OSError, ValueError, sqlite3.Error):
            continue
        for row in rows:
            title = names.get(row["session_id"])
            if isinstance(title, str):
                title = " ".join(title.split())[:300].encode("utf-8", "replace").decode("utf-8")
                if title:
                    if "sessions" in result or "turns" in result:
                        row["session_name"] = title
                    if selected_session:
                        result["session_name"] = title


def session_search(db, params):
    """Resolve names at read time. Only provider/ID pairs reach the ledger."""
    if "search" not in params:
        return
    search = params.pop("search")
    if params.get("view") != "sessions" or len(search) > 120:
        raise ValueError("会话搜索限 120 个字符")
    term = search.strip().casefold()
    if not term:
        return
    sessions = [dict(provider=p, session_id=s) for p, s in storage.session_keys(db, params.get("provider", "all"))]
    add_session_names({"sessions": sessions})
    params["session_keys"] = [(r["provider"], r["session_id"]) for r in sessions
                              if term in r["session_id"].casefold() or term in r.get("session_name", "").casefold()]


def csv_value(value):
    # Quoting alone does not prevent spreadsheet formula execution.
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + value
    if isinstance(value, float):
        return format(value, ".15g")
    return value


def export_csv(db, params, stream):
    sessions = params.get("view") == "sessions"
    rows = iter(storage.export_rows(db, **params))
    rate = storage.settings(db)["usd_cny"]
    writer = csv.writer(stream)
    common = ["总 Token", "API 等价美元", "美元兑人民币", "API 等价人民币"]
    if sessions:
        writer.writerow(["来源", "会话 ID", "会话名称", "首次调用", "末次调用", "调用次数",
                         "已记录用量次数", "可估价次数", *common])
    else:
        writer.writerow(["来源", "会话 ID", "调用 ID", "调用时间", "模型", "速度档位", "输入 Token（含缓存）",
                         "未缓存输入", "缓存读取", "缓存写入", "输出 Token", "推理 Token", *common, "未计价原因"])

    def stamp(ts):
        return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="milliseconds")

    while True:
        batch = list(islice(rows, 500))
        if not batch:
            break
        if sessions:
            add_session_names({"sessions": batch})
        for row in batch:
            cny = row["estimated_cny"]
            line = [row["provider"], row["session_id"]]
            if sessions:
                line.extend([row.get("session_name"), stamp(row["first_ts"]), stamp(row["last_ts"]), row["calls"],
                             row["token_calls"], row["priced_calls"], row["tokens"]])
            else:
                line.extend([row["id"], stamp(row["ts"]), row["model"], row["tier"], row["input_tokens"],
                             row["uncached_input_tokens"], row["cached_tokens"], row["cache_write_tokens"],
                             row["output_tokens"], row["reasoning_tokens"], row["total_tokens"]])
            line.extend([None if cny is None else cny / rate, rate, cny])
            if not sessions:
                line.append(row["price_reason"])
            writer.writerow(map(csv_value, line))


def pricing_gaps(db):
    rows = db.execute("""SELECT provider, model, tier, price_reason AS reason,
        count(*) AS calls, sum(total_tokens) AS tokens FROM events WHERE usd IS NULL
        GROUP BY provider,model,tier,price_reason ORDER BY calls DESC,provider,model,tier,price_reason""")
    groups = [dict(row) for row in rows]
    return {"calls": sum(row["calls"] for row in groups), "groups": groups}


def add_price_details(db, events):
    priced = [row for row in events if row["estimated_cny"] is not None]
    if not priced:
        return
    rate, rates = storage.settings(db)["usd_cny"], rate_updates.current(db)
    for row in priced:
        result = pricing.estimate(row, rate, rates=rates, details=True)
        if result.get("breakdown") and math.isclose(result["cny"], row["estimated_cny"], abs_tol=1e-12):
            row.update(breakdown=result["breakdown"], usd_cny=rate)


class QuotaSync:
    """A single manual request can span both independently scheduled collectors."""
    def __init__(self):
        self.lock = threading.Lock()
        self.requested_at = None
        self.panel_updated_at = None
        self.pending = set()
        self.sources = {}
        self.reset_credits = codex_resets.Reader()

    def request(self, enabled):
        with self.lock:
            if self.pending:
                return False
            self.requested_at = time.time()
            self.pending = set(enabled)
            if "codex" in self.pending:
                self.reset_credits.read(force=True)
            return True

    def requested(self, provider):
        with self.lock:
            return provider in self.pending

    def record(self, provider, requested, status):
        with self.lock:
            self.sources[provider] = status
            if status["state"] in ("ok", "partial") and "scanned_at" in status:
                self.panel_updated_at = max(self.panel_updated_at or 0, status["scanned_at"])
            if provider == "codex" and status["state"] == "paused":
                self.reset_credits.pause()
            # A scan started before the button was pressed cannot resolve it.
            if requested and status["state"] != "pending":
                self.pending.discard(provider)

    def status(self):
        with self.lock:
            return dict(requested_at=self.requested_at, pending=sorted(self.pending),
                        sources=self.sources.copy(), panel_updated_at=self.panel_updated_at)


def sync_quotas(server):
    with closing(storage.connect(server.db_path)) as db:
        prefs = storage.settings(db)
    enabled = [p for p in COLLECTORS if prefs[p + "_enabled"]]
    if server.quota_sync.request(enabled):
        for provider in enabled:
            server.wake[provider].set()
    return server.quota_sync.status()


def save_reset_limits(path, limits):
    """A successful redemption is final even if the quota read or local save fails."""
    if not limits:
        return False
    try:
        with closing(storage.connect(path)) as db:
            sink = storage.Sink(db, "codex")
            for window in codex.account_snapshots(limits, time.time()):
                sink.quota(window)
            return bool(sink.quotas) and sink.commit(None, require_enabled=True)
    except (sqlite3.Error, ValueError, OverflowError, OSError):
        return False


def reset_action(server, path, body):
    """One short-lived preview per menu, never queue or retry a redemption."""
    if not server.reset_lock.acquire(blocking=False):
        return 409, {"error": "正在处理上一次操作，请稍后核对重置卡。"}
    try:
        with closing(storage.connect(server.db_path)) as db:
            if not storage.settings(db)["codex_enabled"]:
                server.reset_preview = None
                return 409, {"error": "Codex 采集已暂停，未使用重置卡。"}
        reader = server.quota_sync.reset_credits
        if path == RESET_PREVIEW:
            if body:
                raise ValueError("核对重置卡无需参数")
            server.reset_preview = None
            public, target = codex_resets.preview()
            if public["outcome"] == "ready" and target:
                token = str(uuid.uuid4())
                server.reset_preview = (token, target, time.monotonic() + 60)
                return 200, dict(public, token=token)
            if public["outcome"] == "noCredit":
                reader.pause()
            return 200, public
        if body.keys() != {"token"} or not isinstance(body["token"], str):
            raise ValueError("请先核对重置卡")
        attempt = server.reset_preview
        if not attempt or attempt[0] != body["token"] or time.monotonic() >= attempt[2]:
            return 409, {"error": "确认已失效，请重新核对额度和重置卡。"}
        # Invalidate before sending. The same UUID identifies this attempt to Codex.
        server.reset_preview = None
        outcome, limits = codex_resets.consume(attempt[1], attempt[0])
        reader.pause()  # Drop pre-action snapshots and any older in-flight reads.
        refreshed = outcome == "reset" and save_reset_limits(server.db_path, limits)
        return 200, {"outcome": outcome, "refreshed": refreshed}
    finally:
        server.reset_lock.release()


def scan_loop(provider, path, stop, wake, quota_sync=None):
    quota_sync = quota_sync or QuotaSync()
    idle_samples = 0
    last_interval = None
    scheduled = False
    with closing(storage.connect(path)) as db:
        while not stop.is_set():
            wake.clear()
            if stop.is_set():
                break
            started = time.monotonic()
            requested = quota_sync.requested(provider)
            delay = storage.DEFAULT_SETTINGS["refresh_seconds"]
            sink = storage.Sink(db, provider)
            try:
                prefs = storage.settings(db)
                if not prefs[provider + "_enabled"]:
                    if provider == "codex":
                        codex.reset()
                        idle_samples = 0
                        scheduled = False
                    else:
                        antigravity.pause()
                    quota_sync.record(provider, requested, dict(state="paused"))
                    wake.wait()
                    continue
                delay = prefs["refresh_seconds"]
                options = dict(force_quota=requested, wake=wake) if provider == "antigravity" else {}
                status = COLLECTORS[provider](sink, **options)
                if provider == "codex":
                    changed = status.pop("logs_changed", False) or bool(status.get("backlog"))
                    if changed or last_interval != delay:
                        idle_samples = 0
                    elif scheduled and not requested:
                        idle_samples += 1
                    last_interval = delay
                    for window in quota_sync.reset_credits.take_windows(changed=changed):
                        sink.quota(window)
                if sink.commit(status, require_enabled=True):
                    result = dict(status.get("quota", status), scanned_at=time.time())
                    if provider == "codex" and idle_samples * delay >= CODEX_IDLE_SECONDS:
                        idle_samples = 0
                        quota_sync.reset_credits.read(idle_wake=wake)
                else:
                    result = dict(state="paused")
                    idle_samples = 0
                quota_sync.record(provider, requested, result)
                if status.get("backlog"):
                    # Pace the one-time import by the cost of the previous batch.
                    delay = max(0.15, 1.5 * (time.monotonic() - started))
            except Exception as exc:
                # Never print records, prompts, filesystem contents or credentials.
                db.rollback()
                if provider == "codex":
                    codex.reset()
                    idle_samples = 0
                    quota_sync.reset_credits.take_windows(changed=True)
                print(f"Antidex {provider}: {type(exc).__name__}", file=sys.stderr, flush=True)
                error = dict(state="error", detail=f"本轮读取失败（{type(exc).__name__}），将自动重试")
                quota_sync.record(provider, requested, error)
                with db:
                    storage.store_source(db, provider, error)
            # Manual sync, settings changes, worker completion and fast backfill
            # scans do not represent a full sampling interval.
            scheduled = not wake.wait(delay) and delay == last_interval


class MenuStatusReader:
    """Reuse the summary between menu polls when the SQLite ledger is unchanged."""
    def __init__(self, path):
        self.db = storage.connect(path, check_same_thread=False)
        self.lock = threading.Lock()
        self.key = self.last = self.prefs = None

    def read(self):
        with self.lock, self.db:
            self.db.execute("BEGIN")
            key = (self.db.execute("PRAGMA data_version").fetchone()[0], date.today())
            if self.key != key:
                self.prefs = storage.settings(self.db)
            # A quota can expire without the database changing. Its index lookup is cheap.
            if self.key != key or self.last["menu_display"].startswith("quota"):
                self.last = storage.menu_status(self.db, self.prefs)
                self.key = key
            if self.last["quota_alerts"]:
                return dict(self.last, alerts=storage.current_quota_alerts(self.db, self.prefs))
            return self.last

    def close(self):
        with self.lock:
            self.db.close()


class DashboardServer(ThreadingHTTPServer):
    """Limit accepted work before starting a request thread."""
    max_workers = 16

    def __init__(self, address, handler):
        self._slots = threading.BoundedSemaphore(self.max_workers)
        self.reset_key = self.reset_preview = None
        self.detail_key = None
        self.reset_lock = threading.Lock()
        self.history_cache = storage.HistoryCache()
        super().__init__(address, handler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            # Keep the accept loop responsive even if all workers are busy.
            try:
                request.setblocking(False)
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nRetry-After: 1\r\n"
                                b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "Antidex"
    sys_version = ""
    timeout = 5  # Per-socket I/O timeout, independent of the server's accept loop.

    def log_message(self, fmt, *args):
        pass

    def call_detail(self, params):
        fields = {"provider", "id"}
        if self.path == CALL_PART:
            fields.update(("part", "index", "offset"))
            if (params.get("part") not in ("context", "arguments", "result")
                    or any(type(params.get(k)) is not int or params[k] < 0 for k in ("index", "offset"))):
                raise ValueError("条目标识无效")
        if (params.keys() != fields or params["provider"] not in storage.PROVIDERS
                or not isinstance(params["id"], str) or not params["id"] or not params["id"].isprintable()):
            raise ValueError("调用标识无效")
        # Never take a session, turn, step, timestamp or path from the page.
        with closing(storage.connect(self.server.db_path)) as db:
            db.execute("BEGIN")
            key = (params["provider"], params["id"])
            if self.path in (CALL_DETAIL, CALL_PART):
                events = [dict(r) for r in db.execute("SELECT * FROM events WHERE provider=? AND id=?", key)]
            else:
                events = storage.turn_events(db, *key)
                if events and self.path == TURN_USAGE:
                    first = events[0]
                    number = storage.turn_number(db, first["provider"], first["session_id"], first["turn_id"])
                    add_price_details(db, events)
        if not events:
            return self.reply(404, {"error": "未找到这次调用，请刷新列表。"})
        if self.path == TURN_USAGE:
            result = dict(events=events, turn_number=number)
            title = dict(sessions=[dict(provider=first["provider"], session_id=first["session_id"])])
            add_session_names(title)
            result["session_name"] = title["sessions"][0].get("session_name")
            return self.reply(200, result)
        try:
            if self.path == CALL_PART:
                result = call_detail.read_part(events[0], params["part"], params["index"], params["offset"])
                if result is None:
                    message = {"context": "日志中没有可读取的条目正文。", "arguments": "日志中未记录调用参数。",
                               "result": "日志中暂未找到能与这次工具调用匹配的结果。"}
                    return self.reply(404, {"error": message[params["part"]]})
            elif self.path == TURN_TEXT:
                result = call_detail.read_turn(events)
            else:
                result = call_detail.read(events[0])
            if result is None:
                return self.reply(404, {"error": "本机日志中找不到这次调用的对应内容。"})
            self.reply(200, result)
        except (OSError, ValueError, TypeError, OverflowError, RecursionError, sqlite3.Error):
            # Decoder errors can contain private text or paths.
            self.reply(503, {"error": "暂时无法读取本机日志，请稍后重试。"})

    def export(self, params):
        if (not isinstance(params, dict) or params.keys() - MONITOR_FIELDS or
                any(not isinstance(value, str) for value in params.values())):
            raise ValueError("导出筛选无效")
        # Finish one consistent read before sending any bytes. Larger files
        # spill to a private temporary file, never holding a WAL read while saving.
        with tempfile.SpooledTemporaryFile(max_size=1024*1024) as out:
            with closing(storage.connect(self.server.db_path)) as db:
                db.execute("BEGIN")
                session_search(db, params)
                # Python 3.9's spooled files lack the IOBase methods TextIOWrapper requires.
                export_csv(db, params, codecs.getwriter("utf-8-sig")(out))
            length = out.tell()
            out.seek(0)
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Length", str(length))
            self.send_header("Content-Disposition", 'attachment; filename="Antidex.csv"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            try:
                self.end_headers()
                shutil.copyfileobj(out, self.wfile)
            except OSError:
                pass  # The client may have cancelled the save.

    def reply(self, code, data, mime="application/json; charset=utf-8"):
        if not isinstance(data, bytes):
            data = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; "
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                         "connect-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'")
        try:
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def local(self):
        port = self.server.server_port
        hosts = (f"127.0.0.1:{port}", f"localhost:{port}")
        host = self.headers.get("Host", "")
        if host not in hosts or self.headers.get("Origin") not in (None, "http://" + host):
            self.reply(403, {"error": "仅允许本机面板访问"})
            return False
        return True

    def do_GET(self):
        if not self.local():
            return
        url = urlsplit(self.path)
        if url.path in STATIC:
            file, mime = STATIC[url.path]
            self.reply(200, (ROOT / "web" / file).read_bytes(), mime)
        elif url.path == "/api/health":
            self.reply(200, {"app": "Antidex", "pid": os.getpid()})
        elif url.path in ("/api/settings", "/api/status", "/api/panel-state", "/api/pricing"):
            try:
                if url.path == "/api/status":
                    result = self.server.menu_status.read()
                elif url.path == "/api/pricing":
                    with closing(storage.connect(self.server.db_path)) as db:
                        db.execute("BEGIN")
                        result = dict(rate_updates.catalog(db), unpriced=pricing_gaps(db))
                else:
                    with closing(storage.connect(self.server.db_path)) as db:
                        result = storage.panel_state(db) if url.path == "/api/panel-state" else storage.settings(db)
                self.reply(200, result)
            except sqlite3.Error:
                self.reply(503, {"error": "设置数据库暂时不可用"})
        elif url.path in ("/api/dashboard", "/api/monitor", "/api/quotas"):
            try:
                query = parse_qs(url.query, keep_blank_values=url.path != "/api/dashboard",
                                 max_num_fields=len(MONITOR_FIELDS)+3 if url.path == "/api/monitor" else 10)
                allowed = {"/api/monitor": MONITOR_FIELDS | {"cursor", "limit", "compare"},
                           "/api/quotas": {"date"}}.get(url.path)
                if allowed is not None and (query.keys() - allowed or any(len(v) != 1 for v in query.values())):
                    raise ValueError("查询参数无效")
                params = {k: v[0] for k, v in query.items()}
                # Sample before the first SQLite read so the footer never dates older rows
                # with a scan that finished while this query was running.
                sync = getattr(self.server, "quota_sync", None)
                live = url.path in ("/api/quotas", "/api/monitor") and not {"date", "cursor"} & params.keys()
                status = sync.status() if sync and live else None
                with closing(storage.connect(self.server.db_path)) as db:
                    # A single snapshot keeps totals, charts and paged rows consistent.
                    db.execute("BEGIN")
                    if url.path == "/api/monitor":
                        session_search(db, params)
                        result = storage.monitor(db, cache=getattr(self.server, "history_cache", None), **params)
                        add_price_details(db, result.get("events", []))
                    elif url.path == "/api/quotas":
                        result = storage.quota_overview(db, **params)
                        if status is not None:
                            result["sync"] = status
                            if result["sources"]["codex"]["state"] != "paused":
                                result["reset_credits"] = sync.reset_credits.read()
                    else:
                        result = storage.dashboard(db, params.get("period", "day"), params.get("provider", "all"),
                                                   params.get("date"), int(params.get("offset", 0)))
                if status is not None:
                    result["panel_updated_at"] = status["panel_updated_at"]
                if url.path == "/api/monitor":
                    add_session_names(result, "session" in params)
                self.reply(200, result)
            except (storage.WeekChanged, storage.SessionsChanged) as exc:
                self.reply(409, {"error": str(exc)})
            except (ValueError, OverflowError) as exc:
                self.reply(400, {"error": str(exc)})
            except sqlite3.Error:
                self.reply(503, {"error": "用量数据库暂时不可用"})
        else:
            self.reply(404, {"error": "页面不存在"})

    def do_POST(self):
        if not self.local():
            return
        if self.path not in ("/api/settings", "/api/panel-state", "/api/exchange-rate", "/api/export",
                             "/api/quotas/sync", RESET_PREVIEW, RESET_CONFIRM, CALL_DETAIL, CALL_PART, TURN_USAGE,
                             TURN_TEXT, "/api/pricing/check", "/api/pricing/apply"):
            self.reply(404, {"error": "设置项不存在"})
            return
        if self.headers.get("X-Antidex-Request") != "1" or self.headers.get_content_type() != "application/json":
            self.reply(403, {"error": "请在本机面板中操作"})
            return
        def authorized(header, expected):
            value = self.headers.get(header, "")
            return expected and value.isascii() and hmac.compare_digest(value, expected)

        if self.path in (RESET_PREVIEW, RESET_CONFIRM):
            if not authorized("X-Antidex-Reset", self.server.reset_key):
                return self.reply(403, {"error": "请在 Antidex 菜单栏中操作。"})
        elif self.path in (CALL_DETAIL, CALL_PART, TURN_TEXT):
            if not (authorized("X-Antidex-Detail", self.server.detail_key) or
                    self.path == CALL_DETAIL and authorized("X-Antidex-Panel", self.server.reset_key)):
                return self.reply(403, {"error": "请从 Antidex 菜单栏查看本机日志。"})
        try:
            length = int(self.headers.get("Content-Length", 0))
            position = self.path == "/api/panel-state"
            limit = storage.PANEL_STATE_LIMIT if position or self.path == "/api/export" else 2048
            if not 0 < length <= limit:
                raise ValueError("请求长度无效")
            try:
                data = self.rfile.read(length)
            except socket.timeout:
                # Close a stalled upload without attempting another write.
                self.close_connection = True
                return
            body = json.loads(data)
            if not isinstance(body, dict):
                raise ValueError("请求须为 JSON 对象")
            if self.path in (CALL_DETAIL, CALL_PART, TURN_USAGE, TURN_TEXT):
                self.call_detail(body)
                return
            if self.path == "/api/export":
                self.export(body)
                return
            if self.path == "/api/quotas/sync":
                if body:
                    raise ValueError("同步额度无需参数")
                self.reply(200, sync_quotas(self.server))
                return
            if self.path in (RESET_PREVIEW, RESET_CONFIRM):
                self.reply(*reset_action(self.server, self.path, body))
                return
            rate_date = None
            if self.path == "/api/exchange-rate":
                if body != {}:
                    raise ValueError("刷新汇率无需参数")
                try:
                    rate, rate_date = pricing.fetch_exchange_rate()
                except OSError as exc:
                    self.reply(502, {"error": str(exc)})
                    return
                body = {"usd_cny": rate}
            with closing(storage.connect(self.server.db_path)) as db:
                if self.path == "/api/pricing/check":
                    if body:
                        raise ValueError("检查费率无需参数")
                    try:
                        self.reply(200, rate_updates.check(db))
                    except OSError as exc:
                        self.reply(502, {"error": str(exc)})
                    return
                if self.path == "/api/pricing/apply":
                    if body.keys() != {"token"}:
                        raise ValueError("请选择已核对的费率预览")
                    self.reply(200, rate_updates.apply(db, body["token"]))
                    return
                if position:
                    generation = self.headers.get("X-Antidex-Panel-Generation", "")
                    if not generation.isascii() or not generation.isdecimal():
                        raise ValueError("弹窗位置版本无效")
                    storage.save_panel_state(db, body, int(generation))
                    self.reply(200, {"success": True})
                    return
                prefs = storage.update_settings(db, body, rate_date=rate_date)
        except storage.PanelStateConflict as exc:
            self.reply(409, {"error": str(exc)})
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            self.reply(400, {"error": "请求须为有效的 JSON 对象"})
        except (ValueError, OverflowError) as exc:
            self.reply(400, {"error": str(exc)})
        except sqlite3.Error:
            self.reply(503, {"error": "设置数据库暂时不可用"})
        except OSError:
            self.reply(503, {"error": "暂时无法处理本机请求，请稍后重试"})
        else:
            for provider, wake in self.server.wake.items():
                if "refresh_seconds" in body or provider + "_enabled" in body:
                    wake.set()
            self.reply(200, {"success": True, "settings": prefs})


def runtime_info(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def serve(port, show):
    # Only a menu-launched service should exit if its parent is killed.
    owner = os.environ.pop("ANTIDEX_PARENT_PID", None)
    reset_key = os.environ.pop("ANTIDEX_RESET_KEY", None)
    detail_key = os.environ.pop("ANTIDEX_DETAIL_KEY", None)

    def owner_alive():
        return owner is None or str(os.getppid()) == owner

    home = Path(os.environ.get("ANTIDEX_HOME", "~/Library/Application Support/Antidex")).expanduser()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    runtime = home / "runtime.json"
    path = home / "usage.sqlite3"
    with (home / "service.lock").open("a") as lock:
        # On a quick relaunch the previous service may still be joining its collectors.
        deadline = time.monotonic() + 3
        while owner_alive():
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if owner is not None and time.monotonic() < deadline:
                    time.sleep(0.1)
                    continue
                current = runtime_info(runtime)
                if current.get("port"):
                    url = f"http://127.0.0.1:{int(current['port'])}/"
                    print(url, flush=True)
                    if show:
                        webbrowser.open(url)
                return
        else:
            return
        storage.initialize(path)
        if not owner_alive():
            return
        with DashboardServer(("127.0.0.1", port), DashboardHandler) as server, closing(MenuStatusReader(path)) as menu:
            server.db_path = path
            if owner:
                server.reset_key = reset_key
                server.detail_key = detail_key
            server.menu_status = menu
            server.wake = {p: threading.Event() for p in COLLECTORS}
            server.quota_sync = QuotaSync()
            stop = threading.Event()
            def shutdown(signum, frame):
                stop.set()
            signal.signal(signal.SIGINT, shutdown)
            signal.signal(signal.SIGTERM, shutdown)
            server.timeout = 0.5
            with tempfile.NamedTemporaryFile("w", dir=home, delete=False) as tmp:
                info = {"pid": os.getpid(), "port": server.server_port}
                if owner is not None:
                    info["owner_pid"] = int(owner)
                json.dump(info, tmp)
            os.replace(tmp.name, runtime)
            threads = [threading.Thread(target=scan_loop, args=(p, path, stop, server.wake[p], server.quota_sync), daemon=True)
                       for p in COLLECTORS]
            try:
                for thread in threads:
                    thread.start()
                url = f"http://127.0.0.1:{server.server_port}/"
                print(url, flush=True)
                if show:
                    webbrowser.open(url)
                while not stop.is_set() and owner_alive():
                    server.handle_request()
            finally:
                stop.set()
                for wake in server.wake.values():
                    wake.set()
                runtime.unlink(missing_ok=True)
                for thread in threads:
                    thread.join(timeout=1)


def main():
    parser = argparse.ArgumentParser(description="Antidex 本机用量监测")
    parser.add_argument("command", choices=["serve"], nargs="?", default="serve")
    parser.add_argument("--port", type=int, default=0, help="本机监听端口，默认由系统分配")
    parser.add_argument("--open", action="store_true", help="在浏览器打开面板")
    args = parser.parse_args()
    os.umask(0o077)
    serve(args.port, args.open)


if __name__ == "__main__":
    main()
