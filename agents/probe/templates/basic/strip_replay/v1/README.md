# strip_replay (v1)

三级 HTTP 剥离重放与列表样例命中判定（`bare` → `+headers` → `+cookies`），定位最轻可用运行维度（L0/L1）。

- 提炼自 `docs/example/0-collect/_probe/probe_evidence.py`
- 输入：请求规格与目标样例关键词；输出：最低可行级别与排序漂移检测证据。
