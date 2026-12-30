from plain_data_layer.runner.collect import TaskLedger, parse_list_response, seed_tasks


def seed(site_cfg, target):
    return seed_tasks(site_cfg, target)


def parse(task, raw_text, site_cfg, http_status=200):
    return parse_list_response(task, raw_text, site_cfg, http_status)


def expand(ledger: TaskLedger, task, attempt_id: str, parsed, site_cfg, target, visited_cursors: set[str]):
    return ledger.expand_list_result(task, attempt_id, parsed, site_cfg, target, visited_cursors)
