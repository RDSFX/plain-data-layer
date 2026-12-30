import unittest
from main import PageAudit


class TestPageAudit(unittest.TestCase):
    def test_drift_and_review_recovery(self):
        audit = PageAudit("social")
        audit.observe(1, [{"id": "J1"}, {"id": "J2"}], lambda r: r["id"], total=4, last_page=2)
        # Drift: J2 repeated on page 2, J4 missed initially
        audit.observe(2, [{"id": "J2"}, {"id": "J3"}], lambda r: r["id"], total=4, last_page=2)
        s1 = audit.summary()
        self.assertEqual(s1["unique_ids"], 3)
        self.assertEqual(s1["remaining_gap"], 1)
        self.assertIn(2, s1["review_candidates"])
        # Review pass recovers J4
        audit.reviewing = True
        fresh = audit.observe(2, [{"id": "J3"}, {"id": "J4"}], lambda r: r["id"], total=4, last_page=2)
        self.assertEqual([x["id"] for x in fresh], ["J4"])
        self.assertEqual(audit.summary()["remaining_gap"], 0)
