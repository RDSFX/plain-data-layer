"""Aggregate & persist common fields and learned raw-path sniff aliases per data domain (pure stdlib)."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

from ..runner.utils import read_json, utc_now_iso, write_json


def _dedupe_keep_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        s = str(item or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


class DomainFieldRegistry:
    """Builds and stores domain-level common field profiles from existing accepted sources."""

    def __init__(self, repo_root: Path, data_dir: Path) -> None:
        self.repo_root = Path(repo_root)
        self.domains_dir = self.repo_root / "config" / "domains"
        self.schemas_dir = Path(data_dir) / "domain_schemas"

    def _schema_path(self, domain: str) -> Path:
        safe = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in str(domain or "general").strip().lower())
        return self.schemas_dir / f"{safe or 'general'}.json"

    def _load_static_template(self, domain: str) -> dict[str, Any]:
        p = self.domains_dir / f"{domain}.json"
        if p.exists():
            try:
                data = read_json(p)
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {}

    def _select_source_package_dir(self, src: dict[str, Any]) -> Path | None:
        versions = src.get("versions") if isinstance(src.get("versions"), dict) else {}
        if not versions:
            return None
        cand_vers: list[str] = []
        active_ver = src.get("active_version")
        if active_ver and active_ver in versions:
            cand_vers.append(active_ver)
        for ver_key, vinfo in versions.items():
            if ver_key not in cand_vers and isinstance(vinfo, dict) and vinfo.get("status") == "accepted":
                cand_vers.append(ver_key)
        for ver_key in cand_vers:
            vinfo = versions.get(ver_key) or {}
            pkg_raw = vinfo.get("package_dir")
            if pkg_raw:
                pkg_dir = Path(pkg_raw)
                if (pkg_dir / "target.json").exists():
                    return pkg_dir
        return None

    def aggregate_domain(
        self,
        domain: str,
        sources_map: dict[str, Any],
        *,
        persist: bool = True,
    ) -> dict[str, Any]:
        dom = str(domain or "general").strip() or "general"
        tpl = self._load_static_template(dom)
        domain_name = str(tpl.get("name") or dom)
        static_fields = tpl.get("fields") if isinstance(tpl.get("fields"), dict) else {}

        field_seen_sources: dict[str, list[str]] = {}
        field_types: dict[str, Counter[str]] = {}
        field_learned_paths: dict[str, Counter[str]] = {}
        field_sources_pref: dict[str, Counter[str]] = {}
        field_strip_html_votes: dict[str, Counter[bool]] = {}
        field_static_aliases: dict[str, list[str]] = {}
        field_required: dict[str, bool] = {}

        for fname, fspec in static_fields.items():
            if not isinstance(fspec, dict):
                continue
            field_required[fname] = bool(fspec.get("required"))
            ft = str(fspec.get("type") or "string")
            field_types.setdefault(fname, Counter())[ft] += 1
            aliases = fspec.get("aliases") if isinstance(fspec.get("aliases"), list) else []
            field_static_aliases[fname] = _dedupe_keep_order([str(a) for a in aliases])

        contributing_sources: list[str] = []
        for sid, src in sorted((sources_map or {}).items()):
            if not isinstance(src, dict) or str(src.get("domain") or "recruitment") != dom:
                continue
            pkg_dir = self._select_source_package_dir(src)
            if pkg_dir is None:
                continue
            try:
                target = read_json(pkg_dir / "target.json")
                mapping_path = pkg_dir / "rules" / "mapping.json"
                mapping_cfg = read_json(mapping_path) if mapping_path.exists() else {}
            except Exception:
                continue

            t_fields = target.get("fields") if isinstance(target.get("fields"), dict) else {}
            m_fields = mapping_cfg.get("fields") if isinstance(mapping_cfg.get("fields"), dict) else {}
            all_fnames = list(dict.fromkeys(list(t_fields.keys()) + list(m_fields.keys())))
            if not all_fnames:
                continue

            contributing_sources.append(str(sid))
            for fname in all_fnames:
                field_seen_sources.setdefault(fname, [])
                if str(sid) not in field_seen_sources[fname]:
                    field_seen_sources[fname].append(str(sid))
                if fname in t_fields and t_fields[fname]:
                    field_types.setdefault(fname, Counter())[str(t_fields[fname])] += 1
                else:
                    field_types.setdefault(fname, Counter())["string"] += 0
                rule = m_fields.get(fname)
                if isinstance(rule, dict):
                    p = rule.get("path")
                    if isinstance(p, str) and p.strip():
                        field_learned_paths.setdefault(fname, Counter())[p.strip()] += 1
                    elif isinstance(rule.get("paths"), list) and rule["paths"]:
                        joined = "+".join(str(x).strip() for x in rule["paths"] if str(x).strip())
                        if joined:
                            field_learned_paths.setdefault(fname, Counter())[joined] += 1
                    fb_p = rule.get("fallback_path")
                    if isinstance(fb_p, str) and fb_p.strip():
                        field_learned_paths.setdefault(fname, Counter())[fb_p.strip()] += 1
                    pref = str(rule.get("source") or "list").strip() or "list"
                    field_sources_pref.setdefault(fname, Counter())[pref] += 1
                    field_strip_html_votes.setdefault(fname, Counter())[bool(rule.get("strip_html", False))] += 1

        src_count = len(contributing_sources)
        ordered_names = list(
            dict.fromkeys(list(static_fields.keys()) + list(field_seen_sources.keys()))
        )

        fields_out: dict[str, dict[str, Any]] = {}
        common_fields: list[str] = []

        for fname in ordered_names:
            seen_srcs = field_seen_sources.get(fname, [])
            seen_cnt = len(seen_srcs)
            cov_ratio = round(seen_cnt / src_count, 4) if src_count > 0 else 0.0
            req = bool(field_required.get(fname, False))
            is_common = bool(req or (src_count > 0 and cov_ratio >= 0.5))

            t_counter = field_types.get(fname) or Counter()
            inferred_type = t_counter.most_common(1)[0][0] if t_counter else "string"

            lp_counter = field_learned_paths.get(fname) or Counter()
            learned_paths = [p for p, _cnt in lp_counter.most_common()]
            static_aliases = field_static_aliases.get(fname, [])
            sniff_aliases = _dedupe_keep_order(learned_paths + static_aliases)

            pref_counter = field_sources_pref.get(fname) or Counter()
            pref_source = pref_counter.most_common(1)[0][0] if pref_counter else "list"

            strip_counter = field_strip_html_votes.get(fname) or Counter()
            strip_html = bool(strip_counter.get(True, 0) > strip_counter.get(False, 0))

            fields_out[fname] = {
                "field": fname,
                "type": inferred_type,
                "required": req,
                "is_common": is_common,
                "seen_count": seen_cnt,
                "coverage_ratio": cov_ratio,
                "seen_in_sources": seen_srcs,
                "learned_paths": learned_paths,
                "static_aliases": static_aliases,
                "sniff_aliases": sniff_aliases,
                "preferred_source": pref_source,
                "strip_html": strip_html,
            }
            if is_common:
                common_fields.append(fname)

        profile = {
            "domain": dom,
            "domain_name": domain_name,
            "updated_at": utc_now_iso(),
            "source_count": src_count,
            "contributing_sources": contributing_sources,
            "common_fields": common_fields,
            "fields": fields_out,
        }
        if persist:
            write_json(self._schema_path(dom), profile)
        return profile

    def get_domain_profile(
        self,
        domain: str,
        sources_map: dict[str, Any] | None = None,
        *,
        refresh: bool = False,
    ) -> dict[str, Any]:
        dom = str(domain or "general").strip() or "general"
        p = self._schema_path(dom)
        if not refresh and p.exists():
            try:
                cached = read_json(p)
                if isinstance(cached, dict) and cached.get("domain") == dom:
                    return cached
            except Exception:
                pass
        return self.aggregate_domain(dom, sources_map or {}, persist=True)

    def list_domain_profiles(
        self,
        sources_map: dict[str, Any],
        *,
        refresh: bool = False,
    ) -> list[dict[str, Any]]:
        doms: list[str] = ["recruitment", "news"]
        if self.domains_dir.exists():
            for fp in sorted(self.domains_dir.glob("*.json")):
                stem = fp.stem
                if stem not in doms:
                    doms.append(stem)
        for src in (sources_map or {}).values():
            if isinstance(src, dict) and src.get("domain"):
                d = str(src["domain"])
                if d not in doms:
                    doms.append(d)
        return [self.get_domain_profile(d, sources_map, refresh=refresh) for d in doms]

    def build_sniff_hints(self, profile: dict[str, Any]) -> dict[str, Any]:
        """Extract compact field sniffing clues suitable for Sandbox ticket handoff."""
        dom = str(profile.get("domain") or "general")
        fields_map = profile.get("fields") if isinstance(profile.get("fields"), dict) else {}
        field_specs: dict[str, dict[str, Any]] = {}
        all_raw_keys: list[str] = []

        for fname, info in fields_map.items():
            if not isinstance(info, dict):
                continue
            aliases = _dedupe_keep_order(list(info.get("sniff_aliases") or []))
            field_specs[fname] = {
                "type": info.get("type", "string"),
                "required": bool(info.get("required", False)),
                "is_common": bool(info.get("is_common", False)),
                "preferred_source": info.get("preferred_source", "list"),
                "strip_html": bool(info.get("strip_html", False)),
                "sniff_aliases": aliases,
                "learned_paths": list(info.get("learned_paths") or []),
            }
            for al in aliases:
                for seg in al.split("+"):
                    leaf = seg.split(".")[-1].strip()
                    if leaf:
                        all_raw_keys.append(leaf)

        return {
            "domain": dom,
            "domain_name": profile.get("domain_name", dom),
            "source_count": int(profile.get("source_count") or 0),
            "common_fields": list(profile.get("common_fields") or []),
            "field_specs": field_specs,
            "all_raw_key_hints": _dedupe_keep_order(all_raw_keys),
        }
