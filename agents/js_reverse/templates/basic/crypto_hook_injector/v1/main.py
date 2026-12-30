"""Generate read-only runtime hooks for CryptoJS, WebCrypto SubtleCrypto, atob, and TextDecoder."""
from __future__ import annotations


def build_crypto_hook_js(*, max_records: int = 30) -> str:
    cap = max(5, min(int(max_records), 100))
    return f"""
(() => {{
  window.__PDL_CRYPTO_LOGS__ = [];
  const push = (rec) => {{
    if (window.__PDL_CRYPTO_LOGS__.length < {cap}) {{
      window.__PDL_CRYPTO_LOGS__.push(rec);
    }}
  }};

  // 1. WebCrypto subtle.decrypt / encrypt / sign
  try {{
    const subtle = window.crypto && window.crypto.subtle;
    if (subtle) {{
      for (const fn of ['decrypt', 'encrypt', 'sign']) {{
        if (typeof subtle[fn] === 'function') {{
          const orig = subtle[fn].bind(subtle);
          subtle[fn] = function(alg, key, data) {{
            try {{
              push({{
                lib: 'WebCrypto',
                op: fn,
                algorithm: typeof alg === 'string' ? alg : (alg && alg.name) || 'unknown',
                iv_len: alg && alg.iv ? alg.iv.byteLength : null,
                data_len: data ? data.byteLength : null,
                stack: (new Error('webcrypto_' + fn)).stack || ''
              }});
            }} catch (e) {{}}
            return orig(alg, key, data);
          }};
        }}
      }}
    }}
  }} catch (e) {{}}

  // 2. Global CryptoJS (when attached to window)
  try {{
    const wrapCryptoJS = (cj) => {{
      if (!cj || !cj.AES || cj.__pdl_wrapped) return;
      cj.__pdl_wrapped = true;
      for (const op of ['decrypt', 'encrypt']) {{
        if (typeof cj.AES[op] === 'function') {{
          const orig = cj.AES[op];
          cj.AES[op] = function(data, key, cfg) {{
            const res = orig.apply(this, arguments);
            try {{
              push({{
                lib: 'CryptoJS.AES',
                op,
                key_preview: key ? String(key).slice(0, 64) : null,
                iv_preview: cfg && cfg.iv ? String(cfg.iv).slice(0, 64) : null,
                data_len: data ? String(data).length : 0,
                stack: (new Error('cryptojs_' + op)).stack || ''
              }});
            }} catch (e) {{}}
            return res;
          }};
        }}
      }}
    }};
    if (window.CryptoJS) wrapCryptoJS(window.CryptoJS);
  }} catch (e) {{}}

  // 3. TextDecoder.decode (often final step after AES/SM4/WASM decrypt)
  try {{
    if (window.TextDecoder && TextDecoder.prototype.decode) {{
      const origDecode = TextDecoder.prototype.decode;
      TextDecoder.prototype.decode = function(input, opts) {{
        const out = origDecode.apply(this, arguments);
        try {{
          if (typeof out === 'string' && out.length >= 64 && (out.startsWith('{{') || out.startsWith('['))) {{
            push({{
              lib: 'TextDecoder',
              op: 'decode',
              out_len: out.length,
              out_preview: out.slice(0, 180),
              stack: (new Error('textdecoder_json')).stack || ''
            }});
          }}
        }} catch (e) {{}}
        return out;
      }};
    }}
  }} catch (e) {{}}
}})();
""".strip()
