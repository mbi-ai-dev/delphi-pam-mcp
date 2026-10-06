"""Query layer over the index. All functions return plain text meant for an agent."""

from __future__ import annotations

import bisect
import fnmatch
import json
import re
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .dstquery import DstQueries

RESOLVED = ("unique", "same_file", "same_patch", "linux", "non_stub", "equivalent", "same_layout")


@dataclass
class Seg:
    id: int
    kind: str
    name: str
    file: str
    patch: str | None
    line_start: int
    line_end: int
    key: str
    condition: str | None
    implicit: bool = False

    @property
    def loc(self) -> str:
        return f"{self.file}:{self.patch or '-'}/{self.name}"


@dataclass
class Rt:
    id: int
    name: str
    kind: str
    line: int
    parent_id: int | None
    seg: Seg

    @property
    def loc(self) -> str:
        return f"{self.seg.file}:{self.seg.patch or '-'}/{self.seg.name}:{self.line}"


class NotFound(Exception):
    pass


@dataclass
class FileText:
    """Full text of a source file with what is needed to place a line in its patch/deck."""
    id: int
    name: str
    kind: str
    text: str
    starts: list[int]          # character offset of each line
    lines: list[str]
    segs: list[tuple]          # (line_start, line_end, kind, patch, name), by line_start
    patches: list[tuple]       # (line_start, line_end, name), by line_start
    routines: list[tuple]      # (line, end line or end of its deck, name), by line

    def line_of(self, offset: int) -> int:
        return min(bisect.bisect_right(self.starts, offset), len(self.lines))

    @staticmethod
    def _covering(items: list[tuple], line: int):
        # items do not overlap, so only the closest start can cover the line
        i = bisect.bisect_right(items, (line, float("inf"))) - 1
        return items[i] if i >= 0 and line <= items[i][1] else None

    def place(self, line: int) -> tuple[str, str]:
        """(location 'file:PATCH/DECK' or 'file:PATCH', routine name or '') of a line."""
        seg = self._covering(self.segs, line)
        if seg:
            loc = f"{seg[2]} {self.name}:{seg[3] or '-'}/{seg[4]}"
        else:
            p = self._covering(self.patches, line)
            loc = f"{self.kind} {self.name}" + (f":{p[2]}" if p else "")
        rt = self._covering(self.routines, line) if seg else None
        return loc, (rt[2] if rt else "")


class Index(DstQueries):
    def __init__(self, path: Path | str, store=None):
        self.path = Path(path)
        if not self.path.exists():
            raise FileNotFoundError(f"index not found: {self.path} (set DELPHI_PAM or run delphi-pam-index)")
        self.store = store  # cache.Store: annotations are written there too
        self.con = sqlite3.connect(self.path, check_same_thread=False)
        self.con.row_factory = sqlite3.Row
        self._graph = None
        self._texts: dict[int, FileText] = {}  # file id -> full text, loaded on demand

    # -- helpers ----------------------------------------------------------------------
    def q(self, sql, args=()):
        return self.con.execute(sql, args).fetchall()

    def _seg_from_row(self, r) -> Seg:
        return Seg(r["id"], r["kind"], r["name"], r["file"], r["patch"], r["line_start"],
                   r["line_end"], r["key"], r["condition"], bool(r["implicit"]))

    SEG_SQL = ("SELECT s.id, s.kind, s.name, f.name AS file, p.name AS patch, s.line_start, s.line_end,"
               " s.key, s.condition, s.implicit FROM segments s JOIN files f ON f.id=s.file_id"
               " LEFT JOIN patches p ON p.id=s.patch_id")

    def seg(self, seg_id: int) -> Seg:
        return self._seg_from_row(self.q(self.SEG_SQL + " WHERE s.id=?", (seg_id,))[0])

    def routine(self, rid: int) -> Rt:
        r = self.q("SELECT * FROM routines WHERE id=?", (rid,))[0]
        return Rt(r["id"], r["name"], r["kind"], r["line"], r["parent_id"], self.seg(r["segment_id"]))

    @staticmethod
    def _file_filter(file: str | None) -> tuple[str, list]:
        if not file:
            return "", []
        f = file.strip()
        if "." not in f:
            return " AND (f.name = ? OR f.name LIKE ?)", [f + ".car", f + ".%"]
        return " AND f.name = ?", [f]

    @staticmethod
    def _name_pat(name: str) -> tuple[str, str]:
        n = name.strip().upper()
        if any(c in n for c in "*?["):
            return "GLOB", n
        return "=", n

    def find_segments(self, name: str, kind: str | None = None, file: str | None = None,
                      patch: str | None = None) -> list[Seg]:
        op, pat = self._name_pat(name)
        ff, fa = self._file_filter(file)
        sql = self.SEG_SQL + f" WHERE upper(s.name) {op} ?" + ff
        args = [pat, *fa]
        if kind:
            sql += " AND s.kind=?"
            args.append(kind)
        if patch:
            sql += " AND upper(p.name)=?"
            args.append(patch.upper())
        sql += " ORDER BY f.name, s.line_start"
        return [self._seg_from_row(r) for r in self.q(sql, args)]

    def find_routines(self, name: str, file: str | None = None, include_corrections=False) -> list[Rt]:
        op, pat = self._name_pat(name)
        ff, fa = self._file_filter(file)
        sql = ("SELECT r.id FROM routines r JOIN segments s ON s.id=r.segment_id JOIN files f"
               f" ON f.id=s.file_id WHERE r.name {op} ?" + ff)
        if not include_corrections:
            sql += " AND s.kind='deck'"
        sql += " ORDER BY f.name, r.line"
        return [self.routine(r["id"]) for r in self.q(sql, [pat, *fa])]

    def summary_for_seg(self, seg_id: int, key: str | None = None) -> tuple[str, str]:
        """(one-line summary, provenance) preferring author docs, then LLM, then agent."""
        r = self.q("SELECT summary FROM docs WHERE owner_kind='segment' AND owner_id=?", (seg_id,))
        if r and r[0]["summary"]:
            return r[0]["summary"], "author"
        if key is None:
            key = self.q("SELECT key FROM segments WHERE id=?", (seg_id,))[0]["key"]
        r = self.q("SELECT summary, model FROM summaries WHERE key=? ORDER BY created DESC LIMIT 1", (key,))
        if r and r[0]["summary"]:
            return r[0]["summary"], "llm"
        return "", ""

    def summary_for_routine(self, rt: Rt) -> tuple[str, str]:
        r = self.q("SELECT summary FROM docs WHERE owner_kind='routine' AND owner_id=?", (rt.id,))
        if r and r[0]["summary"]:
            return r[0]["summary"], "author"
        # LLM summaries are per deck
        r = self.q("SELECT summary FROM summaries WHERE key=? ORDER BY created DESC LIMIT 1", (rt.seg.key,))
        if r and r[0]["summary"]:
            return r[0]["summary"], "llm"
        return "", ""

    @staticmethod
    def _fmt_summary(s: tuple[str, str], width=110) -> str:
        text, prov = s
        if not text:
            return ""
        text = " ".join(text.split())
        if len(text) > width:
            text = text[: width - 1].rsplit(" ", 1)[0] + "…"
        return f" — {text}" + (" [LLM]" if prov == "llm" else "")

    def _pick_routine(self, name: str, file: str | None) -> tuple[Rt | None, str]:
        rts = self.find_routines(name, file)
        if not rts:
            return None, f"No routine named {name.upper()}" + (f" in {file}" if file else "") + \
                ". Try find() with a glob, or search()."
        if len(rts) > 1:
            lines = [f"{name.upper()} is defined {len(rts)} times; pass file= to choose:"]
            for r in rts:
                lines.append(f"  {r.loc}{self._fmt_summary(self.summary_for_routine(r))}")
            return None, "\n".join(lines)
        return rts[0], ""

    # -- overview & listing -------------------------------------------------------------
    def overview(self) -> str:
        meta = {r["key"]: r["value"] for r in self.q("SELECT * FROM meta")}
        stats = json.loads(meta.get("stats", "{}"))
        sources = json.loads(meta.get("sources", "{}")) or {meta.get("source_root"): None}
        out = ["DELPHI Patchy source index — " + "; ".join(
                   f"{label} ({path})" if label and label != path else str(path) for path, label in sources.items()),
               f"built {meta.get('built')}; " + ", ".join(f"{k} {v}" for k, v in stats.items() if k != "seconds"),
               "", "Car files (patches/decks/keeps, title):"]
        rows = self.q(
            "SELECT f.name, f.kind, f.title, f.n_lines,"
            " (SELECT count(*) FROM patches p WHERE p.file_id=f.id) np,"
            " (SELECT count(*) FROM segments s WHERE s.file_id=f.id AND s.kind='deck' AND NOT s.implicit) nd,"
            " (SELECT count(*) FROM segments s WHERE s.file_id=f.id AND s.kind='keep') nk,"
            " (SELECT count(*) FROM segments s WHERE s.file_id=f.id AND s.kind='correction') nc"
            " FROM files f ORDER BY f.kind, f.name")
        cra = []
        for r in rows:
            if r["kind"] == "cra":
                cra.append(r["name"])
                continue
            extra = f", {r['nc']} corrections" if r["nc"] else ""
            out.append(f"  {r['name']:<16} {r['np']:>3}p {r['nd']:>4}d {r['nk']:>4}k {r['n_lines']:>6} lines{extra}"
                       + (f"  {r['title'][:60]}" if r["title"] else ""))
        out += ["", "Cradles (full-text only): " + " ".join(cra),
                "", "Start with find(name), describe(name), call_tree(name) or search_docs(topic)."]
        return "\n".join(out)

    def list_patches(self, file: str) -> str:
        ff, fa = self._file_filter(file)
        rows = self.q(
            "SELECT p.id, p.name, p.title, p.line_start, p.line_end, p.condition, f.name file,"
            " (SELECT count(*) FROM segments s WHERE s.patch_id=p.id AND s.kind='deck' AND NOT s.implicit) nd,"
            " (SELECT count(*) FROM segments s WHERE s.patch_id=p.id AND s.kind='keep') nk,"
            " (SELECT count(*) FROM segments s WHERE s.patch_id=p.id AND s.kind='correction') nc"
            " FROM patches p JOIN files f ON f.id=p.file_id WHERE 1" + ff + " ORDER BY f.name, p.line_start", fa)
        if not rows:
            return f"No file matching {file!r}."
        out = []
        for r in rows:
            bits = [f"{r['nd']} decks" if r["nd"] else "", f"{r['nk']} keeps" if r["nk"] else "",
                    f"{r['nc']} corrections" if r["nc"] else "", f"IF={r['condition']}" if r["condition"] else ""]
            out.append(f"{r['file']}:{r['name']:<14} L{r['line_start']}-{r['line_end']}  "
                       + ", ".join(b for b in bits if b) + (f"  {r['title'][:50]}" if r["title"] else ""))
        return "\n".join(out)

    def list_segments(self, kind: str, file: str | None, patch: str | None, limit: int, offset: int) -> str:
        ff, fa = self._file_filter(file)
        sql = self.SEG_SQL + " WHERE s.kind=?" + ff
        args = [kind, *fa]
        if kind == "deck":
            sql += " AND NOT s.implicit"
        if patch:
            sql += " AND upper(p.name)=?"
            args.append(patch.upper())
        total = self.q(f"SELECT count(*) FROM ({sql})", args)[0][0]
        rows = self.q(sql + " ORDER BY f.name, s.line_start LIMIT ? OFFSET ?", [*args, limit, offset])
        out = []
        for r in rows:
            s = self._seg_from_row(r)
            rts = ""
            if kind == "deck":
                names = [x["name"] for x in self.q("SELECT name FROM routines WHERE segment_id=? AND kind!='ENTRY'", (s.id,))]
                if names and names != [s.name]:
                    rts = " (" + ",".join(names) + ")"
            cond = f" [IF={s.condition}]" if s.condition else ""
            out.append(f"{s.loc}{rts} L{s.line_start}-{s.line_end}{cond}{self._fmt_summary(self.summary_for_seg(s.id, s.key), 90)}")
        more = f"\n… {total - offset - len(rows)} more (use offset={offset + len(rows)})" if total > offset + len(rows) else ""
        return (f"{total} {kind}s\n" + "\n".join(out) + more) if out else f"No {kind}s found."

    # -- find ------------------------------------------------------------------------------
    def find(self, name: str, kind: str | None = None, limit: int = 50) -> str:
        op, pat = self._name_pat(name)
        out = []
        if kind in (None, "routine"):
            for r in self.find_routines(name)[:limit]:
                k = r.kind.lower() + (f" (entry of {self.routine(r.parent_id).name})" if r.parent_id else "")
                out.append(f"routine {r.name:<10} {k:<11} {r.loc}{self._fmt_summary(self.summary_for_routine(r))}")
        if kind in (None, "deck", "keep", "patch"):
            kinds = ["deck", "keep"] if kind in (None, "deck", "keep") else []
            if kind in ("deck", "keep"):
                kinds = [kind]
            for k in kinds:
                for s in self.find_segments(name, k)[:limit]:
                    if k == "deck":
                        if s.implicit:
                            continue
                        # skip decks already reported via their routine of the same name
                        if any(line.startswith("routine") and f" {s.loc}:" in line for line in out):
                            continue
                    n_use = ""
                    if k == "keep":
                        n = self.q("SELECT count(*) FROM includes WHERE target_id=?", (s.id,))[0][0]
                        n_use = f" (included {n}x)"
                    out.append(f"{k:<7} {s.name:<10} {s.loc} L{s.line_start}{n_use}"
                               f"{self._fmt_summary(self.summary_for_seg(s.id, s.key))}")
        if kind in (None, "patch"):
            for r in self.q(f"SELECT p.name, f.name file, p.line_start, p.title FROM patches p JOIN files f"
                            f" ON f.id=p.file_id WHERE upper(p.name) {op} ? LIMIT ?", (pat, limit)):
                out.append(f"patch   {r['name']:<10} {r['file']} L{r['line_start']}  {r['title'][:60]}")
        if kind in (None, "common"):
            for r in self.q(f"SELECT block, count(DISTINCT segment_id) n FROM commons WHERE block {op} ?"
                            f" GROUP BY block LIMIT ?", (pat, limit)):
                out.append(f"common  /{r['block']}/ declared in {r['n']} places (use common_users)")
        if kind in (None, "external"):
            for r in self.q(f"SELECT callee, count(*) n FROM calls WHERE resolution='external' AND callee {op} ?"
                            f" GROUP BY callee ORDER BY n DESC LIMIT ?", (pat, limit)):
                e = self.q("SELECT * FROM externals WHERE name=?", (r["callee"],))
                desc = (f" — {e[0]['package']}: {e[0]['purpose']} [{self._external_source(e[0])}]"
                        if e and e[0]["purpose"] else "")
                out.append(f"external {r['callee']:<9} called {r['n']}x, not defined in the sources{desc}")
        if not out:
            return f"Nothing named {name!r}. Names are matched exactly (case-insensitive); use * ? globs or search()."
        return "\n".join(out[: limit * 2])

    # -- source ----------------------------------------------------------------------------
    def _resolve_seg(self, name: str, kind: str, file: str | None, patch: str | None) -> tuple[Seg | None, str]:
        segs = self.find_segments(name, kind, file, patch)
        if not segs and kind == "deck":
            # maybe a routine name inside a differently named deck
            rts = self.find_routines(name, file)
            segs = list({r.seg.id: r.seg for r in rts}.values())
        if not segs:
            return None, f"No {kind} named {name.upper()}" + (f" in {file}" if file else "") + "."
        if len(segs) > 1:
            lines = [f"{len(segs)} {kind}s named {name.upper()}; pass file= (and patch=) to choose:"]
            for s in segs:
                lines.append(f"  {s.loc} L{s.line_start}-{s.line_end}" + (f" [IF={s.condition}]" if s.condition else "")
                             + self._fmt_summary(self.summary_for_seg(s.id, s.key)))
            return None, "\n".join(lines)
        return segs[0], ""

    def _segment_text(self, seg_id: int) -> list[str]:
        return self.q("SELECT text FROM segments WHERE id=?", (seg_id,))[0]["text"].split("\n")

    def _include_target(self, seg_id: int, line: int, name: str):
        r = self.q("SELECT target_id, resolution, n_candidates FROM includes WHERE segment_id=? AND line=? AND keep_name=?",
                   (seg_id, line, name))
        return r[0] if r else None

    def get_source(self, name: str, kind: str = "deck", file: str | None = None, patch: str | None = None,
                   with_includes: bool = False, offset: int = 0, max_lines: int = 400) -> str:
        seg, msg = self._resolve_seg(name, kind, file, patch)
        if seg is None:
            return msg
        lines = self._segment_text(seg.id)
        out = [f"{kind} {seg.loc}  lines {seg.line_start}-{seg.line_end}" + (f"  [IF={seg.condition}]" if seg.condition else "")]
        if kind == "deck":
            nc = self.q("SELECT count(*) FROM corrections WHERE target_segment_id=?", (seg.id,))[0][0]
            nc_maybe = self.q("SELECT count(*) FROM corrections WHERE target_segment_id IS NULL AND n_targets>1"
                              " AND upper(target_deck)=? AND upper(target_patch)=?", (seg.name.upper(), (seg.patch or "").upper()))[0][0]
            if nc or nc_maybe:
                out.append(f"NOTE: {nc + nc_maybe} correction(s) (+REP/+ADD/+DEL) target this deck — see corrections_for().")
        body = []
        for i, text in enumerate(lines):
            no = seg.line_start + i
            body.append(f"{no:>6}| {text.rstrip()}")
            if with_includes and text[:1] == "+" and re.match(r"^\+(CDE|SEQ)\b", text, re.I):
                from .patchy import parse_directive
                d = parse_directive(text, no)
                for n in d.names if d else []:
                    t = self._include_target(seg.id, no, n)
                    if not t or t["target_id"] is None:
                        why = "not in sources" if not t or t["resolution"] == "missing" else f"{t['resolution']}, {t['n_candidates']} definitions"
                        body.append(f"      :   ({n}: {why})")
                        continue
                    ks = self.seg(t["target_id"])
                    body.append(f"      : >>> {n} from {ks.loc} ({t['resolution']})")
                    for kl in self._segment_text(ks.id)[1:]:
                        body.append(f"      : {kl.rstrip()}")
                    body.append(f"      : <<< {n}")
        total = len(body)
        chunk = body[offset: offset + max_lines]
        out.extend(chunk)
        if offset + max_lines < total:
            out.append(f"… {total - offset - max_lines} more lines (offset={offset + max_lines})")
        return "\n".join(out)

    # -- xrefs -----------------------------------------------------------------------------
    def where_included(self, keep: str, limit: int = 100) -> str:
        k = keep.upper()
        rows = self.q(
            "SELECT i.*, s.kind skind, s.name sname, f.name file, p.name patch, r.name rname FROM includes i"
            " JOIN segments s ON s.id=i.segment_id JOIN files f ON f.id=s.file_id LEFT JOIN patches p ON p.id=s.patch_id"
            " LEFT JOIN routines r ON r.id=i.routine_id WHERE upper(i.keep_name)=? ORDER BY f.name, i.line", (k,))
        defs = self.find_segments(k, "keep")
        out = [f"KEEP {k}: {len(defs)} definition(s): " + (", ".join(d.loc for d in defs) or "none in sources")]
        out.append(f"included {len(rows)}x:")
        for r in rows[:limit]:
            who = r["rname"] or f"{r['skind']} {r['sname']}"
            tgt = ""
            if len(defs) > 1:
                tgt = f"  → {self.seg(r['target_id']).file if r['target_id'] else '?'} ({r['resolution']})"
            cond = f" [IF={r['condition']}]" if r["condition"] else ""
            out.append(f"  {r['file']}:{r['patch'] or '-'}/{r['sname']}:{r['line']} {who}{cond}{tgt}")
        if len(rows) > limit:
            out.append(f"… {len(rows) - limit} more")
        return "\n".join(out)

    def common_users(self, block: str, limit: int = 100) -> str:
        b = block.strip("/ ").upper()
        rows = self.q(
            "SELECT c.*, s.kind skind, s.name sname, f.name file, p.name patch FROM commons c JOIN segments s ON"
            " s.id=c.segment_id JOIN files f ON f.id=s.file_id LEFT JOIN patches p ON p.id=s.patch_id"
            " WHERE c.block=? ORDER BY s.kind DESC, f.name", (b,))
        if not rows:
            return f"No COMMON /{b}/ found."
        out = [f"COMMON /{b}/"]
        keeps = [r for r in rows if r["skind"] == "keep"]
        direct = [r for r in rows if r["skind"] != "keep"]
        for r in keeps:
            n = self.q("SELECT count(*) FROM includes WHERE target_id=?", (r["segment_id"],))[0][0]
            out.append(f"  declared in KEEP {r['sname']} ({r['file']}:{r['patch']}) L{r['line']}, included {n}x"
                       f"\n    vars: {r['variables'][:300]}")
        if direct:
            out.append(f"  declared directly in {len(direct)} deck(s):")
            for r in direct[:limit]:
                out.append(f"    {r['file']}:{r['patch'] or '-'}/{r['sname']} L{r['line']}")
        if keeps:
            out.append(f"  (use where_included({keeps[0]['sname']}) for the routines that see it)")
        return "\n".join(out)

    def _callee_rows(self, routine_ids: list[int]):
        ph = ",".join("?" * len(routine_ids))
        return self.q(f"SELECT * FROM calls WHERE routine_id IN ({ph}) ORDER BY line", routine_ids)

    def _routine_label(self, rid: int, with_summary=True) -> str:
        rt = self.routine(rid)
        s = self._fmt_summary(self.summary_for_routine(rt)) if with_summary else ""
        return f"{rt.name}  {rt.loc}{s}"

    @staticmethod
    def _external_source(e) -> str:
        """Short provenance tag of an externals.csv entry: the writeup it was checked against, or 'guessed'."""
        if e["confidence"] == "verified":
            return re.sub(r"\s*\(checked [^)]*\)$", "", e["provenance"] or "") or "verified"
        return "guessed"

    def _external_label(self, name: str) -> str:
        e = self.q("SELECT * FROM externals WHERE name=?", (name,))
        if e and e[0]["category"] not in ("", "unknown"):
            e = e[0]
            pkg = e["package"] or e["category"]
            return f"[external {pkg}: {e['purpose']} ({self._external_source(e)})]" if e["purpose"] else f"[external {pkg}]"
        return "[external: not in sources]"

    def callees(self, name: str, file: str | None = None) -> str:
        rt, msg = self._pick_routine(name, file)
        if rt is None:
            return msg
        base = rt.parent_id or rt.id
        rows = self._callee_rows([base])
        if not rows:
            return f"{rt.name} ({rt.loc}) calls nothing."
        out = [f"{rt.name} ({rt.loc}) calls:"]
        seen = {}
        for r in rows:
            k = (r["callee"], r["kind"])
            if k in seen:
                seen[k][1].append(r["line"])
                continue
            seen[k] = (r, [r["line"]])
        for (callee, kind), (r, lines) in seen.items():
            out.append(f"  {self._edge_text(r, lines)}")
        return "\n".join(out)

    def _edge_text(self, r, lines) -> str:
        where = "L" + ",".join(str(x) for x in lines[:5]) + ("…" if len(lines) > 5 else "")
        tags = []
        if r["kind"] == "func":
            tags.append("func")
        elif r["kind"] == "external_arg":
            tags.append("passed as EXTERNAL")
        if r["condition"]:
            tags.append(f"IF={r['condition']}")
        tag = f" [{', '.join(tags)}]" if tags else ""
        if r["target_id"]:
            t = self.routine(r["target_id"])
            how = "" if r["resolution"] == "unique" else f" ({r['resolution']} of {r['n_candidates']})"
            return f"{r['callee']}{tag} {where} → {t.loc}{how}{self._fmt_summary(self.summary_for_routine(t), 80)}"
        if r["resolution"] == "ambiguous":
            return f"{r['callee']}{tag} {where} → [ambiguous: {r['n_candidates']} definitions, see find({r['callee']})]"
        return f"{r['callee']}{tag} {where} {self._external_label(r['callee'])}"

    def callers(self, name: str, file: str | None = None, limit: int = 100) -> str:
        rts = self.find_routines(name, file)
        n = name.upper()
        if not rts:
            rows = self.q("SELECT * FROM calls WHERE callee=? ORDER BY segment_id, line", (n,))
            if not rows:
                return f"No routine {n} and no calls to it."
            head = f"{n} is not defined in the sources {self._external_label(n)}; called {len(rows)}x from:"
        else:
            ids = [r.id for r in rts]
            ph = ",".join("?" * len(ids))
            rows = self.q(f"SELECT * FROM calls WHERE target_id IN ({ph}) OR (callee=? AND target_id IS NULL"
                          f" AND resolution='ambiguous') ORDER BY segment_id, line", [*ids, n])
            head = f"Callers of {n}" + (f" ({rts[0].loc})" if len(rts) == 1 else f" ({len(rts)} definitions)") + ":"
        out = [head]
        seen = set()
        count = 0
        for r in rows:
            key = (r["routine_id"], r["segment_id"])
            if key in seen:
                continue
            seen.add(key)
            count += 1
            if count > limit:
                continue
            if r["routine_id"]:
                who = self._routine_label(r["routine_id"])
            else:
                s = self.seg(r["segment_id"])
                who = f"{s.kind} {s.loc}"
            tags = []
            if r["kind"] != "call":
                tags.append(r["kind"])
            if r["condition"]:
                tags.append(f"IF={r['condition']}")
            if r["target_id"] is None and rts:
                tags.append("ambiguous target")
            elif len(rts) > 1 and r["target_id"]:
                tags.append("→ " + self.routine(r["target_id"]).seg.file)
            out.append(f"  {who} L{r['line']}" + (f" [{', '.join(tags)}]" if tags else ""))
        if count > limit:
            out.append(f"… {count - limit} more callers")
        return "\n".join(out)

    # -- call graph -------------------------------------------------------------------------
    def graph(self):
        """Adjacency over resolved edges: routine id → [(callee id|None, row)] and reverse."""
        if self._graph is None:
            down = defaultdict(list)
            up = defaultdict(list)
            parent = {r["id"]: r["parent_id"] for r in self.q("SELECT id, parent_id FROM routines")}
            for r in self.q("SELECT * FROM calls WHERE routine_id IS NOT NULL ORDER BY line"):
                down[r["routine_id"]].append(r)
                if r["target_id"]:
                    t = parent.get(r["target_id"]) or r["target_id"]
                    up[t].append(r)
            self._graph = (down, up, parent)
        return self._graph

    def _candidates(self, callee: str) -> list[int]:
        return [r["id"] for r in self.q(
            "SELECT r.id FROM routines r JOIN segments s ON s.id=r.segment_id WHERE r.name=? AND s.kind='deck'",
            (callee,))]

    def _context_choice(self, callee: str, root_file: str) -> int | None:
        """Definition of callee in the file the traversal started from, if exactly one.

        Link semantics: a program's own routines replace library defaults, so when PSMAIN
        (skelana) calls PHDST, which calls the hook USER00, skelana's USER00 is the one
        that runs — not PHDST's dummy default."""
        c = [rid for rid in self._candidates(callee) if self.routine(rid).seg.file == root_file]
        return c[0] if len(c) == 1 else None

    def _traverse_target(self, r, root_file: str) -> tuple[int | None, str]:
        """(target routine id, note) for a call edge during a traversal from root_file."""
        tid = r["target_id"]
        if r["resolution"] in ("external",):
            return None, ""
        ctx = self._context_choice(r["callee"], root_file)
        if ctx and ctx != tid:
            if tid:
                return ctx, f"override: {root_file} version replaces default in {self.routine(tid).seg.file}"
            return ctx, f"ambiguous ({r['n_candidates']} defs); chose the one in {root_file}"
        return tid, ""

    def call_tree(self, name: str, file: str | None = None, direction: str = "down", depth: int = 3,
                  include_external: bool = True, max_nodes: int = 200) -> str:
        rt, msg = self._pick_routine(name, file)
        if rt is None:
            return msg
        down, up, parent = self.graph()
        root = rt.parent_id or rt.id
        out = [f"{'Callees' if direction == 'down' else 'Callers'} of {self._routine_label(rt.id)}"]
        expanded: set[int] = set()
        nodes = 0
        truncated = False

        def emit(prefix: str, text: str):
            nonlocal nodes
            nodes += 1
            out.append(prefix + text)

        def walk(rid: int, prefix: str, level: int, path: set[int]):
            nonlocal truncated
            edges = down.get(rid, []) if direction == "down" else up.get(rid, [])
            # one line per distinct target
            items = {}
            for r in edges:
                if direction == "down":
                    k = (r["callee"], r["kind"])
                else:
                    k = (r["routine_id"],)
                items.setdefault(k, []).append(r)
            items = list(items.items())
            if direction == "down" and not include_external:
                items = [x for x in items if x[1][0]["resolution"] != "external"]
            for i, (k, rows) in enumerate(items):
                if nodes >= max_nodes:
                    truncated = True
                    return
                last = i == len(items) - 1
                branch = "└─ " if last else "├─ "
                child_prefix = prefix + ("   " if last else "│  ")
                r = rows[0]
                lines = [x["line"] for x in rows]
                if direction == "down":
                    tid, note = self._traverse_target(r, rt.seg.file)
                    if note:
                        t = self.routine(tid)
                        text = (f"{r['callee']} L{lines[0]} → {t.loc} [{note}]"
                                f"{self._fmt_summary(self.summary_for_routine(t), 70)}")
                    else:
                        text = self._edge_text(r, lines)
                    nxt = (parent.get(tid) or tid) if tid else None
                else:
                    tags = []
                    if r["kind"] != "call":
                        tags.append(r["kind"])
                    if r["condition"]:
                        tags.append(f"IF={r['condition']}")
                    text = self._routine_label(r["routine_id"]) + f" L{lines[0]}" + (f" [{', '.join(tags)}]" if tags else "")
                    nxt = parent.get(r["routine_id"]) or r["routine_id"]
                if nxt is None:
                    emit(prefix + branch, text)
                    continue
                if nxt in path:
                    emit(prefix + branch, text + "  [cycle]")
                    continue
                has_children = bool(down.get(nxt) if direction == "down" else up.get(nxt))
                if nxt in expanded and has_children:
                    emit(prefix + branch, text + "  [see above]")
                    continue
                if level >= depth and has_children:
                    emit(prefix + branch, text + "  [depth limit]")
                    continue
                emit(prefix + branch, text)
                expanded.add(nxt)
                walk(nxt, child_prefix, level + 1, path | {nxt})

        expanded.add(root)
        walk(root, "", 1, {root})
        if nodes == 0:
            out.append("  (none)" if direction == "down" else "  (no callers in the sources — entry point, hook or unused)")
        if truncated:
            out.append(f"… truncated at {max_nodes} nodes; lower depth or start deeper in the tree")
        return "\n".join(out)

    def call_path(self, source: str, target: str, source_file: str | None = None,
                  target_file: str | None = None, max_depth: int = 8, max_paths: int = 3) -> str:
        a, msg = self._pick_routine(source, source_file)
        if a is None:
            return msg
        targets = self.find_routines(target, target_file)
        tset = {t.parent_id or t.id for t in targets}
        tname = target.upper()
        down, up, parent = self.graph()
        start = a.parent_id or a.id

        def bfs(mode: str):
            """mode 'context': ambiguous calls follow the definition in the start routine's
            file; mode 'all': ambiguous calls follow every definition."""
            prev: dict[int, list] = {start: []}
            dist = {start: 0}
            frontier = [start]
            found = []
            for d in range(max_depth):
                nxt = []
                for rid in frontier:
                    for r in down.get(rid, []):
                        tid, note = self._traverse_target(r, a.seg.file)
                        tids = [tid] if tid else []
                        via = "?ctx" if note else ""
                        if not tids and r["resolution"] == "ambiguous":
                            if mode == "all":
                                tids = self._candidates(r["callee"])
                                via = "?any"
                        if not tids:
                            if r["callee"] == tname:
                                found.append((rid, r, ""))
                            continue
                        for tid in tids:
                            t = parent.get(tid) or tid
                            if t in tset:
                                found.append((rid, r, via))
                            if t not in dist:
                                dist[t] = d + 1
                                prev[t] = [(rid, r, via)]
                                nxt.append(t)
                            elif dist[t] == d + 1:
                                prev[t].append((rid, r, via))
                if found:
                    break
                frontier = nxt
            return found, prev

        found, prev = bfs("context")
        mode_note = ""
        if not found:
            found, prev = bfs("all")
            mode_note = ("\nNOTE: path goes through ambiguous calls (marked ?); each such step was followed to "
                         "every definition of that name, so check that the chosen definition is the one linked.")
        if not found:
            return f"No call path from {a.name} to {tname} within {max_depth} levels."

        def paths_to(rid, limit):
            if rid == start:
                return [[]]
            res = []
            for p, r, via in prev.get(rid, []):
                for tail in paths_to(p, limit):
                    res.append(tail + [(p, r, via)])
                    if len(res) >= limit:
                        return res
            return res

        out = []
        shown = 0
        for rid, r, via in found:
            for p in paths_to(rid, max_paths):
                chain = p + [(rid, r, via)]
                shown += 1
                parts = [a.name]
                for caller, row, v in chain:
                    mark = "?" if v else ""
                    parts.append(f"{row['callee']}{mark}(L{row['line']})")
                out.append(f"{shown}. " + " → ".join(parts))
                if shown >= max_paths:
                    break
            if shown >= max_paths:
                break
        head = f"Shortest call path(s) {a.name} ({a.seg.file}) → {tname}:"
        if any("?" in o for o in out) and not mode_note:
            mode_note = (f"\n? = hook/ambiguous call followed to the definition in {a.seg.file} "
                         "(a program's own routines replace library defaults at link time).")
        return "\n".join([head, *out]) + mode_note + "\nUse call_tree or describe on any step for details."

    # -- meaning -----------------------------------------------------------------------------
    def describe(self, name: str, file: str | None = None, kind: str | None = None) -> str:
        n = name.upper()
        rts = self.find_routines(n, file) if kind in (None, "routine", "deck") else []
        keeps = self.find_segments(n, "keep", file) if kind in (None, "keep") else []
        if kind == "deck" and not rts:
            segs = self.find_segments(n, "deck", file)
        else:
            segs = []
        if not (rts or keeps or segs):
            ext = self.q("SELECT count(*) FROM calls WHERE callee=? AND resolution='external'", (n,))[0][0]
            if ext:
                return self.external_info(n)
            if self.q("SELECT 1 FROM commons WHERE block=? LIMIT 1", (n,)):
                return self.common_users(n)
            return f"Nothing named {n}" + (f" in {file}" if file else "") + ". Try find() or search_docs()."
        items = []
        if len(rts) + len(keeps) + len(segs) > 1:
            items.append(f"{n}: {len(rts) + len(keeps) + len(segs)} definitions" +
                         ("" if file else " (pass file= to narrow)") + "\n")
        for rt in rts[:6]:
            items.append(self._describe_routine(rt))
        for k in keeps[:6]:
            items.append(self._describe_keep(k))
        for s in segs[:6]:
            items.append(self._describe_deck(s))
        return "\n\n".join(items)

    def _doc_block(self, owner_kind, owner_id) -> list[str]:
        r = self.q("SELECT * FROM docs WHERE owner_kind=? AND owner_id=?", (owner_kind, owner_id))
        if not r:
            return []
        d = r[0]
        out = []
        fields = [("purpose", "Purpose"), ("input", "Input"), ("output", "Output"), ("args", "Arguments"),
                  ("called_by", "Called by (doc)"), ("calls", "Calls (doc)"), ("author", "Author"),
                  ("date", "Date"), ("modified", "Modified"), ("remark", "Remark")]
        got = [(lbl, d[k]) for k, lbl in fields if d[k]]
        if got or d["summary"]:
            out.append("Author comments:")
            if d["summary"] and not d["purpose"]:
                out.append(f"  {d['summary']}")
            for lbl, v in got:
                out.append(f"  {lbl}: {v[:400]}")
        if d["outline"]:
            ol = json.loads(d["outline"])
            out.append("Outline (section comments): " + " | ".join(f"L{no} {t}" for no, t in ol[:15]))
        if d["cmz"]:
            out.append(f"History: {d['cmz']}")
        return out

    def _llm_block(self, key: str, sha: str | None) -> list[str]:
        out = []
        for r in self.q("SELECT * FROM summaries WHERE key=? ORDER BY created DESC", (key,)):
            stale = " (stale: source changed since)" if sha and r["source_sha1"] != sha else ""
            out.append(f"LLM summary ({r['model']}, {r['prompt_version']}){stale}: {r['summary']}")
            if r["details"]:
                out.append(f"  {r['details']}")
            break
        for r in self.q("SELECT * FROM annotations WHERE key=? ORDER BY created", (key,)):
            out.append(f"Agent note ({r['author'] or 'agent'}, {r['created'][:10]}): {r['text']}")
        return out

    def _describe_routine(self, rt: Rt) -> str:
        row = self.q("SELECT * FROM routines WHERE id=?", (rt.id,))[0]
        sig = f"{row['type'] + ' ' if row['type'] else ''}{row['kind']} {rt.name}({row['args'] or ''})"
        out = [f"{sig}", f"  at {rt.loc}  (deck lines {rt.seg.line_start}-{rt.seg.line_end})"]
        if rt.parent_id:
            out.append(f"  ENTRY point of {self.routine(rt.parent_id).name}")
        base = rt.parent_id or rt.id
        out += self._doc_block("routine", base)
        sha = self.q("SELECT sha1 FROM segments WHERE id=?", (rt.seg.id,))[0]["sha1"]
        out += self._llm_block(rt.seg.key, sha)
        # structure
        calls = self._callee_rows([base])
        names = []
        for r in calls:
            if r["callee"] not in names:
                names.append(r["callee"])
        n_ext = len({r["callee"] for r in calls if r["resolution"] == "external"})
        out.append(f"Calls {len(names)}: " + ", ".join(names[:40]) + (" …" if len(names) > 40 else "")
                   + (f"  ({n_ext} external)" if n_ext else ""))
        down, up, parent = self.graph()
        caller_ids = {r["routine_id"] for r in up.get(base, [])}
        by_name: dict[str, int] = {}
        for cid in caller_ids:
            nm = self.routine(cid).name
            by_name[nm] = by_name.get(nm, 0) + 1
        callers = [f"{nm} ({k} defs)" if k > 1 else nm for nm, k in sorted(by_name.items())]
        amb = self.q("SELECT count(*) FROM calls WHERE callee=? AND target_id IS NULL AND resolution='ambiguous'", (rt.name,))[0][0]
        out.append(f"Called by {len(callers)}: " + (", ".join(callers[:30]) + (" …" if len(callers) > 30 else "") if callers else "—")
                   + (f"  (+{amb} ambiguous call sites)" if amb else ""))
        incs = self.q("SELECT DISTINCT keep_name FROM includes WHERE routine_id=? OR (segment_id=? AND routine_id IS NULL)",
                      (base, rt.seg.id))
        if incs:
            out.append("Includes: " + ", ".join(r["keep_name"] for r in incs))
        commons = self._commons_seen(base, rt.seg.id)
        if commons:
            out.append("COMMON blocks: " + ", ".join(f"/{c}/" for c in commons))
        nc = self.q("SELECT count(*) FROM corrections WHERE target_segment_id=?", (rt.seg.id,))[0][0]
        if nc:
            out.append(f"Corrections: {nc} +REP/+ADD target this deck (corrections_for)")
        dst = self._dst_summary_line(base)
        if dst:
            out.append(dst)
        return "\n".join(out)

    def _commons_seen(self, rid: int, seg_id: int) -> list[str]:
        """COMMON blocks declared directly or via included keeps (one level of keep nesting)."""
        blocks = [r["block"] for r in self.q("SELECT DISTINCT block FROM commons WHERE routine_id=?", (rid,))]
        tids = [r["target_id"] for r in self.q(
            "SELECT DISTINCT target_id FROM includes WHERE (routine_id=? OR (segment_id=? AND routine_id IS NULL))"
            " AND target_id IS NOT NULL", (rid, seg_id))]
        seen = set(tids)
        while tids:
            ph = ",".join("?" * len(tids))
            for r in self.q(f"SELECT DISTINCT block FROM commons WHERE segment_id IN ({ph})", tids):
                if r["block"] not in blocks:
                    blocks.append(r["block"])
            nxt = [r["target_id"] for r in self.q(
                f"SELECT DISTINCT target_id FROM includes WHERE segment_id IN ({ph}) AND target_id IS NOT NULL", tids)]
            tids = [t for t in nxt if t not in seen]
            seen.update(tids)
        return blocks

    def _describe_keep(self, k: Seg) -> str:
        r = self.q("SELECT sha1 FROM segments WHERE id=?", (k.id,))[0]
        n = self.q("SELECT count(*) FROM includes WHERE target_id=?", (k.id,))[0][0]
        out = [f"KEEP {k.name}", f"  at {k.loc} L{k.line_start}-{k.line_end}; included {n}x (resolved to this copy)"]
        out += self._doc_block("segment", k.id)
        out += self._llm_block(k.key, r["sha1"])
        for c in self.q("SELECT block, variables FROM commons WHERE segment_id=?", (k.id,)):
            out.append(f"COMMON /{c['block']}/ {c['variables'][:300]}")
        sub = self.q("SELECT DISTINCT keep_name FROM includes WHERE segment_id=?", (k.id,))
        if sub:
            out.append("Includes: " + ", ".join(x["keep_name"] for x in sub))
        return "\n".join(out)

    def _describe_deck(self, s: Seg) -> str:
        sha = self.q("SELECT sha1 FROM segments WHERE id=?", (s.id,))[0]["sha1"]
        out = [f"DECK {s.loc} L{s.line_start}-{s.line_end} (no routine statement)"]
        out += self._doc_block("segment", s.id)
        out += self._llm_block(s.key, sha)
        return "\n".join(out)

    def external_info(self, name: str) -> str:
        n = name.upper()
        rows = self.q("SELECT c.*, r.name rname FROM calls c LEFT JOIN routines r ON r.id=c.routine_id"
                      " WHERE c.callee=? AND c.resolution='external'", (n,))
        e = self.q("SELECT * FROM externals WHERE name=?", (n,))
        out = [f"{n}: not defined in the indexed sources; referenced {len(rows)}x"]
        if e:
            e = e[0]
            out.append(f"  category: {e['category']}" + (f", package: {e['package']}" if e["package"] else ""))
            if e["purpose"]:
                out.append(f"  purpose: {e['purpose']}")
            if e["signature"]:
                out.append(f"  signature: {e['signature']}")
            out.append(f"  source of this description: {e['provenance'] or '?'} (confidence {e['confidence'] or '?'})")
        else:
            out.append("  no description available (likely CERNLIB, system library, or DELPHI code outside this tree)")
        callers = sorted({r["rname"] for r in rows if r["rname"]})
        out.append(f"  called from {len(callers)} routines: " + ", ".join(callers[:40]) + (" …" if len(callers) > 40 else ""))
        return "\n".join(out)

    def corrections_for(self, deck: str, patch: str | None = None, file: str | None = None) -> str:
        d = deck.upper()
        rows = self.q(
            "SELECT c.*, s.text, s.line_start, f.name file, p.name patch FROM corrections c JOIN segments s ON"
            " s.id=c.segment_id JOIN files f ON f.id=s.file_id LEFT JOIN patches p ON p.id=s.patch_id"
            " WHERE upper(c.target_deck)=?" + (" AND upper(c.target_patch)=?" if patch else "")
            + " ORDER BY c.target_patch, c.line1", (d, patch.upper()) if patch else (d,))
        if not rows:
            return f"No corrections target deck {d}."
        out = [f"{len(rows)} correction(s) targeting deck {d} (Patchy line n = n-th line after the +DECK line):"]
        for r in rows:
            tgt = ""
            if r["target_segment_id"]:
                ts = self.seg(r["target_segment_id"])
                a = ts.line_start + (r["line1"] or 0)
                b = ts.line_start + (r["line2"] or r["line1"] or 0)
                tgt = f" → {ts.file} lines {a}" + (f"-{b}" if b != a else "")
            elif r["n_targets"] == 0:
                tgt = " → target deck not in the indexed sources"
            else:
                tgt = f" → {r['n_targets']} decks match {r['target_patch']}/{d}"
            rng = f"{r['line1']}" + (f"-{r['line2']}" if r["line2"] else "")
            out.append(f"\n+{r['op']},{r['target_patch']},{d},{rng}  from {r['file']}:{r['patch']} L{r['line_start']}{tgt}"
                       + (f"\n  comment: {r['comment']}" if r["comment"] else ""))
            body = r["text"].split("\n")[1:]
            for i, t in enumerate(body[:30]):
                out.append(f"  {r['line_start'] + 1 + i:>6}| {t.rstrip()}")
            if len(body) > 30:
                out.append(f"  … {len(body) - 30} more lines")
        return "\n".join(out)

    # -- search ----------------------------------------------------------------------------
    @staticmethod
    def _fts_query(q: str) -> str:
        q = q.strip()
        if any(op in q for op in ('"', " AND ", " OR ", " NOT ", "*", "NEAR(")):
            return q
        toks = re.findall(r"[A-Za-z0-9_$]+", q)
        return " ".join(f'"{t}"' for t in toks)

    def search(self, query: str, file: str | None = None, kind: str | None = None, limit: int = 30) -> str:
        fq = self._fts_query(query)
        if not fq:
            return "Empty query."
        ff, fa = self._file_filter(file)
        sql = ("SELECT s.id, s.kind, s.name, s.line_start, s.text, f.name file, p.name patch, s.key, s.condition,"
               " s.line_end FROM code_fts JOIN segments s ON s.id=code_fts.rowid JOIN files f ON f.id=s.file_id"
               " LEFT JOIN patches p ON p.id=s.patch_id WHERE code_fts MATCH ?" + ff)
        args = [fq, *fa]
        if kind:
            sql += " AND s.kind=?"
            args.append(kind)
        sql += " ORDER BY rank LIMIT ?"
        try:
            rows = self.q(sql, [*args, limit])
        except sqlite3.OperationalError as e:
            return f"Bad search query {fq!r}: {e}"
        toks = [t.strip('"*').upper() for t in re.findall(r'"[^"]+"|[A-Za-z0-9_$*]+', fq)
                if t.upper() not in ("AND", "OR", "NOT")]
        out = []
        for r in rows:
            hits = []
            for i, line in enumerate(r["text"].split("\n")):
                u = line.upper()
                if any(t and t in u for t in toks):
                    hits.append(f"    {r['line_start'] + i:>6}| {line.strip()[:110]}")
                if len(hits) >= 4:
                    break
            out.append(f"{r['kind']} {r['file']}:{r['patch'] or '-'}/{r['name']} L{r['line_start']}")
            out.extend(hits)
        # cradles
        if not kind and not file:
            try:
                for r in self.q("SELECT f.name, f.text FROM file_fts JOIN files f ON f.id=file_fts.rowid"
                                " WHERE file_fts MATCH ? AND f.kind='cra' ORDER BY rank LIMIT 5", (fq,)):
                    hits = [f"    {i + 1:>6}| {ln.strip()[:110]}" for i, ln in enumerate(r["text"].split("\n"))
                            if any(t and t in ln.upper() for t in toks)][:3]
                    out.append(f"cradle {r['name']}")
                    out.extend(hits)
            except sqlite3.OperationalError:
                pass
        return "\n".join(out) if out else f"No matches for {fq}."

    def search_docs(self, query: str, limit: int = 20) -> str:
        fq = self._fts_query(query)
        if not fq:
            return "Empty query."
        # for docs, OR the words: concepts are rarely phrased identically
        if not any(op in query for op in ('"', " AND ", " OR ", " NOT ")):
            fq = " OR ".join(fq.split())
        try:
            rows = self.q("SELECT key, source, snippet(docs_fts, 2, '«', '»', ' … ', 18) snip FROM docs_fts"
                          " WHERE docs_fts MATCH ? ORDER BY rank LIMIT ?", (fq, limit))
        except sqlite3.OperationalError as e:
            return f"Bad query {fq!r}: {e}"
        dst = self._dst_doc_hits(fq)
        dst_hint = ("DST content descriptions also match: " + ", ".join(dst) + " (dst_search for more)") if dst else ""
        if not rows:
            return f"No documentation matches {query!r}. Try search() over the code." + ("\n" + dst_hint if dst else "")
        out = []
        for r in rows:
            key = r["key"]
            file, patch, kind, rest = key.split(":", 3)
            src = {"author": "author comments", "agent": "agent note"}.get(r["source"], r["source"])
            out.append(f"{kind} {file}:{patch}/{rest}  [{src}]\n    {' '.join(r['snip'].split())[:240]}")
        if dst_hint:
            out.append(dst_hint)
        return "\n".join(out)

    # -- raw text: grep, patches, file lines -------------------------------------------------
    def _file_text(self, file_id: int) -> FileText:
        ft = self._texts.get(file_id)
        if ft is None:
            f = self.q("SELECT name, kind, text FROM files WHERE id=?", (file_id,))[0]
            text = f["text"] or ""
            lines = text.split("\n")
            if len(lines) > 1 and lines[-1] == "":
                lines.pop()  # final newline
            starts, pos = [], 0
            for line in lines:
                starts.append(pos)
                pos += len(line) + 1
            segs = [(r["line_start"], r["line_end"], r["kind"], r["patch"], r["name"]) for r in self.q(
                "SELECT s.line_start, s.line_end, s.kind, s.name, p.name patch FROM segments s"
                " LEFT JOIN patches p ON p.id=s.patch_id WHERE s.file_id=? ORDER BY s.line_start", (file_id,))]
            patches = [(r["line_start"], r["line_end"], r["name"]) for r in self.q(
                "SELECT line_start, line_end, name FROM patches WHERE file_id=? ORDER BY line_start", (file_id,))]
            routines = [(r["line"], r["end_line"] or r["seg_end"], r["name"]) for r in self.q(
                "SELECT r.line, r.end_line, r.name, s.line_end seg_end FROM routines r JOIN segments s"
                " ON s.id=r.segment_id WHERE s.file_id=? AND r.kind!='ENTRY' ORDER BY r.line", (file_id,))]
            ft = self._texts[file_id] = FileText(file_id, f["name"], f["kind"], text, starts, lines,
                                                 segs, patches, routines)
        return ft

    def _match_files(self, file: str | None) -> list[sqlite3.Row]:
        """Files by name ("skelana", "skelana.car") or glob ("*.cra", "ux*"), case-insensitive."""
        rows = self.q("SELECT id, name, kind, n_lines FROM files ORDER BY kind, name")
        if not file:
            return rows
        f = file.strip().lower()
        if any(c in f for c in "*?["):
            return [r for r in rows if fnmatch.fnmatchcase(r["name"].lower(), f)]
        if "." in f:
            return [r for r in rows if r["name"].lower() == f]
        return [r for r in rows if r["name"].lower().rsplit(".", 1)[0] == f]

    def _one_file(self, file: str) -> tuple[sqlite3.Row | None, str]:
        rows = self._match_files(file)
        if not rows:
            return None, f"No file matching {file!r}; overview() lists them."
        if len(rows) > 1:
            return None, f"{file!r} matches {', '.join(r['name'] for r in rows)}; give the full name."
        return rows[0], ""

    def grep(self, pattern: str, file: str | None = None, regex: bool = True, ignore_case: bool = True,
             code_only: bool = False, context: int = 0, limit: int = 100) -> str:
        try:
            rx = re.compile(pattern if regex else re.escape(pattern), re.M | (re.I if ignore_case else 0))
        except re.error as e:
            return f"Bad regular expression {pattern!r}: {e}"
        files = self._match_files(file)
        if not files:
            return f"No file matching {file!r}; overview() lists them."
        context = max(0, min(context, 10))
        out, counts, shown, total = [], {}, 0, 0
        for f in files:
            ft = self._file_text(f["id"])
            hits, last = [], 0
            for m in rx.finditer(ft.text):
                line = ft.line_of(m.start())
                if line == last:
                    continue
                last = line
                if code_only and ft.lines[line - 1][:1] in "Cc*!":
                    continue
                hits.append(line)
            if not hits:
                continue
            counts[ft.name] = len(hits)
            total += len(hits)
            for line in hits:
                if shown >= limit:
                    break
                shown += 1
                out.append((ft, line))
        if not out:
            return f"No lines match {pattern!r}" + (f" in {file}" if file else "") + "."
        text, head, printed = [], None, set()
        shown_hits = {(ft.id, line) for ft, line in out}
        for ft, line in out:
            loc, rt = ft.place(line)
            h = loc + (f" ({rt})" if rt else "")
            if h != head:
                text.append(h)
                head = h
            for n in range(max(1, line - context), min(len(ft.lines), line + context) + 1):
                if (ft.id, n) in printed:
                    continue
                printed.add((ft.id, n))
                mark = "|" if (ft.id, n) in shown_hits else "-"
                text.append(f"  {n:>6}{mark} {ft.lines[n - 1].rstrip()[:160]}")
        summary = f"{total} matching lines in {len(counts)} files"
        if total > shown:
            per_file = ", ".join(f"{n} {c}" for n, c in sorted(counts.items(), key=lambda x: -x[1])[:15])
            summary += f"; showing the first {shown} (raise limit= or narrow with file=). Per file: {per_file}"
        return summary + "\n" + "\n".join(text)

    def get_patch(self, patch: str, file: str | None = None, offset: int = 0, max_lines: int = 400) -> str:
        op, pat = self._name_pat(patch)
        ff, fa = self._file_filter(file)
        rows = self.q("SELECT p.*, f.name file FROM patches p JOIN files f ON f.id=p.file_id"
                      f" WHERE upper(p.name) {op} ?" + ff + " ORDER BY f.name, p.line_start", [pat, *fa])
        if not rows:
            return f"No patch named {patch.upper()}" + (f" in {file}" if file else "") + ". Try list_patches(file)."
        if len(rows) > 1:
            return (f"{len(rows)} patches named {patch.upper()}; pass file= to choose:\n"
                    + "\n".join(f"  {r['file']}:{r['name']} L{r['line_start']}-{r['line_end']}" for r in rows))
        p = rows[0]
        ft = self._file_text(p["file_id"])
        out = [f"patch {p['file']}:{p['name']}  lines {p['line_start']}-{p['line_end']}"
               + (f"  [IF={p['condition']}]" if p["condition"] else "") + (f"  {p['title']}" if p["title"] else "")]
        if offset == 0:
            segs = self.q("SELECT kind, name, line_start FROM segments WHERE patch_id=? AND NOT implicit"
                          " ORDER BY line_start", (p["id"],))
            for kind in ("deck", "keep", "correction"):
                items = [f"{s['name']}@{s['line_start']}" for s in segs if s["kind"] == kind]
                if items:
                    out.append(f"{len(items)} {kind}s: " + " ".join(items))
        body, rest = self._numbered(ft, p["line_start"] + max(0, offset), p["line_end"], max_lines)
        if rest:
            body.append(f"… {rest} more lines (offset={offset + max_lines})")
        return "\n".join(out + body)

    def read_file(self, file: str, start: int = 1, end: int | None = None, max_lines: int = 400) -> str:
        f, msg = self._one_file(file)
        if f is None:
            return msg
        ft = self._file_text(f["id"])
        n = len(ft.lines)
        start = max(1, start)
        end = min(n, end or n)
        if start > n:
            return f"{ft.name} has only {n} lines."
        loc, rt = ft.place(start)
        body, rest = self._numbered(ft, start, end, max_lines)
        head = (f"{ft.name} lines {start}-{end - rest} of {n}; line {start} is in {loc}"
                + (f" ({rt})" if rt else ""))
        if rest:
            body.append(f"… {rest} more lines (start={end - rest + 1})")
        return "\n".join([head] + body)

    @staticmethod
    def _numbered(ft: FileText, first: int, last: int, max_lines: int) -> tuple[list[str], int]:
        """Numbered file lines first..last (1-based, inclusive), at most max_lines; and how many were cut."""
        b = min(last, first + max(1, max_lines) - 1)
        return [f"{no:>6}| {ft.lines[no - 1].rstrip()}" for no in range(first, b + 1)], max(0, last - b)

    # -- annotations ------------------------------------------------------------------------
    def annotate(self, name: str, text: str, file: str | None = None, kind: str = "deck", author: str = "agent") -> str:
        segs = self.find_segments(name, kind, file)
        if not segs and kind == "deck":
            segs = list({r.seg.id: r.seg for r in self.find_routines(name, file)}.values())
        if not segs:
            return f"No {kind} {name.upper()} found."
        if len(segs) > 1:
            return f"{len(segs)} {kind}s match {name.upper()}; pass file=: " + ", ".join(s.loc for s in segs)
        s = segs[0]
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        if self.store is not None:
            self.store.add_annotation(key=s.key, text=text, author=author, created=now)
        self.con.execute("INSERT INTO annotations(key, text, author, created) VALUES(?,?,?,?)", (s.key, text, author, now))
        self.con.execute("INSERT INTO docs_fts(key, source, text) VALUES(?,?,?)", (s.key, "agent", text))
        self.con.commit()
        return f"Note stored for {s.loc}."
