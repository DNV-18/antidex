"""Read Codex account limits and reset credits, or explicitly redeem a credit."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
import threading
import time

from collectors import codex


def _binary():
    for app in ("ChatGPT.app", "Codex.app"):
        resources = Path("/Applications") / app / "Contents/Resources"
        for path in (resources / "codex-cli/CodexCLI.app/Contents/MacOS/codex", resources / "codex"):
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
    return shutil.which("codex")


def _credits(result, now):
    resets = result.get("rateLimitResetCredits") if isinstance(result, dict) else None
    count = resets.get("availableCount") if isinstance(resets, dict) else None
    if type(count) is not int or count < 0:
        raise ValueError("Codex 未提供重置卡数量")
    # The count is authoritative. Optional details can be absent or truncated.
    available = []
    cards = resets.get("credits")
    if not isinstance(cards, list):
        cards = []
    for card in cards:
        if not isinstance(card, dict) or card.get("status") != "available" or "expiresAt" not in card:
            continue
        expires = card["expiresAt"]
        if expires is None or (type(expires) is int and now < expires < 253402300800):
            available.append(card)
    available.sort(key=lambda card: (card["expiresAt"] is None, card["expiresAt"]))
    return count, available


def _summary(result, now):
    count, cards = _credits(result, now)
    return {"available_count": count, "expires_at": [card["expiresAt"] for card in cards[:count]]}


class _Connection:
    def __init__(self, proc):
        self.proc = proc
        self.buffer = b""
        self.sequence = 0

    def send(self, message):
        self.proc.stdin.write(json.dumps(message).encode() + b"\n")
        self.proc.stdin.flush()

    def request(self, method, params, deadline):
        self.sequence += 1
        self.send({"id": self.sequence, "method": method, "params": params})
        # The server also emits notifications, sometimes alongside a reply.
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError()
            if b"\n" not in self.buffer:
                if not select.select([self.proc.stdout], [], [], remaining)[0]:
                    raise TimeoutError()
                chunk = os.read(self.proc.stdout.fileno(), 65536)
                if not chunk or len(self.buffer) > 1024 * 1024:
                    raise ValueError("Codex 响应无效")
                self.buffer += chunk
                continue
            line, self.buffer = self.buffer.split(b"\n", 1)
            message = json.loads(line)
            if not isinstance(message, dict) or message.get("id") != self.sequence or "method" in message:
                continue
            if "error" in message or not isinstance(message.get("result"), dict):
                raise ValueError("Codex 账号请求失败")
            return message["result"]


@contextmanager
def _session():
    binary = _binary()
    if not binary:
        raise FileNotFoundError("未找到 Codex CLI")
    with subprocess.Popen([binary, "app-server", "--listen", "stdio://"], cwd="/",
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            connection = _Connection(proc)
            deadline = time.monotonic() + 12
            client = {"name": "antidex", "title": "Antidex", "version": "1.5.1"}
            connection.request("initialize", {"clientInfo": client}, deadline)
            connection.send({"method": "initialized", "params": {}})
            yield connection, connection.request("account/rateLimits/read", {}, deadline)
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                proc.kill()


def fetch():
    """One read, with independent handling of optional credit and quota fields."""
    observed = time.time()
    with _session() as (_, result):
        try:
            summary = _summary(result, time.time())
        except ValueError:
            summary = None
        limits = _main_limits(result)
        windows = tuple(codex.account_snapshots(limits, observed)) if limits else ()
        return summary, windows


def _main_limits(result):
    buckets = result.get("rateLimitsByLimitId") or {}
    if not isinstance(buckets, dict):
        return None
    limits = buckets.get("codex", result.get("rateLimits"))
    if isinstance(limits, dict) and limits.get("limitId") in (None, "codex"):
        return limits
    return None


def _preview(result):
    now = time.time()
    count, cards = _credits(result, now)
    public = dict(outcome="unavailable", available_count=count, windows=[], expires_at=None)
    if not count:
        public["outcome"] = "noCredit"
        return public, None
    account = result.get("accountId")
    limits = _main_limits(result)
    if not isinstance(account, str) or not account.strip() or not limits or len(cards) != count:
        return public, None
    if any(card.get("resetType") != "codexRateLimits" or not isinstance(card.get("id"), str)
           or not card["id"].strip() for card in cards) or len({card["id"] for card in cards}) != count:
        return public, None
    windows = []
    for slot in ("primary", "secondary"):
        window = limits.get(slot)
        if window is None:
            continue
        if not isinstance(window, dict):
            return public, None
        used, minutes, reset = window.get("usedPercent"), window.get("windowDurationMins"), window.get("resetsAt")
        if (type(used) not in (int, float) or not 0 <= used <= 100 or type(minutes) is not int or minutes <= 0 or
                (reset is not None and (type(reset) is not int or reset <= now))):
            return public, None
        windows.append(dict(minutes=minutes, remaining=100 - used))
    if not windows:
        return public, None
    card = cards[0]
    public.update(windows=windows, expires_at=card["expiresAt"])
    # Manual redemption requires at least one covered allowance below 80% remaining.
    if all(window["remaining"] >= 80 for window in windows):
        public["outcome"] = "nothingToReset"
        return public, None
    public["outcome"] = "ready"
    return public, (account, card["id"], card["expiresAt"])


def _fingerprint(target):
    return hashlib.sha256(json.dumps(target).encode()).digest()


def preview():
    """Return safe display values separately from the server-only confirmation target."""
    try:
        with _session() as (_, result):
            public, target = _preview(result)
            return public, _fingerprint(target) if target else None
    except Exception:
        return dict(outcome="unavailable", available_count=None, windows=[], expires_at=None), None


def consume(target, attempt_id):
    """Recheck and submit exactly once. A lost response must never trigger another redemption."""
    outcome = "unavailable"
    try:
        with _session() as (connection, result):
            public, current = _preview(result)
            if current is None:
                return public["outcome"], None
            if _fingerprint(current) != target:
                return "changed", None
            if not isinstance(attempt_id, str) or not attempt_id.strip():
                return outcome, None
            account, credit_id, _ = current
            outcome = "unknown"
            reply = connection.request("account/rateLimitResetCredit/consume",
                                       {"creditId": credit_id, "idempotencyKey": attempt_id}, time.monotonic() + 12)
            if reply.get("outcome") in ("reset", "nothingToReset", "noCredit", "alreadyRedeemed"):
                outcome = reply["outcome"]
            updated = connection.request("account/rateLimits/read", {}, time.monotonic() + 6)
            if updated.get("accountId") == account:
                return outcome, _main_limits(updated)
    except Exception:
        # Never leak account details, or discard a confirmed outcome if the final read fails.
        pass
    return outcome, None


class Reader:
    """Panel reads are cache-only. Explicit sync and idle checks share a worker."""
    def __init__(self):
        self.lock = threading.Lock()
        self.snapshot = None
        self.worker = None
        self.idle_wake = None
        self.windows = ()

    def pause(self):
        with self.lock:
            self.snapshot = self.worker = self.idle_wake = None
            self.windows = ()

    def take_windows(self, *, changed):
        """New log activity invalidates both queued and in-flight idle results."""
        with self.lock:
            windows, self.windows = self.windows, ()
            if changed:
                self.idle_wake = None
                return ()
            return windows

    def read(self, *, force=False, idle_wake=None):
        with self.lock:
            now = time.time()
            if self.snapshot:
                dates = self.snapshot.get("expires_at")
                if dates and dates[0] is not None and dates[0] <= now:
                    self.snapshot = None
            if self.worker is None and not force and idle_wake is None:
                return self.snapshot or {"state": "idle"}
            if idle_wake is not None:
                self.idle_wake = idle_wake
            if self.worker is None:
                worker = threading.Thread(target=self._load, name="Antidex-codex-resets", daemon=True)
                try:
                    worker.start()
                except RuntimeError:
                    self.idle_wake = None
                    self.snapshot = {"state": "error", "checked_at": now}
                    return self.snapshot
                self.worker = worker
            return dict(self.snapshot or {}, state="pending")

    def _load(self):
        try:
            summary, windows = fetch()
        except Exception:
            # Never send CLI errors or account data to the panel.
            summary, windows = None, ()
        with self.lock:
            if self.worker is threading.current_thread():
                self.snapshot = dict(summary or {}, state="ok" if summary else "error", checked_at=time.time())
                self.worker = None
                if self.idle_wake is not None:
                    if windows:
                        self.windows = windows
                        self.idle_wake.set()
                    self.idle_wake = None
