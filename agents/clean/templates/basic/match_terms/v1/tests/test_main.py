import unittest
from main import match_terms


class TestMatchTerms(unittest.TestCase):
    def test_sql_hit(self):
        kws, hits = match_terms({"job_id": "J02", "require": "熟悉 SQL"}, ["SQL"], ["require"])
        self.assertEqual(kws, ["SQL"])
        self.assertEqual(hits[0]["fragment"], "熟悉 SQL")
