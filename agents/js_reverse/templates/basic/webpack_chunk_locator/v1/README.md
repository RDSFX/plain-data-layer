# webpack_chunk_locator v1

静态扫描压缩后的 Webpack / Vite 前端 JS bundle，识别打包器特征（`webpackChunk` / `webpackJsonp` / `__webpack_require__` / ESM Vite），按加密与签名关键词定位命中位置并截取上下文源码片段。
