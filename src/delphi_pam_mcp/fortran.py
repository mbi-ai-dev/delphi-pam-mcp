"""Lightweight fixed-form Fortran 77 scanner.

Not a full parser: it joins continuation lines into statements and extracts what the
index needs — routine headers, ENTRY, CALL targets, function references, COMMON blocks,
EXTERNAL names and array declarations (to tell A(I) array access from a function call).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

TYPE_PREFIX = (
    r"(?:(?:INTEGER|REAL|LOGICAL|COMPLEX|DOUBLE\s*PRECISION|DOUBLE\s*COMPLEX|CHARACTER|BYTE)"
    r"(?:\s*\*\s*(?:\d+|\(\s*\*\s*\)|\(\s*\d+\s*\)))?\s*)"
)
ROUTINE_RE = re.compile(
    rf"^(?P<type>{TYPE_PREFIX})?(?:RECURSIVE\s+)?(?P<kind>SUBROUTINE|FUNCTION|PROGRAM)\s*"
    r"(?P<name>[A-Z][A-Z0-9_$]*)\s*(?:\((?P<args>[^)]*)\))?\s*$"
)
BLOCKDATA_RE = re.compile(r"^BLOCK\s*DATA\s*(?P<name>[A-Z][A-Z0-9_$]*)?\s*$")
ENTRY_RE = re.compile(r"^ENTRY\s*(?P<name>[A-Z][A-Z0-9_$]*)\s*(?:\((?P<args>[^)]*)\))?\s*$")
CALL_RE = re.compile(r"(?:^|[^A-Z0-9_$])CALL\s+([A-Z][A-Z0-9_$]*)")
# IF(...) CALL X without space before CALL is handled by the non-identifier lookbehind above.
COMMON_RE = re.compile(r"^COMMON\s*(/.*)$")
EXTERNAL_RE = re.compile(r"^EXTERNAL\s*(.+)$")
DIMENSION_RE = re.compile(r"^(?:DIMENSION|VIRTUAL)\s*(.+)$")
TYPE_DECL_RE = re.compile(rf"^{TYPE_PREFIX}(?!\s*FUNCTION)(?P<rest>[A-Z].*)$")
IDENT_PAREN_RE = re.compile(r"(?<![A-Z0-9_$.])([A-Z][A-Z0-9_$]*)\s*\(")
ASSIGN_TARGET_RE = re.compile(r"^([A-Z][A-Z0-9_$]*)\s*\([^=]*\)\s*=(?!=)")
END_RE = re.compile(r"^END\s*$")
DECL_KEYWORDS = re.compile(
    r"^(?:IMPLICIT|PARAMETER|DATA|SAVE|EQUIVALENCE|INTRINSIC|FORMAT|INCLUDE|"
    r"COMMON|DIMENSION|EXTERNAL|NAMELIST)\b"
)
_STRING_RE = re.compile(r"'(?:[^']|'')*'|\"[^\"]*\"")


@dataclass
class Statement:
    text: str  # upper case, strings blanked, continuation joined
    line: int  # line of the first physical line
    condition: str | None = None


def is_comment(line: str) -> bool:
    if not line.strip():
        return True
    c = line[0]
    if c in "Cc*!":
        return True
    if c in "Dd" and len(line) > 1 and line[1] in " \t":  # debug lines
        return True
    s = line.lstrip()
    return s.startswith("!")


def _split_fixed(line: str) -> tuple[bool, str]:
    """Return (is_continuation, statement text) of a non-comment fixed-form line."""
    head = line[:6]
    if "\t" in head:
        i = line.index("\t")
        rest = line[i + 1 :]
        if rest[:1] in "123456789":
            return True, rest[1:]
        return False, rest
    cont = len(line) > 5 and line[5] not in " 0"
    return cont, line[6:72] if len(line) > 6 else ""


def _strip_inline_comment(text: str) -> str:
    if "!" not in text:
        return text
    out = []
    quote = None
    for ch in text:
        if quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "!":
            break
        out.append(ch)
    return "".join(out)


def statements(lines, keep_strings: bool = False) -> list[Statement]:
    """lines: iterable of (line_no, text, condition); text None marks a Patchy directive,
    which ends the current statement (a continuation after +CDE continues the keep's
    statement, not ours). String literals are blanked unless keep_strings."""
    stmts: list[Statement] = []
    barrier = True  # next continuation line would not belong to stmts[-1]
    orphan = False  # skipping continuation lines of an included keep's statement
    for no, text, cond in lines:
        if text is None:
            barrier = True
            continue
        if is_comment(text):
            continue
        cont, body = _split_fixed(text)
        body = _strip_inline_comment(body)
        if cont:
            if orphan or barrier or not stmts:
                orphan = True
                barrier = False
                continue
            stmts[-1].text += body
            continue
        barrier = orphan = False
        stmts.append(Statement(body, no, cond))
    for s in stmts:
        t = (s.text if keep_strings else _STRING_RE.sub("''", s.text)).upper()
        s.text = " ".join(t.split())
    return [s for s in stmts if s.text]


def _names_with_dims(decl: str) -> tuple[set[str], set[str]]:
    """Parse 'A(10), B, C*8(3)' → (array names, scalar names). Top-level commas only."""
    arrays, scalars = set(), set()
    depth = 0
    item = []
    parts = []
    for ch in decl:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(item))
            item = []
        else:
            item.append(ch)
    parts.append("".join(item))
    for p in parts:
        m = re.match(r"\s*([A-Z][A-Z0-9_$]*)\s*(\*\s*(?:\d+|\(\s*\*\s*\)))?\s*(\()?", p)
        if not m:
            continue
        (arrays if m.group(3) else scalars).add(m.group(1))
    return arrays, scalars


def parse_common(text: str) -> list[tuple[str, list[str]]]:
    """'COMMON /A/ X(3),Y /B/ Z' → [('A', ['X','Y']), ('B', ['Z'])]. Blank common = ''."""
    m = COMMON_RE.match(text)
    if not m:
        if text.startswith("COMMON"):
            rest = text[6:].strip()
            return [("", _var_list(rest))]
        return []
    rest = m.group(1)
    blocks = []
    for bm in re.finditer(r"/\s*([A-Z0-9_$]*)\s*/([^/]*)", rest):
        blocks.append((bm.group(1), _var_list(bm.group(2))))
    return blocks


def _var_list(s: str) -> list[str]:
    arrays, scalars = _names_with_dims(s.strip().rstrip(","))
    # keep order of appearance
    names = re.findall(r"(?:^|,)\s*([A-Z][A-Z0-9_$]*)", _strip_parens(s))
    return [n for n in names if n in arrays or n in scalars]


def _strip_parens(s: str) -> str:
    out, depth = [], 0
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0:
            out.append(ch)
    return "".join(out)


@dataclass
class Routine:
    name: str
    kind: str  # SUBROUTINE | FUNCTION | PROGRAM | BLOCKDATA | ENTRY
    type: str | None
    args: str | None
    line: int
    end_line: int | None = None
    parent: "Routine | None" = None  # for ENTRY


@dataclass
class CallRef:
    name: str
    kind: str  # call | func | external_arg
    line: int
    condition: str | None


@dataclass
class UnitScan:
    """Result of scanning one code unit (a routine body or a keep)."""

    routines: list[Routine] = field(default_factory=list)
    # per routine index (or -1 for material outside any routine)
    calls: dict[int, list[CallRef]] = field(default_factory=dict)
    candidate_funcs: dict[int, list[CallRef]] = field(default_factory=dict)
    commons: list[tuple[int, str, list[str], int]] = field(default_factory=list)  # ri, block, vars, line
    arrays: dict[int, set[str]] = field(default_factory=dict)
    stmt_funcs: dict[int, set[str]] = field(default_factory=dict)
    externals: dict[int, set[str]] = field(default_factory=dict)
    # names given a non-CHARACTER type without dimensions (e.g. INTEGER LENOCC): if later
    # used as NAME(...) they must be functions.
    typed_scalars: dict[int, set[str]] = field(default_factory=dict)
    includes_at: dict[int, int] = field(default_factory=dict)  # line -> routine index


def scan(stmts: list[Statement]) -> UnitScan:
    res = UnitScan()
    ri = -1  # current routine index; ENTRY does not change it
    for st in stmts:
        t = st.text
        m = ROUTINE_RE.match(t)
        if m and not t.startswith("END"):
            typ = (m.group("type") or "").strip() or None
            res.routines.append(
                Routine(m.group("name"), m.group("kind"), typ and " ".join(typ.split()), m.group("args"), st.line)
            )
            ri = len(res.routines) - 1
            continue
        m = BLOCKDATA_RE.match(t)
        if m:
            res.routines.append(Routine(m.group("name") or "BLOCKDATA", "BLOCKDATA", None, None, st.line))
            ri = len(res.routines) - 1
            continue
        m = ENTRY_RE.match(t)
        if m and ri >= 0:
            parent = res.routines[ri]
            res.routines.append(Routine(m.group("name"), "ENTRY", None, m.group("args"), st.line, parent=parent))
            continue
        if END_RE.match(t):
            if ri >= 0 and res.routines[ri].end_line is None:
                res.routines[ri].end_line = st.line
            continue
        calls = res.calls.setdefault(ri, [])
        for cm in CALL_RE.finditer(t):
            calls.append(CallRef(cm.group(1), "call", st.line, st.condition))
        if t.startswith("COMMON"):
            for block, vars_ in parse_common(t):
                res.commons.append((ri, block, vars_, st.line))
            arrays, _ = _names_with_dims(_after_common_names(t))
            res.arrays.setdefault(ri, set()).update(arrays)
            continue
        m = EXTERNAL_RE.match(t)
        if m:
            names = {n for n in re.findall(r"[A-Z][A-Z0-9_$]*", m.group(1))}
            res.externals.setdefault(ri, set()).update(names)
            for n in sorted(names):
                calls.append(CallRef(n, "external_arg", st.line, st.condition))
            continue
        m = DIMENSION_RE.match(t)
        if m:
            arrays, _ = _names_with_dims(m.group(1))
            res.arrays.setdefault(ri, set()).update(arrays)
            continue
        m = TYPE_DECL_RE.match(t)
        # A declaration has no top-level '=' (that would be an assignment like REALV = 1).
        if m and "=" not in _strip_parens(t):
            arrays, scalars = _names_with_dims(m.group("rest"))
            res.arrays.setdefault(ri, set()).update(arrays)
            if not t.startswith("CHARACTER"):
                res.typed_scalars.setdefault(ri, set()).update(scalars)
            continue
        if DECL_KEYWORDS.match(t):
            continue
        am = ASSIGN_TARGET_RE.match(t)
        body = t
        if am:
            # NAME(...) = expr : array element or statement function; not a call.
            res.stmt_funcs.setdefault(ri, set()).add(am.group(1))
            body = t[am.end() :]
        # Candidate function references; resolved against known FUNCTION names later.
        body_nocall = CALL_RE.sub(" ", body)
        fl = res.candidate_funcs.setdefault(ri, [])
        for fm in IDENT_PAREN_RE.finditer(body_nocall):
            fl.append(CallRef(fm.group(1), "func", st.line, st.condition))
    return res


def _after_common_names(t: str) -> str:
    """Turn 'COMMON /A/ X(3),Y /B/ Z' into 'X(3),Y,Z' for dimension scanning."""
    return re.sub(r"/\s*[A-Z0-9_$]*\s*/", ",", t[6:]).strip(",")


def keep_arrays(stmts: list[Statement]) -> set[str]:
    """Arrays declared by a keep (DIMENSION, typed arrays, COMMON with dims)."""
    sc = scan(stmts)
    out = set()
    for v in sc.arrays.values():
        out |= v
    return out
