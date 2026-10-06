#!/usr/bin/env python3
"""Check the curated DST content descriptions (src/delphi_pam_mcp/data/dst).

  python scripts/check_dst_docs.py [--pdf-dir DIR] [--format short] [-v]

Checks: YAML loads, schema (dstdoc.validate), every TOC entry has its file, every page from
the first section to the last is claimed by a section. With --pdf-dir (holding
shortdes.pdf, xshortdes.pdf, longdes.pdf; see _format.yaml for the URLs) it also compares,
page by page, the '+n' offsets printed in the PDF text layer with the offsets of the
sections on that page: an offset only one side has hints at a misread or missing word.
Messages starting with 'warning:' are cases the notes themselves print that way.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from delphi_pam_mcp import dstdoc  # noqa: E402

PDF = {"short": "shortdes.pdf", "xshort": "xshortdes.pdf", "long": "longdes.pdf"}


def page_offsets(pdf: Path, page: int) -> set[int]:
    """'+n' word offsets at the start of lines on a PDF page; '+8+m' expressions and '+4 to' range
    starts (transcribed as groups) are skipped."""
    txt = subprocess.run(["pdftotext", "-layout", "-f", str(page), "-l", str(page), str(pdf), "-"],
                         capture_output=True, text=True).stdout
    return {int(m.group(1)) for m in re.finditer(r"(?m)^\s{0,12}\+(\d{1,3})\b(?![.\d]|\s*\+\s*[A-Za-z]|\s+to\b)", txt)}


def section_offsets(sec: dict) -> set[int]:
    out = set()
    for v in sec.get("variants") or []:
        for _, _, w in dstdoc.iter_words(v.get("words")):
            if isinstance(w, dict) and isinstance(w.get("off"), int):
                out.add(w["off"])
                if isinstance(w.get("to"), int):
                    out.add(w["to"])
    return out


def check_format(fdir: Path, pdf_dir: Path | None, verbose: bool) -> tuple[int, int]:
    meta, sections, errors = dstdoc.read_format(fdir)
    fmt = meta.get("format") or fdir.name
    have = {p.name: s for p, s in sections}
    for p, s in sections:
        errors += dstdoc.validate(s, p.name)
        if s.get("format") not in (None, fmt):
            errors.append(f"{p.name}: format {s.get('format')!r} in directory {fmt}")
    toc = meta.get("toc") or []
    for e in toc:
        if e.get("file") and e["file"] not in have:
            errors.append(f"missing section file {e['file']} ({e['toc']} {e['title']}, p.{e['page']})")
    listed = {e.get("file") for e in toc}
    for name in have:
        if name not in listed:
            errors.append(f"warning: {name} is not in the TOC of _format.yaml")
    # page coverage
    claimed = defaultdict(list)
    for p, s in sections:
        for pg in s.get("pages") or []:
            claimed[pg].append(p.name)
    first = min((e["page"] for e in toc), default=1)
    last = max(claimed, default=first)
    for pg in range(first, last + 1):
        if pg not in claimed:
            errors.append(f"warning: printed page {pg} is not claimed by any section (blank page?)")
    # numeric cross-check
    if pdf_dir is not None and not (pdf_dir / PDF.get(fmt, "?")).is_file():
        errors.append(f"--pdf-dir: {pdf_dir / PDF.get(fmt, '?')} not found ({meta.get('url')}); offsets not compared")
    elif pdf_dir is not None:
        pdf = pdf_dir / PDF[fmt]
        shift = int(meta.get("page_offset", 0))
        for pg in sorted(claimed):
            printed = page_offsets(pdf, pg + shift)
            ours = set().union(*(section_offsets(have[n]) for n in claimed[pg]))
            missing = sorted(printed - ours)
            if missing:
                errors.append(f"p.{pg} ({', '.join(claimed[pg])}): offsets printed but not transcribed: "
                              + " ".join(f"+{n}" for n in missing))
    n_err = sum(1 for e in errors if not e.startswith("warning:"))
    print(f"== {fmt}: {len(sections)} sections, {n_err} errors, {len(errors) - n_err} warnings")
    for e in errors:
        if verbose or not e.startswith("warning:"):
            print("  " + e)
    return n_err, len(errors) - n_err


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pdf-dir", type=Path, help="directory with the PDFs for the numeric cross-check")
    ap.add_argument("--format", help="check one format only")
    ap.add_argument("-v", "--verbose", action="store_true", help="also print warnings")
    a = ap.parse_args()
    root = dstdoc.data_root()
    total = 0
    for fdir in sorted(d for d in root.iterdir() if (d / "_format.yaml").exists()):
        if a.format and fdir.name != a.format:
            continue
        total += check_format(fdir, a.pdf_dir, a.verbose)[0]
    sys.exit(1 if total else 0)


if __name__ == "__main__":
    main()
