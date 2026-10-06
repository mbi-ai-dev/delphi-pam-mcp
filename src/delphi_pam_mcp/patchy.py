"""Parser for Patchy car/cra files.

Only the structure DELPHI actually uses is modelled: PATCH, DECK, KEEP segments,
the inline directives CDE/SEQ/SELF inside them, and correction directives
(REP/ADD/DEL/ADB/REPL) that patch decks elsewhere.

A directive is a line starting with '+' in column 1 followed by a letter.
Keywords are case-insensitive, arguments are comma separated, the first '.'
terminates the argument list and anything after it is a comment.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

SEGMENT_KEYWORDS = {"PATCH", "DECK", "KEEP", "TITLE"}
CORRECTION_KEYWORDS = {"REP", "ADD", "DEL", "ADB", "REPL"}
# End-of-material directives; lines after them until the next segment are ignored.
END_KEYWORDS = {"EOD", "QUIT"}

_DIRECTIVE_RE = re.compile(r"^\+([A-Za-z_][A-Za-z0-9_]*)\s*(.*)$")


@dataclass
class Directive:
    keyword: str  # upper case, e.g. "CDE"
    names: list[str]  # positional arguments, upper case
    options: dict[str, list[str]]  # K=V[,V...] arguments, keys and values upper case
    comment: str  # text after the terminating '.'
    raw: str
    line: int  # 1-based line number in file

    @property
    def condition(self) -> str | None:
        """The IF= expression, e.g. 'UNIX,VAXVMS' or '-FITDST', or None."""
        ifs = self.options.get("IF")
        return ",".join(ifs) if ifs else None


def parse_directive(text: str, line: int) -> Directive | None:
    m = _DIRECTIVE_RE.match(text)
    if not m:
        return None
    keyword = m.group(1).upper()
    rest = m.group(2)
    # A few keywords (+CDE etc.) may be followed directly by the first separator.
    rest = rest.lstrip()
    if rest.startswith(","):
        rest = rest[1:]
    elif rest.startswith("."):
        return Directive(keyword, [], {}, rest[1:].strip(), text, line)
    dot = rest.find(".")
    if dot >= 0:
        args, comment = rest[:dot], rest[dot + 1 :].strip()
    else:
        args, comment = rest, ""
    # '!' starts an inline comment in some files (+CDE,EVIOTD.!Vdcommon handled by '.',
    # but also +CDE,X!comment).
    if "!" in args:
        args, extra = args.split("!", 1)
        comment = (extra + " " + comment).strip()
    names: list[str] = []
    options: dict[str, list[str]] = {}
    current: str | None = None
    for item in args.split(","):
        item = item.strip()
        if not item:
            continue
        if "=" in item:
            k, v = item.split("=", 1)
            current = k.strip().upper()
            # Repeated keys (IF=A,IF=B) accumulate.
            options.setdefault(current, []).append(v.strip().upper())
        elif current is not None:
            # Patchy: bare items after K=V continue that option (T=A,C / IF=UNIX,VMS).
            options[current].append(item.upper())
        else:
            names.append(item.upper())
    return Directive(keyword, names, options, comment, text, line)


@dataclass
class Include:
    names: list[str]
    directive: str  # CDE or SEQ
    line: int
    condition: str | None  # IF= on the directive itself or the enclosing SELF region


@dataclass
class Segment:
    """A contiguous block of a car file: a deck, a keep, or a correction."""

    kind: str  # deck | keep | correction | title
    name: str
    patch: str
    line_start: int  # line of the directive (or of the patch line for implicit decks)
    line_end: int = 0
    lines: list[str] = field(default_factory=list)  # all lines incl. the directive line
    directive: Directive | None = None
    implicit: bool = False  # deck material directly after +PATCH
    # IF= of the deck a keep is defined in (+DECK,GOULD,IF=GOULD. +KEEP,Q$JBIT. ...)
    context_condition: str | None = None
    includes: list[Include] = field(default_factory=list)
    conditions: list[tuple[str, int, int]] = field(default_factory=list)  # expr, start, end
    # Per source line (parallel to self.lines): active SELF condition or None.
    line_conditions: list[str | None] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def code_lines(self):
        """Yield (line_no, text, condition) for Fortran lines. +CDE/+SEQ lines are yielded
        with text None: they end the current statement for the Fortran scanner (a
        continuation after them continues the included keep, not our statement).
        Other directives (+SELF) are transparent."""
        for i, text in enumerate(self.lines):
            if text.startswith("+"):
                m = _DIRECTIVE_RE.match(text)
                if m:
                    if m.group(1).upper() in ("CDE", "SEQ"):
                        yield self.line_start + i, None, self.line_conditions[i]
                    continue
            yield self.line_start + i, text, self.line_conditions[i]


@dataclass
class Correction:
    op: str
    target_patch: str | None
    target_deck: str | None
    line1: int | None
    line2: int | None
    comment: str
    segment: Segment


@dataclass
class Patch:
    name: str
    line_start: int
    line_end: int = 0
    title: str = ""
    condition: str | None = None


@dataclass
class CarFile:
    path: Path
    name: str
    kind: str  # car | cra | f
    lines: list[str]
    patches: list[Patch] = field(default_factory=list)
    segments: list[Segment] = field(default_factory=list)
    corrections: list[Correction] = field(default_factory=list)
    title: str = ""

    @property
    def decks(self):
        return [s for s in self.segments if s.kind == "deck"]

    @property
    def keeps(self):
        return [s for s in self.segments if s.kind == "keep"]


def read_lines(path: Path) -> list[str]:
    text = path.read_bytes().decode("latin-1").replace("\r\n", "\n")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _parse_correction_target(d: Directive):
    """+REP,PATCH,DECK,n[-m]. or +REP,P=..,D=..,C=n[-m]."""
    patch = deck = None
    spec = None
    pos = list(d.names)
    if "P" in d.options:
        patch = d.options["P"][0]
    if "D" in d.options:
        deck = d.options["D"][0]
    if "C" in d.options:
        spec = d.options["C"][0]
    if patch is None and pos:
        patch = pos.pop(0)
    if deck is None and pos:
        deck = pos.pop(0)
    if spec is None and pos:
        spec = pos.pop(0)
    line1 = line2 = None
    if spec:
        m = re.match(r"^(\d+)(?:\s*-\s*(\d+))?", spec)
        if m:
            line1 = int(m.group(1))
            line2 = int(m.group(2)) if m.group(2) else None
    return patch, deck, line1, line2


def parse_file(path: Path, kind: str | None = None) -> CarFile:
    path = Path(path)
    if kind is None:
        kind = {".car": "car", ".cra": "cra"}.get(path.suffix.lower(), "f")
    lines = read_lines(path)
    cf = CarFile(path=path, name=path.name, kind=kind, lines=lines)
    if kind == "f":
        seg = Segment("deck", path.stem.upper(), "", 1, len(lines), list(lines), implicit=True)
        seg.line_conditions = [None] * len(lines)
        cf.segments.append(seg)
        return cf
    patch: Patch | None = None
    seg: Segment | None = None
    self_cond: str | None = None
    ended = False  # after +EOD/+QUIT until next segment
    deck_cond: list[str | None] = [None]  # IF= of the current +DECK

    def close(lineno: int):
        nonlocal seg
        if seg is not None:
            seg.line_end = lineno
            cf.segments.append(seg)
        seg = None

    def open_segment(kind_: str, name: str, lineno: int, d: Directive | None, implicit=False):
        nonlocal seg, self_cond
        close(lineno - 1)
        self_cond = None
        seg = Segment(kind_, name, patch.name if patch else "", lineno, directive=d, implicit=implicit)
        if kind_ == "deck":
            deck_cond[0] = d.condition if d is not None and not implicit else None
        elif kind_ == "keep":
            seg.context_condition = deck_cond[0]

    for idx, text in enumerate(lines):
        lineno = idx + 1
        d = parse_directive(text, lineno) if text.startswith("+") else None
        if d is not None:
            kw = d.keyword
            if kw == "PATCH":
                close(lineno - 1)
                if patch is not None:
                    patch.line_end = lineno - 1
                patch = Patch(d.names[0] if d.names else "", lineno, condition=d.condition)
                deck_cond[0] = None
                patch.title = d.comment.strip("=*- ")
                cf.patches.append(patch)
                # Material after +PATCH before the first +DECK is a deck named like the patch.
                open_segment("deck", patch.name, lineno, d, implicit=True)
                ended = False
            elif kw == "DECK":
                open_segment("deck", d.names[0] if d.names else "", lineno, d)
                ended = False
            elif kw == "KEEP":
                open_segment("keep", d.names[0] if d.names else "", lineno, d)
                ended = False
            elif kw == "TITLE":
                open_segment("title", "TITLE", lineno, d)
                ended = False
            elif kw in CORRECTION_KEYWORDS:
                open_segment("correction", kw, lineno, d)
                tp, td, l1, l2 = _parse_correction_target(d)
                cf.corrections.append(Correction(kw, tp, td, l1, l2, d.comment, seg))
                ended = False
            elif kw in END_KEYWORDS:
                close(lineno - 1)
                ended = True
                continue
            if seg is None:
                if ended:
                    continue
                # Directive outside any segment (e.g. +USE at file top): implicit header.
                open_segment("deck", patch.name if patch else "", lineno, None, implicit=True)
            if kw == "SELF":
                if self_cond is not None and seg.conditions and seg.conditions[-1][2] == 0:
                    e, s, _ = seg.conditions[-1]
                    seg.conditions[-1] = (e, s, lineno - 1)
                self_cond = d.condition
                if self_cond:
                    seg.conditions.append((self_cond, lineno, 0))
            elif kw in ("CDE", "SEQ"):
                names = [n for n in d.names if n]
                if names:
                    seg.includes.append(Include(names, kw, lineno, d.condition or self_cond))
            seg.lines.append(text)
            seg.line_conditions.append(self_cond)
            continue
        if seg is None:
            if ended or patch is None:
                # Material before the first +PATCH (rare) or after +EOD.
                if ended:
                    continue
                open_segment("deck", "", lineno, None, implicit=True)
            else:
                continue
        seg.lines.append(text)
        seg.line_conditions.append(self_cond)
    close(len(lines))
    if patch is not None:
        patch.line_end = len(lines)
    # Close open SELF regions.
    for s in cf.segments:
        s.conditions = [(e, a, b or s.line_end) for e, a, b in s.conditions]
    # +TITLE: the following line is the title text.
    for s in cf.segments:
        if s.kind == "title" and len(s.lines) > 1:
            t = s.lines[1]
            # the title line is literal text; strip a comment marker only if one is there
            cf.title = (t[1:] if t[:1] in "Cc*" and t[1:2] in (" ", "") else t).strip()
            break
    if kind == "cra":
        # Cradles: only their corrections are structural; the rest is full text only.
        cf.segments = [s for s in cf.segments if s.kind == "correction"]
        return cf
    # Drop implicit decks that contain nothing but the patch line / blank lines.
    cf.segments = [
        s
        for s in cf.segments
        if not (s.kind == "deck" and s.implicit and not any(t.strip() for t in s.lines[1:]))
    ]
    return cf
