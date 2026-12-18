import unittest

from app.new_ai_model import fit_temperature, ranking_scores, select_positive_edge, trifecta_probabilities


class NewAiProbabilityTests(unittest.TestCase):
    def setUp(self):
        self.scores = {1: .8, 2: .7, 3: .6, 4: .5, 5: .4, 6: .3}

    def test_all_120_probabilities_sum_to_one(self):
        probabilities = trifecta_probabilities(self.scores, .2)
        self.assertEqual(len(probabilities), 120)
        self.assertAlmostEqual(sum(probabilities.values()), 1.0, places=10)

    def test_ranking_parser_requires_six_boats(self):
        self.assertEqual(ranking_scores([{"boat": i, "score": i / 10} for i in range(1, 7)]), self.scores)
        self.assertEqual(ranking_scores([{"boat": 1, "score": .1}]), {})

    def test_temperature_fit_uses_training_samples(self):
        samples = [{"scores": self.scores, "order": [1, 2, 3, 4, 5, 6]}] * 4
        fitted = fit_temperature(samples, candidates=[.1, .2, .5])
        self.assertEqual(fitted["training_races"], 4)
        self.assertIn(fitted["temperature"], [.1, .2, .5])

    def test_edge_selector_does_not_force_unpriced_tickets(self):
        result = select_positive_edge({"1-2-3": .2, "1-2-4": .01}, {"1-2-3": 10})
        self.assertEqual([row["ticket"] for row in result], ["1-2-3"])


if __name__ == "__main__":
    unittest.main()
