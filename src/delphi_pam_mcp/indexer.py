"""Build the SQLite index of a DELPHI Patchy source tree.

Usage: delphi-pam-index [--src $DELPHI_PAM] [--db PATH] [--force]

The index is rebuilt from scratch into a temporary file, only if the sources or the
indexer changed (see cache.py); the server does the same on startup. LLM summaries and
agent annotations are loaded from the JSONL state files (they are keyed by a stable text
key, not by row id).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sqlite3
import sys
import time
from collections import defaultdict
from importlib import resources
from pathlib import Path

from . import docs as docs_mod
from . import dstdoc, dstrefs
from .fortran import scan, statements
from .patchy import CarFile, Segment, parse_file

SCHEMA_VERSION = "2"

SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE files(
  id INTEGER PRIMARY KEY, name TEXT, kind TEXT, path TEXT, sha1 TEXT, n_lines INT,
  title TEXT, text TEXT);
CREATE TABLE patches(
  id INTEGER PRIMARY KEY, file_id INT, name TEXT, title TEXT, line_start INT,
  line_end INT, condition TEXT);
-- decks, keeps and correction blocks
CREATE TABLE segments(
  id INTEGER PRIMARY KEY, file_id INT, patch_id INT, kind TEXT, name TEXT,
  line_start INT, line_end INT, implicit INT, condition TEXT, key TEXT UNIQUE,
  sha1 TEXT, text TEXT);
CREATE TABLE routines(
  id INTEGER PRIMARY KEY, segment_id INT, name TEXT, kind TEXT, type TEXT, args TEXT,
  line INT, end_line INT, parent_id INT);
CREATE TABLE includes(
  id INTEGER PRIMARY KEY, segment_id INT, routine_id INT, keep_name TEXT,
  directive TEXT, line INT, condition TEXT, target_id INT, resolution TEXT,
  n_candidates INT);
CREATE TABLE calls(
  id INTEGER PRIMARY KEY, segment_id INT, routine_id INT, callee TEXT, kind TEXT,
  line INT, condition TEXT, target_id INT, resolution TEXT, n_candidates INT);
CREATE TABLE commons(
  id INTEGER PRIMARY KEY, segment_id INT, routine_id INT, block TEXT, variables TEXT,
  line INT);
CREATE TABLE conditions(segment_id INT, expr TEXT, line_start INT, line_end INT);
CREATE TABLE corrections(
  id INTEGER PRIMARY KEY, segment_id INT, op TEXT, target_patch TEXT, target_deck TEXT,
  line1 INT, line2 INT, comment TEXT, target_segment_id INT, n_targets INT);
CREATE TABLE docs(
  owner_kind TEXT, owner_id INT, header TEXT, purpose TEXT, author TEXT, date TEXT,
  modified TEXT, called_by TEXT, calls TEXT, input TEXT, output TEXT, args TEXT,
  remark TEXT, summary TEXT, outline TEXT, cmz TEXT, PRIMARY KEY(owner_kind, owner_id));
CREATE TABLE externals(
  name TEXT PRIMARY KEY, category TEXT, package TEXT, purpose TEXT, signature TEXT,
  confidence TEXT, provenance TEXT);
CREATE TABLE IF NOT EXISTS summaries(
  key TEXT, model TEXT, prompt_version TEXT, source_sha1 TEXT, summary TEXT,
  details TEXT, created TEXT, PRIMARY KEY(key, model, prompt_version));
CREATE TABLE IF NOT EXISTS annotations(
  id INTEGER PRIMARY KEY, key TEXT, text TEXT, author TEXT, created TEXT);
CREATE VIRTUAL TABLE code_fts USING fts5(
  text, content='segments', content_rowid='id', tokenize="unicode61 tokenchars '_$'");
CREATE VIRTUAL TABLE file_fts USING fts5(
  text, content='files', content_rowid='id', tokenize="unicode61 tokenchars '_$'");
-- concept search over author docs, LLM summaries and agent notes
CREATE VIRTUAL TABLE docs_fts USING fts5(
  key UNINDEXED, source UNINDEXED, text, tokenize='porter unicode61');
""" + dstdoc.SCHEMA

INDEXES = """
CREATE INDEX seg_name ON segments(name);
CREATE INDEX seg_file ON segments(file_id);
CREATE INDEX rt_name ON routines(name);
CREATE INDEX rt_seg ON routines(segment_id);
CREATE INDEX inc_seg ON includes(segment_id);
CREATE INDEX inc_name ON includes(keep_name);
CREATE INDEX inc_target ON includes(target_id);
CREATE INDEX call_rt ON calls(routine_id);
CREATE INDEX call_seg ON calls(segment_id);
CREATE INDEX call_callee ON calls(callee);
CREATE INDEX call_target ON calls(target_id);
CREATE INDEX com_block ON commons(block);
CREATE INDEX com_seg ON commons(segment_id);
CREATE INDEX corr_target ON corrections(target_deck);
CREATE INDEX corr_tseg ON corrections(target_segment_id);
""" + dstdoc.INDEXES


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("latin-1", "replace")).hexdigest()


def _source_files(src: Path) -> list[Path]:
    out = []
    for p in sorted(src.iterdir()):
        if p.is_file() and p.suffix.lower() in (".car", ".cra", ".f"):
            out.append(p)
    return out


def load_externals_csv(path: Path | None = None) -> list[dict]:
    if path is None:
        try:
            text = resources.files("delphi_pam_mcp").joinpath("data/externals.csv").read_text()
        except (FileNotFoundError, ModuleNotFoundError):
            return []
    else:
        text = Path(path).read_text()
    rows = []
    for r in csv.DictReader(line for line in text.splitlines() if not line.startswith("#")):
        if r.get("name"):
            rows.append({k: (v or "").strip() for k, v in r.items()})
    return rows


class Builder:
    def __init__(self, con: sqlite3.Connection, verbose=True):
        self.con = con
        self.verbose = verbose
        self.seg_rows: dict[int, tuple] = {}  # segment id -> (file_id, patch, kind, name)
        self.routine_defs: dict[str, list[int]] = defaultdict(list)  # name -> routine ids
        self.routine_info: dict[int, tuple] = {}  # id -> (name, kind, file_id, patch, parent_id)
        self.func_names: set[str] = set()
        self.keep_defs: dict[str, list[int]] = defaultdict(list)  # keep name -> segment ids
        self.keep_info: dict[int, tuple] = {}  # seg id -> (file_id, patch, seg id)
        # seg id -> (conditions, is_stub, sha1): used to choose among duplicate definitions
        self.seg_pref: dict[int, tuple] = {}
        self.keep_arrays: dict[str, set[str]] = defaultdict(set)
        self.keep_stmt_funcs: dict[str, set[str]] = defaultdict(set)
        self.keep_scalars: dict[str, set[str]] = defaultdict(set)
        self.keep_includes: dict[str, set[str]] = defaultdict(set)
        # pending per-routine function candidates: (seg_id, routine_id, file_id, patch,
        #   candidates, local arrays, local stmt funcs, local typed scalars, included keeps)
        self.pending: list = []
        self.pending_calls: list = []  # (seg_id, routine_id, file_id, patch, CallRef)
        self.pending_includes: list = []  # (seg_id, routine_id, file_id, patch, name, Include)

    def log(self, *a):
        if self.verbose:
            print(*a, file=sys.stderr)

    # -- pass 1: structure -------------------------------------------------------
    def add_file(self, cf: CarFile, src_text: str):
        cur = self.con.execute(
            "INSERT INTO files(name, kind, path, sha1, n_lines, title, text) VALUES(?,?,?,?,?,?,?)",
            (cf.name, cf.kind, str(cf.path), sha1(src_text), len(cf.lines), cf.title, src_text),
        )
        file_id = cur.lastrowid
        patch_ids = {}
        for p in cf.patches:
            cur = self.con.execute(
                "INSERT INTO patches(file_id, name, title, line_start, line_end, condition) VALUES(?,?,?,?,?,?)",
                (file_id, p.name, p.title, p.line_start, p.line_end, p.condition),
            )
            patch_ids.setdefault(p.name, cur.lastrowid)
            patch_ids[(p.name, p.line_start)] = cur.lastrowid
        patch_conds = {p.name: patch_conditions(p.name, p.condition) for p in cf.patches}
        # patch id for a segment: the last patch starting at or before it
        starts = sorted((p.line_start, patch_ids[(p.name, p.line_start)]) for p in cf.patches)

        def patch_id_for(line):
            pid = None
            for s, i in starts:
                if s <= line:
                    pid = i
                else:
                    break
            return pid

        ordinals = defaultdict(int)
        corr_by_seg = {id(c.segment): c for c in cf.corrections}
        for seg in cf.segments:
            if seg.kind == "title":
                continue
            base = f"{cf.name}:{seg.patch}:{seg.kind}:{seg.name}"
            ordinals[base] += 1
            key = base if ordinals[base] == 1 else f"{base}#{ordinals[base]}"
            cond = seg.directive.condition if seg.directive else None
            text = seg.text
            cur = self.con.execute(
                "INSERT INTO segments(file_id, patch_id, kind, name, line_start, line_end, implicit,"
                " condition, key, sha1, text) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (file_id, patch_id_for(seg.line_start), seg.kind, seg.name, seg.line_start,
                 seg.line_start + len(seg.lines) - 1, int(seg.implicit), cond, key, sha1(text), text),
            )
            seg_id = cur.lastrowid
            self.seg_rows[seg_id] = (file_id, seg.patch, seg.kind, seg.name)
            self.seg_pref[seg_id] = [
                patch_conds.get(seg.patch, []) + [c for c in (cond, seg.context_condition) if c],
                is_stub_patch(seg.patch),
                normalized_sha1(seg),
                None,  # COMMON layout signature, filled for keeps
            ]
            for expr, a, b in seg.conditions:
                self.con.execute("INSERT INTO conditions VALUES(?,?,?,?)", (seg_id, expr, a, b))
            if seg.kind == "correction":
                c = corr_by_seg[id(seg)]
                self.con.execute(
                    "INSERT INTO corrections(segment_id, op, target_patch, target_deck, line1, line2, comment)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (seg_id, c.op, c.target_patch, c.target_deck, c.line1, c.line2, c.comment),
                )
                self._scan_code(seg, seg_id, file_id, from_correction=True)
            elif seg.kind == "keep":
                self.keep_defs[seg.name].append(seg_id)
                self.keep_info[seg_id] = (file_id, seg.patch, seg_id)
                self._scan_keep(seg, seg_id, file_id)
            elif seg.kind == "deck":
                self._scan_code(seg, seg_id, file_id)

    def _scan_keep(self, seg: Segment, seg_id: int, file_id: int):
        st = statements(seg.code_lines())
        sc = scan(st)
        name = seg.name
        for v in sc.arrays.values():
            self.keep_arrays[name] |= v
        for v in sc.stmt_funcs.values():
            self.keep_stmt_funcs[name] |= v
        for v in sc.typed_scalars.values():
            self.keep_scalars[name] |= v
        for inc in seg.includes:
            for n in inc.names:
                self.keep_includes[name].add(n)
                self.pending_includes.append((seg_id, None, file_id, seg.patch, n, inc))
        for ri, block, vars_, line in sc.commons:
            self.con.execute(
                "INSERT INTO commons(segment_id, routine_id, block, variables, line) VALUES(?,?,?,?,?)",
                (seg_id, None, block, ",".join(vars_), line),
            )
        if sc.commons:
            self.seg_pref[seg_id][3] = sha1(";".join(f"{b}:{','.join(v)}" for _, b, v, _ in sc.commons))
        # Code fragments in keeps: calls are attributed to the keep (routine NULL).
        for ri, calls in sc.calls.items():
            for c in calls:
                self.pending_calls.append((seg_id, None, file_id, seg.patch, c))
        d = docs_mod.keep_doc(seg.directive.comment if seg.directive else "", seg.lines)
        self._add_doc("segment", seg_id, d)

    def _scan_code(self, seg: Segment, seg_id: int, file_id: int, from_correction=False):
        lines = list(seg.code_lines())
        st = statements(lines)
        sc = scan(st)
        rids: dict[int, int] = {}
        top: dict[int, int] = {}  # routine index -> id of the non-ENTRY routine it belongs to
        for i, r in enumerate(sc.routines):
            parent_id = rids.get(sc.routines.index(r.parent)) if r.parent else None
            cur = self.con.execute(
                "INSERT INTO routines(segment_id, name, kind, type, args, line, end_line, parent_id)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (seg_id, r.name, r.kind, r.type, r.args, r.line, r.end_line, parent_id),
            )
            rid = cur.lastrowid
            rids[i] = rid
            if not from_correction:
                self.routine_defs[r.name].append(rid)
                self.routine_info[rid] = (r.name, r.kind, file_id, seg.patch, parent_id, seg_id)
                if r.kind == "FUNCTION" or (r.kind == "ENTRY" and r.parent and r.parent.kind == "FUNCTION"):
                    self.func_names.add(r.name)
        # scan() keys calls by the index of the enclosing non-ENTRY routine
        for ri in set(sc.calls) | set(sc.candidate_funcs):
            top[ri] = rids.get(ri) if ri >= 0 else None
        # includes: attribute to the routine whose range contains the line
        bounds = [(r.line, rids[i]) for i, r in enumerate(sc.routines) if r.kind != "ENTRY"]

        def routine_at(line):
            rid = None
            for ln, i in bounds:
                if ln <= line:
                    rid = i
            return rid

        inc_by_routine: dict[int | None, set[str]] = defaultdict(set)
        for inc in seg.includes:
            rid = routine_at(inc.line)
            for n in inc.names:
                inc_by_routine[rid].add(n)
                self.pending_includes.append((seg_id, rid, file_id, seg.patch, n, inc))
        for ri, calls in sc.calls.items():
            for c in calls:
                self.pending_calls.append((seg_id, top.get(ri), file_id, seg.patch, c))
        for ri, cands in sc.candidate_funcs.items():
            if not cands:
                continue
            rid = top.get(ri)
            own = {sc.routines[ri].name} if ri >= 0 else set()
            incs = inc_by_routine.get(rid, set()) | inc_by_routine.get(None, set())
            self.pending.append(
                (seg_id, rid, file_id, seg.patch, cands, sc.arrays.get(ri, set()),
                 sc.stmt_funcs.get(ri, set()) | own, sc.typed_scalars.get(ri, set()), incs)
            )
        for ri, block, vars_, line in sc.commons:
            self.con.execute(
                "INSERT INTO commons(segment_id, routine_id, block, variables, line) VALUES(?,?,?,?,?)",
                (seg_id, top.get(ri) if ri >= 0 else None, block, ",".join(vars_), line),
            )
        if from_correction:
            return
        # docs: per routine, and for the deck (= first routine, or leading comments)
        numbered = [(no, t) for no, t, _ in seg_lines_all(seg)]
        first_doc = None
        for i, r in enumerate(sc.routines):
            if r.kind == "ENTRY":
                continue
            end = r.end_line or seg.line_start + len(seg.lines)
            d = docs_mod.routine_doc(numbered, r.line, end)
            self._add_doc("routine", rids[i], d)
            if first_doc is None:
                first_doc = d
        if first_doc is None:
            comments = [t for _, t in numbered if t is not None and t[:1] in "Cc*!" and t.strip()]
            first_doc = docs_mod.parse_block(comments[:40])
        self._add_doc("segment", seg_id, first_doc)

    def _add_doc(self, owner_kind: str, owner_id: int, d: docs_mod.Doc):
        if not (d.header or d.summary or d.outline or d.cmz):
            return
        f = d.fields
        self.con.execute(
            "INSERT OR REPLACE INTO docs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (owner_kind, owner_id, d.header, f.get("purpose", ""), f.get("author", ""),
             f.get("date", ""), f.get("modified", ""), f.get("called_by", ""), f.get("calls", ""),
             f.get("input", ""), f.get("output", ""), f.get("args", ""), f.get("remark", ""),
             d.summary, json.dumps(d.outline) if d.outline else "", d.cmz),
        )

    # -- pass 2: resolution -----------------------------------------------------------
    def _pick(self, cands: list[int], file_id: int, patch: str, info: dict) -> tuple[int | None, str]:
        """Choose the definition a reference most likely means.

        info[cand] = (file_id, patch, segment_id). Order of preference: the only
        definition; definitions in the caller's file (then patch); definitions active in a
        default Linux build; non-stub patches (DUMMY/UNUSED/EXAMPLE...); copies whose code is identical up to
        comments/whitespace ("equivalent"); keeps with the same COMMON layout.
        """
        if not cands:
            return None, "external"
        if len(cands) == 1:
            return cands[0], "unique"
        pool, how = cands, None
        same_file = [c for c in cands if info[c][0] == file_id]
        if same_file:
            pool, how = same_file, "same_file"
            if len(pool) == 1:
                return pool[0], how
            same_patch = [c for c in pool if info[c][1] == patch]
            if len(same_patch) == 1:
                return same_patch[0], "same_patch"
            if same_patch:
                pool = same_patch
        for label, keep in (
            ("linux", lambda c: all(condition_active(x) for x in self.seg_pref[info[c][2]][0])),
            ("non_stub", lambda c: not self.seg_pref[info[c][2]][1]),
        ):
            sub = [c for c in pool if keep(c)]
            if sub and len(sub) < len(pool):
                pool, how = sub, label
                if len(pool) == 1:
                    return pool[0], how
        if len({self.seg_pref[info[c][2]][2] for c in pool}) == 1:
            return pool[0], "equivalent"
        layouts = {self.seg_pref[info[c][2]][3] for c in pool}
        if len(layouts) == 1 and None not in layouts:
            return pool[0], "same_layout"
        return None, "ambiguous"

    def _expand_keeps(self, names: set[str]) -> set[str]:
        seen, todo = set(), list(names)
        while todo:
            n = todo.pop()
            if n in seen:
                continue
            seen.add(n)
            todo.extend(self.keep_includes.get(n, ()))
        return seen

    def resolve(self):
        rinfo = {rid: (v[2], v[3], v[5]) for rid, v in self.routine_info.items()}
        kinfo = self.keep_info
        # includes
        rows = []
        for seg_id, rid, file_id, patch, name, inc in self.pending_includes:
            cands = self.keep_defs.get(name, [])
            tid, res = self._pick(cands, file_id, patch, kinfo)
            if not cands:
                res = "missing"
            rows.append((seg_id, rid, name, inc.directive, inc.line, inc.condition, tid, res, len(cands)))
        self.con.executemany(
            "INSERT INTO includes(segment_id, routine_id, keep_name, directive, line, condition,"
            " target_id, resolution, n_candidates) VALUES(?,?,?,?,?,?,?,?,?)", rows)
        # calls
        rows = []
        seen = set()

        def add_call(seg_id, rid, file_id, patch, name, kind, line, cond):
            k = (seg_id, rid, name, kind, line)
            if k in seen:
                return
            seen.add(k)
            cands = self.routine_defs.get(name, [])
            tid, res = self._pick(cands, file_id, patch, rinfo)
            rows.append((seg_id, rid, name, kind, line, cond, tid, res, len(cands)))

        for seg_id, rid, file_id, patch, c in self.pending_calls:
            if c.kind == "external_arg" and name_is_intrinsic(c.name):
                continue
            if c.name in _PROSE_WORDS:  # 'call to the ...' in uncommented prose
                continue
            add_call(seg_id, rid, file_id, patch, c.name, c.kind, c.line, c.condition)
        n_func = 0
        for seg_id, rid, file_id, patch, cands, arrays, sfuncs, scalars, incs in self.pending:
            keeps = self._expand_keeps(incs)
            k_arrays, k_sfuncs, k_scalars = set(), set(), set()
            for k in keeps:
                k_arrays |= self.keep_arrays.get(k, set())
                k_sfuncs |= self.keep_stmt_funcs.get(k, set())
                k_scalars |= self.keep_scalars.get(k, set())
            not_func = arrays | sfuncs | k_arrays | k_sfuncs
            typed = scalars | k_scalars
            for c in cands:
                n = c.name
                if n in not_func or n in _KEYWORDS:
                    continue
                if n in self.func_names or (n in typed and not name_is_intrinsic(n)):
                    add_call(seg_id, rid, file_id, patch, n, "func", c.line, c.condition)
                    n_func += 1
        self.con.executemany(
            "INSERT INTO calls(segment_id, routine_id, callee, kind, line, condition, target_id,"
            " resolution, n_candidates) VALUES(?,?,?,?,?,?,?,?,?)", rows)
        # corrections → target deck
        decks = defaultdict(list)
        for sid, (fid, patch, kind, name) in self.seg_rows.items():
            if kind == "deck":
                decks[(patch, name)].append(sid)
                decks[(None, name)].append(sid)
        upd = []
        for cid, tp, td in self.con.execute("SELECT id, target_patch, target_deck FROM corrections").fetchall():
            c = decks.get((tp, td)) or []
            upd.append((c[0] if len(c) == 1 else None, len(c), cid))
        self.con.executemany("UPDATE corrections SET target_segment_id=?, n_targets=? WHERE id=?", upd)

    def load_externals(self, rows: list[dict]):
        self.con.executemany(
            "INSERT OR REPLACE INTO externals VALUES(?,?,?,?,?,?,?)",
            [(r["name"].upper(), r.get("category", "unknown"), r.get("package", ""), r.get("purpose", ""),
              r.get("signature", ""), r.get("confidence", ""), r.get("provenance", "")) for r in rows],
        )

    def build_fts(self):
        self.con.execute("INSERT INTO code_fts(code_fts) VALUES('rebuild')")
        self.con.execute("INSERT INTO file_fts(file_fts) VALUES('rebuild')")
        rebuild_docs_fts(self.con)


def rebuild_docs_fts(con: sqlite3.Connection):
    con.execute("DELETE FROM docs_fts")
    con.execute(
        "INSERT INTO docs_fts(key, source, text) "
        "SELECT s.key, 'author', coalesce(d.summary,'') || char(10) || coalesce(d.header,'') "
        "FROM docs d JOIN segments s ON d.owner_kind='segment' AND s.id=d.owner_id"
    )
    con.execute(
        "INSERT INTO docs_fts(key, source, text) "
        "SELECT s.key || '/' || r.name, 'author', coalesce(d.summary,'') || char(10) || coalesce(d.header,'') "
        "FROM docs d JOIN routines r ON d.owner_kind='routine' AND r.id=d.owner_id "
        "JOIN segments s ON s.id=r.segment_id "
        "WHERE r.id NOT IN (SELECT min(id) FROM routines GROUP BY segment_id)"
    )
    refresh_note_fts(con)


def refresh_note_fts(con: sqlite3.Connection):
    """Rebuild the docs_fts rows of LLM summaries and agent notes."""
    con.execute("DELETE FROM docs_fts WHERE source='agent' OR source LIKE 'llm:%'")
    con.execute(
        "INSERT INTO docs_fts(key, source, text) SELECT key, 'llm:' || model, summary || char(10) || "
        "coalesce(details,'') FROM summaries"
    )
    con.execute(
        "INSERT INTO docs_fts(key, source, text) SELECT key, 'agent', text FROM annotations"
    )


def normalized_sha1(seg: Segment) -> str:
    """Hash of the code without comments, whitespace and case (directive line excluded)."""
    parts = []
    for text in seg.lines[1:]:
        if not text.strip() or text[:1] in "Cc*!":
            continue
        parts.append("".join(text.split()).upper())
    return sha1("".join(parts))


def seg_lines_all(seg: Segment):
    for i, text in enumerate(seg.lines):
        is_dir = text.startswith("+") and text[1:2].isalpha()
        yield seg.line_start + i, (None if is_dir else text), seg.line_conditions[i]


_INTRINSICS = set(
    """ABS IABS DABS CABS SQRT DSQRT CSQRT EXP DEXP CEXP LOG ALOG DLOG CLOG LOG10 ALOG10 DLOG10
    SIN DSIN CSIN COS DCOS CCOS TAN DTAN ASIN DASIN ACOS DACOS ATAN DATAN ATAN2 DATAN2 SINH
    DSINH COSH DCOSH TANH DTANH INT IFIX IDINT NINT IDNINT REAL FLOAT SNGL DBLE CMPLX AINT DINT
    ANINT DNINT MOD AMOD DMOD SIGN ISIGN DSIGN DIM IDIM DDIM MAX MAX0 AMAX1 DMAX1 AMAX0 MAX1
    MIN MIN0 AMIN1 DMIN1 AMIN0 MIN1 LEN INDEX CHAR ICHAR LGE LGT LLE LLT AIMAG CONJG DPROD
    IAND IOR IEOR NOT ISHFT ISHFTC IBITS BTEST IBSET IBCLR MVBITS LOC""".split()
)


def name_is_intrinsic(n: str) -> bool:
    return n in _INTRINSICS


_KEYWORDS = set(
    """IF ELSEIF WRITE READ PRINT OPEN CLOSE INQUIRE REWIND BACKSPACE ENDFILE FORMAT DO
    WHILE GOTO GO CALL RETURN STOP DATA ASSIGN THEN""".split()
)

_PROSE_WORDS = {"TO", "THE", "A", "AN", "OF", "IS", "IT", "AND", "OR", "IN", "ON", "FOR", "BY",
                "FROM", "THIS", "THAT", "WITH", "AS", "AT", "BE", "NOT"}

# Flags assumed set when choosing among platform variants of the same routine/keep.
DEFAULT_FLAGS = {"UNIX", "LINUX"}
_STUB_WORDS = ("DUMMY", "UNUSED", "UNREF", "EXAMPLE", "OBSOLETE")


def condition_active(expr: str, flags=DEFAULT_FLAGS) -> bool:
    """Evaluate a Patchy IF= list (comma = OR; '-X' = not X) for a default Linux build."""
    terms = [t.strip().lstrip("*") for t in expr.split(",") if t.strip()]
    if not terms:
        return True
    for t in terms:
        if t.startswith("-"):
            if t[1:] not in flags:
                return True
        elif t in flags:
            return True
    return False


def patch_conditions(name: str, cond: str | None) -> list[str]:
    """Conditions (ANDed) under which a patch is active. '+PATCH,*LINUX.' is the LINUX
    variant of a platform-specific patch (selected in the cradle via +USE)."""
    out = [cond] if cond else []
    if name.startswith("*") and len(name) > 1:
        out.append(name[1:])
    return out


def is_stub_patch(name: str) -> bool:
    return any(w in name.upper() for w in _STUB_WORDS)


def require_fts5():
    """Fail early and clearly if this Python's SQLite lacks FTS5 (the full-text index)."""
    try:
        sqlite3.connect(":memory:").execute("CREATE VIRTUAL TABLE t USING fts5(x)")
    except sqlite3.OperationalError as e:
        raise RuntimeError(f"SQLite {sqlite3.sqlite_version} of this Python has no FTS5 ({e}); "
                           "use a Python built with a full SQLite (python.org, conda, uv, Key4hep)") from None


def build(src: Path, db_path: Path, externals_csv: Path | None = None, verbose=True,
          store=None, meta: dict | None = None, dst_root: Path | None = None) -> dict:
    """Build the index of `src` into `db_path`; `store` (a cache.Store) supplies the LLM
    summaries and agent notes, `meta` extra entries for the meta table."""
    require_fts5()
    t0 = time.time()
    tmp = db_path.with_suffix(db_path.suffix + f".tmp{os.getpid()}")
    if tmp.exists():
        tmp.unlink()
    con = sqlite3.connect(tmp)
    con.executescript(SCHEMA)
    b = Builder(con, verbose)
    files = _source_files(src)
    for p in files:
        cf = parse_file(p)
        b.add_file(cf, "\n".join(cf.lines))
    b.resolve()
    b.load_externals(load_externals_csv(externals_csv))
    dst = dstdoc.load(con, dst_root, verbose)
    n_refs = dstrefs.resolve(con)
    if store is not None:
        store.load_into(con)
    con.executescript(INDEXES)
    b.build_fts()
    stats = {
        "files": con.execute("SELECT count(*) FROM files").fetchone()[0],
        "patches": con.execute("SELECT count(*) FROM patches").fetchone()[0],
        "decks": con.execute("SELECT count(*) FROM segments WHERE kind='deck'").fetchone()[0],
        "keeps": con.execute("SELECT count(*) FROM segments WHERE kind='keep'").fetchone()[0],
        "corrections": con.execute("SELECT count(*) FROM corrections").fetchone()[0],
        "routines": con.execute("SELECT count(*) FROM routines r JOIN segments s ON s.id=r.segment_id "
                                "WHERE s.kind='deck'").fetchone()[0],
        "calls": con.execute("SELECT count(*) FROM calls").fetchone()[0],
        "includes": con.execute("SELECT count(*) FROM includes").fetchone()[0],
        "dst_sections": dst["sections"],
        "dst_words": dst["words"],
        "dst_refs": n_refs,
        "seconds": round(time.time() - t0, 1),
    }
    meta = {"schema_version": SCHEMA_VERSION, "source_root": str(src),
            "built": time.strftime("%Y-%m-%d %H:%M:%S"), "stats": json.dumps(stats), **(meta or {})}
    con.executemany("INSERT OR REPLACE INTO meta VALUES(?,?)", meta.items())
    con.commit()
    con.execute("VACUUM")
    con.close()
    os.replace(tmp, db_path)
    return stats


def main(argv=None):
    from .cache import cache_dir, ensure_db, list_indexes, prune

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--src", default=os.environ.get("DELPHI_PAM"), help="source dir (default $DELPHI_PAM)")
    ap.add_argument("--db", default=None,
                    help="database path (default $DELPHI_PAM_DB, else one per source version in $XDG_CACHE_HOME/delphi-pam)")
    ap.add_argument("--label", default=None, help="version label of the sources (default from the path or $DELPHI_PAM_LABEL)")
    ap.add_argument("--force", action="store_true", help="rebuild even if the index is up to date")
    ap.add_argument("--list", action="store_true", help="list the cached indexes and the sources they serve")
    ap.add_argument("--prune", type=float, metavar="DAYS", help="delete cached indexes unused for DAYS days")
    ap.add_argument("-q", "--quiet", action="store_true")
    a = ap.parse_args(argv)
    if a.list or a.prune is not None:
        if a.prune is not None:
            prune(days=a.prune)
        if a.list:
            rows = list_indexes()
            print(f"{len(rows)} index(es) in {cache_dir()}")
            for r in rows:
                print(f"{r['path'].name}  {r['size_mb']:.0f} MB  built {r['built']}  last used {r['used']}")
                for path, label in r["sources"].items():
                    print(f"    {label}" + (f"  {path}" if label != path else ""))
        return
    if not a.src:
        ap.error("no source directory: pass --src or set DELPHI_PAM")
    if not Path(a.src).is_dir():
        ap.error(f"source directory {a.src} does not exist")
    db, stats = ensure_db(Path(a.src), Path(a.db) if a.db else None, force=a.force, verbose=not a.quiet, label=a.label)
    if stats is None:
        print(f"{db} is up to date with {a.src}")
    else:
        print(f"indexed {a.src} -> {db}: " + ", ".join(f"{k}={v}" for k, v in stats.items()))


if __name__ == "__main__":
    main()
