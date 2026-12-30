# interactive_page_detail_diff (v1)

## Purpose
Diff two captured XHR list requests (`req1`, `req2`) triggered by an interactive Page-2 click to discover arbitrary pagination parameters (query/body, 0-based or 1-based page, or offset step), and parameterize a captured detail XHR (`detail_req`) with `{id}` placeholder.

## Inputs
- `diff_page_requests(req1, req2)`: two XHR capture dicts (`url`, `method`, `post_data`).
- `build_detail_config_from_capture(detail_req, sample_id)`: captured detail XHR dict and matched list `job_id`.

## Outputs
- Pagination metadata dict (`kind`, `param`, `page_base` / `step`, `base_body`) or `None`.
- Detail endpoint config (`detail_http_method`, `detail_endpoint`, optional `detail_body_template`) or `None`.

## Limitations
- Assumes pagination parameter changes numerically between Page 1 and Page 2 (or is newly added on Page 2).
- Encrypted/signed request bodies require `js_reverse` rather than plain key diffing.
