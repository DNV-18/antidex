"""User-initiated, reviewable updates of official API text-token prices."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import hashlib
from html.parser import HTMLParser
from http.client import HTTPException
import json
import re
import secrets
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import pricing


_PREVIEW_SECONDS = 30 * 60
_ACTIVE = "rate_overrides"
_PREVIEW = "rate_preview"
_TIERS = {"Standard": "standard", "Fast": "priority", "Batch": "batch",
          "Flex": "flex", "Ultrafast": "ultrafast"}
_MODEL = re.compile(r"(?:gpt-[0-9]|gemini-[0-9]|claude-)[a-z0-9.-]{1,64}")
_PRICE = re.compile(r"\$([0-9]{1,5}(?:\.[0-9]{1,8})?)")


def _fingerprint(rates):
    # Changing the display order must not invalidate a preview or reprice the ledger.
    catalog = pricing.catalog(rates, display_order=False)
    return hashlib.sha256(json.dumps(catalog, sort_keys=True).encode()).hexdigest()


def _get(db, name):
    row = db.execute("SELECT value FROM settings WHERE key=?", (name,)).fetchone()
    return json.loads(row[0]) if row else None


def _set(db, name, value):
    db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)",
               (name, json.dumps(value, separators=(",", ":"), allow_nan=False)))


def _valid_rows(model, tier, rows):
    if not _MODEL.fullmatch(model) or tier not in _TIERS.values():
        return False
    # Promo rates carry date-specific logic in pricing.estimate. A plain table
    # must never overwrite them and accidentally apply the multiplier twice.
    if tier == "ultrafast" and model in pricing.PROMO_MODELS:
        return False
    if model.startswith("gpt-"):
        source, limits = pricing.OPENAI, ([None], [pricing.BOUNDARY], [pricing.BOUNDARY, None])
    elif model.startswith("gemini-"):
        source, limits = pricing.GOOGLE, ([None], [200_000, None])
    else:
        source, limits = pricing.ANTHROPIC, ([None],)
    if [row[0] for row in rows] not in limits or (source != pricing.OPENAI and tier != "standard"):
        return False
    for _, uncached, cached, output, url in rows:
        prices = [uncached, output] + ([] if cached is None else [cached])
        if (url != source or any(type(p) not in (float, int) or not 0 < p < 10_000 for p in prices)
                or (cached is not None and cached > uncached)):
            return False
    return True


def _read_active(db):
    """New bundled rules win over older downloads, per model and tier."""
    try:
        saved = _get(db, _ACTIVE)
        if not saved:
            return None, None
        checked = date.fromisoformat(saved["checked_on"]).isoformat()
        bundled_on = date.fromisoformat(saved["bundled_on"]).isoformat()
        rates = pricing.bundled_rates()
        used = False
        for model, tier, original, replacement in saved["items"]:
            old = rates.get((model, tier), [])
            if old != [tuple(row) for row in original] or (old and max(checked, bundled_on) < pricing.CHECKED_ON):
                continue
            if _valid_rows(model, tier, replacement):
                rates[model, tier] = [tuple(row) for row in replacement]
                used = True
        return (rates, checked) if used else (None, None)
    except (TypeError, KeyError, ValueError, IndexError, RecursionError):
        # A damaged local cache must not prevent opening the dashboard.
        return None, None


def current(db):
    """Return the active rate map for this SQLite snapshot, or None for built-ins."""
    return _read_active(db)[0]


def catalog(db):
    rates, applied = _read_active(db)
    return dict(pricing.catalog(rates), applied_on=applied)


def _reprice(db, rates, keys=None, *, preview=False):
    query = "SELECT * FROM events"
    models = []
    if keys is not None:
        # Look up actual log identifiers, including the documented Gemini
        # suffixes. Most new catalog entries have no matching local events.
        models = list({row["model"] for row in db.execute("SELECT DISTINCT provider,model,tier FROM events")
                       if pricing.rate_key(dict(row)) in keys})
        if not models:
            return 0
        query += " WHERE model IN (" + ",".join("?" for _ in models) + ")"
    count = 0
    for row in db.execute(query, models):
        event = dict(row)
        if keys is not None and pricing.rate_key(event) not in keys:
            continue
        quote = pricing.estimate(event, rates=rates)
        if (event["usd"], event["price_reason"]) == (quote["usd"], quote["reason"]):
            continue
        count += 1
        if not preview:
            db.execute("UPDATE events SET usd=?,price_reason=? WHERE event_pk=?",
                       (quote["usd"], quote["reason"], event["event_pk"]))
    return count


def _stamp(db, fingerprint):
    db.execute("INSERT OR REPLACE INTO settings VALUES ('catalog',?)", (fingerprint,))


def initialize(db):
    """Migrate the original price fingerprint in the same transaction as the ledger."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        active = current(db)
        fingerprint = _fingerprint(active)
        old = db.execute("SELECT value FROM settings WHERE key='catalog'").fetchone()
        if old is None or old[0] != fingerprint:
            _reprice(db, active)
            _stamp(db, fingerprint)
            db.execute("DELETE FROM settings WHERE key=?", (_PREVIEW,))


def _amounts(row):
    return dict(input=row[1], cached=row[2], output=row[3])


def _diff(rates, offered):
    changes, updates = [], {}
    for (model, tier), rows in offered.items():
        old = rates.get((model, tier), [])
        # No automatic deletion or new boundary for an existing price.
        if (len(rows) < len(old) or not _valid_rows(model, tier, rows)
                or any(a[0] != b[0] or (a[2] is not None and b[2] is None) for a, b in zip(old, rows))):
            continue
        for index, row in enumerate(rows):
            before = _amounts(old[index]) if index < len(old) else None
            after = _amounts(row)
            if before == after:
                continue
            updates[model, tier] = rows
            context = pricing.context_label(row[0], rows[index - 1][0] if index else 0)
            changes.append(dict(model=model, tier=tier, context=context, source=row[-1],
                                before=before, after=after))
    return changes, updates


def check(db):
    """Fetch first, then snapshot the changes. No database lock during network I/O."""
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(_fetch, _SOURCES))
    sources = [status for status, _ in results]
    offered = {key: rows for _, data in results for key, rows in data.items()}
    if not offered:
        raise OSError("未能核实官方费率，原有费率已保留。请检查网络或查看官方来源。")
    checked = date.today().isoformat()
    token, affected = None, 0
    with db:
        db.execute("BEGIN IMMEDIATE")
        rates = current(db) or pricing.bundled_rates()
        changes, updates = _diff(rates, offered)
        db.execute("DELETE FROM settings WHERE key=?", (_PREVIEW,))
        if changes:
            token = secrets.token_hex(16)
            affected = _reprice(db, rates | updates, updates.keys(), preview=True)
            _set(db, _PREVIEW, dict(token=token, fingerprint=_fingerprint(rates),
                                    checked_on=checked, expires=time.time() + _PREVIEW_SECONDS,
                                    items=[[*key, rows] for key, rows in updates.items()]))
    return dict(token=token, checked_on=checked, sources=sources, changes=changes, affected_calls=affected)


def apply(db, token):
    """Only the server's exact, unexpired preview can be applied, once."""
    if not isinstance(token, str) or not re.fullmatch("[a-f0-9]{32}", token):
        raise ValueError("费率预览标识无效")
    with db:
        db.execute("BEGIN IMMEDIATE")
        preview = _get(db, _PREVIEW)
        rates = current(db) or pricing.bundled_rates()
        if (not preview or token != preview["token"] or time.time() >= preview["expires"]
                or preview["fingerprint"] != _fingerprint(rates)):
            raise ValueError("费率预览已失效，请重新检查")
        offered = {(m, t): [tuple(row) for row in rows] for m, t, rows in preview["items"]}
        _, updates = _diff(rates, offered)
        if not updates or updates != offered:
            raise ValueError("费率预览无效，请重新检查")
        rates.update(updates)
        bundled = pricing.bundled_rates()
        items = [[*key, bundled.get(key, []), rows] for key, rows in rates.items()
                 if rows != bundled.get(key)]
        _set(db, _ACTIVE, dict(checked_on=preview["checked_on"], bundled_on=pricing.CHECKED_ON, items=items))
        updated = _reprice(db, rates, updates.keys())
        _stamp(db, _fingerprint(rates))
        db.execute("DELETE FROM settings WHERE key=?", (_PREVIEW,))
    return dict(success=True, updated_calls=updated, checked_on=preview["checked_on"])


def _price(value):
    match = _PRICE.fullmatch(value)
    if not match:
        raise ValueError("金额格式不明")
    return float(match[1])


def _add(data, model, tier, rows):
    if _valid_rows(model, tier, rows):
        if data.setdefault((model, tier), rows) != rows:
            raise ValueError("相同档位有不同报价")


def _openai_row(row, context):
    prefix = context + " " if context else ""
    cached = row[prefix + "cached input"]
    rates = (_price(row[prefix + "input"]), None if cached == "-" else _price(cached),
             _price(row[prefix + "output"]))
    if row["model"] == "gpt-6.3-astra":
        # The built-in catalog also displays these two write prices.
        if (_price(row[prefix + "30m write"]), _price(row[prefix + "12h write"])) != (
                rates[0] * 1.25, rates[0] * 2.5):
            raise ValueError("缓存写入规则已变化")
    return (pricing.BOUNDARY if context == "short context" else None, *rates, pricing.OPENAI)


def _openai(text):
    # Never treat multimodal, tool or per-minute tables as text prices.
    flagship = text.partition("Flagship models")[2].partition("Multimodal models")[0]
    specialized = text.partition("Specialized models")[2].partition("\nTools\n")[0]
    boundary = "Short context: ≤272K input tokens. Long context: >272K input tokens."
    prices = {"input", "output", "cached input"}
    with_writes = prices | {"30m write", "12h write"}
    context_columns = [{f"{length} context {column}" for length in ("short", "long") for column in fields}
                       for fields in (prices, with_writes)]
    data = {}
    for section, codex in ((flagship, False), (specialized, True)):
        if "Prices per 1M tokens." not in section:
            continue
        tier, header = None, []
        for line in map(str.strip, section.splitlines()):
            if line.startswith("#") and not codex:
                heading = re.fullmatch(r"### (\w+) pricing data|#### (Batch|Flex)", line)
                tier = _TIERS.get(heading[1] or heading[2]) if heading else None
            elif codex and line in _TIERS:
                tier = _TIERS[line]
            if not line.startswith("|") or not line.endswith("|"):
                header = []
                continue
            cells = [c.strip() for c in line[1:-1].split("|")]
            if cells[0] == ("Category" if codex else "Model"):
                header = [cell.lower() for cell in cells]
                continue
            if not tier or len(cells) != len(header) or len(set(header)) != len(header):
                continue
            row = dict(zip(header, cells))
            if codex and row["category"] != "Codex":
                continue
            columns = row.keys() - ({"category", "model"} if codex else {"model"})
            model = row.get("model", "").removesuffix(" (<272K context length)")
            if not model.startswith("gpt-"):
                continue
            try:
                if columns in context_columns and boundary in flagship:
                    rows = [_openai_row(row, "short context")]
                    if row["long context input"] != "-":
                        rows.append(_openai_row(row, "long context"))
                elif columns in (prices, with_writes):
                    rows = [_openai_row(row, "")]
                else:
                    continue
            except (KeyError, ValueError):
                continue
            _add(data, model, tier, rows)
    return data


def _gemini_amounts(cell):
    value = " ".join(cell.split())
    value = value.removesuffix(" Implicit caching only (explicit caching is not supported).")
    value = re.sub(r" \$[0-9.]+ / 1,000,000 tokens per hour \(storage price\)$", "", value)
    tiers = re.fullmatch(r"(\$[0-9.]+), prompts <= 200k tokens (\$[0-9.]+), prompts > 200k(?: tokens)?", value)
    if tiers:
        return [_price(tiers[1]), _price(tiers[2])]
    # Take the explicit text rate only. Promotional dates and other conditions
    # do not match and need a rule change rather than a number substitution.
    value = re.sub(r" \(text / image / video(?: / audio)?\)(?: \$[0-9.]+ \(audio\))?$", "", value)
    return [_price(value)]


def _google(text):
    data = {}
    for section in re.split(r"(?=^## )", text, flags=re.M):
        heading = re.match(r'## Gemini [^\n]+?\{% id="(gemini-[a-z0-9.-]+)" %\}', section)
        if not heading or f"[`{heading[1]}`](/docs/models/{heading[1]})" not in section:
            continue
        standard = section.partition('{% tab title="Standard" %}')[2].partition("{% /tab %}")[0]
        table = standard.partition("{% table %}")[2].partition("{% /table %}")[0]
        groups = re.split(r"^\s*---\s*$", table, flags=re.M)
        if " ".join(groups[0].split()) != "* Feature * Free Tier * Paid Tier, per 1M tokens in USD":
            continue
        prices = {}
        for group in groups[1:]:
            cells = re.split(r"^\s*\* ", group, flags=re.M)[1:]
            if len(cells) == 3:
                prices[cells[0].strip()] = cells[2]
        try:
            input_price = prices.get("Input price", prices.get("Input price (text, image, video)", ""))
            amounts = [_gemini_amounts(cell) for cell in (input_price, prices["Context caching price"],
                                                         prices["Output price (including thinking tokens)"])]
        except (ValueError, KeyError):
            continue
        if len({len(values) for values in amounts}) != 1:
            continue
        limits = [None] if len(amounts[0]) == 1 else [200_000, None]
        _add(data, heading[1], "standard",
             [(*values, pricing.GOOGLE) for values in zip(limits, *amounts)])
    return data


class _ClaudeCards(HTMLParser):
    """Only read the visible API card headings, labels and price values."""
    def __init__(self):
        super().__init__()
        self.cards = []
        self.tag = None

    def handle_starttag(self, tag, attrs):
        classes = dict(attrs).get("class") or ""
        if "ApiTab-" in classes and ((tag == "h3" and "__modelName" in classes) or
                                    (tag == "p" and ("__priceLabel" in classes or "__priceValue" in classes))):
            self.tag = tag
            self.parts = []

    def handle_data(self, text):
        if self.tag:
            self.parts.append(text)

    def handle_endtag(self, tag):
        if tag != self.tag:
            return
        self.tag = None
        text = " ".join("".join(self.parts).split())
        if tag == "h3":
            self.cards.append([text])
        elif self.cards:
            self.cards[-1].append(text)


def _anthropic(text):
    parser = _ClaudeCards()
    parser.feed(text)
    parser.close()
    data = {}
    # These display-name mappings are confirmed by the two release articles.
    ids = {"Opus 5.5": "claude-opus-5-5", "Sonnet 5.5": "claude-sonnet-5-5"}
    for name, *fields in parser.cards:
        if name not in ids or not fields:
            continue
        if fields[0] != "Prompt caching" or fields[1::2] != ["Read", "Write", "Input", "Output"]:
            continue
        try:
            cached, _, uncached, output = [_price(value.removesuffix(" / MTok"))
                                          for value in fields[2::2] if value.endswith(" / MTok")]
        except ValueError:
            continue
        _add(data, ids[name], "standard", [(None, uncached, cached, output, pricing.ANTHROPIC)])
    return data


_SOURCES = (
    ("OpenAI", pricing.OPENAI + ".md", {"developers.openai.com"}, _openai),
    ("Google", pricing.GOOGLE + ".md", {"ai.google.dev", "aistudio.google.com"}, _google),
    ("Anthropic", pricing.ANTHROPIC, {"www.anthropic.com", "claude.com"}, _anthropic),
)


class _OfficialRedirect(HTTPRedirectHandler):
    def __init__(self, hosts):
        self.hosts = hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.netloc not in self.hosts:
            raise OSError("官方来源跳转异常")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(url, hosts):
    request = Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Antidex/1.5",
        "Accept": "text/markdown,text/html;q=0.9,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.9",
    })
    opener = build_opener(_OfficialRedirect(hosts))
    maximum = 2_500_000
    with opener.open(request, timeout=9) as response:
        contents = response.read(maximum + 1)
    if len(contents) > maximum:
        raise ValueError("费率页面过大")
    return contents.decode("utf-8")


def _fetch(source):
    label, url, hosts, parse = source
    status = dict(label=label, url=url, count=0, error=None)
    try:
        rows = parse(_download(url, hosts))
        count = sum(map(len, rows.values()))
        if not count or count > 512:
            raise ValueError("无法核对费率")
    except (OSError, HTTPException):
        status["error"] = "连接失败，已保留现有费率"
    except (ValueError, AssertionError):
        status["error"] = "页面格式或计价条件无法核实，已保留现有费率"
    else:
        status["count"] = count
        return status, rows
    return status, {}
