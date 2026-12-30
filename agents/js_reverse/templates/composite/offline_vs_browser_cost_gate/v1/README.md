# offline_vs_browser_cost_gate v1

离线解密 vs 浏览器 JS 注入的工程成本与稳定性决策门禁：严格要求离线解密必须通过实测对照（`offline_roundtrip_verified=True`）才允许降级至 L0，否则按 L2 无头优先、L3 有头兜底输出最小依赖建议。
