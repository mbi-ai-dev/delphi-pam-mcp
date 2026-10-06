"""DST content queries of the Index (mixin): bank/blocklet/module layouts, word meanings and
the code that reads them. All functions return plain text meant for an agent."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import defaultdict

FORMAT_ORDER = {"short": 0, "xshort": 1, "long": 2}
PROV = ("Source: the DELPHI DST content notes (Tz.Spassoff), transcribed from the PDF pages; "
        "code links are inferred from the access idioms (LPHPA/IPHPIC/LQ(LDTOP-n)...).")


def _ver(v: str) -> tuple[int, int]:
    a, _, b = v.strip().partition(".")
    return int(a), int(b or 0)


def version_matches(spec: str | None, version: str | None) -> bool:
    """Does a variant/word versions spec (all, >=1.04, <=1.03, 1.02-1.03, 1.05) cover version?"""
    if not version or not spec or spec == "all":
        return True
    s = spec.replace(" ", "")
    try:
        v = _ver(version)
        if "-" in s and not s.startswith(("<", ">")):
            a, b = s.split("-", 1)
            return _ver(a) <= v <= _ver(b)
        for op, f in ((">=", lambda x, y: x >= y), ("<=", lambda x, y: x <= y), (">", lambda x, y: x > y),
                      ("<", lambda x, y: x < y), ("=", lambda x, y: x == y)):
            if s.startswith(op):
                return f(v, _ver(s[len(op):]))
        return v == _ver(s)
    except ValueError:
        return True


def _vals_lines(vals, indent: str) -> list[str]:
    if not vals:
        return []
    if isinstance(vals, str):
        vals = json.loads(vals)
    if isinstance(vals, dict):
        return [f"{indent}= {k}: {v}" for k, v in vals.items()]
    return [f"{indent}{vals}"]


class DstQueries:
    con: sqlite3.Connection

    def _has_dst(self) -> bool:
        try:
            return bool(self.q("SELECT 1 FROM dst_sections LIMIT 1"))
        except sqlite3.OperationalError:
            return False

    _NO_DST = "No DST content descriptions in this index (rebuild it with a version that has data/dst)."

    # -- lookup ------------------------------------------------------------------------------
    def _dst_find(self, name: str, format: str | None = None) -> list[sqlite3.Row]:
        n = name.strip().upper()
        m = re.search(r"\s*\(\s*([-+]?[\d.]+)\s*\)$", n)  # "MAIN(0)", "DANA (8.0)", "UNASSOCIATED_TE(23)"
        if m:
            n = n[:m.start()]
            ident = m.group(1).lstrip("+")
            rows = self._dst_find(n, format)
            sel = [r for r in rows if (r["ident"] or "").lstrip("+-") == ident.lstrip("-")]
            return sel or rows
        fm = " AND format=?" if format else ""
        fa = [format.lower()] if format else []
        order = " ORDER BY CASE format WHEN 'short' THEN 0 WHEN 'xshort' THEN 1 ELSE 2 END, toc"
        for sql, args in (
            ("upper(qual)=?", [n]),
            ("name=?", [n]),
            ("name=?", [n.replace(" ", "_")]),
            ("kind='blocklet' AND ident=?", [n]),
            ("upper(title)=? OR upper(title)=?", [n, n + " BANK"]),
            ("upper(title) LIKE ?", [f"%{n}%"]),
        ):
            rows = self.q(f"SELECT * FROM dst_sections WHERE ({sql}){fm}{order}", [*args, *fa])
            if rows:
                return rows
        return []

    def _dst_head(self, s) -> str:
        pages = json.loads(s["pages"] or "[]")
        p = f"p.{pages[0]}" + (f"-{pages[-1]}" if len(pages) > 1 else "") if pages else ""
        ident = f" ({s['ident']})" if s["ident"] not in (None, "") else ""
        return f"[{s['format']}] {s['toc']} {s['title']}{ident} — {s['qual']}, {s['kind']}, {p}"

    def _dst_refcounts(self, sid: int) -> dict[int, int]:
        out: dict[int, int] = defaultdict(int)
        for r in self.q("SELECT off, off_to, count(DISTINCT routine_id) n FROM dst_refs WHERE section_id=? "
                        "GROUP BY off, off_to", (sid,)):
            for o in range(r["off"], (r["off_to"] or r["off"]) + 1):
                out[o] += r["n"]
        return out

    # -- tools -------------------------------------------------------------------------------
    def dst_formats(self) -> str:
        if not self._has_dst():
            return self._NO_DST
        out = []
        for f in self.q("SELECT * FROM dst_formats ORDER BY CASE format WHEN 'short' THEN 0 "
                        "WHEN 'xshort' THEN 1 ELSE 2 END"):
            counts = self.q("SELECT kind, count(*) n FROM dst_sections WHERE format=? GROUP BY kind", (f["format"],))
            nw = self.q("SELECT count(*) FROM dst_words w JOIN dst_sections s ON s.id=w.section_id WHERE s.format=?",
                        (f["format"],))[0][0]
            out.append(f"{f['format']}: {f['title']} v{f['version']} ({f['note']}, {f['date']}) — {f['data']}")
            out.append("    " + ", ".join(f"{r['n']} {r['kind']}" for r in counts) + f", {nw} words; {f['url']}")
            names = self.q("SELECT qual, kind FROM dst_sections WHERE format=? AND kind!='text' ORDER BY toc",
                           (f["format"],))
            for kind, label in (("blocklet", "pilot blocklets"), ("bank", "banks"), ("pa_module", "PA modules"),
                                ("sub_bank", "sub-banks")):
                lst = [r["qual"] if kind == "blocklet" else r["qual"].split(".")[-1] for r in names if r["kind"] == kind]
                if lst:
                    out.append(f"    {label}: {' '.join(lst)}")
        out.append("Word +n of a section is Q(L+n)/IQ(L+n) (bank or module at L) or IPILOT(IADDR+n) (blocklet).")
        out.append("Use dst_section(name) for a layout, dst_word(section, offset) for one word and the code "
                   "reading it, dst_search(text) to find words by meaning, dst_refs(routine) to decode a routine's accesses.")
        out.append(PROV)
        return "\n".join(out)

    def dst_section(self, name: str, format: str | None = None, version: str | None = None,
                    max_lines: int = 400) -> str:
        if not self._has_dst():
            return self._NO_DST
        rows = self._dst_find(name, format)
        if not rows:
            return f"No DST section {name!r}" + (f" in {format}" if format else "") + ". Try dst_formats() or dst_search()."
        if len(rows) > 1:
            lines = [f"{name!r} matches {len(rows)} sections; pass format= (short, xshort, long), a qualified "
                     "name (PA.MAIN) or NAME(id) (e.g. UNASSOCIATED_TE(23)):"]
            lines += ["  " + self._dst_head(r) for r in rows]
            return "\n".join(lines)
        s = rows[0]
        f = self.q("SELECT * FROM dst_formats WHERE format=?", (s["format"],))
        out = [self._dst_head(s) + (f"  [{f[0]['note']} v{f[0]['version']}]" if f else "")]
        if s["access"]:
            out.append(f"Access: {s['access']}")
        if s["header"]:
            h = json.loads(s["header"])
            out.append("Header: " + "; ".join(f"{k.replace('_', ' ')} {v}" for k, v in h.items()))
        if s["kind"] == "text":
            out.append(s["text"] or "")
            if s["notes"]:
                out.append(f"Notes: {s['notes']}")
            return self._cap("\n".join(out), max_lines)
        links = self.q("SELECT * FROM dst_links WHERE section_id=? ORDER BY seq", (s["id"],))
        if links:
            out.append("LINKS")
            for ln in links:
                key = f"{ln['off']:>4}" if ln["off"] is not None else f"  {ln['expr']}"
                out.append(f"  {key}  {ln['text']}")
        st = self.q("SELECT * FROM dst_status WHERE section_id=? ORDER BY seq", (s["id"],))
        if st:
            out.append("STATUS BITS")
            for b in st:
                out.append(f"  bits {b['bits']}: {b['text']}" + (f"  [{b['cond']}]" if b["cond"] else ""))
                out += _vals_lines(b["vals"], "      ")
        refs = self._dst_refcounts(s["id"])
        words = self.q("SELECT * FROM dst_words WHERE section_id=? ORDER BY seq", (s["id"],))
        variants = list(dict.fromkeys(w["variant"] for w in words))
        for v in variants:
            if not version_matches(v, version):
                continue
            out.append("DATA" + (f" (versions {v})" if v != "all" else ""))
            group = None
            for w in (w for w in words if w["variant"] == v):
                if w["versions"] and not version_matches(w["versions"], version):
                    continue
                if w["group_path"] != group:
                    group = w["group_path"]
                    if group:
                        out.append(f"  {group}" + (f"  [count: {w['group_count']}]" if w["group_count"] else "")
                                   + "  (offsets relative to the group)")
                ind = "    " if group else "  "
                rng = f"+{w['off']}" + (f"..+{w['off_to']}" if w["off_to"] else "")
                extra = "".join(f"  [{x}]" for x in (w["cond"], w["versions"] and f"versions {w['versions']}") if x)
                n = refs.get(w["off"], 0) if not group else 0
                out.append(f"{ind}{rng:>9}  {w['text']}{extra}" + (f"  ({n} routines)" if n else ""))
                out += _vals_lines(w["vals"], ind + "           ")
                for b in json.loads(w["bits"]) if w["bits"] else []:
                    c = f"  [{b['cond']}]" if b.get("cond") else ""
                    out.append(f"{ind}           bits {b.get('bits')}: {b.get('text') or ''}{c}")
                    out += _vals_lines(b.get("values"), ind + "               ")
        if s["notes"]:
            out.append(f"Notes: {s['notes'].strip()}")
        others = self.q("SELECT format FROM dst_sections WHERE qual=? AND format!=?", (s["qual"], s["format"]))
        if others:
            out.append("Also in: " + ", ".join(r["format"] for r in others))
        if refs:
            out.append("(n routines) = routines reading the word, inferred from the code: dst_word(section, offset) lists them.")
        return self._cap("\n".join(out), max_lines)

    @staticmethod
    def _cap(text: str, max_lines: int) -> str:
        lines = text.split("\n")
        if len(lines) <= max_lines:
            return text
        return "\n".join(lines[:max_lines] + [f"… {len(lines) - max_lines} more lines (raise max_lines)"])

    def dst_word(self, section: str, offset: int, format: str | None = None, limit: int = 60) -> str:
        if not self._has_dst():
            return self._NO_DST
        rows = self._dst_find(section, format)
        if not rows:
            return f"No DST section {section!r}. Try dst_formats() or dst_search()."
        per_format = defaultdict(list)
        for r in rows:
            per_format[r["format"]].append(r)
        if any(len(v) > 1 for v in per_format.values()):
            lines = [f"{section!r} matches several sections; use a qualified name or NAME(id):"]
            return "\n".join(lines + ["  " + self._dst_head(r) for r in rows])
        out = []
        sids = []
        for s in rows:
            sids.append(s["id"])
            out.append(self._dst_head(s))
            if offset < 0:
                for ln in self.q("SELECT * FROM dst_links WHERE section_id=? AND off=?", (s["id"], offset)):
                    out.append(f"  link {offset}: {ln['text']}")
                continue
            ws = self.q("SELECT * FROM dst_words WHERE section_id=? AND (off=? OR (off<? AND off_to>=?)) ORDER BY seq",
                        (s["id"], offset, offset, offset))
            if not ws:
                out.append(f"  no word +{offset} described")
            for w in ws:
                where = f" (in group '{w['group_path']}', relative offset)" if w["group_path"] else ""
                tags = "".join(f" [{x}]" for x in (w["cond"], w["variant"] != "all" and f"versions {w['variant']}",
                                                    w["versions"] and f"versions {w['versions']}") if x)
                out.append(f"  +{offset}{where}{tags}: {w['text']}")
                out += _vals_lines(w["vals"], "      ")
                for b in json.loads(w["bits"]) if w["bits"] else []:
                    out.append(f"      bits {b.get('bits')}: {b.get('text') or ''}")
                    out += _vals_lines(b.get("values"), "          ")
        ph = ",".join("?" * len(sids))
        refs = self.q(f"SELECT DISTINCT r.segment_id, r.routine_id, r.line, r.expr, r.how FROM dst_refs r "
                      f"WHERE r.section_id IN ({ph}) AND (r.off=? OR (r.off<? AND r.off_to>=?)) ORDER BY r.segment_id, r.line",
                      [*sids, offset, offset, offset])
        if refs:
            out.append(f"Code reading it ({len(refs)} sites, inferred):")
            for r in refs[:limit]:
                seg = self.seg(r["segment_id"])
                rt = self.routine(r["routine_id"]).name if r["routine_id"] else seg.name
                out.append(f"  {rt}  {seg.file}:{seg.patch or '-'}/{seg.name}:{r['line']}  {r['expr']}  [{r['how']}]")
            if len(refs) > limit:
                out.append(f"  … {len(refs) - limit} more")
        else:
            out.append("No code found reading it with the recognised access idioms (try grep).")
        return "\n".join(out)

    def dst_search(self, query: str, format: str | None = None, limit: int = 25) -> str:
        if not self._has_dst():
            return self._NO_DST
        fq = self._fts_query(query)
        if not fq:
            return "Empty query."
        if not any(op in query for op in ('"', " AND ", " OR ", " NOT ")):
            fq = " OR ".join(fq.split())
        sql = ("SELECT key, snippet(dst_fts, 3, '«', '»', ' … ', 16) snip FROM dst_fts WHERE dst_fts MATCH ?"
               + (" AND key LIKE ?" if format else "") + " ORDER BY rank LIMIT ?")
        try:
            rows = self.q(sql, [fq, *([f"{format.lower()}:%"] if format else []), limit])
        except sqlite3.OperationalError as e:
            return f"Bad query {fq!r}: {e}"
        if not rows:
            return f"No DST description matches {query!r}."
        out = [f"{r['key']}\n    {' '.join(r['snip'].split())[:240]}" for r in rows]
        out.append("Keys are format:SECTION+offset ([group] = offset inside a repeated group); "
                   "dst_section/dst_word give the details.")
        return "\n".join(out)

    def dst_refs(self, name: str, file: str | None = None, limit: int = 200) -> str:
        if not self._has_dst():
            return self._NO_DST
        rts = self.find_routines(name, file)
        segs = []
        if rts:
            if len(rts) > 1:
                rt, msg = self._pick_routine(name, file)
                if rt is None:
                    return msg
                rts = [rt]
            refs = self.q("SELECT * FROM dst_refs WHERE routine_id=? ORDER BY line", (rts[0].id,))
            head = f"{rts[0].name} at {rts[0].loc}"
        else:
            segs = self.find_segments(name, "deck", file)
            if not segs:
                return f"No routine or deck {name.upper()}."
            if len(segs) > 1:
                return f"{len(segs)} decks named {name.upper()}; pass file=: " + ", ".join(s.loc for s in segs)
            refs = self.q("SELECT * FROM dst_refs WHERE segment_id=? ORDER BY line", (segs[0].id,))
            head = f"deck {segs[0].loc}"
        if not refs:
            return f"{head}: no DST word accesses recognised (LPHPA/LPHPAN/IPHPIC/IPHPIL/LQ(LDTOP-n) idioms)."
        sec_cache: dict[int, sqlite3.Row] = {}

        def sec(sid):
            if sid not in sec_cache:
                sec_cache[sid] = self.q("SELECT * FROM dst_sections WHERE id=?", (sid,))[0]
            return sec_cache[sid]

        by_site = defaultdict(list)
        for r in refs:
            by_site[(r["line"], r["expr"], r["target"], r["off"], r["off_to"], r["how"])].append(r["section_id"])
        out = [f"{head}: {len(by_site)} DST accesses (inferred from the code; meanings per format)"]
        for (line, expr, target, off, off_to, how), sids in list(by_site.items())[:limit]:
            rng = f"{off:+d}" + (f"..+{off_to}" if off_to else "")
            out.append(f"  L{line}  {expr}  → {target} {rng}  [{how}]")
            meanings = defaultdict(list)
            for sid in sids:
                if sid is None:
                    continue
                s = sec(sid)
                if off < 0:
                    t = [x["text"] for x in self.q("SELECT text FROM dst_links WHERE section_id=? AND off=?", (sid, off))]
                else:
                    ws = self.q("SELECT text, cond, variant, versions FROM dst_words WHERE section_id=? AND "
                                "group_path='' AND off<=? AND coalesce(off_to, off)>=? ORDER BY seq",
                                (sid, off_to or off, off))
                    base = [x["text"] + (f" [{x['cond']}]" if x["cond"] else "") for x in ws]
                    # version labels only where the variants differ
                    same = len(set(base)) == 1
                    t = [b + ("" if same or x["variant"] == "all" else f" (versions {x['variant']})")
                         + (f" (versions {x['versions']})" if x["versions"] else "") for b, x in zip(base, ws)]
                for x in dict.fromkeys(t) or ["(not described at this offset)"]:
                    meanings[x].append(s["format"])
            if not any(sids):
                out.append("      (section not in the DST descriptions)")
            for text, fmts in meanings.items():
                out.append(f"      {','.join(sorted(set(fmts), key=FORMAT_ORDER.get))}: {text[:160]}")
        if len(by_site) > limit:
            out.append(f"  … {len(by_site) - limit} more")
        return "\n".join(out)

    def _dst_summary_line(self, rid: int) -> str:
        """Compact 'DST words accessed' line for describe()."""
        try:
            rows = self.q("SELECT DISTINCT target, off, off_to FROM dst_refs WHERE routine_id=? ORDER BY target, off", (rid,))
        except sqlite3.OperationalError:
            return ""
        if not rows:
            return ""
        by = defaultdict(list)
        for r in rows:
            o = f"{r['off']:+d}" + (f"..+{r['off_to']}" if r["off_to"] else "")
            if o not in by[r["target"]]:
                by[r["target"]].append(o)
        parts = [f"{t} {' '.join(v[:12])}{' …' if len(v) > 12 else ''}" for t, v in by.items()]
        return "DST words accessed (inferred; dst_refs for meanings): " + "; ".join(parts[:10])

    def _dst_doc_hits(self, fq: str, limit: int = 3) -> list[str]:
        try:
            rows = self.q("SELECT key FROM dst_fts WHERE dst_fts MATCH ? ORDER BY rank LIMIT ?", (fq, limit))
        except sqlite3.OperationalError:
            return []
        return [r["key"] for r in rows]
