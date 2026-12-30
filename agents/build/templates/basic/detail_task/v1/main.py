from plain_data_layer.runner.collect import TaskLedger


def register_detail(ledger: TaskLedger, biz_id: str, parent_id: str, location: str):
    tid = f"D{biz_id[1:]}" if biz_id.startswith("J") and biz_id[1:].isdigit() else f"D_{biz_id}"
    return ledger.register_task(tid, "detail", {"id": biz_id}, parent_id=parent_id, discovery_ref=location)
