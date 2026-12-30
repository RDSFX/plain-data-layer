import unittest
from plain_data_layer.testkit import FixtureMockServer
from main import probe_jobs_cursor


class TestJobsCursor(unittest.TestCase):
    def test_site1_and_site2_reuse(self):
        with FixtureMockServer() as srv:
            r1 = probe_jobs_cursor({
                "start_url": srv.base_url + "/open",
                "selector": "script#jobs",
                "list_url": srv.base_url + "/api/list",
                "cursor_param": "cursor",
                "items_path": "items",
                "id_field": "id",
                "has_next_path": "has_next",
                "next_path": "next",
            })
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["unique_ids"], ["J01", "J02", "J03"])

            # Site 2: different selector & nested paths, same composite template
            r2 = probe_jobs_cursor({
                "start_url": srv.base_url + "/site2/open",
                "selector": "script#positions",
                "list_url": srv.base_url + "/site2/api/list",
                "cursor_param": "token",
                "items_path": "data.records",
                "id_field": "code",
                "has_next_path": "data.more",
                "next_path": "data.next_token",
            })
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["unique_ids"], ["S01", "S02", "S03"])

            # Site 2 duplicate first page detection (A15)
            srv.set_variant("A15_site2_dup")
            r3 = probe_jobs_cursor({
                "start_url": srv.base_url + "/site2/open",
                "selector": "script#positions",
                "list_url": srv.base_url + "/site2/api/list",
                "cursor_param": "token",
                "items_path": "data.records",
                "id_field": "code",
                "has_next_path": "data.more",
                "next_path": "data.next_token",
            })
            self.assertFalse(r3["ok"])
            self.assertEqual(r3["issue"], "duplicate_first_page")
            self.assertFalse(r3["ready_for_build"])
