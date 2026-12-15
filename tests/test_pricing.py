from io import BytesIO
from itertools import groupby
import unittest
from unittest.mock import patch

import pricing


class PricingTest(unittest.TestCase):
    def quote(self, **changes):
        event = dict(provider="codex", model="gpt-6.2-astra", tier="standard",
                     input_tokens=100_000, cached_tokens=80_000, output_tokens=2_000,
                     reasoning_tokens=1_000)
        event.update(changes)
        return pricing.estimate(event, 7)

    def test_cached_input_and_reasoning_are_paid_once(self):
        quote = self.quote()
        self.assertAlmostEqual(quote["usd"], (20_000 * 8 + 80_000 * .4 + 2_000 * 40) / 1e6)
        self.assertAlmostEqual(quote["cny"], quote["usd"] * 7)
        self.assertIsNone(quote["reason"])

    def test_fast_context_boundary_includes_cached_input(self):
        short = self.quote(tier="fast", input_tokens=272_000, cached_tokens=272_000)
        long = self.quote(tier="priority", input_tokens=272_001, cached_tokens=272_000)
        self.assertAlmostEqual(short["usd"], (272_000 * .8 + 2_000 * 80) / 1e6)
        self.assertAlmostEqual(long["usd"], (32 + 272_000 * 1.6 + 2_000 * 120) / 1e6)
        self.assertEqual(short["tier"], "priority")

    def test_astra_63_prices_the_whole_request_at_the_matching_context_rate(self):
        for tier, multiplier in (("standard", 1), ("default", 1), ("priority", 2),
                                 ("fast", 2), ("batch", .5)):
            with self.subTest(tier=tier):
                short = self.quote(model="gpt-6.3-astra", tier=tier, input_tokens=272_000)
                long = self.quote(model="gpt-6.3-astra", tier=tier, input_tokens=272_001)
                self.assertAlmostEqual(short["usd"], multiplier * (192_000 * 8 + 80_000 * .4 + 2_000 * 40) / 1e6)
                self.assertAlmostEqual(long["usd"], multiplier * (192_001 * 16 + 80_000 * .8 + 2_000 * 60) / 1e6)
                self.assertAlmostEqual(long["cny"], long["usd"] * 7)
        for tier in ("flex", "ultrafast", "unknown"):
            self.assertIsNone(self.quote(model="gpt-6.3-astra", tier=tier, ts=1)["usd"])

    def test_astra_63_cache_write_prices_require_retention_details(self):
        rows = [r for r in pricing.catalog()["rates"] if r["model"] == "gpt-6.3-astra"]
        self.assertEqual(len(rows), 6)
        for row in rows:
            self.assertEqual(row["write_30m"], row["input"] * 1.25)
            self.assertEqual(row["write_12h"], row["input"] * 2.5)
        quote = self.quote(model="gpt-6.3-astra", cache_write_tokens=100)
        self.assertIsNone(quote["usd"])
        self.assertIn("保留时长", quote["reason"])

    def test_missing_rates_and_unknown_tiers_have_no_price(self):
        for changes in [dict(model="gpt-unknown"), dict(tier=None), dict(tier="unknown"),
                        dict(tier="mystery"), dict(cached_tokens=None), dict(cache_write_tokens=50),
                        dict(cached_tokens=100_001), dict(output_tokens=None)]:
            with self.subTest(changes=changes):
                quote = self.quote(**changes)
                self.assertIsNone(quote["usd"])
                self.assertIsNone(quote["cny"])
                self.assertTrue(quote["reason"])

    def test_gemini_thinking_level_remains_same_price(self):
        for model in ("gemini-4-neon", "gemini-4-neon-medium", "gemini-4-neon-xhigh"):
            quote = self.quote(provider="antigravity", model=model, tier=None)
            self.assertAlmostEqual(quote["usd"], (20_000 * 3 + 80_000 * .15 + 2_000 * 15) / 1e6)
        mystery = self.quote(provider="antigravity", model="gemini-4-neon-experimental", tier=None)
        self.assertIsNone(mystery["usd"])

    def test_hydrogen_caching_price_and_unverified_suffix(self):
        model = dict(provider="antigravity", model="gemini-4-hydrogen-medium", tier=None)
        self.assertAlmostEqual(self.quote(**model)["usd"], .051)
        model["model"] = "gemini-4-hydrogen-tiered-high"
        self.assertIsNone(self.quote(**model)["usd"])

    def test_ultrafast_promotion_uses_pacific_cutoff(self):
        end = pricing.ULTRA_PROMO_END
        normal = self.quote(input_tokens=272_001)
        before = self.quote(tier="ultrafast", ts=end - 1, input_tokens=272_001)
        after = self.quote(tier="ultrafast", ts=end, input_tokens=272_001)
        self.assertAlmostEqual(before["usd"], 3 * normal["usd"])
        self.assertAlmostEqual(after["usd"], 6 * normal["usd"])
        self.assertIsNone(self.quote(tier="ultrafast")["usd"])

    def test_antigravity_claude_uses_anthropic_cache_read_rate(self):
        quote = self.quote(provider="antigravity", model="claude-opus-5-5", tier=None)
        self.assertAlmostEqual(quote["usd"], (20_000 * 4 + 80_000 * .20 + 2_000 * 20) / 1e6)

    def test_true_zero_remains_zero(self):
        self.assertEqual(self.quote(input_tokens=0, cached_tokens=None, output_tokens=0)["usd"], 0)

    def test_wrong_provider_is_not_assumed(self):
        self.assertIsNone(self.quote(provider="antigravity")["usd"])
        self.assertIsNone(self.quote(provider="unknown")["usd"])

    def test_catalog_lists_sources_and_numeric_rates(self):
        data = pricing.catalog()
        self.assertTrue(all(row["source"].startswith("https://") for row in data["rates"]))
        self.assertTrue(any(r["model"] == "gpt-6.2-astra" and r["tier"] == "priority" for r in data["rates"]))

    def test_catalog_groups_models_by_first_api_release_across_vendors(self):
        rows = pricing.catalog()["rates"]
        models = [model for model, _ in groupby(rows, key=lambda r: r["model"])]
        self.assertEqual(len(models), len({model for model, tier in pricing.bundled_rates()}))
        self.assertEqual(models[:8], [
            "gpt-6.3-astra", "gemini-4-neon", "gpt-6.2-astra", "gpt-6.2-sol",
            "gemini-4-hydrogen", "gemini-4-carbon", "gpt-6.1-terra", "gemini-4-argon",
        ])
        self.assertLess(models.index("claude-sonnet-5-5"), models.index("claude-opus-5-5"))
        self.assertLess(models.index("gpt-5.4-mini"), models.index("gpt-5.4"))
        self.assertEqual(models[-2:], ["gpt-4o-mini", "gpt-4o"])

    def test_catalog_keeps_online_tiers_and_contexts_together_without_repricing(self):
        rates = dict(reversed(list(pricing.bundled_rates().items())))
        for model, tier in [("gpt-7.2", "priority"), ("gpt-6.2-astra", "batch"),
                            ("gpt-7.10", "standard"), ("gpt-7.2", "standard")]:
            rates[model, tier] = [(None, 1, .1, 4, pricing.OPENAI)]
        original = pricing.catalog(rates, display_order=False)["rates"]
        rows = pricing.catalog(rates)["rates"]
        self.assertCountEqual(rows, original)
        self.assertEqual(pricing.catalog(rates, display_order=False)["rates"], original)
        self.assertEqual([key for key, _ in groupby(original, key=lambda r: (r["model"], r["tier"]))],
                         list(rates))
        self.assertEqual([(r["model"], r["tier"]) for r in rows[-3:]],
                         [("gpt-7.10", "standard"), ("gpt-7.2", "standard"), ("gpt-7.2", "priority")])
        astra = [r for r in rows if r["model"] == "gpt-6.2-astra"]
        self.assertEqual([tier for tier, _ in groupby(astra, key=lambda r: r["tier"])],
                         ["standard", "priority", "ultrafast", "batch"])
        self.assertEqual([r for r in astra if r["tier"] == "ultrafast"],
                         [r for r in original if r["model"] == "gpt-6.2-astra" and r["tier"] == "ultrafast"])

    def test_ecb_cross_rate_uses_one_day_and_both_currency_legs(self):
        feed = b"""<Envelope xmlns="Envelope"><Cube xmlns="EuroFX">
            <Cube time="2026-12-11">
              <Cube currency="USD" rate="1.0820"/><Cube currency="CNY" rate="7.2284"/>
            </Cube>
        </Cube></Envelope>"""
        with patch.object(pricing, "urlopen", return_value=BytesIO(feed)) as request:
            self.assertEqual(pricing.fetch_exchange_rate(), (6.680591, "2026-12-11"))
            request.assert_called_once_with(pricing.FX_FEED, timeout=8)
        for bad_feed in (b"invalid", feed.replace(b"CNY", b"EUR"), feed.replace(b"1.0820", b"nan"),
                         feed.replace(b"2026-12-11", b"2026-02-31"), b"x" * 16_385):
            with self.subTest(feed=bad_feed[:24]):
                with patch.object(pricing, "urlopen", return_value=BytesIO(bad_feed)):
                    with self.assertRaises(OSError):
                        pricing.fetch_exchange_rate()


if __name__ == "__main__":
    unittest.main()
