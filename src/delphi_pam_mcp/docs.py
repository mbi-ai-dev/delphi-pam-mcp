"""Extract documentation written by the original authors from comment blocks.

Handles the styles found in DELPHI code: boxed headers with 'Label : value' fields
(skelana, kal), JETSET 'C...Purpose: ...', '*--' section comments, CMZ history lines.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .fortran import is_comment

# Map of label spellings → normalised field.
FIELD_LABELS = {
    "TASK": "purpose",
    "PURPOSE": "purpose",
    "FUNCTION": "purpose",
    "DESCRIPTION": "purpose",
    "ACTION": "purpose",
    "AUTHOR": "author",
    "AUTHORS": "author",
    "BY": "author",
    "DATE OF CODING": "date",
    "CREATED": "date",
    "DATE": "date",
    "LAST UPDATE": "modified",
    "MODIFIED": "modified",
    "CALLED BY": "called_by",
    "CALLS": "calls",
    "INPUT": "input",
    "INPUTS": "input",
    "OUTPUT": "output",
    "OUTPUTS": "output",
    "ARGUMENTS": "args",
    "ARGS": "args",
    "REMARK": "remark",
    "REMARKS": "remark",
    "COMMENT": "remark",
    "COMMENTS": "remark",
    "NAME": "name",
}
_LABEL_RE = re.compile(r"^([A-Za-z][A-Za-z ]{0,20}?)\s*:\s*(.*)$")
_CMZ_RE = re.compile(r"^\*(CMZ|CMZU|--\s*Author)\b", re.I)
_BOX_CHARS = "*-=+#.~_ "


@dataclass
class Doc:
    header: str = ""  # cleaned comment block text
    fields: dict[str, str] = field(default_factory=dict)
    summary: str = ""
    outline: list[tuple[int, str]] = field(default_factory=list)
    cmz: str = ""  # last CMZ history line

    def get(self, k: str) -> str:
        return self.fields.get(k, "")


def clean_comment(line: str) -> str:
    """Strip the comment marker and box decoration: '*   Task : foo   *' → 'Task : foo'."""
    s = line[1:] if line[:1] in "Cc*!" else line.lstrip()[1:] if line.lstrip().startswith("!") else line
    s = s.rstrip()
    # JETSET style C...Purpose
    s = s.lstrip(_BOX_CHARS)
    s = s.rstrip(" *|")
    return s.strip()


def _is_decoration(s: str) -> bool:
    return not s or all(c in _BOX_CHARS + "|" for c in s)


def _first_sentence(text: str, limit: int = 220) -> str:
    text = " ".join(text.split())
    m = re.search(r"(?<=[a-z0-9)\]])\.(\s|$)", text)
    if m and m.start() > 10:
        text = text[: m.start() + 1]
    if len(text) > limit:
        text = text[: limit - 1].rsplit(" ", 1)[0] + "…"
    return text


def parse_block(comment_lines: list[str]) -> Doc:
    doc = Doc()
    cleaned: list[str] = []
    cur: str | None = None
    for raw in comment_lines:
        if _CMZ_RE.match(raw):
            if raw[:4].upper() == "*CMZ":
                doc.cmz = raw[1:].strip()
            continue
        s = clean_comment(raw)
        if _is_decoration(s):
            cur = None
            if cleaned and cleaned[-1] != "":
                cleaned.append("")
            continue
        cleaned.append(s)
        m = _LABEL_RE.match(s)
        if m and m.group(1).strip().upper() in FIELD_LABELS:
            key = FIELD_LABELS[m.group(1).strip().upper()]
            val = m.group(2).strip()
            if key in doc.fields and val:
                doc.fields[key] += "; " + val
            elif val or key not in doc.fields:
                doc.fields[key] = val
            cur = key
        elif cur is not None and (
            raw[1:].startswith("  ") or not doc.fields[cur].rstrip().endswith((".", ":"))
        ):
            # continuation of the previous field: indented, or the value's sentence
            # is not finished yet (JETSET 'C...Purpose: to connect ...,' / 'C...as ...')
            doc.fields[cur] = (doc.fields[cur] + " " + s).strip()
        else:
            cur = None
    doc.header = "\n".join(cleaned).strip()
    doc.summary = _summary(doc, cleaned)
    return doc


def _summary(doc: Doc, cleaned: list[str]) -> str:
    if doc.fields.get("purpose"):
        return _first_sentence(doc.fields["purpose"])
    for s in cleaned:
        if not s:
            continue
        m = _LABEL_RE.match(s)
        if m and m.group(1).strip().upper() in FIELD_LABELS:
            continue
        words = re.findall(r"[A-Za-z]{2,}", s)
        if len(words) >= 3 and not re.match(r"^(SUBROUTINE|FUNCTION|PROGRAM)\b", s, re.I):
            # sentence may continue on the next lines
            idx = cleaned.index(s)
            para = []
            for t in cleaned[idx:]:
                if not t or (_LABEL_RE.match(t) and _LABEL_RE.match(t).group(1).strip().upper() in FIELD_LABELS):
                    break
                para.append(t)
            return _first_sentence(" ".join(para))
    return ""


def routine_doc(lines: list[tuple[int, str | None]], header_line: int, body_end: int) -> Doc:
    """lines: (line_no, text) of the deck (text None for directives).

    Header comments = contiguous comment lines right before the routine statement
    (after the previous code) plus those right after it (skipping directives and
    IMPLICIT/blank lines) until the first other statement. Outline = '*--'/'C--'/'C...'
    comments later in the body.
    """
    by_no = {no: t for no, t in lines}
    nos = [no for no, _ in lines]
    try:
        hi = nos.index(header_line)
    except ValueError:
        return Doc()
    before: list[str] = []
    i = hi - 1
    while i >= 0:
        t = by_no[nos[i]]
        if t is None:
            i -= 1
            continue
        if is_comment(t):
            if t.strip():
                before.append(t)
            i -= 1
            continue
        break
    before.reverse()
    after: list[str] = []
    j = hi + 1
    while j < len(nos):
        t = by_no[nos[j]]
        if t is None:
            j += 1
            continue
        if is_comment(t):
            if t.strip():
                after.append(t)
            j += 1
            continue
        # skip continuation lines of the header and IMPLICIT NONE
        if len(t) > 5 and t[5] not in " 0" and not t.startswith("\t") or re.match(r"^\s+IMPLICIT\b", t, re.I):
            j += 1
            continue
        break
    doc = parse_block(before + after)
    # JETSET: 'C...Purpose:' comes after the header; it is handled by parse_block too.
    outline = []
    for no in nos[j:]:
        if no > body_end:
            break
        t = by_no[no]
        if t and re.match(r"^[Cc*](--|\.\.\.)", t):
            s = clean_comment(t)
            if not _is_decoration(s) and len(s) > 3:
                outline.append((no, s))
    doc.outline = outline[:40]
    return doc


def keep_doc(title: str, lines: list[str]) -> Doc:
    """Doc for a KEEP: its +KEEP comment plus leading and '*--' comments of its body."""
    comments = [t for t in lines[1:] if t and is_comment(t)]
    doc = parse_block(comments[:30])
    title = title.strip(_BOX_CHARS)
    if title:
        doc.summary = _first_sentence(title) if not doc.summary else f"{_first_sentence(title)} — {doc.summary}"
    return doc
