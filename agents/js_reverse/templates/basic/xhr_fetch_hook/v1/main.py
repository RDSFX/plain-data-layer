"""Read-only XHR/Fetch request & signature header hook generator for CDP reverse debugging."""
from __future__ import annotations

import re
from typing import Any

SIGN_HEADER_RE = re.compile(
    r"^(?:x-)?(?:sign|signature|sig|nonce|timestamp|ts|token|csrf|xsrf|app-?id|auth|digest|verify|encrypt)",
    re.IGNORECASE,
)


def build_xhr_fetch_hook_js(url_filter: str = "") -> str:
    flt = url_filter.replace("\\", "\\\\").replace("'", "\\'")
    return f"""
(() => {{
  window.__PDL_NET_TRACES__ = [];
  const FILTER = '{flt}';
  const match = (u) => !FILTER || String(u || '').includes(FILTER);

  const origFetch = window.fetch;
  if (origFetch) {{
    window.fetch = function(resource, config) {{
      try {{
        const url = typeof resource === 'string' ? resource : (resource && resource.url) || '';
        if (match(url) && window.__PDL_NET_TRACES__.length < 40) {{
          window.__PDL_NET_TRACES__.push({{
            transport: 'fetch',
            method: (config && config.method) || 'GET',
            url,
            headers: (config && config.headers) || {{}},
            body_preview: typeof (config && config.body) === 'string' ? config.body.slice(0, 600) : null,
            stack: (new Error('fetch_hook')).stack || ''
          }});
        }}
      }} catch (e) {{}}
      return origFetch.apply(this, arguments);
    }};
  }}

  const origOpen = XMLHttpRequest.prototype.open;
  const origSetHeader = XMLHttpRequest.prototype.setRequestHeader;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function(method, url) {{
    this.__pdl_req = {{ method: String(method || 'GET').toUpperCase(), url: String(url || ''), headers: {{}} }};
    return origOpen.apply(this, arguments);
  }};
  XMLHttpRequest.prototype.setRequestHeader = function(k, v) {{
    if (this.__pdl_req) this.__pdl_req.headers[k] = v;
    return origSetHeader.apply(this, arguments);
  }};
  XMLHttpRequest.prototype.send = function(body) {{
    try {{
      const info = this.__pdl_req;
      if (info && match(info.url) && window.__PDL_NET_TRACES__.length < 40) {{
        window.__PDL_NET_TRACES__.push({{
          transport: 'xhr',
          method: info.method,
          url: info.url,
          headers: info.headers,
          body_preview: typeof body === 'string' ? body.slice(0, 600) : null,
          stack: (new Error('xhr_hook')).stack || ''
        }});
      }}
    }} catch (e) {{}}
    return origSend.apply(this, arguments);
  }};
}})();
""".strip()


def extract_signature_headers(headers: dict[str, Any]) -> dict[str, str]:
    """Extract likely dynamic signature, timestamp, nonce, or token headers from a captured request."""
    out: dict[str, str] = {}
    for k, v in (headers or {}).items():
        if SIGN_HEADER_RE.search(str(k).strip()):
            out[str(k)] = str(v)
    return out
