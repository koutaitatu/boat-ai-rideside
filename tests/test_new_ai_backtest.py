import unittest

from app.new_ai_backtest import (
    is_valid_pre_deadline_sample,
    parse_official_trifecta_payout,
    parse_official_trifecta_payouts,
    parse_trifecta_odds,
    settle_flat_stakes,
)


class NewAiBacktestDataTests(unittest.TestCase):
    def test_parse_all_120_odds_and_reject_invalid(self):
        payload = {"odds": {"1-2-3": 10.5, "1-1-2": 5, "1-2-7": 8, "2-3-4": "22.1"}}
        self.assertEqual(parse_trifecta_odds(payload), {"1-2-3": 10.5, "2-3-4": 22.1})

    def test_official_trifecta_payout(self):
        payload = {"payouts": {"trifecta": [{"combination": "1-6-4", "amount": 22090}]}}
        self.assertEqual(parse_official_trifecta_payout(payload), ("1-6-4", 22090))

    def test_parse_multiple_official_payouts_for_dead_heat(self):
        payload = {"payouts": {"trifecta": [
            {"combination": "1-2-3", "amount": 1200},
            {"combination": "1-3-2", "amount": 1450},
            {"combination": "1-1-2", "amount": 900},
        ]}}
        self.assertEqual(parse_official_trifecta_payouts(payload), [
            ("1-2-3", 1200), ("1-3-2", 1450)
        ])
        self.assertEqual(parse_official_trifecta_payout(payload), ("1-2-3", 1200))

    def test_reject_missing_or_malformed_payout(self):
        self.assertEqual(parse_official_trifecta_payout({"payouts": {}}), (None, None))
        self.assertEqual(parse_official_trifecta_payouts({"payouts": {}}), [])

    def test_snapshot_must_be_pre_deadline_and_after_prediction(self):
        self.assertTrue(is_valid_pre_deadline_sample(
            "2026-12-18T15:35:53+09:00",
            "2026-12-18T15:39:20+09:00",
            99,
        ))
        self.assertFalse(is_valid_pre_deadline_sample(
            "2026-12-18T15:40:00+09:00",
            "2026-12-18T15:39:20+09:00",
            99,
        ))
        self.assertFalse(is_valid_pre_deadline_sample(
            "2026-12-18T15:35:53+09:00",
            "2026-12-18T15:39:20+09:00",
            -41523,
        ))

    def test_settle_uses_official_payout_per_100_yen(self):
        settled = settle_flat_stakes(
            {"1-6-4": 500, "1-2-3": 300},
            "1-6-4",
            22090,
        )
        self.assertEqual(settled["invested_yen"], 800)
        self.assertEqual(settled["returned_yen"], 110450)
        self.assertEqual(settled["profit_yen"], 109650)
        self.assertTrue(settled["hit"])


if __name__ == "__main__":
    unittest.main()
