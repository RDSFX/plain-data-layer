# csrf_auto_downgrade (v1)

## Purpose
Build an ordered list of L1 CSRF handshake candidates (`csrf_handshake` configs) from observed CDP CSRF endpoints, cookies, and list request headers — supporting TokenEndpoint->Header (Feishu/Bilibili), Cookie->Query (Alibaba `_csrf`), and Cookie->Header (Spring/Axios `X-XSRF-TOKEN`).

## Dependencies
- `probe/basic/csrf_session/v1`
- `probe/basic/interactive_page_detail_diff/v1`

## Inputs
- `entry_url`: target SPA entry URL
- `csrf_hints`: `{"endpoints": [...], "cookies": [...]}` captured by CDP
- `list_req_headers`: headers observed on the target list XHR

## Outputs
- Ordered list of `csrf_handshake` candidate dicts consumable by `collect.py`.
