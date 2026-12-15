from contextlib import closing
from io import BytesIO
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import pricing
import rate_updates
import storage


def event(**changes):
    data = dict(provider="codex", model="gpt-6.3-astra", tier="fast", ts=1000,
                input_tokens=272_001, cached_tokens=200_000, output_tokens=400)
    data.update(changes)
    return data


class BreakdownTest(unittest.TestCase):
    def test_quote_components_match_entire_request_and_effective_tier(self):
        row = event()
        quote = pricing.estimate(row, 7, details=True)
        costs = quote.pop("breakdown")
        self.assertEqual(quote, pricing.estimate(row, 7))
        self.assertEqual((costs["model"], costs["tier"], costs["context"]),
                         ("gpt-6.3-astra", "priority", "> 272,000"))
        self.assertEqual(costs["source"], quote["source"])
        self.assertEqual(costs["input"], dict(tokens=72_001, rate=32, usd=72_001 * 32 / 1e6))
        self.assertEqual(costs["cached"], dict(tokens=200_000, rate=1.6, usd=.32))
        self.assertEqual(costs["output"], dict(tokens=400, rate=120, usd=.048))
        self.assertAlmostEqual(sum(costs[key]["usd"] for key in ("input", "cached", "output")),
                               quote["usd"])

    def test_components_respect_promotion_and_unknowns(self):
        row = event(model="gpt-6.2-astra", tier="ultrafast", ts=pricing.ULTRA_PROMO_END)
        quote = pricing.estimate(row, details=True)
        costs = quote["breakdown"]
        self.assertEqual(costs["input"]["rate"], 96)
        self.assertAlmostEqual(sum(costs[key]["usd"] for key in ("input", "cached", "output")),
                               quote["usd"])
        self.assertIsNone(pricing.estimate(event(cached_tokens=None), details=True).get("breakdown"))
        missing_cache = pricing.estimate(event(model="gpt-5.2-pro", tier="standard", cached_tokens=0),
                                         details=True)
        self.assertEqual(missing_cache["breakdown"]["cached"], dict(rate=None, tokens=0, usd=0))

    def test_one_off_catalog_does_not_leak_to_other_quotes(self):
        override = pricing.bundled_rates()
        override["gpt-6.3-astra", "priority"] = [(None, 10, .5, 60, pricing.OPENAI)]
        custom = pricing.estimate(event(), rates=override, details=True)
        self.assertEqual(custom["breakdown"]["context"], "全部")
        self.assertEqual(custom["breakdown"]["input"]["rate"], 10)
        self.assertNotEqual(custom["usd"], pricing.estimate(event())["usd"])
        self.assertNotEqual(pricing.catalog(override), pricing.catalog())


OPENAI = """Flagship models
Prices per 1M tokens.
### Standard pricing data
| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-4o | $3.00 | $11 | $1.30 |
| gpt-7-example | $9.00 | $44.00 | $0.60 |
### Fast pricing data
| Model | Short context input | Short context output | Short context cached input | Long context input | Long context output | Long context cached input |
| --- | --- | --- | --- | --- | --- | --- |
| gpt-7-example | $18 | $88 | $1.20 | $36 | $132 | $2.40 |
Short context: ≤272K input tokens. Long context: >272K input tokens.
### Batch pricing data
#### Batch
| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-7-example | $4.50 | $22 | $0.30 |
#### Flex
| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-7-example | $5.00 | $23 | $0.40 |
Multimodal models
### Standard pricing data
| Model | Input | Output | Cached input |
| gpt-7-audio | $100 | $2 | $0.10 |
"""

GOOGLE = """## Gemini 4 Hydrogen  {% id="gemini-4-hydrogen" %}
*[`gemini-4-hydrogen`](/docs/models/gemini-4-hydrogen)*
{% tab title="Standard" %}
{% table %}
* Feature
* Free Tier
* Paid Tier, per 1M tokens in USD
---
* Input price
* Free of charge
* $1.60
---
* Output price (including thinking tokens)
* Free of charge
* $7.50
---
* Context caching price
* Free of charge
* $0.075
Implicit caching only (explicit caching is not supported).
{% /table %}
{% /tab %}
"""


def _claude_card(name):
    fields = ["Prompt caching", "Read", "$0.20 / MTok", "Write", "$5 / MTok",
              "Input", "$4 / MTok", "Output", "$20 / MTok"]
    return (f'<h3 class="ApiTab-sample__modelName">{name}</h3>' +
            "".join(f'<p class="ApiTab-sample__priceLabel">{value}</p>' for value in fields))


class OfficialSourcesTest(unittest.TestCase):
    def test_openai_scopes_unit_context_and_batch_subheadings(self):
        table = rate_updates._openai(OPENAI)
        self.assertEqual(table["gpt-7-example", "priority"], [
            (272_000, 18, 1.2, 88, pricing.OPENAI), (None, 36, 2.4, 132, pricing.OPENAI)])
        self.assertEqual(table["gpt-7-example", "batch"][0][1], 4.5)
        self.assertEqual(table["gpt-7-example", "flex"][0][1], 5)
        self.assertNotIn(("gpt-7-audio", "standard"), table)
        self.assertFalse(rate_updates._openai(OPENAI.replace("1M tokens", "1K tokens")))
        changed = rate_updates._openai(OPENAI.replace("272K", "500K"))
        self.assertNotIn(("gpt-7-example", "priority"), changed)
        wrong_source = OPENAI.replace("$3.00", "call us").replace("$9.00", "$NaN")
        self.assertNotIn(("gpt-4o", "standard"), rate_updates._openai(wrong_source))
        duplicate = OPENAI.replace("### Fast", "| gpt-4o | $7.00 | $11 | $1.30 |\n### Fast")
        with self.assertRaises(ValueError):
            rate_updates._openai(duplicate)

    def test_google_does_not_match_promotions_or_non_text_prices(self):
        result = rate_updates._google(GOOGLE)
        self.assertEqual(result["gemini-4-hydrogen", "standard"][0][1:4], (1.6, .075, 7.5))
        self.assertFalse(rate_updates._google(GOOGLE.replace("Standard", "Batch")))
        self.assertFalse(rate_updates._google(GOOGLE.replace("$1.60", "$1.60 through May")))
        self.assertFalse(rate_updates._google(GOOGLE.replace("$1.60", "$1.60 (audio)")))
        self.assertFalse(rate_updates._google(GOOGLE.replace("1M tokens", "1M characters")))
        self.assertEqual(rate_updates._gemini_amounts("$2, prompts <= 200k tokens\n$4, prompts > 200k"),
                         [2, 4])

    def test_anthropic_uses_confirmed_ids_and_read_not_write(self):
        result = rate_updates._anthropic(_claude_card("Opus 5.5") + _claude_card("Opus 9.0"))
        self.assertEqual(result, {("claude-opus-5-5", "standard"): [(None, 4, .2, 20, pricing.ANTHROPIC)]})
        self.assertFalse(rate_updates._anthropic(_claude_card("Opus 5.5").replace("MTok", "hour")))
        self.assertFalse(rate_updates._anthropic("<script>" + _claude_card("Opus 5.5") + "</script>"))

    def test_network_restricts_destinations_and_response_size(self):
        redirect = rate_updates._OfficialRedirect({"developers.openai.com"})
        for bad in ("http://developers.openai.com/api", "https://invalid.example/",
                    "https://developers.openai.com@bad.example/"):
            with self.assertRaises(OSError):
                redirect.redirect_request(None, None, 301, "", None, bad)
        with patch.object(rate_updates, "build_opener") as opener:
            opener.return_value.open.return_value = BytesIO(b"x" * 2_500_001)
            with self.assertRaises(ValueError):
                rate_updates._download(pricing.OPENAI, {"developers.openai.com"})


class RateUpdateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.db"
        storage.initialize(self.path)
        self.db = storage.connect(self.path)
        self.addCleanup(self.db.close)
        self.add("codex", "old", model="gpt-4o", tier="default")
        self.add("codex", "new", model="gpt-7-example")
        self.add("antigravity", "google", model="models/gemini-4-hydrogen-high")
        self.add("antigravity", "unknown", model="gemini-4-hydrogen-tiered-high")

    def add(self, provider, ident, **fields):
        sink = storage.Sink(self.db, provider)
        sink.event(event(provider=provider, id=ident, **fields))
        sink.commit(dict(state="ok", detail=""))

    def prices(self, db=None):
        return dict((db or self.db).execute("SELECT id,usd FROM events"))

    def preview(self, openai=OPENAI):
        docs = {pricing.OPENAI + ".md": openai, pricing.GOOGLE + ".md": GOOGLE}
        with patch.object(rate_updates, "_download", side_effect=lambda url, _: docs.get(url, "")):
            return rate_updates.check(self.db)

    def test_display_order_does_not_reprice_history_or_invalidate_a_preview(self):
        preview = self.preview()
        first = pricing.catalog()["rates"][0]["model"]
        with patch.dict(pricing._MODEL_ORDER, {"gpt-4o": (-20990101, 0)}):
            self.assertNotEqual(pricing.catalog()["rates"][0]["model"], first)
            with patch.object(rate_updates, "_reprice") as reprice:
                rate_updates.initialize(self.db)
                reprice.assert_not_called()
            result = rate_updates.apply(self.db, preview["token"])
            self.assertEqual(result["updated_calls"], preview["affected_calls"])

    def test_preview_then_apply_is_atomic_and_persists(self):
        old = self.prices()
        self.assertIsNone(old["new"])
        preview = self.preview()
        self.assertEqual(self.prices(), old)
        self.assertIsNone(rate_updates.current(self.db))
        self.assertEqual(preview["affected_calls"], 3)
        self.assertEqual([s["count"] for s in preview["sources"]], [6, 1, 0])
        self.assertTrue(preview["sources"][2]["error"])
        first = preview["changes"][0]
        self.assertEqual(first["before"], dict(input=2.5, cached=1.25, output=10))
        self.assertEqual(first["after"], dict(input=3, cached=1.3, output=11))
        self.assertIsNone(preview["changes"][1]["before"])
        with closing(storage.connect(self.path)) as reader:
            reader.execute("BEGIN")
            self.assertEqual(self.prices(reader), old)
            result = rate_updates.apply(self.db, preview["token"])
            self.assertEqual(result["updated_calls"], 3)
            self.assertEqual(self.prices(reader), old)
            self.assertIsNone(rate_updates.current(reader))
            reader.commit()
            self.assertEqual(self.prices(reader), self.prices())
        new = self.prices()
        self.assertNotEqual(new["old"], old["old"])
        self.assertNotEqual(new["google"], old["google"])
        self.assertIsNone(new["unknown"])
        self.assertAlmostEqual(new["new"], (72_001 * 36 + 200_000 * 2.4 + 400 * 132) / 1e6)
        self.assertEqual(rate_updates.catalog(self.db)["applied_on"], preview["checked_on"])
        rate_updates.initialize(self.db)
        self.assertEqual(self.prices(), new)
        self.assertIsNotNone(rate_updates.current(self.db))
        self.assertEqual(self.preview()["changes"], [])
        self.assertIsNone(self.preview()["token"])
        with self.assertRaises(ValueError):
            rate_updates.apply(self.db, preview["token"])

    def test_failed_network_and_stale_or_wrong_tokens_preserve_ledger(self):
        before = self.prices()
        first = self.preview()
        second = self.preview()
        for invalid in (first["token"], "00" * 16, {}, [], None, 1):
            with self.assertRaises(ValueError):
                rate_updates.apply(self.db, invalid)
        with patch.object(rate_updates.time, "time", return_value=10 ** 11):
            with self.assertRaises(ValueError):
                rate_updates.apply(self.db, second["token"])
        with patch.object(rate_updates, "_download", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                rate_updates.check(self.db)
        self.assertEqual(self.prices(), before)
        self.assertIsNone(rate_updates.current(self.db))

    def test_failed_repricing_rolls_back_overlay_and_keeps_confirmation_valid(self):
        preview = self.preview()
        before = self.prices()
        self.db.execute("""CREATE TRIGGER fail_price BEFORE UPDATE OF usd ON events
                           BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            rate_updates.apply(self.db, preview["token"])
        self.assertEqual(self.prices(), before)
        self.assertIsNone(rate_updates.current(self.db))
        self.db.execute("DROP TRIGGER fail_price")
        self.assertTrue(rate_updates.apply(self.db, preview["token"])["success"])

    def test_collector_batch_crossing_approval_uses_new_rates_for_insert_and_merge(self):
        preview = self.preview()
        pending = storage.Sink(self.db, "codex")
        pending.event(event(id="pending", model="gpt-7-example"))
        pending.event(dict(id="old", ts=1000, output_tokens=900))
        pending.set("offset", 1500)
        with closing(storage.connect(self.path)) as writer:
            rate_updates.apply(writer, preview["token"])
        pending.commit(dict(state="ok", detail=""), require_enabled=True)
        rows = self.prices()
        self.assertIsNotNone(rows["new"])
        self.assertEqual(rows["pending"], rows["new"])
        self.assertAlmostEqual(rows["old"], (72_001 * 3 + 200_000 * 1.3 + 900 * 11) / 1e6)
        self.assertEqual(storage.Sink(self.db, "codex").get("offset"), 1500)

    def test_offline_restart_keeps_catalog_and_ledger_then_prices_new_calls(self):
        rate_updates.apply(self.db, self.preview()["token"])
        expected = self.prices()
        before = rate_updates.catalog(self.db)
        self.db.close()
        with patch.object(rate_updates, "_download", side_effect=AssertionError("must be offline")) as fetch:
            storage.initialize(self.path)
            with closing(storage.connect(self.path)) as db:
                self.assertEqual(self.prices(db), expected)
                self.assertEqual(rate_updates.catalog(db), before)
                sink = storage.Sink(db, "codex")
                sink.event(event(id="reopened", model="gpt-7-example"))
                sink.commit(dict(state="ok", detail=""))
                self.assertEqual(self.prices(db)["reopened"], expected["new"])
                self.assertNotIn("rate_overrides", storage.settings(db))
            fetch.assert_not_called()

    def test_newer_bundle_supersedes_old_overlay_only_for_supported_keys(self):
        original = self.prices()
        rate_updates.apply(self.db, self.preview()["token"])
        changed = self.prices()
        with patch.object(pricing, "CHECKED_ON", "2099-01-01"):
            rate_updates.initialize(self.db)
            restored = self.prices()
            self.assertEqual(restored["old"], original["old"])
            self.assertEqual(restored["google"], original["google"])
            self.assertEqual(restored["new"], changed["new"])

    def test_missing_context_or_cache_cannot_delete_a_working_price(self):
        rates = pricing.bundled_rates()
        offered = {("gpt-4o", "standard"): [(None, 4, None, 15, pricing.OPENAI)],
                   ("gpt-6.3-astra", "priority"): [(272_000, 1, .1, 5, pricing.OPENAI)],
                   ("gpt-6.2-astra", "ultrafast"): [(272_000, 6, .3, 30, pricing.OPENAI),
                                                     (None, 12, .6, 45, pricing.OPENAI)]}
        self.assertEqual(rate_updates._diff(rates, offered), ([], {}))
