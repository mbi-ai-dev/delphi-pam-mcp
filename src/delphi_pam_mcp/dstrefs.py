"""Heuristic links from Fortran code to DST words (provenance 'inferred').

Per routine, variables are bound to a DST section by the PHDST access idioms:

    L = LPHPA('MAIN', LPA, 0)     PA extra-module MAIN       (also 'EMCA.SHOWER': sub-structure)
    L = LPHPAN(LPA, 8)            PA extra-module with label 8
    I = IPHPIC('DANA', 0)         pilot blocklet DANA
    I = IPHPIL(8, 0)              pilot blocklet 8.0
    L = LQ(LDTOP-22)              bank at DTOP link -22 (V0ID); LQ(LDTOP-1) is the PV chain
    L = LQ(LPV-1)                 PA chain of a vertex; LQ(LPA-1) the end vertex of a track
    L = LQ(L)                     next bank of the same chain

LDTOP, LPV and LPA (also as dummy arguments) are bound by convention. Then Q(L+n), IQ(L+n),
IPILOT(I+n) and UCOPY(Q(L+a), X, m) are recorded as uses of word +n (+a..+a+m-1), and
LQ(L-n) as uses of link -n. Any other assignment to a bound variable unbinds it, so pointer
arithmetic (L = L + NW in loops over repeated groups) is not followed.
"""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict

from .fortran import statements

_ID = r"[A-Z][A-Z0-9_$]*"
_ASSIGN = re.compile(rf"^(?:\d+\s+)?(?:IF\s*\(.*\)\s*)?({_ID})\s*=\s*(.+)$")
_LPHPA = re.compile(r"^LPHPA\s*\(\s*'([A-Z0-9_.]+)'\s*,")
_LPHPAN = re.compile(rf"^LPHPAN\s*\(\s*{_ID}\s*,\s*(\d+)\s*\)$")
_IPHPIC = re.compile(r"^IPHPIC\s*\(\s*'([A-Z0-9_]+)'")
_IPHPIL = re.compile(r"^IPHPIL\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)$")
_LQ_DOWN = re.compile(rf"^LQ\s*\(\s*({_ID})\s*-\s*(\d+)\s*\)$")
_LQ_NEXT = re.compile(rf"^LQ\s*\(\s*({_ID})\s*\)$")
_USE = re.compile(rf"(?<![A-Z0-9_$])(Q|IQ|LQ|IPILOT)\s*\(\s*({_ID})\s*([+-])\s*(\d+)\s*\)")
_UCOPY = re.compile(rf"(?<![A-Z0-9_$])UCOPY\s*\(\s*I?Q\s*\(\s*({_ID})\s*\+\s*(\d+)\s*\)\s*,[^,]+,\s*(\d+)\s*\)")
_ROUTINE = re.compile(rf"^(?:.*\s)?(?:SUBROUTINE|FUNCTION|PROGRAM)\s*({_ID})\s*(?:\(([^)]*)\))?\s*$")
_DIRECTIVE = re.compile(r"^\+([A-Za-z]+)")

CONVENTIONAL = {"LDTOP": ("bank", "DTOP"), "LPV": ("bank", "PV"), "LPA": ("bank", "PA")}


def _code_lines(text: str, line_start: int):
    """(line, text, condition) as patchy.Segment.code_lines does, from stored segment text."""
    for i, t in enumerate(text.split("\n")):
        if t.startswith("+"):
            m = _DIRECTIVE.match(t)
            if m:
                if m.group(1).upper() in ("CDE", "SEQ"):
                    yield line_start + i, None, None
                continue
        yield line_start + i, t, None


class Targets:
    """Maps a binding to DST sections of each format."""

    def __init__(self, con: sqlite3.Connection):
        self.by_name = defaultdict(list)    # (kind, NAME) -> [section ids]
        self.by_ident = defaultdict(list)   # (kind, ident) -> [section ids]
        for sid, kind, name, ident, parent in con.execute(
                "SELECT id, kind, name, ident, parent FROM dst_sections"):
            k = "module" if kind == "pa_module" else kind
            self.by_name[(k, name)].append(sid)
            if ident is not None:
                if kind == "bank" and parent == "DTOP":
                    self.by_ident[("dtop_link", ident.lstrip("+"))].append(sid)
                elif kind == "blocklet":
                    self.by_ident[("blocklet", _norm_blocklet(ident))].append(sid)
                elif kind == "pa_module":
                    self.by_ident[("module", ident)].append(sid)

    def sections(self, b: tuple) -> list[int]:
        kind, val = b[0], b[1]
        if kind == "bank":
            return self.by_name.get(("bank", val), [])
        if kind == "dtop_link":
            # LQ(LDTOP-1) is the PV chain: a bank named PV
            if val == "-1":
                return self.by_name.get(("bank", "PV"), [])
            return self.by_ident.get(("dtop_link", val), [])
        if kind == "module":
            return self.by_name.get(("module", val), [])
        if kind == "module_label":
            return self.by_ident.get(("module", val), [])
        if kind == "blocklet":
            return self.by_name.get(("blocklet", val), [])
        if kind == "blocklet_id":
            return self.by_ident.get(("blocklet", _norm_blocklet(val)), [])
        return []


def _norm_blocklet(ident: str) -> str:
    a, _, b = str(ident).partition(".")
    return f"{int(a)}.{int(b or 0)}" if a.isdigit() and (b or "0").isdigit() else str(ident)


def _label(b: tuple) -> str:
    kind, val = b[0], b[1]
    sub = f".{b[2]}" if len(b) > 2 and b[2] else ""
    return {"bank": val, "dtop_link": f"DTOP link {val}", "module": f"PA.{val}{sub}",
            "module_label": f"PA module {val}", "blocklet": f"PILOT.{val}",
            "blocklet_id": f"PILOT blocklet {val}"}[kind]


def _bind(rhs: str, env: dict) -> tuple | None:
    """The binding an assignment's right-hand side gives, or None."""
    rhs = rhs.strip()
    m = _LPHPA.match(rhs)
    if m:
        name, _, sub = m.group(1).partition(".")
        return ("module", name, sub, "lphpa")
    m = _LPHPAN.match(rhs)
    if m:
        return ("module_label", m.group(1), "", "lphpan")
    m = _IPHPIC.match(rhs)
    if m:
        return ("blocklet", m.group(1), "", "iphpic")
    m = _IPHPIL.match(rhs)
    if m:
        return ("blocklet_id", f"{m.group(1)}.{m.group(2)}", "", "iphpil")
    m = _LQ_DOWN.match(rhs)
    if m and m.group(1) in env:
        base, n = env[m.group(1)], int(m.group(2))
        if base[:2] == ("bank", "DTOP"):
            if n == 1:  # the PV chain
                return ("bank", "PV", "", "lq_dtop")
            return ("dtop_link", f"-{n}", "", "lq_dtop")
        if base[:2] == ("bank", "PV") and n == 1:
            return ("bank", "PA", "", "lq_pv")
        if base[:2] == ("bank", "PA") and n == 1:
            return ("bank", "PV", "", "lq_pa_end")
        return None
    m = _LQ_NEXT.match(rhs)
    if m and m.group(1) in env:
        base = env[m.group(1)]
        if base[0] in ("bank", "dtop_link"):
            return base[:3] + ("lq_next",)
    return None


def scan_routine(stmts, args: list[str]) -> list[tuple]:
    """[(line, binding, off, off_to, expr, how)] for one routine's statements."""
    env: dict[str, tuple] = {}
    for a in args:
        if a in CONVENTIONAL:
            env[a] = CONVENTIONAL[a] + ("", "convention_arg")
    out = []
    for st in stmts:
        t = st.text
        # uses first: in L = LQ(L) or X = Q(L+3) the right-hand side sees the old binding
        ucopy_spans = []
        for m in _UCOPY.finditer(t):
            ucopy_spans.append(m.span())
            v = m.group(1)
            b = env.get(v) or (CONVENTIONAL[v] + ("", "convention") if v in CONVENTIONAL else None)
            if b:
                a, n = int(m.group(2)), int(m.group(3))
                out.append((st.line, b, a, a + n - 1 if n > 1 else None, m.group(0), b[3] + "+ucopy"))
        for m in _USE.finditer(t):
            if any(a <= m.start() < b for a, b in ucopy_spans):
                continue
            arr, v, sign, n = m.group(1), m.group(2), m.group(3), int(m.group(4))
            b = env.get(v) or (CONVENTIONAL[v] + ("", "convention") if v in CONVENTIONAL else None)
            if not b:
                continue
            if arr == "LQ":
                if sign != "-":
                    continue
                out.append((st.line, b, -n, None, m.group(0), b[3] + "+link"))
            elif sign == "+":
                if arr == "IPILOT" and b[0] not in ("blocklet", "blocklet_id"):
                    continue
                if arr != "IPILOT" and b[0] in ("blocklet", "blocklet_id"):
                    continue
                out.append((st.line, b, n, None, m.group(0), b[3]))
        m = _ASSIGN.match(t)
        if m and "(" not in m.group(1):
            var, rhs = m.group(1), m.group(2)
            b = _bind(rhs, {**{k: v + ("", "convention") for k, v in CONVENTIONAL.items()}, **env})
            if b:
                env[var] = b
            else:
                env.pop(var, None)
    return out


def resolve(con: sqlite3.Connection) -> int:
    """Fill dst_refs for all decks; returns the number of rows."""
    targets = Targets(con)
    con.execute("DELETE FROM dst_refs")
    rows = []
    segs = con.execute("SELECT id, line_start, text FROM segments WHERE kind='deck' AND "
                       "(text LIKE '%LPHPA%' OR text LIKE '%IPHPI%' OR text LIKE '%LDTOP%' OR text LIKE '%LPA%' "
                       "OR text LIKE '%LPV%' OR upper(text) LIKE '%IPILOT%')").fetchall()
    for seg_id, line_start, text in segs:
        rts = con.execute("SELECT id, name, kind, args, line, end_line FROM routines WHERE segment_id=? "
                          "AND kind != 'ENTRY' ORDER BY line", (seg_id,)).fetchall()
        stmts = statements(_code_lines(text, line_start), keep_strings=True)
        if not stmts:
            continue
        # split the statements by routine (bounds = routine header lines)
        groups: list[tuple[int | None, list[str], list]] = []
        if not rts:
            groups.append((None, [], stmts))
        else:
            starts = [r[4] for r in rts]
            for i, r in enumerate(rts):
                lo = starts[i] if i else -1
                hi = starts[i + 1] if i + 1 < len(starts) else float("inf")
                body = [s for s in stmts if lo <= s.line < hi]
                args = [a.strip().upper() for a in (r[3] or "").split(",") if a.strip()]
                groups.append((r[0], args, body))
        for rid, args, body in groups:
            for line, b, off, off_to, expr, how in scan_routine(body, args):
                sids = targets.sections(b)
                label = _label(b)
                for sid in sids or [None]:
                    rows.append((seg_id, rid, line, label, sid, off, off_to, " ".join(expr.split()), how))
    con.executemany("INSERT INTO dst_refs(segment_id, routine_id, line, target, section_id, off, off_to, expr, how)"
                    " VALUES(?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)
