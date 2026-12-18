import unittest
from app.new_ai_features import (
    feature_matrix, fit_feature_weights, learned_boat_scores,
    ordered_top3_probabilities, FEATURE_NAMES,
)


def evidence():
    out = {}
    for boat in range(1, 7):
        out[str(boat)] = {"features": {
            "racer_win_rate": 7 - boat,
            "motor_win_rate": 45 - boat * 3,
            "boat_win_rate": 40 - boat * 2,
            "exhibition_time": 6.7 + boat * 0.02,
            "start_timing": 0.05 + boat * 0.01,
            "course_number": boat,
        }}
    return out


class FeatureModelTests(unittest.TestCase):
    def test_feature_matrix_has_six_boats_and_all_features(self):
        matrix = feature_matrix(evidence())
        self.assertEqual(set(matrix), {1, 2, 3, 4, 5, 6})
        self.assertEqual(set(matrix[1]), set(FEATURE_NAMES))
        self.assertGreater(matrix[1]["racer_win_rate"], matrix[6]["racer_win_rate"])

    def test_fit_learns_from_training_orders(self):
        matrix = feature_matrix(evidence())
        samples = [{"matrix": matrix, "order": [1, 2, 3, 4, 5, 6]} for _ in range(20)]
        fit = fit_feature_weights(samples, epochs=250)
        self.assertEqual(fit["training_races"], 20)
        scores = learned_boat_scores(matrix, fit["weights"])
        self.assertGreater(scores[1], scores[6])

    def test_top3_probabilities_cover_all_120_and_sum_to_one(self):
        matrix = feature_matrix(evidence())
        scores = {boat: float(7 - boat) for boat in range(1, 7)}
        probs = ordered_top3_probabilities(scores)
        self.assertEqual(len(probs), 120)
        self.assertAlmostEqual(sum(probs.values()), 1.0, places=10)

    def test_missing_boat_is_rejected(self):
        self.assertEqual(feature_matrix({"1": {"features": {}}}), {})

    def test_missing_core_observation_rejects_entire_race(self):
        rows = evidence()
        del rows["4"]["features"]["exhibition_time"]
        self.assertEqual(feature_matrix(rows), {})


if __name__ == "__main__":
    unittest.main()
