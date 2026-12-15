"""Local metering ledger. Provider cursors and their events commit together."""
import base64
import binascii
from copy import deepcopy
import datetime as dt
import hashlib
import json
import math
import os
import sqlite3
import threading
import time

import pricing
import quota_forecast
import quota_week
import rate_updates


PROVIDERS = ("codex", "antigravity")
# Group and duration stay stable when a client swaps slots or rotates bucket IDs.
QUOTA_GROUPS = {
    quota_week.CODEX: ("codex", "C"), quota_week.GEMINI: ("gemini", "G"),
    quota_week.THIRD_PARTY: ("third", "CG"), quota_week.ALL_MODELS: ("all", "A"),
}
QUOTA_PERIODS = {10080: ("week", "周"), 300: ("5h", "5h")}
QUOTA_WINDOWS = {
    f"{key}_{period}": (group.replace(" 和 ", "/"), short, duration)
    for group, (key, short) in QUOTA_GROUPS.items()
    for period, duration in QUOTA_PERIODS.values()
}
DEFAULT_SETTINGS = {
    "usd_cny": pricing.DEFAULT_USD_CNY, "usd_cny_date": None, "theme": "system", "menu_display": "icon",
    "refresh_seconds": 15, "default_period": "day", "codex_enabled": True,
    "antigravity_enabled": True, "quota_alerts": False, "quota_threshold": 10,
    "quota_thresholds": {}, "quota_recovery": False, "menu_quota_pin": "codex_week",
    "menu_quota_pair": ["codex_week", "gemini_week"],
    "menu_quota_favorites": ["codex_week", "gemini_week"],
    "remember_panel_position": True,
}
SETTING_CHOICES = {
    "theme": ("system", "light", "dark"),
    "menu_display": ("icon", "tokens", "cost", "quota", "quota_pin", "quota_pair", "quota_lowest"),
    "menu_quota_pin": tuple(QUOTA_WINDOWS),
    "default_period": ("day", "week"),
    "refresh_seconds": (5, 10, 15, 30, 60, 300),
}
TOKEN_FIELDS = ("input_tokens", "cached_tokens", "output_tokens", "reasoning_tokens",
                "cache_write_tokens", "uncached_input_tokens", "total_tokens")
PAGE_SIZE = 50
MONITOR_LIST_LIMIT = 2000
OUTPUT_KINDS = ("message", "tool_call", "compaction")
EVENT_FIELDS = ("provider", "id", "ts", "model", "tier", "session_id", *TOKEN_FIELDS,
                "usd", "price_reason", "output_kind", "turn_id")
# Copied Codex history can lose its session but retain a native turn UUID.
# Never combine these rows with a known session or trust local placeholders.
_CODEX_TURN_UUID = "xxxxxxxx-xxxx-[47]xxx-[89ab]xxx-xxxxxxxxxxxx".replace("x", "[0-9a-f]")
_SINGLE_CALL = f"""CASE WHEN nullif(turn_id,'') IS NULL THEN id
    WHEN nullif(session_id,'') IS NOT NULL THEN NULL
    WHEN provider='codex' AND turn_id GLOB '{_CODEX_TURN_UUID}' THEN NULL
    ELSE id END"""
# INTEGER PRIMARY KEY is SQLite's automatically assigned rowid. Keep the long
# log identifier in just the deduplication index, out of secondary index keys.
_EVENT_DEFINITION = """(
    event_pk INTEGER PRIMARY KEY,
    provider TEXT NOT NULL, id TEXT NOT NULL, ts REAL NOT NULL, model TEXT, tier TEXT,
    input_tokens INTEGER, cached_tokens INTEGER, output_tokens INTEGER,
    reasoning_tokens INTEGER, cache_write_tokens INTEGER, uncached_input_tokens INTEGER, total_tokens INTEGER,
    usd REAL, price_reason TEXT, session_id TEXT, output_kind TEXT, turn_id TEXT,
    UNIQUE (id,provider)
)"""
_EVENT_TIME_INDEX = "CREATE INDEX IF NOT EXISTS events_time ON events(ts,provider)"
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS events {_EVENT_DEFINITION};
{_EVENT_TIME_INDEX};
-- Only ledger changes invalidate history. The revision commits or rolls back
-- with the rows, including edits to old calls and session attribution.
CREATE TABLE IF NOT EXISTS event_revision (
    id INTEGER PRIMARY KEY CHECK (id=1), revision INTEGER NOT NULL
);
INSERT OR IGNORE INTO event_revision VALUES (1,0);
CREATE TRIGGER IF NOT EXISTS event_insert AFTER INSERT ON events
BEGIN UPDATE event_revision SET revision=revision+1; END;
CREATE TRIGGER IF NOT EXISTS event_update AFTER UPDATE ON events
BEGIN UPDATE event_revision SET revision=revision+1; END;
CREATE TRIGGER IF NOT EXISTS event_delete AFTER DELETE ON events
BEGIN UPDATE event_revision SET revision=revision+1; END;
CREATE TABLE IF NOT EXISTS quotas (
    provider TEXT NOT NULL, id TEXT NOT NULL, label TEXT NOT NULL,
    remaining_percent REAL, ts REAL NOT NULL, reset_at REAL, window_minutes REAL,
    remaining_amount REAL, unit TEXT, observed_day TEXT NOT NULL,
    PRIMARY KEY (provider,id,observed_day)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS quotas_time ON quotas(ts);
CREATE TABLE IF NOT EXISTS quota_history (
    minute INTEGER NOT NULL, provider TEXT NOT NULL, id TEXT NOT NULL, ts REAL NOT NULL,
    remaining_percent REAL, remaining_amount REAL, unit TEXT, reset_at REAL, window_minutes REAL,
    PRIMARY KEY (minute,provider,id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS quota_calibration (
    provider TEXT NOT NULL, model_group TEXT NOT NULL, minutes REAL NOT NULL,
    start_ts REAL NOT NULL, end_ts REAL NOT NULL, points REAL NOT NULL, usd REAL,
    PRIMARY KEY (provider,end_ts,model_group,minutes)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS pending_calibration ON quota_calibration(usd) WHERE usd IS NULL;
CREATE INDEX IF NOT EXISTS priced_calibration ON quota_calibration(provider,end_ts) WHERE usd IS NOT NULL;
-- Only archived intervals cache prices. Late events and repricing invalidate the affected spans.
CREATE TRIGGER IF NOT EXISTS calibration_insert AFTER INSERT ON events BEGIN
    UPDATE quota_calibration SET usd=NULL
    WHERE provider=NEW.provider AND end_ts>=NEW.ts AND start_ts<NEW.ts;
END;
CREATE TRIGGER IF NOT EXISTS calibration_delete AFTER DELETE ON events BEGIN
    UPDATE quota_calibration SET usd=NULL
    WHERE provider=OLD.provider AND end_ts>=OLD.ts AND start_ts<OLD.ts;
END;
CREATE TRIGGER IF NOT EXISTS calibration_update AFTER UPDATE OF usd,model,ts,provider ON events BEGIN
    -- Bulk repricing touches many events. Invalidate each provider's cache just once.
    UPDATE quota_calibration SET usd=NULL
    WHERE usd IS NOT NULL AND provider IN (OLD.provider, NEW.provider);
END;
CREATE TABLE IF NOT EXISTS weekly_reset_days (
    day TEXT NOT NULL, provider TEXT NOT NULL, id TEXT NOT NULL, label TEXT NOT NULL,
    ts REAL NOT NULL, reset_at REAL NOT NULL,
    PRIMARY KEY (day,provider,id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS state (
    provider TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
    PRIMARY KEY (provider,key)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS panel_position (
    id INTEGER PRIMARY KEY CHECK (id=1), generation INTEGER NOT NULL, snapshot TEXT
);
INSERT OR IGNORE INTO panel_position(id,generation) VALUES (1,0);
CREATE TABLE IF NOT EXISTS sources (provider TEXT PRIMARY KEY, state TEXT, detail TEXT);
"""

# Keep the latest observation of each explicitly reported reset day. Codex
# can vary the reported timestamp by a second or two within the same window.
CODEX_RESET_JITTER = 2
RESET_UPSERT = f""" ON CONFLICT(day,provider,id) DO UPDATE SET
    label=excluded.label, ts=excluded.ts,
    reset_at=CASE WHEN excluded.provider='codex'
        AND abs(excluded.reset_at-weekly_reset_days.reset_at)<={CODEX_RESET_JITTER}
        THEN weekly_reset_days.reset_at ELSE excluded.reset_at END
    WHERE excluded.ts>=weekly_reset_days.ts"""

QUOTA_RETENTION_SECONDS = 48 * 3600
QUOTA_CHART_SECONDS = 24 * 3600
HISTORY_UPSERT = """ ON CONFLICT(minute,provider,id) DO UPDATE SET
    ts=excluded.ts, remaining_percent=excluded.remaining_percent,
    remaining_amount=excluded.remaining_amount, unit=excluded.unit,
    reset_at=excluded.reset_at, window_minutes=excluded.window_minutes
    WHERE excluded.ts>=quota_history.ts"""


def connect(path, *, check_same_thread=True):
    db = sqlite3.connect(str(path), timeout=15, check_same_thread=check_same_thread)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA synchronous=NORMAL")
    return db


def _migrate_event_keys(db):
    """Rebuild inside the caller's transaction, without replaying insert triggers."""
    fields = ",".join(EVENT_FIELDS)
    if {r["name"] for r in db.execute("PRAGMA table_info(events)")} != set(EVENT_FIELDS):
        raise sqlite3.DatabaseError("调用记录字段与预期不符，已取消迁移")
    triggers = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name='events'").fetchall()
    db.execute("CREATE TABLE events_new " + _EVENT_DEFINITION)
    db.execute(f"INSERT INTO events_new ({fields}) SELECT {fields} FROM events ORDER BY ts,provider,id")
    db.execute("DROP TABLE events")
    db.execute("ALTER TABLE events_new RENAME TO events")
    db.execute(_EVENT_TIME_INDEX)
    for trigger in triggers:
        db.execute(trigger["sql"])


def initialize(path):
    db = connect(path)
    try:
        db.execute("PRAGMA journal_mode=WAL")
        with db:
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            columns = {r["name"] for r in db.execute("PRAGMA table_info(events)")}
            if "output_kind" not in columns:
                db.execute("ALTER TABLE events ADD COLUMN output_kind TEXT")
            if "session_id" not in columns:
                db.execute("ALTER TABLE events ADD COLUMN session_id TEXT")
                db.execute("INSERT OR IGNORE INTO state VALUES ('antigravity','session_id_migration',?)",
                           (json.dumps(""),))
            if "turn_id" not in columns:
                db.execute("ALTER TABLE events ADD COLUMN turn_id TEXT")
            migrated = "event_pk" not in columns
            if migrated:
                _migrate_event_keys(db)
            db.execute("CREATE INDEX IF NOT EXISTS events_turn ON events(session_id,provider,turn_id)")
            _backfill_transcript_ids(db)
        if migrated:
            # Reclaim the old table and index pages only on the upgrading launch.
            db.execute("VACUUM")
        if db.execute("PRAGMA user_version").fetchone()[0] < 1:
            with db:
                db.execute("""INSERT INTO weekly_reset_days
                    SELECT date(CAST(reset_at AS INTEGER),'unixepoch','localtime'),provider,id,label,ts,reset_at
                    FROM quotas WHERE window_minutes=10080 AND reset_at IS NOT NULL
                    AND date(CAST(reset_at AS INTEGER),'unixepoch','localtime') IS NOT NULL""" + RESET_UPSERT)
                db.execute("PRAGMA user_version=1")
        cutoff = time.time() - QUOTA_RETENTION_SECONDS
        with db:
            if db.execute("PRAGMA user_version").fetchone()[0] < 2:
                # A legacy daily row is one real observation, at its original timestamp.
                db.execute("""INSERT INTO quota_history
                    SELECT CAST(ts/60 AS INTEGER),provider,id,ts,remaining_percent,
                           remaining_amount,unit,reset_at,window_minutes
                    FROM quotas WHERE ts>=?""" + HISTORY_UPSERT, (cutoff,))
                db.execute("PRAGMA user_version=2")
            _archive_quota_history(db, cutoff)
        rate_updates.initialize(db)
        with db:
            _price_archived_ranges(db)
            db.execute("DELETE FROM sources")
    finally:
        db.close()


def finite(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    return None


def token_count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**63 else None


def _session_id(value):
    if (isinstance(value, str) and value.strip() and value.isprintable() and
            value not in (".", "..") and "/" not in value and "\\" not in value):
        return value
    return None


def _turn_id(value):
    return _session_id(value) if isinstance(value, str) and len(value) <= 256 else None


def _backfill_transcript_ids(db):
    key = ("antigravity", "session_id_migration")
    cursor = db.execute("SELECT value FROM state WHERE provider=? AND key=?", key).fetchone()
    if not cursor:
        return
    from collectors.antigravity import session_from_event_id
    rows = db.execute("""SELECT id,ts,session_id FROM events WHERE provider='antigravity' AND id>?
                         ORDER BY id LIMIT 512""", (json.loads(cursor[0]),)).fetchall()
    updates = []
    for ident, ts, existing in rows:
        if existing is None:
            session = _session_id(session_from_event_id(ident, ts))
            if session:
                updates.append((session, ident))
    db.executemany("UPDATE events SET session_id=? WHERE provider='antigravity' AND id=? AND session_id IS NULL",
                   updates)
    if len(rows) == 512:
        db.execute("UPDATE state SET value=? WHERE provider=? AND key=?", (json.dumps(rows[-1]["id"]), *key))
    else:
        db.execute("DELETE FROM state WHERE provider=? AND key=?", key)


def store_source(db, provider, status):
    db.execute("""INSERT INTO sources VALUES (?,?,?) ON CONFLICT(provider) DO UPDATE SET
                  state=excluded.state, detail=excluded.detail
                  WHERE state IS NOT excluded.state OR detail IS NOT excluded.detail""",
               (provider, status["state"], status["detail"]))


class Sink:
    def __init__(self, db, provider):
        self.db = db
        self.provider = provider
        self.events = []
        self.tags = []
        self.turns = []
        self.identities = []
        self.quotas = []
        self.reset_days = []
        self.pending = {}

    def event(self, event):
        ts = finite(event.get("ts"))
        if ts is None or not event.get("id"):
            raise ValueError("用量记录缺少时间或标识")
        row = {k: token_count(event.get(k)) for k in TOKEN_FIELDS}
        if row["total_tokens"] is None and row["input_tokens"] is not None and row["output_tokens"] is not None:
            row["total_tokens"] = row["input_tokens"] + row["output_tokens"]
        kind = event.get("output_kind")
        row.update(provider=self.provider, id=str(event["id"]), ts=ts,
                   output_kind=kind if kind in OUTPUT_KINDS else None,
                   session_id=_session_id(event.get("session_id")),
                   turn_id=_turn_id(event.get("turn_id")),
                   model=event.get("model"), tier=event.get("tier"))
        self.events.append(row)

    def tag(self, event_id, output_kind):
        if output_kind in OUTPUT_KINDS:
            self.tags.append((output_kind, self.provider, str(event_id)))

    def turn(self, event_id, turn_id):
        turn = _turn_id(turn_id)
        if turn:
            self.turns.append((turn, self.provider, str(event_id)))

    def identify(self, event):
        session = _session_id(event.get("session_id"))
        if session:
            self.identities.append((session, self.provider, str(event["id"])))

    def quota(self, quota):
        remaining = finite(quota.get("remaining_percent"))
        used = finite(quota.get("used_percent"))
        if remaining is None and used is not None:
            remaining = 100 - used
        if remaining is not None:
            remaining = min(100, max(0, remaining))
        ts = finite(quota.get("ts"))
        if ts is None or not quota.get("id"):
            raise ValueError("额度记录缺少时间或标识")
        self.quotas.append((self.provider, str(quota["id"]), quota["label"], remaining, ts,
                            finite(quota.get("reset_at")), finite(quota.get("window_minutes")),
                            finite(quota.get("remaining_amount")), quota.get("unit"),
                            dt.date.fromtimestamp(ts).isoformat()))
        reset = finite(quota.get("reset_at"))
        if quota.get("window_minutes") == 10080 and reset is not None:
            try:
                day = dt.date.fromtimestamp(reset).isoformat()
            except (OverflowError, OSError, ValueError):
                return
            self.reset_days.append((day, self.provider, str(quota["id"]), quota["label"], ts, reset))

    def get(self, key, default=None):
        if key in self.pending:
            return json.loads(self.pending[key])
        row = self.db.execute("SELECT value FROM state WHERE provider=? AND key=?",
                              (self.provider, key)).fetchone()
        return default if row is None else json.loads(row[0])

    def set(self, key, value):
        self.pending[key] = json.dumps(value, separators=(",", ":"), ensure_ascii=False)

    def commit(self, status, *, require_enabled=False):
        with self.db:
            if (require_enabled or self.events) and not self.db.in_transaction:
                self.db.execute("BEGIN IMMEDIATE")
            if require_enabled:
                # Serialize the enabled check with settings changes. A batch already
                # being read at the time of a pause must not advance its cursor.
                if not settings(self.db)[self.provider + "_enabled"]:
                    return False
            if self.events:
                # Reading prices under the same write lock prevents a batch from
                # inserting stale quotes just after a user approved a rate update.
                rates = rate_updates.current(self.db)

                def price(row):
                    quote = pricing.estimate(row) if rates is None else pricing.estimate(row, rates=rates)
                    row.update(usd=quote["usd"], price_reason=quote.get("reason"))

                fields = ",".join(EVENT_FIELDS)
                markers = ",".join("?" for _ in EVENT_FIELDS)
                insert = f"INSERT OR IGNORE INTO events ({fields}) VALUES ({markers})"
                for event in self.events:
                    price(event)
                    values = [event[k] for k in EVENT_FIELDS]
                    if self.db.execute(insert, values).rowcount:
                        continue
                    # A replay can fill in missing usage or the final model identifier.
                    previous = dict(self.db.execute(
                        "SELECT * FROM events WHERE provider=? AND id=?",
                        (event["provider"], event["id"])).fetchone())
                    if previous["output_kind"] != event["output_kind"]:
                        self.tag(event["id"], event["output_kind"])
                    if previous["turn_id"] is None and event["turn_id"] is not None:
                        self.turn(event["id"], event["turn_id"])
                    merged = previous.copy()
                    if previous["session_id"] is None:
                        merged["session_id"] = event["session_id"]
                    for field in ("model", "tier", *TOKEN_FIELDS):
                        if event[field] is not None and event[field] != "unknown":
                            merged[field] = event[field]
                    if merged != previous:
                        price(merged)
                        assignments = ",".join(f"{k}=:{k}" for k in EVENT_FIELDS if merged[k] != previous[k])
                        self.db.execute(f"UPDATE events SET {assignments} WHERE event_pk=:event_pk", merged)
            if self.tags:
                # Text takes precedence over tools. A later compaction marker
                # identifies an internal summary, even if it contained text.
                self.db.executemany("""UPDATE events SET output_kind=?1 WHERE provider=?2 AND id=?3
                    AND (output_kind IS NULL OR (output_kind='tool_call' AND ?1='message')
                         OR (output_kind!='compaction' AND ?1='compaction'))""", self.tags)
            if self.identities:
                self.db.executemany("UPDATE events SET session_id=? WHERE provider=? AND id=? AND session_id IS NULL",
                                    self.identities)
            if self.turns:
                self.db.executemany("UPDATE events SET turn_id=? WHERE provider=? AND id=? AND turn_id IS NULL",
                                    self.turns)
            if self.provider == "antigravity":
                _backfill_transcript_ids(self.db)
            if self.quotas:
                self.db.executemany("""INSERT INTO quotas VALUES (?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(provider,id,observed_day) DO UPDATE SET label=excluded.label,
                    remaining_percent=excluded.remaining_percent,ts=excluded.ts,
                    reset_at=excluded.reset_at,window_minutes=excluded.window_minutes,
                    remaining_amount=excluded.remaining_amount,unit=excluded.unit
                    WHERE excluded.ts>=quotas.ts""", self.quotas)
                self.db.executemany("INSERT INTO weekly_reset_days VALUES (?,?,?,?,?,?)" + RESET_UPSERT,
                                    self.reset_days)
                cutoff = time.time() - QUOTA_RETENTION_SECONDS
                _archive_quota_history(self.db, cutoff)
                samples = ((int(ts // 60), provider, group, ts, percent, amount, unit, reset, minutes)
                           for provider, group, label, percent, ts, reset, minutes, amount, unit, day in self.quotas
                           if ts >= cutoff)
                self.db.executemany("INSERT INTO quota_history VALUES (?,?,?,?,?,?,?,?,?)" + HISTORY_UPSERT,
                                    samples)
            if self.quotas or self.events:
                _price_archived_ranges(self.db)
            self.db.executemany("""INSERT INTO state VALUES (?,?,?) ON CONFLICT(provider,key)
                DO UPDATE SET value=excluded.value WHERE value IS NOT excluded.value""",
                                ((self.provider, key, v) for key, v in self.pending.items()))
            if status is not None:  # A manual quota observation carries no log collector status.
                store_source(self.db, self.provider, status)
            return True


def settings(db):
    result = deepcopy(DEFAULT_SETTINGS)
    for key, value in db.execute("SELECT key,value FROM settings WHERE key!='catalog'"):
        if key in result:
            # Earlier Antidex versions stored the exchange rate as a decimal string.
            result[key] = json.loads(value)
    return result


def update_settings(db, changes, *, rate_date=None):
    if (not isinstance(changes, dict) or not changes or changes.keys() - DEFAULT_SETTINGS.keys()
            or "usd_cny_date" in changes):
        raise ValueError("设置字段无效")
    for key, value in changes.items():
        if key == "usd_cny":
            if type(value) not in (int, float) or not 0.01 <= value <= 100:
                raise ValueError("美元兑人民币汇率须在 0.01 到 100 之间")
        elif key == "quota_threshold":
            if type(value) is not int or not 1 <= value <= 99:
                raise ValueError("额度提醒阈值须为 1 至 99 的整数")
        elif key == "quota_thresholds":
            if not isinstance(value, dict) or any(window not in QUOTA_WINDOWS or
                    type(level) is not int or not 1 <= level <= 99 for window, level in value.items()):
                raise ValueError("各窗口的额度提醒阈值须为 1 至 99 的整数")
        elif key in ("menu_quota_pair", "menu_quota_favorites"):
            if (not isinstance(value, list) or not value or
                    (key == "menu_quota_pair" and len(value) != 2) or
                    any(not isinstance(window, str) or window not in QUOTA_WINDOWS for window in value) or
                    len(value) != len(set(value))):
                raise ValueError("请选择有效且不重复的额度窗口")
        elif key in SETTING_CHOICES:
            options = SETTING_CHOICES[key]
            if type(value) is not type(options[0]) or value not in options:
                raise ValueError(f"{key} 选项无效")
        elif type(value) is not bool:
            raise ValueError("开关设置须为布尔值")
    if "usd_cny" in changes:
        changes = dict(changes, usd_cny_date=rate_date)
    with db:
        db.execute("BEGIN IMMEDIATE")
        before = settings(db)
        db.executemany("INSERT OR REPLACE INTO settings VALUES (?,?)",
                       ((key, json.dumps(value)) for key, value in changes.items() if value != before[key]))
        if changes.get("remember_panel_position", before["remember_panel_position"]) != before["remember_panel_position"]:
            # Both transitions invalidate any saves still in flight from a previous panel.
            db.execute("UPDATE panel_position SET generation=generation+1,snapshot=NULL WHERE id=1")
        for provider in PROVIDERS:
            enabled = provider + "_enabled"
            if enabled in changes and changes[enabled] != before[enabled]:
                status = (dict(state="starting", detail="正在恢复采集") if changes[enabled]
                          else dict(state="paused", detail="已暂停采集，历史记录可继续查看"))
                store_source(db, provider, status)
        before.update(changes)
        return before


def save_rate(db, value):
    update_settings(db, {"usd_cny": value})


PANEL_STATE_LIMIT = 32768


class PanelStateConflict(ValueError):
    pass


def panel_state(db):
    row = db.execute("""SELECT generation,snapshot,coalesce(
        (SELECT value FROM settings WHERE key='remember_panel_position'),'true')='true' AS enabled
        FROM panel_position WHERE id=1""").fetchone()
    return dict(generation=row["generation"], enabled=bool(row["enabled"]),
                state=json.loads(row["snapshot"]) if row["enabled"] and row["snapshot"] else None)


def save_panel_state(db, state, generation):
    if type(generation) is not int or not 0 <= generation < 2**63:
        raise ValueError("弹窗位置版本无效")
    if not isinstance(state, dict) or state.get("view") not in ("quotas", "monitor"):
        raise ValueError("弹窗页面无效")
    scroll = state.get("quotaScroll", 0)
    if type(scroll) not in (float, int) or not 0 <= scroll <= 2**31:
        raise ValueError("弹窗滚动位置无效")
    expanded = state.get("quotaExpanded", [])
    if not isinstance(expanded, list) or any(p not in PROVIDERS for p in expanded):
        raise ValueError("额度展开项无效")
    if state.get("monitor") is not None and not isinstance(state["monitor"], dict):
        raise ValueError("监控面板位置无效")
    # Reject deeply nested input before persisting it. Monitor filter and
    # scroll-anchor details are interpreted by the version of the UI restoring them.
    level = [state]
    for _ in range(8):
        level = [child for node in level if isinstance(node, (list, dict))
                 for child in (node.values() if isinstance(node, dict) else node)]
        if not level:
            break
    if level:
        raise ValueError("弹窗状态嵌套过深")
    snapshot = json.dumps(state, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    if len(snapshot.encode()) > PANEL_STATE_LIMIT:
        raise ValueError("弹窗状态过大")
    with db:
        written = db.execute("""UPDATE panel_position SET snapshot=? WHERE id=1 AND generation=?
            AND coalesce((SELECT value FROM settings WHERE key='remember_panel_position'),'true')='true'""",
                             (snapshot, generation)).rowcount
        if not written:
            raise PanelStateConflict("弹窗位置设置已变更")


def period_bounds(period, date):
    if period not in ("day", "week"):
        raise ValueError("周期须为 day 或 week")
    try:
        anchor = dt.date.fromisoformat(date) if date else dt.date.today()
        start = anchor if period == "day" else anchor - dt.timedelta(days=anchor.weekday())
        stop = start + dt.timedelta(days=1 if period == "day" else 7)
        midnight = dt.time()
        return start, stop, dt.datetime.combine(start, midnight).timestamp(), dt.datetime.combine(stop, midnight).timestamp()
    except (ValueError, OverflowError, OSError):
        raise ValueError("日期格式须为 YYYY-MM-DD，可选择有效的本地日期") from None


AGGREGATES = """count(*) AS calls, sum(total_tokens) AS tokens,
                count(total_tokens) AS token_calls, sum(usd) AS usd, count(usd) AS priced_calls"""
# Missing rows contribute zero; rows with entirely unknown usage retain NULL.
SOURCE_SUMS = ", ".join(
    f"CASE WHEN count(*) FILTER (WHERE provider='{source}') = 0 THEN 0 "
    f"ELSE sum(total_tokens) FILTER (WHERE provider='{source}') END AS {source}"
    for source in PROVIDERS)


def amounts(row, rate):
    data = dict(row)
    usd = data.pop("usd")
    data["estimated_cny"] = usd * rate if usd is not None else (None if data["calls"] else 0)
    if not data["calls"]:
        data["tokens"] = 0
    return data


def event_amounts(row, rate):
    data = dict(row)
    usd = data.pop("usd")
    data["estimated_cny"] = usd * rate if usd is not None else None
    return data


def model_breakdown(db, condition, args, rate):
    rows = db.execute("SELECT provider,model,tier," + AGGREGATES + " FROM events" + condition +
                      " GROUP BY provider,model,tier ORDER BY calls DESC,provider,model,tier", args)
    return [amounts(row, rate) for row in rows]


def compact_value(value, lower_bound=False):
    for magnitude, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if value >= magnitude:
            scaled = value / magnitude
            if lower_bound:
                scaled = math.floor(10 * scaled) / 10
            return f"{scaled:.1f}".rstrip("0").rstrip(".") + suffix
    return str(value)


def quota_window_key(row):
    group = QUOTA_GROUPS.get(quota_week._group(row))
    period = QUOTA_PERIODS.get(row["window_minutes"])
    return f"{group[0]}_{period[0]}" if group and period else None


def _current_percentages(db, prefs, *, alerts=False):
    """Read each window once. A new empty or expired sample supersedes older ones."""
    now = time.time()
    age_limit = 86400 if alerts else quota_week.WEEK_SECONDS
    rows = db.execute("""
        SELECT provider,id,label,remaining_percent,ts,reset_at,window_minutes FROM (
            SELECT *, row_number() OVER (PARTITION BY provider,id ORDER BY ts DESC) AS position
            FROM quotas WHERE ts BETWEEN ? AND ?
        ) WHERE position=1 ORDER BY ts DESC,provider,id""", (now - age_limit, now))
    result = {}
    seen = set()
    for row in rows:
        if not prefs.get(row["provider"] + "_enabled"):
            continue
        key = quota_window_key(row)
        if key and key in seen:
            continue
        seen.add(key)
        left, reset, duration = row["remaining_percent"], row["reset_at"], row["window_minutes"]
        if (left is None or (reset is not None and reset <= now) or
                (duration is not None and row["ts"] + duration * 60 <= now)):
            continue
        if alerts:
            threshold = prefs["quota_thresholds"].get(key, prefs["quota_threshold"])
            # A full, just-reset bucket may omit its countdown. It can confirm
            # recovery, but a low alert needs a reset for once-per-cycle delivery.
            if reset is None and not (prefs["quota_recovery"] and key and left > threshold):
                continue
            alert = dict(row, window_key=key, threshold=threshold)
            if key:
                name, _, period = QUOTA_WINDOWS[key]
                alert["label"] = f"{name} · {period}"
            result[key or (row["provider"], row["id"])] = alert
        elif key:
            result[key] = left
    return result


def current_quota_alerts(db, prefs):
    return list(_current_percentages(db, prefs, alerts=True).values())


def _menu_quota(db, prefs):
    remaining = _current_percentages(db, prefs)
    mode = prefs["menu_display"]
    if mode == "quota_lowest":
        candidates = [key for key in prefs["menu_quota_favorites"] if key in remaining]
        if not candidates:
            return "额度 —", "关注的额度窗口暂无有效百分比"
        keys = [min(candidates, key=remaining.get)]
    elif mode == "quota_pair":
        keys = prefs["menu_quota_pair"]
    else:
        keys = [prefs["menu_quota_pin"]]
    mixed = len({QUOTA_WINDOWS[k][2] for k in keys}) > 1
    fields, hints = [], []
    for key in keys:
        group, short, period = QUOTA_WINDOWS[key]
        label = f"{group} {period}"
        percent = remaining.get(key)
        if percent is None:
            enabled = prefs["codex_enabled" if key.startswith("codex_") else "antigravity_enabled"]
            display = "—"
            detail = "暂无有效百分比" if enabled else "已暂停"
        else:
            display = ("<1%" if 0 < percent < 1 else ">99%" if 99 < percent < 100
                       else f"{math.floor(percent + 0.5)}%")
            detail = f"{percent:g}%"
        prefix = short + (period if mixed else "") if mode == "quota_pair" else label
        fields.append(f"{prefix} {display}")
        hints.append(f"{label} {detail}")
    return " ".join(fields), "  ·  ".join(hints)


def menu_status(db, prefs):
    mode = prefs["menu_display"]
    text = ""
    hint = None
    if mode in ("tokens", "cost"):
        column = "total_tokens" if mode == "tokens" else "usd"
        _, _, start, end = period_bounds("day", None)
        calls, known, value = db.execute(
            f"SELECT count(*),count({column}),sum({column}) FROM events WHERE ts>=? AND ts<?",
            (start, end)).fetchone()
        partial = known < calls
        if calls and not known:
            text = "—"
        elif mode == "tokens":
            text = ("≥" if partial else "") + compact_value(value or 0, partial)
        else:
            cost = (value or 0) * prefs["usd_cny"]
            if partial:
                cost = math.floor(cost * 100) / 100
            shown = compact_value(cost, partial) if cost >= 1000 else f"{cost:.2f}"
            text = ("≥" if partial else "≈") + "¥" + shown
    elif mode == "quota" and not prefs["codex_enabled"]:
        text = "Codex 已暂停"
    elif mode == "quota":
        now = time.time()
        text = "Codex —"
        # Each lookup reads the newest entry of one indexed account window.
        for slot in ("primary", "secondary"):
            quota = db.execute(
                "SELECT remaining_percent,reset_at FROM quotas WHERE provider='codex' "
                "AND id=? AND ts<=? ORDER BY observed_day DESC LIMIT 1",
                ("codex/" + slot, now)).fetchone()
            if quota and quota[0] is not None and quota[1] is not None and quota[1] > now:
                text = f"Codex {quota[0]:g}%"
                break
    elif mode in ("quota_pin", "quota_pair", "quota_lowest"):
        text, hint = _menu_quota(db, prefs)
    keys = ("menu_display", "theme", "refresh_seconds", "quota_alerts", "quota_threshold", "quota_recovery")
    result = {key: prefs[key] for key in keys} | {"text": text}
    if hint:
        result["quota_hint"] = hint
    return result


def latest_quotas(db, upper, provider="all", inclusive=False):
    comparison = "<=" if inclusive else "<"
    quota_query = ("SELECT *, row_number() OVER (PARTITION BY provider,id ORDER BY ts DESC) AS rank "
                  "FROM quotas WHERE ts " + comparison + " ?")
    args = [upper]
    if provider != "all":
        quota_query += " AND provider=?"
        args.append(provider)
    return [dict(row) for row in db.execute(
        "SELECT provider,id,label,remaining_percent,remaining_amount,unit,ts,reset_at,window_minutes "
        "FROM (" + quota_query + ") WHERE rank=1 ORDER BY provider,window_minutes,label", args)]


def source_status(db, prefs):
    sources = {p: dict(state="starting", detail="正在读取本机用量记录") for p in PROVIDERS}
    for row in db.execute("SELECT * FROM sources"):
        sources[row["provider"]] = dict(state=row["state"], detail=row["detail"])
    for p in PROVIDERS:
        if not prefs[p + "_enabled"]:
            sources[p] = dict(state="paused", detail="已暂停采集，历史记录可继续查看")
    return sources


def _range_usd(db, provider, group, start, end):
    """Only complete, model-matched prices are usable. Both ranges are (start, end]."""
    models, args = quota_week.model_predicate(group)
    condition = "provider=? AND ts>? AND ts<=?"
    if models:
        condition += " AND " + models
    row = db.execute(f"""SELECT CASE WHEN count(*)=count(usd) THEN sum(usd) END
                         FROM events WHERE {condition}""", (provider, start, end, *args)).fetchone()
    return finite(row[0])


def _calibration_tail(db, provider, key):
    row = db.execute("SELECT value FROM state WHERE provider=? AND key=?",
                     (provider, "calibration/" + key)).fetchone()
    return json.loads(row[0]) if row else {}


def _archive_quota_history(db, cutoff):
    """Keep completed measurement intervals and one boundary per meter, not the chart."""
    minute = int(cutoff // 60)
    expired = {}
    for row in db.execute("SELECT * FROM quota_history WHERE minute<? ORDER BY minute", (minute,)):
        expired.setdefault((row["provider"], row["id"]), []).append(dict(row))
    for (provider, key), samples in expired.items():
        label = db.execute("SELECT label FROM quotas WHERE provider=? AND id=? ORDER BY ts DESC LIMIT 1",
                           (provider, key)).fetchone()
        group = quota_week._group(dict(provider=provider, id=key, label=label[0] if label else ""))
        if not group:
            continue
        ranges, tail = quota_forecast.calibration_ranges(samples, **_calibration_tail(db, provider, key))
        db.executemany("INSERT OR IGNORE INTO quota_calibration VALUES (?,?,?,?,?,?,NULL)",
                       ((provider, group, *span) for span in ranges if span[0] is not None))
        db.execute("INSERT OR REPLACE INTO state VALUES (?,?,?)",
                   (provider, "calibration/" + key, json.dumps(tail)))
    if expired:
        db.execute("DELETE FROM quota_history WHERE minute<?", (minute,))


def _price_archived_ranges(db):
    pending = db.execute("""SELECT provider,model_group,minutes,start_ts,end_ts
                            FROM quota_calibration WHERE usd IS NULL""").fetchall()
    for provider, group, minutes, start, end in pending:
        # Zero excludes missing or incomplete intervals until the ledger changes.
        cost = _range_usd(db, provider, group, start, end) or 0
        db.execute("""UPDATE quota_calibration SET usd=?
                      WHERE provider=? AND end_ts=? AND model_group=? AND minutes=?""",
                   (cost, provider, end, group, minutes))


def _calibration_rates(db, quotas, histories, upper, inclusive):
    """Build intervals per meter, then pool their costs by model group and duration."""
    comparison = "<=" if inclusive else "<"
    totals = {}
    for provider, group, minutes, cost, points in db.execute(f"""
            SELECT provider,model_group,minutes,total(usd),total(points) FROM quota_calibration
            WHERE end_ts{comparison}? AND usd>0 GROUP BY provider,model_group,minutes""", (upper,)):
        totals[provider, group, minutes] = (cost, points)
    ranges = {}
    for quota in quotas:
        provider, key, group = quota["provider"], quota["id"], quota_week._group(quota)
        if not group:
            continue
        tail = _calibration_tail(db, provider, key)
        spans, _ = quota_forecast.calibration_ranges(histories[provider, key], **tail)
        for minutes, start, end, drop in spans:
            if minutes is not None:
                ranges[provider, group, minutes, end] = (start, drop)
    # A rate update may commit between collector writes. Read its new prices immediately.
    for provider, group, minutes, end, start, drop in db.execute(f"""
            SELECT provider,model_group,minutes,end_ts,start_ts,points FROM quota_calibration
            WHERE end_ts{comparison}? AND usd IS NULL""", (upper,)):
        ranges[provider, group, minutes, end] = (start, drop)
    for (provider, group, minutes, end), (start, drop) in ranges.items():
        cost = _range_usd(db, provider, group, start, end)
        if cost and cost > 0:
            key = provider, group, minutes
            dollars, points = totals.get(key, (0, 0))
            totals[key] = (dollars + cost, points + drop)
    return {key: finite(dollars / points) for key, (dollars, points) in totals.items()}


def _last_quota_calls(db, quotas, upper, inclusive):
    """Share the latest matching call across the short and weekly windows."""
    comparison = "<=" if inclusive else "<"
    calls = {}
    for provider, group in {(q["provider"], quota_week._group(q)) for q in quotas}:
        models, args = quota_week.model_predicate(group)
        condition = f"provider=? AND ts{comparison}?"
        if models:
            condition += " AND " + models
        row = db.execute(f"SELECT ts FROM events WHERE {condition} ORDER BY ts DESC LIMIT 1",
                         (provider, upper, *args)).fetchone()
        if row:
            calls[provider, group] = row["ts"]
    return calls


def quota_overview(db, date=None):
    now = time.time()
    upper = now
    day_start = dt.datetime.combine(dt.date.fromtimestamp(now), dt.time()).timestamp()
    inclusive = True
    if date is not None:
        day, _, start, end = period_bounds("day", date)
        if date != day.isoformat():
            raise ValueError("日期格式须为 YYYY-MM-DD")
        if end <= now:
            day_start, upper, inclusive = start, end, False
    quotas = latest_quotas(db, upper, inclusive=inclusive)
    prefs = settings(db)
    groups = {(q["provider"], q["id"]): [] for q in quotas}
    # Forecasts use the full retained history, independent of the visible chart range.
    retained = now - QUOTA_RETENTION_SECONDS
    calls = _last_quota_calls(db, quotas, upper, inclusive)
    costs = {key: _range_usd(db, *key, last - quota_forecast.HOUR, last) for key, last in calls.items()}
    comparison = "<=" if inclusive else "<"
    samples = db.execute(f"""SELECT provider,id,ts,remaining_percent,remaining_amount,unit,reset_at,window_minutes
        FROM quota_history WHERE minute<=? AND ts{comparison}?
        ORDER BY minute""", (int(upper // 60), upper))
    for row in samples:
        sample = dict(row)
        group = groups.get((sample.pop("provider"), sample.pop("id")))
        if group is not None:
            group.append(sample)
    rates = _calibration_rates(db, quotas, groups, upper, inclusive)
    for quota in quotas:
        provider = quota["provider"]
        history = groups[provider, quota["id"]]
        quota["window_key"] = quota_window_key(quota)
        group = quota_week._group(quota)
        quota["family"] = {quota_week.GEMINI: "gemini", quota_week.THIRD_PARTY: "third_party"}.get(group, "all")
        rate = rates.get((provider, group, quota["window_minutes"])) if quota["remaining_percent"] is not None else None
        history = [p for p in history if p["ts"] >= retained]
        quota["forecast"] = quota_forecast.describe(
            quota, history, upper, prefs[provider + "_enabled"], day_start, calls.get((provider, group)),
            hour_usd=costs.get((provider, group)), usd_per_point=rate)
        quota["history"] = [p for p in history if p["ts"] >= upper - QUOTA_CHART_SECONDS]
    return dict(generated_at=now, quotas=quotas, sources=source_status(db, prefs))


def unix_seconds(value):
    if value is None:
        return None
    try:
        ts = float(value)
        if not math.isfinite(ts) or isinstance(value, bool):
            raise ValueError
        dt.datetime.fromtimestamp(ts)
        return ts
    except (TypeError, ValueError, OverflowError, OSError):
        raise ValueError("时间范围须使用有效的 Unix 秒时间戳") from None


class WeekChanged(Exception):
    """A weekly cursor refers to a previous set of quota windows."""


class SessionsChanged(Exception):
    """A backfill changed the groups within a paginated session snapshot."""


def encode_cursor(key):
    return base64.urlsafe_b64encode(json.dumps(key, separators=(",", ":")).encode()).decode()


def read_cursor(cursor, filters, sort):
    selected, start, end = filters[:3]
    try:
        data = base64.b64decode(cursor, altchars=b"-_", validate=True)
        selection, ts, provider, event_id, listed, *score = json.loads(data)
        if (len(filters) >= 4 and isinstance(filters[3], str) and isinstance(selection, list)
                and len(selection) == len(filters) and isinstance(selection[3], str)
                and selection[:3] == filters[:3] and selection[4:] == filters[4:] and selection[3] != filters[3]):
            raise WeekChanged("额度周已更新，请刷新调用列表")
        if (selection != filters or finite(ts) is None or provider not in PROVIDERS or
                not isinstance(event_id, str) or not event_id or
                (selected != "all" and selected != provider) or
                (start is not None and ts < start) or (end is not None and ts >= end)):
            raise ValueError
        if (type(listed) is not int or not 0 < listed < MONITOR_LIST_LIMIT or
                len(score) != (0 if sort == "time" else 1)):
            raise ValueError
        if sort in ("sessions", "turns"):
            stamp = score[0]
            if (not isinstance(stamp, list) or len(stamp) != 2 or finite(stamp[0]) is None or
                    ts > stamp[0] or not isinstance(stamp[1], str) or len(stamp[1]) != 64):
                raise ValueError
        elif score and score[0] is not None:
            value = token_count(score[0]) if sort == "tokens" else finite(score[0])
            if value is None:
                raise ValueError
        return ts, provider, event_id, listed, score[0] if score else None
    except (TypeError, ValueError, binascii.Error, RecursionError, OverflowError):
        raise ValueError("分页位置无效，请重新选择筛选条件") from None


def monitor_page(db, conditions, args, filters, cursor, rate, sort, page_size):
    provider = filters[0]
    column = {"time": None, "tokens": "total_tokens", "cost": "usd"}[sort]
    listed = 0
    if cursor is not None:
        ts, source, event_id, listed, score = read_cursor(cursor, filters, sort)
        # Seek by time and break ties by the same stable log IDs used in cursors.
        if provider == "all":
            tie, values = "ts,provider,id", [ts, source, event_id]
        else:
            tie, values = "ts,id", [ts, event_id]
        marks = ",".join("?" for _ in values)
        seek = f"({tie})<({marks})"
        if column and score is None:
            seek = f"{column} IS NULL AND {seek}"
        elif column:
            seek = f"({column} IS NULL OR ({column},{tie})<(?,{marks}))"
            values.insert(0, score)
        conditions = [*conditions, seek]
        args = [*args, *values]
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    # Multiple weekly windows form an OR. SQLite's multi-index OR plan sorts
    # the entire matching set on every page. Seek the ordered index instead.
    table = "events"
    order = "ts DESC,provider DESC,id DESC"
    if column:
        order = f"{column} DESC," + order  # SQLite orders NULL last in descending order.
    else:
        table += " INDEXED BY events_time"
    sql = "SELECT " + _EVENT_COLUMNS + " FROM " + table + where + " ORDER BY " + order
    if page_size is None:
        return (event_amounts(row, rate) for row in db.execute(sql, args))
    rows = db.execute(sql + " LIMIT ?", [*args, min(page_size + 1, MONITOR_LIST_LIMIT - listed)]).fetchall()
    next_cursor = None
    if len(rows) > page_size:
        rows.pop()
        last = rows[-1]
        key = [filters, last["ts"], last["provider"], last["id"], listed + len(rows)]
        if column:
            key.append(last[column])
        next_cursor = encode_cursor(key)
    return dict(events=[event_amounts(row, rate) for row in rows], next_cursor=next_cursor)


def _turn_order(db, provider, session_id):
    """First call and ordinal within a whole session, independent of UI filters."""
    rows = db.execute("""SELECT turn_id,id FROM events WHERE provider=? AND session_id=?
                         AND turn_id IS NOT NULL AND turn_id!='' ORDER BY ts,turn_id,id""",
                      (provider, session_id))
    order = {}
    for turn_id, event_id in rows:
        if turn_id not in order:
            order[turn_id] = (event_id, len(order) + 1)
    return order


def turn_number(db, provider, session_id, turn_id):
    if not session_id or not turn_id:
        return None
    item = _turn_order(db, provider, session_id).get(turn_id)
    return item[1] if item else None


def _describe_turns(db, turns, conditions, args):
    # Only look up sessions and models for the requested page. A date/model
    # filter narrows the totals and display model, but never renumbers turns.
    orders = {}
    # Treat filters as residual predicates, so each lookup seeks a single
    # turn instead of scanning the entire selected date range for every row.
    where = " AND (" + " AND ".join(conditions) + ") IS TRUE" if conditions else ""
    for row in turns:
        provider, session, turn = row["provider"], row["session_id"], row["turn_id"]
        row["has_message"] = bool(row["has_message"])
        row["turn_number"] = None
        if row.pop("single_id") is None:
            if session:
                key = provider, session
                if key not in orders:
                    orders[key] = _turn_order(db, provider, session)
                row["id"], row["turn_number"] = orders[key][turn]
            else:
                row["id"] = db.execute("""SELECT id FROM events
                    WHERE provider=? AND session_id IS ? AND turn_id=? ORDER BY ts,id LIMIT 1""",
                    (provider, session, turn)).fetchone()[0]
            # The final call can lack a model (e.g. an internal compaction).
            # Keep the tier paired with the latest known model.
            models = db.execute(f"""SELECT model,tier FROM events
                WHERE provider=? AND session_id IS ? AND turn_id=?{where}
                ORDER BY ts DESC,id DESC""", [provider, session, turn, *args])
            model = next(models)
            if not model[0] or model[0] == "unknown":
                model = next((item for item in models if item[0] and item[0] != "unknown"), model)
        else:
            model = db.execute("SELECT model,tier FROM events WHERE provider=? AND id=?",
                               (provider, row["id"])).fetchone()
        row["model"], row["tier"] = model


def session_page(db, conditions, args, filters, cursor, rate, page_size, sort="time", *, view="sessions"):
    turns = view == "turns"
    identity = "id" if turns else "session_id"
    changed = "历史调用已更新，请刷新对话列表" if turns else "历史调用已更新，请刷新会话列表"
    previous, anchor, listed = None, None, 0
    if cursor is not None:
        ts, provider, ident, listed, previous = read_cursor(cursor, filters, view)
        anchor = ts, provider, ident
        conditions = [*conditions, "ts<=?"]
        args = [*args, previous[0]]
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    order = {"time": "", "tokens": "tokens DESC,", "cost": "usd DESC,"}[sort]
    if turns:
        # min(id) gives a unique, deterministic pagination tie-breaker.
        # _describe_turns replaces it with the first call of the full turn.
        columns = f"""provider,session_id,turn_id,{_SINGLE_CALL} AS single_id,min(id) AS id,
                     count(*) FILTER (WHERE output_kind='message')>0 AS has_message"""
        grouping = "provider,session_id,turn_id,single_id"
    else:
        columns = "provider,NULLIF(session_id,'') AS session_id"
        grouping = "provider,NULLIF(session_id,'')"
    rows = db.execute(f"""SELECT {columns},min(ts) AS first_ts,max(ts) AS last_ts,{AGGREGATES}
            FROM events {where} GROUP BY {grouping}
            ORDER BY {order}last_ts DESC,provider DESC,{identity} DESC""", args)
    if page_size is None:
        return (amounts(row, rate) for row in rows if row["session_id"] is not None)

    # One sorted scan supplies both the full subtotal and the requested page.
    # A replay can reprice a session or move it across pages without changing
    # any counts. Bind the cursor to the ordered aggregates below its ceiling.
    items = []
    total = dict(calls=0, tokens=0, token_calls=0, priced_calls=0, usd=0)
    count = unknown_calls = 0
    ceiling = None
    digest = hashlib.sha256()
    stop = min(listed + page_size, MONITOR_LIST_LIMIT)
    for row in rows:
        digest.update(repr(tuple(row)).encode())
        if ceiling is None or row["last_ts"] > ceiling:
            ceiling = row["last_ts"]
        for key in total:
            total[key] += row[key] or 0
        if row[identity] is None:
            unknown_calls += row["calls"]
            continue
        count += 1
        if count == listed and anchor != (row["last_ts"], row["provider"], row[identity]):
            raise SessionsChanged(changed)
        if listed < count <= stop:
            items.append(amounts(row, rate))
    stamp = [ceiling, digest.hexdigest()]
    if previous is not None and previous != stamp:
        raise SessionsChanged(changed)
    next_cursor = None
    if stop < min(count, MONITOR_LIST_LIMIT):
        last = items[-1]
        next_cursor = encode_cursor([filters, last["last_ts"], last["provider"], last[identity],
                                     stop, stamp])
    if turns:
        _describe_turns(db, items, conditions, args)
    result = {view: items, "next_cursor": next_cursor}
    if cursor is None:
        if not total["token_calls"]:
            total["tokens"] = None
        if not total["priced_calls"]:
            total["usd"] = None
        result["detail_summary"] = amounts(total, rate)
        if turns:
            result["turn_count"] = count
        else:
            result.update(session_count=count, unknown_calls=unknown_calls)
    return result


# Some clients record only total input and cache reads. Others provide the
# uncached part independently, including when the cache counters are absent.
_UNCACHED = """coalesce(uncached_input_tokens,
    CASE WHEN cached_tokens BETWEEN 0 AND input_tokens THEN input_tokens-cached_tokens
         WHEN input_tokens=0 AND cached_tokens IS NULL THEN 0 END)"""
_EVENT_COLUMNS = ",".join(f"{_UNCACHED} AS {key}" if key == "uncached_input_tokens" else key
                          for key in EVENT_FIELDS)


def turn_events(db, provider, event_id):
    """Resolve an entire turn from a ledger call, never a page-supplied session."""
    selected = db.execute(f"SELECT {_EVENT_COLUMNS},{_SINGLE_CALL} AS single_id FROM events WHERE provider=? AND id=?",
                          (provider, event_id)).fetchone()
    if not selected:
        return []
    rate = settings(db)["usd_cny"]
    selected = dict(selected)
    if selected.pop("single_id") is not None:
        return [event_amounts(selected, rate)]
    rows = db.execute(f"""SELECT {_EVENT_COLUMNS} FROM events WHERE provider=? AND session_id IS ?
                          AND turn_id=? ORDER BY ts,id""", (provider, selected["session_id"], selected["turn_id"]))
    return [event_amounts(row, rate) for row in rows]


_CACHE_KNOWN = "cached_tokens BETWEEN 0 AND input_tokens"
_METRICS = AGGREGATES + f""",sum({_UNCACHED}) AS uncached,count({_UNCACHED}) AS uncached_calls,
    sum(input_tokens) FILTER (WHERE {_CACHE_KNOWN}) AS known_input,
    sum(cached_tokens) FILTER (WHERE {_CACHE_KNOWN}) AS cached,
    count(*) FILTER (WHERE {_CACHE_KNOWN}) AS cache_calls"""


def _metrics(rows, rate):
    """Combine provider totals, weighting the cache percentage by known input."""
    data = {key: sum(row[key] or 0 for row in rows) for key in (
        "calls", "tokens", "token_calls", "usd", "priced_calls", "uncached", "uncached_calls",
        "known_input", "cached", "cache_calls")}
    for key, count in (("tokens", "token_calls"), ("usd", "priced_calls"), ("uncached", "uncached_calls")):
        if data["calls"] and not data[count]:
            data[key] = None
    inputs, cached = data.pop("known_input"), data.pop("cached")
    data["cache_rate"] = 100 * cached / inputs if inputs else None
    return amounts(data, rate)


def _comparison(db, conditions, args, now, compare, rate):
    # Both comparisons use local wall time, even on a clock-change day.
    today = dt.datetime.fromtimestamp(now)
    midnight = dt.datetime.combine(today.date(), dt.time())
    if compare == "day":
        current = midnight, today
        previous = midnight - dt.timedelta(days=1), today - dt.timedelta(days=1)
    else:
        current = midnight - dt.timedelta(days=7), midnight
        previous = midnight - dt.timedelta(days=14), current[0]

    def summary(start, end):
        start, end = start.timestamp(), end.timestamp()
        where = " AND ".join([*conditions, "ts>=?", "ts<?"])
        row = db.execute(f"SELECT {_METRICS} FROM events WHERE " + where, [*args, start, end]).fetchone()
        return dict(start=start, end=end, **_metrics([row], rate))

    return dict(current=summary(*current), previous=summary(*previous))


def _metric_totals(rows, rate):
    totals = {p: _metrics([row for row in rows if row["provider"] == p], rate) for p in PROVIDERS}
    totals["all"] = _metrics(rows, rate)
    return totals


def range_series(db, condition, args, start, end, newest, rate):
    if start is None or (end is None and newest is None):
        return [], _metric_totals([], rate)
    # For an unbounded upper limit the newest timestamp is inclusive.
    stop = newest if end is None else end
    span = stop - start
    first_day = dt.date.fromtimestamp(start)
    last_day = dt.date.fromtimestamp(math.floor(newest) if end is None else math.ceil(end) - 1)
    days = (last_day - first_day).days + 1
    if span <= 86400 or days == 1:
        steps = (1, 5, 15, 30, 60, 300, 900, 1800, 3600, 7200)
        step = next(seconds for seconds in steps if seconds * 25 >= span)
        size = math.floor(span / step) + 1 if end is None else math.ceil(span / step)
        starts = [start + i * step for i in range(max(1, size))]
        label = "%H:%M:%S" if step < 60 else "%H:%M"
        bucket = "CAST((ts - ?) / ? AS INTEGER)"
        bucket_args = [start, step]
    else:
        # Local calendar days have 23 or 25 hours at daylight-saving changes.
        width = math.ceil(days / 25)
        starts = [dt.datetime.combine(first_day + dt.timedelta(days=i), dt.time()).timestamp()
                  for i in range(0, days, width)]
        starts[0] = start
        label = "%Y-%m-%d"
        # Truncate subsecond timestamps before passing them through SQLite's
        # date functions, which round to milliseconds at midnight.
        seconds = "CAST(ts AS INTEGER) - (ts < CAST(ts AS INTEGER))"
        bucket = f"CAST((julianday(date({seconds},'unixepoch','localtime')) - julianday(?)) / ? AS INTEGER)"
        bucket_args = [first_day.isoformat(), width]
    # All-history buckets keep their natural end as more calls arrive.
    last_end = end
    if last_end is None:
        try:
            if span <= 86400 or days == 1:
                last_end = starts[-1] + step
            else:
                after_last = first_day + dt.timedelta(days=len(starts) * width)
                last_end = dt.datetime.combine(after_last, dt.time()).timestamp()
            dt.datetime.fromtimestamp(last_end)
        except (OverflowError, OSError, ValueError):
            last_end = math.nextafter(dt.datetime.max.timestamp(), -math.inf)
    buckets = [{} for _ in starts]
    # At most 25 buckets per source. The legend can reuse these weighted
    # counters instead of scanning the entire ledger once per metric.
    rows = db.execute(f"SELECT {bucket} AS bucket,provider,{_METRICS} FROM events" +
                      condition + " GROUP BY bucket,provider", [*bucket_args, *args]).fetchall()
    for row in rows:
        buckets[row["bucket"]][row["provider"]] = row
    series = []
    for ts, until, providers in zip(starts, [*starts[1:], last_end], buckets):
        item = _metrics(providers.values(), rate)
        sources = {}
        for p in PROVIDERS:
            values = _metrics([providers[p]] if p in providers else [], rate)
            sources[p] = {key: values[key] for key in ("tokens", "calls", "uncached", "cache_rate")}
            sources[p]["cost"] = values["estimated_cny"]
        item.update(ts=ts, end=until, label=dt.datetime.fromtimestamp(ts).strftime(label),
                    by_provider={p: source["tokens"] for p, source in sources.items()},
                    metrics_by_provider=sources)
        series.append(item)
    return series, _metric_totals(rows, rate)


class HistoryCache:
    """One overview and one first page per view and provider, scoped to one ledger."""
    def __init__(self):
        self._entries = {}
        # A session list and its overview are requested in parallel.
        self._locks = {part: threading.Lock() for part in ("overview", "events", "sessions", "turns")}

    def read(self, provider, part, stamp, load):
        slot = (provider, part)
        with self._locks[part]:
            entry = self._entries.get(slot)
            if entry is None or entry[0] != stamp:
                entry = self._entries[slot] = (stamp, load())
        # Callers attach current session names and timestamps to their own response.
        return deepcopy(entry[1])


def monitor_overview(db, conditions, args, start, end, rate):
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    sums = dict(db.execute("SELECT min(ts) AS oldest,max(ts) AS newest," + AGGREGATES +
                           " FROM events" + where, args).fetchone())
    oldest, newest = sums.pop("oldest"), sums.pop("newest")
    series, totals = range_series(db, where, args, oldest if start is None else start, end, newest, rate)
    return dict(summary=amounts(sums, rate), series=series, metric_totals=totals,
                breakdown=model_breakdown(db, where, args, rate))


def session_keys(db, provider="all"):
    """Resolve titles outside the ledger, without storing private session names."""
    if provider not in ("all", *PROVIDERS):
        raise ValueError("调用来源无效")
    sql = "SELECT DISTINCT provider,session_id FROM events WHERE session_id IS NOT NULL AND session_id!=''"
    args = []
    if provider != "all":
        sql += " AND provider=?"
        args.append(provider)
    return [tuple(row) for row in db.execute(sql, args)]


def export_rows(db, **params):
    """Iterate the whole matching selection inside the caller's read snapshot."""
    if "cursor" in params or "limit" in params:
        raise ValueError("导出不接受分页参数")
    return monitor(db, _export=True, **params)


def monitor(db, provider="all", start=None, end=None, cursor=None, period=None, group=None,
            bucket_start=None, bucket_end=None, sort="time", view="events", session=None, limit=None,
            family="all", compare=None, *, cache=None, session_keys=None, _export=False):
    page_size = None if _export else PAGE_SIZE
    if limit is not None:
        try:
            page_size = int(str(limit))
        except ValueError:
            raise ValueError("分页条数无效") from None
        if cursor is None or not 1 <= page_size <= MONITOR_LIST_LIMIT:
            raise ValueError("分页条数须用于续页，并介于 1 和 2000 之间")
    if period is not None and (period != "week" or start is not None or end is not None):
        raise ValueError("额度周须单独选择，自定义时间请使用 start 和 end")
    start, end = unix_seconds(start), unix_seconds(end)
    if provider not in ("all", *PROVIDERS):
        raise ValueError("调用来源无效")
    if family not in ("all", "gemini", "third_party") or (provider == "codex" and family != "all"):
        raise ValueError("额度模型组无效")
    if compare not in (None, "day", "week"):
        raise ValueError("对比时段无效")
    if start is not None and end is not None and start >= end:
        raise ValueError("开始时间必须早于结束时间")
    if sort not in ("time", "tokens", "cost"):
        raise ValueError("调用排序参数无效")
    if view not in ("events", "sessions", "turns"):
        raise ValueError("调用视图无效")
    if _export and view == "turns":
        view = "events"  # CSV continues to list each individual model call.
    if session is not None:
        try:
            session = json.loads(session)
        except (TypeError, ValueError, RecursionError):
            raise ValueError("会话筛选格式无效") from None
        if (not isinstance(session, list) or len(session) != 2 or session[0] not in PROVIDERS or
                not isinstance(session[1], str) or not session[1].strip()):
            raise ValueError("会话筛选须包含来源和会话 ID")
    if group is not None:
        try:
            group = json.loads(group)
        except (TypeError, ValueError, RecursionError):
            raise ValueError("模型与速度档筛选格式无效") from None
        if (not isinstance(group, list) or len(group) != 3 or group[0] not in PROVIDERS or
                any(v is not None and not isinstance(v, str) for v in group[1:])):
            raise ValueError("模型与速度档须包含来源、模型和档位")
    bucket_start, bucket_end = unix_seconds(bucket_start), unix_seconds(bucket_end)
    if ((bucket_start is None) != (bucket_end is None) or
            (bucket_start is not None and bucket_start >= bucket_end)):
        raise ValueError("柱图区间须同时提供有效的起止时间")
    source_conditions, source_args = [], []
    if family != "all":
        provider = "antigravity"
        group_name = quota_week.GEMINI if family == "gemini" else quota_week.THIRD_PARTY
        models, values = quota_week.model_predicate(group_name)
        source_conditions.append(models)
        source_args.extend(values)
    if provider != "all":
        source_conditions.append("provider=?")
        source_args.append(provider)
    conditions, args = source_conditions.copy(), source_args.copy()
    filters = [provider, start, end]
    now = time.time()
    weekly = {}
    if period == "week":
        snapshots = latest_quotas(db, now, provider, inclusive=True)
        # Use a previously reported exact time for the same Codex reset so
        # small countdown fluctuations do not invalidate filters and cursors.
        for snapshot in snapshots:
            reset = snapshot["reset_at"]
            if snapshot["provider"] != "codex" or snapshot["window_minutes"] != 10080 or reset is None:
                continue
            recorded = db.execute("""SELECT reset_at FROM weekly_reset_days
                WHERE day=date(?,'unixepoch','localtime') AND provider='codex' AND id=? AND ts<=?""",
                                  (reset, snapshot["id"], now)).fetchone()
            if recorded is not None and abs(recorded["reset_at"] - reset) <= CODEX_RESET_JITTER:
                snapshot["reset_at"] = recorded["reset_at"]
        # A cleared countdown may overwrite today's last known reset time.
        waiting = {(q["provider"], q["id"]) for q in snapshots
                   if q["window_minutes"] == 10080 and q["reset_at"] is None}
        if waiting:
            _, _, midnight, tomorrow = period_bounds("day", dt.date.fromtimestamp(now).isoformat())
            evidence = db.execute("""SELECT provider,id,label,ts,reset_at,10080 AS window_minutes
                FROM weekly_reset_days WHERE reset_at>=? AND reset_at<? AND ts<=?""", (midnight, tomorrow, now))
            snapshots.extend(dict(row) for row in evidence if (row["provider"], row["id"]) in waiting)
        cycles = quota_week.resolve(snapshots, provider, now)
        if family != "all":
            cycles = [c for c in cycles if c["group"] in (group_name, quota_week.ALL_MODELS)]
        clause, values = quota_week.predicate(cycles)
        # Treat group membership as a residual predicate. SQLite should seek
        # with the outer time bounds/cursor even for a single weekly group.
        conditions.append(clause + " IS TRUE")
        args.extend(values)
        # Bind pages to the effective SQL selection. Remaining quota and the
        # observation timestamp can change without moving a single event.
        selection = json.dumps([clause, values], separators=(",", ":")).encode()
        cycle_key = hashlib.sha256(selection).hexdigest()
        filters.append(cycle_key)
        weekly = dict(cycles=cycles, cycle_key=cycle_key)
        bounds = [(c["start"], c["end"]) for c in cycles if c["start"] is not None and c["end"] is not None]
        if bounds:
            start = min(a for a, _ in bounds)
            end = max(b for _, b in bounds)
    if family != "all":
        filters.append({"family": family})
    # A validated cursor is already below end. A second upper bound can make
    # SQLite scan every preceding page instead of seeking to the cursor.
    for condition, value in [("ts>=?", start), ("ts<?", end if cursor is None or sort != "time" or view != "events" else None)]:
        if value is not None:
            conditions.append(condition)
            args.append(value)
    rate = settings(db)["usd_cny"]
    detail_conditions, detail_args = conditions.copy(), args.copy()
    if group is not None:
        detail_conditions.append("provider=? AND model IS ? AND tier IS ?")
        detail_args.extend(group)
    if bucket_start is not None:
        detail_conditions.append("ts>=? AND ts<?")
        detail_args.extend([bucket_start, bucket_end])
    if group is not None or bucket_start is not None or sort != "time":
        filters.append([group, bucket_start, bucket_end, sort])
    if session is not None:
        detail_conditions.append("provider=? AND session_id=?")
        detail_args.extend(session)
        filters.append({"session": session})
    if session_keys is not None:
        # A search may match thousands of sessions. Bind the full selection as
        # a single value, but keep the continuation URL bounded.
        matches = json.dumps(sorted(session_keys), separators=(",", ":"))
        detail_conditions.append("""(provider, session_id) IN (
            SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(?))""")
        detail_args.append(matches)
        filters.append({"matches": hashlib.sha256(matches.encode()).hexdigest()})

    # Read the revision in the same SQLite snapshot as the rate and results.
    if start is not None or end is not None or period is not None or cursor is not None or _export:
        cache = None
    if cache is not None:
        revision = db.execute("SELECT revision FROM event_revision").fetchone()[0]

    def read(part, selection, load):
        if cache is None:
            return load()
        return cache.read(provider, part, (revision, rate, selection), load)

    def details():
        if view in ("sessions", "turns"):
            return session_page(db, detail_conditions, detail_args, [*filters, {"view": view}],
                                cursor, rate, page_size, sort, view=view)
        page = monitor_page(db, detail_conditions, detail_args, filters, cursor, rate, sort, page_size)
        if cursor is None and not _export and detail_conditions != conditions:
            row = db.execute("SELECT " + AGGREGATES + " FROM events WHERE " +
                             " AND ".join(detail_conditions), detail_args).fetchone()
            page["detail_summary"] = amounts(row, rate)
        return page

    page = read(view, filters, details)
    if cursor is not None or _export:
        return page
    page.update(generated_at=now, list_limit=MONITOR_LIST_LIMIT)
    if view == "sessions":
        return page
    # Zones with the same current offset can have different historical DST rules.
    zone = (os.environ.get("TZ") or os.path.realpath("/etc/localtime")) if cache is not None else None
    overview = read("overview", (zone, family), lambda: monitor_overview(db, conditions, args, start, end, rate))
    page.setdefault("detail_summary", overview["summary"])
    page["detail_count"] = page["detail_summary"]["calls"]
    if compare is not None:
        page["comparison"] = _comparison(db, source_conditions, source_args, now, compare, rate)
    return dict(page, **overview, **weekly)


def dashboard(db, period="day", provider="all", date=None, offset=0):
    if provider not in ("all", *PROVIDERS) or offset < 0 or offset > 2**31-1:
        raise ValueError("来源或分页参数无效")
    start, stop, lower, upper = period_bounds(period, date)
    condition = " WHERE ts>=? AND ts<?"
    args = [lower, upper]
    if provider != "all":
        condition += " AND provider=?"
        args.append(provider)
    prefs = settings(db)
    rate = prefs["usd_cny"]
    summary = amounts(db.execute("SELECT " + AGGREGATES + " FROM events" + condition, args).fetchone(), rate)
    bucket = "strftime('%H',ts,'unixepoch','localtime')" if period == "day" else "date(ts,'unixepoch','localtime')"
    groups = db.execute(f"SELECT {bucket} AS bucket, {AGGREGATES}, {SOURCE_SUMS} FROM events" +
                        condition + " GROUP BY bucket", args)
    buckets = {}
    for row in groups:
        item = amounts(row, rate)
        item["by_provider"] = {source: item.pop(source) for source in PROVIDERS}
        buckets[item.pop("bucket")] = item
    keys = ([f"{h:02d}" for h in range(24)] if period == "day" else
            [(start + dt.timedelta(days=n)).isoformat() for n in range(7)])
    series = []
    for key in keys:
        item = buckets.get(key, dict(calls=0, tokens=0, estimated_cny=0, priced_calls=0, token_calls=0,
                                     by_provider=dict.fromkeys(PROVIDERS, 0)))
        series.append(dict(label=key, **item))
    breakdown = model_breakdown(db, condition, args, rate)
    events = [event_amounts(row, rate) for row in db.execute(
        "SELECT " + _EVENT_COLUMNS + " FROM events" + condition + " ORDER BY ts DESC,provider,id LIMIT ? OFFSET ?",
        [*args, PAGE_SIZE + 1, offset])]
    return dict(generated_at=time.time(), period=period, provider=provider, usd_cny=rate,
                start_date=start.isoformat(), end_date=(stop-dt.timedelta(days=1)).isoformat(),
                today_date=dt.date.today().isoformat(), summary=summary, series=series, breakdown=breakdown,
                events=events[:PAGE_SIZE], has_more=len(events)>PAGE_SIZE, offset=offset,
                quotas=latest_quotas(db, upper, provider), sources=source_status(db, prefs))
