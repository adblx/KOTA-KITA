import unittest

from ai_workers.cog import AIWorkerCog
from bot.marketing import MIN_PROPOSAL_SCORE, score_candidate


class MarketingScoringTests(unittest.TestCase):
    def test_calculates_weighted_score_and_threshold(self):
        candidate = {"skor": {
            "bukti": 25,
            "relevansi": 20,
            "kelayakan": 15,
            "keterukuran": 10,
            "risiko_dan_kebaruan": 5,
        }}
        score, valid = score_candidate(candidate)
        self.assertTrue(valid)
        self.assertEqual(score, 75)
        self.assertEqual(score >= MIN_PROPOSAL_SCORE, True)

    def test_rejects_out_of_range_or_missing_score_components(self):
        score, valid = score_candidate({"skor": {
            "bukti": 31, "relevansi": 25, "kelayakan": 20,
            "keterukuran": 15, "risiko_dan_kebaruan": 10,
        }})
        self.assertFalse(valid)
        self.assertEqual(score, 0)

        score, valid = score_candidate({"skor": {"bukti": 30}})
        self.assertFalse(valid)
        self.assertEqual(score, 0)

    def test_manager_receives_every_candidate_best_first(self):
        report = {
            "recommendations": [{
                "action": "Raw observation must not become a proposal",
            }],
            "ai_analysis": {
                "prioritas_tindakan": [
                    {
                        "tindakan": "Candidate below threshold",
                        "skor_total": 74,
                        "layak_diajukan": False,
                    },
                    {
                        "tindakan": "Candidate at threshold",
                        "skor_total": 75,
                        "layak_diajukan": True,
                    },
                    {
                        "tindakan": "Candidate missing score",
                        "layak_diajukan": True,
                    },
                ],
            },
        }
        items = AIWorkerCog.get_marketing_original_proposal_items(report)
        self.assertEqual([item["proposal"] for item in items], [
            "Candidate at threshold", "Candidate below threshold", "Candidate missing score",
        ])
        self.assertEqual(items[0]["score"], 75)

    def test_rejects_boolean_scores(self):
        score, valid = score_candidate({"skor": {
            "bukti": True, "relevansi": 25, "kelayakan": 20,
            "keterukuran": 15, "risiko_dan_kebaruan": 10,
        }})
        self.assertFalse(valid)
        self.assertEqual(score, 0)


if __name__ == "__main__":
    unittest.main()
