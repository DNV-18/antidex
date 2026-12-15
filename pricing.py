"""Offline API-equivalent text-token estimates. Prices are USD per million tokens."""

from datetime import date, datetime
from http.client import HTTPException
import math
import re
from urllib.request import urlopen
from xml.etree import ElementTree

CHECKED_ON = "2026-12-12"
DEFAULT_FX_DATE = "2026-12-11"
DEFAULT_USD_CNY = round(7.2284 / 1.0820, 6)  # ECB CNY/EUR and USD/EUR.
FX_SOURCE = "https://data.ecb.europa.eu/data/datasets/EXR"
FX_FEED = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
OPENAI = "https://developers.openai.com/api/docs/pricing"
ASTRA_63 = "https://developers.openai.com/api/docs/models/gpt-6.3-astra"
FAST = "https://openai.com/api-priority-processing/"
GOOGLE = "https://ai.google.dev/gemini-api/docs/pricing"
GO_BLOG = "https://blog.google/innovation-and-ai/models-and-research/gemini-models/"
NEON = GO_BLOG + "introducing-gemini-4-neon/"
HYDROGEN = GO_BLOG + "introducing-gemini-4-hydrogen/"
ANTHROPIC = "https://www.anthropic.com/pricing"
AG_MODELS = "https://antigravity.google/docs/models"
ULTRA = "https://developers.openai.com/api/docs/guides/ultrafast-mode"
BOUNDARY = 272_000
ULTRA_PROMO_END = datetime.fromisoformat("2027-03-01T00:00:00-08:00").timestamp()
PROMO_MODELS = {"gpt-6.2-astra", "gpt-6.2-sol"}


def fetch_exchange_rate():
    """Fetch the ECB's latest published USD/CNY reference rate and its date."""
    try:
        with urlopen(FX_FEED, timeout=8) as response:
            data = response.read(16_385)
        if len(data) > 16_384:
            raise ValueError("ECB response exceeds its expected size")
        day = ElementTree.fromstring(data).find("./{*}Cube/{*}Cube")
        if day is None:
            raise ValueError("ECB reference date missing")
        published = date.fromisoformat(day.attrib["time"]).isoformat()
        rates = {row.get("currency"): row.get("rate") for row in day.findall("{*}Cube")}
        usd, cny = float(rates["USD"]), float(rates["CNY"])
        if not all(math.isfinite(value) and value > 0 for value in (usd, cny)):
            raise ValueError("ECB exchange rates must be positive and finite")
        rate = round(cny / usd, 6)
        if not 0.01 <= rate <= 100:
            raise ValueError("ECB USD/CNY rate outside expected bounds")
        return rate, published
    except (OSError, HTTPException, ElementTree.ParseError, KeyError, TypeError, ValueError) as exc:
        raise OSError("暂时无法获取欧洲央行参考汇率，当前汇率已保留。") from exc


# key -> [(maximum inclusive input length, input, cached input, output, source)]
# None as a price marks a component for which a published rate was unavailable.
_RATES = {}


def _add(model, tier, rates, source, max_input=None, long_rates=None):
    rows = [(max_input, *rates, source)]
    if long_rates:
        rows.append((None, *long_rates, source))
    _RATES[model, tier] = rows


# Batch is a separate API tier. GPT-6.3 Astra does not offer Flex or Ultrafast.
_add("gpt-6.3-astra", "standard", (8, .40, 40), ASTRA_63, BOUNDARY, (16, .80, 60))
_add("gpt-6.3-astra", "priority", (16, .80, 80), ASTRA_63, BOUNDARY, (32, 1.60, 120))
_add("gpt-6.3-astra", "batch", (4, .20, 20), ASTRA_63, BOUNDARY, (8, .40, 30))

for _model, _short in (
    ("gpt-5.4-mini", (0.75, 0.075, 4.50)),
    ("gpt-5.4-nano", (0.20, 0.02, 1.25)),
    ("gpt-5.2", (1.75, 0.175, 14.00)),
    ("gpt-5.2-pro", (21.00, None, 168.00)),
    ("gpt-5.1", (1.25, 0.125, 10.00)),
    ("gpt-4.1", (2.00, 0.50, 8.00)),
    ("gpt-4.1-mini", (0.40, 0.10, 1.60)),
    ("gpt-4o", (2.50, 1.25, 10.00)),
    ("gpt-4o-mini", (0.15, 0.075, 0.60)),
):
    _add(_model, "standard", _short, OPENAI)

for _model, _short, _long in (
    ("gpt-6.2-astra", (8.00, 0.40, 40.00), (16.00, 0.80, 60.00)),
    ("gpt-6.2-sol", (2.00, 0.10, 10.00), (4.00, 0.20, 15.00)),
    ("gpt-6-astra", (10.00, 1.00, 50.00), (20.00, 2.00, 75.00)),
    ("gpt-6.1-sol", (2.00, 0.10, 10.00), (4.00, 0.20, 15.00)),
    ("gpt-6.1-terra", (1.00, 0.05, 5.00), (2.00, 0.10, 7.50)),
    ("gpt-6-luna", (0.10, 0.01, 0.50), (0.20, 0.02, 0.75)),
    ("gpt-6-sol", (2.00, 0.20, 10.00), (4.00, 0.40, 15.00)),
    ("gpt-5.6-sol", (5.00, 0.50, 30.00), (10.00, 1.00, 45.00)),
    ("gpt-5.6-terra", (2.00, 0.20, 12.00), (4.00, 0.40, 18.00)),
    ("gpt-5.6-luna", (0.20, 0.02, 1.20), (0.40, 0.04, 1.80)),
    ("gpt-5.5", (5.00, 0.50, 30.00), (10.00, 1.00, 45.00)),
    ("gpt-5.5-pro", (30.00, None, 180.00), (60.00, None, 270.00)),
    ("gpt-5.4", (2.50, 0.25, 15.00), (5.00, 0.50, 22.50)),
    ("gpt-5.4-pro", (30.00, None, 180.00), (60.00, None, 270.00)),
):
    _add(_model, "standard", _short, OPENAI, BOUNDARY, _long)

for _model, _short in (
    ("gpt-5.4-mini", (1.50, 0.15, 9.00)),
    ("gpt-5.2", (3.50, 0.35, 28.00)),
    ("gpt-5.1", (2.50, 0.25, 20.00)),
    ("gpt-4.1", (3.50, 0.875, 14.00)),
    ("gpt-4.1-mini", (0.70, 0.175, 2.80)),
    ("gpt-4o", (4.25, 2.125, 17.00)),
    ("gpt-4o-mini", (0.25, 0.125, 1.00)),
):
    _add(_model, "priority", _short, OPENAI)

for _model, _short, _long in (
    ("gpt-6.2-astra", (16.00, 0.80, 80.00), (32.00, 1.60, 120.00)),
    ("gpt-6.2-sol", (4.00, 0.20, 20.00), (8.00, 0.40, 30.00)),
    ("gpt-6-astra", (20.00, 2.00, 100.00), (40.00, 4.00, 150.00)),
    ("gpt-6.1-sol", (4.00, 0.20, 20.00), (8.00, 0.40, 30.00)),
    ("gpt-6.1-terra", (2.00, 0.10, 10.00), (4.00, 0.20, 15.00)),
    ("gpt-6-luna", (0.20, 0.02, 1.00), (0.40, 0.04, 1.50)),
    ("gpt-6-sol", (4.00, 0.40, 20.00), (8.00, 0.80, 30.00)),
    ("gpt-5.6-sol", (10.00, 1.00, 60.00), (20.00, 2.00, 90.00)),
    ("gpt-5.6-terra", (4.00, 0.40, 24.00), (8.00, 0.80, 36.00)),
    ("gpt-5.6-luna", (0.40, 0.04, 2.40), (0.80, 0.08, 3.60)),
    ("gpt-5.5", (12.50, 1.25, 75.00), None),
    ("gpt-5.4", (5.00, 0.50, 30.00), None),
):
    _add(_model, "priority", _short, OPENAI, BOUNDARY, _long)

for _model, _short in (
    ("gpt-5.4-mini", (0.375, 0.0375, 2.25)),
    ("gpt-5.4-nano", (0.10, 0.01, 0.625)),
    ("gpt-5.2", (0.875, 0.0875, 7.00)),
    ("gpt-5.1", (0.625, 0.0625, 5.00)),
):
    _add(_model, "flex", _short, OPENAI)

for _model, _short, _long in (
    ("gpt-6-astra", (5.00, 0.50, 25.00), (10.00, 1.00, 37.50)),
    ("gpt-6.1-sol", (1.00, 0.05, 5.00), (2.00, 0.10, 7.50)),
    ("gpt-6.1-terra", (0.50, 0.025, 2.50), (1.00, 0.05, 3.75)),
    ("gpt-6-luna", (0.05, 0.005, 0.25), (0.10, 0.01, 0.375)),
    ("gpt-6-sol", (1.00, 0.10, 5.00), (2.00, 0.20, 7.50)),
    ("gpt-5.6-sol", (2.50, 0.25, 15.00), (5.00, 0.50, 22.50)),
    ("gpt-5.6-terra", (1.00, 0.10, 6.00), (2.00, 0.20, 9.00)),
    ("gpt-5.6-luna", (0.10, 0.01, 0.60), (0.20, 0.02, 0.90)),
    ("gpt-5.5", (2.50, 0.25, 15.00), (5.00, 0.50, 22.50)),
    ("gpt-5.5-pro", (15.00, None, 90.00), None),
    ("gpt-5.4", (1.25, 0.13, 7.50), (2.50, 0.25, 11.25)),
    ("gpt-5.4-pro", (15.00, None, 90.00), (30.00, None, 135.00)),
):
    _add(_model, "flex", _short, OPENAI, BOUNDARY, _long)

for _model, _short, _long in (
    ("gpt-6-astra", (60.00, 6.00, 300.00), (120.00, 12.00, 450.00)),
    ("gpt-6.1-sol", (12.00, 0.60, 60.00), (24.00, 1.20, 90.00)),
):
    _add(_model, "ultrafast", _short, OPENAI, BOUNDARY, _long)

for _model, _short, _long in (
    ("gpt-6.2-astra", (24.00, 1.20, 120.00), (48.00, 2.40, 180.00)),
    ("gpt-6.2-sol", (6.00, 0.30, 30.00), (12.00, 0.60, 45.00)),
):
    _add(_model, "ultrafast", _short, OPENAI, BOUNDARY, _long)

# Additional text models from the Codex and Fast tables.
_add("gpt-5.3-codex", "standard", (1.75, .175, 14), OPENAI)
_add("gpt-5.3-codex", "priority", (3.50, .35, 28), OPENAI)
for _model in ("gpt-5", "gpt-5-codex", "gpt-5.1-codex"):
    _add(_model, "priority", (2.50, .25, 20), FAST)

for _model, _rates in (
    ("gemini-4-neon", (3, .15, 15)),
    ("gemini-4-hydrogen", (1.50, .075, 7.50)),
    ("gemini-4-carbon", (4, .20, 20)),
    ("gemini-4-argon", (4, .20, 20)),
    ("gemini-3.5-flash-lite", (.30, .03, 2.50)),
    ("gemini-3.1-flash-lite", (.25, .025, 1.50)),
    ("gemini-3-flash-preview", (.50, .05, 3)),
    ("gemini-2.5-flash-lite", (.10, .01, .40)),
):
    _add(_model, "standard", _rates, GOOGLE)
_add("gemini-3.1-pro-preview", "standard", (2, .20, 12), GOOGLE, 200_000, (4, .40, 18))


_add("claude-sonnet-5-5", "standard", (2, .10, 10), "https://www.anthropic.com/news/claude-sonnet-5-5")
_add("claude-opus-5-5", "standard", (4, .20, 20), "https://www.anthropic.com/news/claude-opus-5-5")

# Google documents the CLI thinking-level suffixes on the model selection page.
_GEMINI_EFFORT = re.compile(r"^(gemini-4-(?:neon|hydrogen|carbon|argon))-(?:low|medium|high|xhigh)$")
_SOURCES = [
    ("OpenAI API 各档价目表", OPENAI), ("OpenAI Fast 价目表", FAST),
    ("OpenAI Ultrafast 说明", ULTRA), ("Google Gemini API 价目表", GOOGLE),
    ("Antigravity 模型与思考级别", AG_MODELS), ("Anthropic API 价目表", ANTHROPIC),
    ("欧洲央行参考汇率", FX_SOURCE), ("Gemini 4 Neon 官方定价公告", NEON), ("Gemini 4 Hydrogen 官方定价公告", HYDROGEN),
]


def bundled_rates():
    """A per-ledger overlay may replace rows without changing the bundled catalog."""
    return {key: list(rows) for key, rows in _RATES.items()}


def context_label(limit, lower):
    return f"≤ {limit:,}" if limit is not None else (f"> {lower:,}" if lower else "全部")


# First API availability of each exact ID, not subsequent tier or price changes.
# Sources: developers.openai.com/api/docs/changelog, ai.google.dev/gemini-api/docs/changelog,
# the GPT snapshot dates and the two Anthropic release articles linked above.
_API_RELEASES = {
    2026_12_11: ("gpt-6.3-astra",),
    2026_11_18: ("gemini-4-neon",),
    2026_11_17: ("gpt-6.2-astra", "gpt-6.2-sol"),
    2026_11_12: ("gemini-4-hydrogen",),
    2026_11_10: ("gemini-4-carbon",),
    2026_10_26: ("gpt-6.1-terra",),
    2026_10_13: ("gemini-4-argon",),
    2026_09_29: ("gpt-6.1-sol",),
    2026_09_28: ("claude-sonnet-5-5",),
    2026_09_22: ("gpt-6-sol", "gpt-6-luna", "claude-opus-5-5"),
    2026_09_03: ("gpt-6-astra",),
    2026_07_21: ("gemini-3.5-flash-lite",),
    2026_07_09: ("gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna"),
    2026_05_07: ("gemini-3.1-flash-lite",),
    2026_04_24: ("gpt-5.5", "gpt-5.5-pro"),
    2026_03_17: ("gpt-5.4-mini", "gpt-5.4-nano"),
    2026_03_05: ("gpt-5.4", "gpt-5.4-pro"),
    2026_02_24: ("gpt-5.3-codex",),
    2026_02_19: ("gemini-3.1-pro-preview",),
    2025_12_17: ("gemini-3-flash-preview",),
    2025_12_11: ("gpt-5.2", "gpt-5.2-pro"),
    2025_11_13: ("gpt-5.1", "gpt-5.1-codex"),
    2025_09_23: ("gpt-5-codex",),
    2025_08_07: ("gpt-5",),
    2025_07_22: ("gemini-2.5-flash-lite",),
    2025_04_14: ("gpt-4.1", "gpt-4.1-mini"),
    2024_07_18: ("gpt-4o-mini",),
    2024_05_13: ("gpt-4o",),
}
_MODEL_ORDER = {name: (-day, i) for day, names in _API_RELEASES.items() for i, name in enumerate(names)}
_TIER_ORDER = {"standard": 0, "priority": 1, "ultrafast": 2, "flex": 3, "batch": 4}


def _catalog_order(key):
    model, tier = key
    # An online price table does not establish a launch date. Place undated
    # groups last, sorting version components numerically (7.10 before 7.2).
    release = _MODEL_ORDER.get(model, (0, 0))
    version = () if model in _MODEL_ORDER else tuple(
        -int(part) if i % 2 else part for i, part in enumerate(re.split(r"([0-9]+)", model)))
    return release, version, model, _TIER_ORDER.get(tier, len(_TIER_ORDER)), tier


def catalog(rates=None, *, display_order=True):
    table = []
    rates = _RATES if rates is None else rates
    # Preserve the old ledger fingerprint, and never reorder context brackets.
    for model, tier in (sorted(rates, key=_catalog_order) if display_order else rates):
        lower = 0
        for limit, uncached, cached, output, source in rates[model, tier]:
            context = context_label(limit, lower)
            row = dict(model=model, tier=tier, context=context, input=uncached,
                       cached=cached, output=output, source=source)
            if model == "gpt-6.3-astra":
                row.update(write_30m=uncached * 1.25, write_12h=uncached * 2.5)
            if model in PROMO_MODELS and tier == "ultrafast":
                table.append(dict(row, context=context + " · 至 2027-02-28（太平洋时间）"))
                row.update(context=context + " · 自 2027-03-01（太平洋时间）",
                           input=uncached * 2, cached=cached * 2, output=output * 2)
            table.append(row)
            lower = limit
    return dict(checked_on=CHECKED_ON, default_usd_cny=DEFAULT_USD_CNY, rates=table,
                fx_date=DEFAULT_FX_DATE, fx_source=FX_SOURCE,
                sources=[dict(label=label, url=url) for label, url in _SOURCES],
                note="按所列官方参考价重估文本 token。汇率可手动调整。订阅、工具及存储费用另计。")


def _count(value):
    return type(value) is int and 0 <= value < 2**63


def rate_key(event):
    model = event.get("model")
    if event.get("provider") == "antigravity":
        if isinstance(model, str):
            model = _GEMINI_EFFORT.sub(r"\1", model.removeprefix("models/"))
        return model, "standard"
    tier = event.get("tier")
    return model, {"fast": "priority", "default": "standard"}.get(tier, tier)


def estimate(event, usd_cny=DEFAULT_USD_CNY, *, rates=None, details=False):
    """Return a unit-price estimate only if all billable components are known."""
    provider = event.get("provider")
    model, tier = rate_key(event)
    is_antigravity = provider == "antigravity"
    source = GOOGLE if is_antigravity else OPENAI

    def result(reason=None, usd=None):
        return dict(usd=usd, cny=None if usd is None else usd * usd_cny,
                    reason=reason, source=source, tier=tier)

    if provider not in ("antigravity", "codex"):
        return result("未收录此来源")
    if not isinstance(model, str) or not model:
        return result("日志未提供模型")
    if not is_antigravity and (not tier or tier == "unknown"):
        return result("日志未提供本次调用的速度档")
    if is_antigravity and model.startswith("claude-"):
        source = ANTHROPIC
    if is_antigravity == model.startswith("gpt-"):
        return result("未收录此来源的模型价格")

    rows = (_RATES if rates is None else rates).get((model, tier))
    if not rows:
        if is_antigravity:
            return result("此客户端模型标识尚未匹配到官方 API 费率")
        if tier == "ultrafast":
            source = ULTRA
        return result("未收录此模型或档位的官方费率")
    source = rows[0][-1]
    if event.get("cache_write_tokens") not in (None, 0):
        if model == "gpt-6.3-astra":
            return result("日志缺少缓存写入的保留时长，无法区分 30 分钟和 12 小时费率")
        return result("另有缓存写入，缺少独立费率")
    input_count = event.get("input_tokens")
    output_count = event.get("output_tokens")
    cached = event.get("cached_tokens")
    if not _count(input_count) or not _count(output_count):
        return result("日志缺少完整输入或输出用量")
    if cached is None and input_count == 0:
        cached = 0
    if not _count(cached) or cached > input_count:
        return result("缓存读取用量缺失或超出总输入")
    if not isinstance(usd_cny, (int, float)) or isinstance(usd_cny, bool) or not math.isfinite(usd_cny) or usd_cny <= 0:
        return result("人民币参考汇率无效")
    lower = 0
    for limit, uncached_rate, cached_rate, output_rate, source in rows:
        if limit is not None and input_count > limit:
            lower = limit
            continue
        if cached_rate is None and cached:
            return result("未核实此模型的缓存读取费率")
        if model in PROMO_MODELS and tier == "ultrafast":
            ts = event.get("ts")
            if type(ts) not in (float, int) or not math.isfinite(ts):
                return result("缺少调用日期，无法选择 Ultrafast 优惠期费率")
            if ts >= ULTRA_PROMO_END:
                uncached_rate *= 2
                cached_rate *= 2
                output_rate *= 2
        uncached = input_count - cached
        usd = (uncached * uncached_rate + cached * (cached_rate or 0) + output_count * output_rate) / 1_000_000
        quote = result(usd=usd)
        if details:
            def part(tokens, price):
                return dict(tokens=tokens, rate=price, usd=tokens * (price or 0) / 1_000_000)
            quote["breakdown"] = dict(model=model, tier=tier, source=source, context=context_label(limit, lower),
                                      input=part(uncached, uncached_rate), cached=part(cached, cached_rate),
                                      output=part(output_count, output_rate))
        return quote
    return result("该上下文区间缺少已核实费率")
