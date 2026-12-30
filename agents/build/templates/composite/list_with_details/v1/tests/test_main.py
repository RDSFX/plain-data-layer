import unittest
from plain_data_layer.runner.collect import TaskLedger
from main import seed, parse, expand


class TestListWithDetails(unittest.TestCase):
    def test_idempotent_expand_and_multi_parent(self):
        site_cfg = {"first_page_format": "json", "details_required": True, "pagination": {"mode": "cursor"}}
        target = {"source_id": "demo_jobs", "scope": {"mode": "snapshot"}}
        led = TaskLedger()
        l1 = seed(site_cfg, target)[0]
        t_l1, _ = led.register_task("L1", "list", l1["input"], page_index=1)
        p1 = parse(t_l1, '{"total":3,"items":[{"id":"J01"},{"id":"J02"}],"has_next":true,"next":"c1"}', site_cfg)
        visited = set()
        e1 = expand(led, t_l1, "L1:attempt1", p1, site_cfg, target, visited)
        # Replay L1 success event (A17)
        e1_dup = expand(led, t_l1, "L1:attempt1", p1, site_cfg, target, visited)
        self.assertTrue(e1_dup["skipped_duplicate_expand"])
        t_l2 = e1["next_task"]
        p2 = parse(t_l2, '{"total":3,"items":[{"id":"J02"},{"id":"J03"}],"has_next":false,"next":null}', site_cfg)
        expand(led, t_l2, "L2:attempt1", p2, site_cfg, target, visited)
        self.assertEqual(len(led.tasks), 5)
        self.assertEqual(led.tasks["D02"]["parents"], ["L1", "L2"])
