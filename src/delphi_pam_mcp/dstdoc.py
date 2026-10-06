"""DST content descriptions: load the curated YAML transcriptions in data/dst into the index.

data/dst/<format>/_format.yaml holds the note's metadata and table of contents, and every
other YAML file one section of the note (pilot blocklet, bank, PA extra-module, intro text);
see data/dst/README.md for the schema. Word offsets are those of the notes, which are the
offsets used in code: word +n of a module at L is Q(L+n), of a blocklet at IADDR IPILOT(IADDR+n).
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path

import yaml

SCHEMA = """
CREATE TABLE dst_formats(
  format TEXT PRIMARY KEY, title TEXT, note TEXT, version TEXT, date TEXT, author TEXT,
  data TEXT, url TEXT, sha256 TEXT, page_offset INT);
CREATE TABLE dst_sections(
  id INTEGER PRIMARY KEY, format TEXT, toc TEXT, kind TEXT, name TEXT, qual TEXT, title TEXT,
  ident TEXT, parent TEXT, pages TEXT, access TEXT, header TEXT, notes TEXT, text TEXT, file TEXT);
-- data words; group_path is '' for fixed offsets, else the repeated group(s) (' / '-joined)
CREATE TABLE dst_words(
  id INTEGER PRIMARY KEY, section_id INT, seq INT, variant TEXT, group_path TEXT, group_count TEXT,
  off INT, off_to INT, cond TEXT, versions TEXT, text TEXT, bits TEXT, vals TEXT);
CREATE TABLE dst_links(section_id INT, seq INT, off INT, expr TEXT, text TEXT);
CREATE TABLE dst_status(section_id INT, seq INT, bits TEXT, text TEXT, vals TEXT, cond TEXT);
-- code -> DST word references found by dstrefs (heuristic: provenance 'inferred')
CREATE TABLE dst_refs(
  id INTEGER PRIMARY KEY, segment_id INT, routine_id INT, line INT, target TEXT, section_id INT,
  off INT, off_to INT, expr TEXT, how TEXT);
CREATE VIRTUAL TABLE dst_fts USING fts5(
  key UNINDEXED, section_id UNINDEXED, off UNINDEXED, text, tokenize='porter unicode61');
"""

INDEXES = """
CREATE INDEX dsts_name ON dst_sections(name);
CREATE INDEX dstw_sec ON dst_words(section_id, off);
CREATE INDEX dstr_sec ON dst_refs(section_id, off);
CREATE INDEX dstr_rt ON dst_refs(routine_id);
CREATE INDEX dstr_seg ON dst_refs(segment_id);
"""

KINDS = ("text", "blocklet", "bank", "pa_module", "sub_bank")
SECTION_KEYS = {"format", "toc", "kind", "name", "title", "id", "parent", "pages", "access", "header",
                "links", "status_bits", "variants", "notes", "text"}
WORD_KEYS = {"off", "to", "text", "bits", "values", "cond", "versions", "unit", "notes"}
GROUP_KEYS = {"group", "count", "words", "cond", "versions", "notes"}
BIT_KEYS = {"bits", "text", "values", "cond", "versions"}
_VERSIONS_RE = re.compile(r"^(all|[<>]=?\s*\d+\.\d+|=?\s*\d+\.\d+|\d+\.\d+\s*-\s*\d+\.\d+)$")
_BITS_RE = re.compile(r"^(\d+)(?:\s*-\s*(\d+))?$")


def data_root() -> Path:
    return Path(__file__).parent / "data" / "dst"


def source_files(root: Path | None = None) -> list[Path]:
    """All YAML files of the DST descriptions (they feed the index fingerprint)."""
    root = root or data_root()
    return sorted(root.glob("*/*.yaml")) if root.is_dir() else []


class _Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """Safe loader where only true/false are booleans: YAML 1.1 also reads on/off/yes/no
    as booleans, which would turn the key `off:` into False."""


_Loader.yaml_implicit_resolvers = {
    k: [(tag, rx) for tag, rx in v if tag != "tag:yaml.org,2002:bool"]
    for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()}
_Loader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
                              list("tTfF"))


def _load_yaml(path: Path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)


def read_format(fdir: Path) -> tuple[dict, list[tuple[Path, dict]], list[str]]:
    """(format metadata, [(path, section)], load errors) of one format directory."""
    errors = []
    meta = _load_yaml(fdir / "_format.yaml")
    sections = []
    for p in sorted(fdir.glob("*.yaml")):
        if p.name == "_format.yaml":
            continue
        try:
            d = _load_yaml(p)
        except yaml.YAMLError as e:
            errors.append(f"{p.name}: invalid YAML: {e}")
            continue
        if not isinstance(d, dict):
            errors.append(f"{p.name}: not a mapping")
            continue
        sections.append((p, d))
    return meta, sections, errors


def bit_range(spec) -> tuple[int, int] | None:
    m = _BITS_RE.match(str(spec).strip())
    if not m:
        return None
    a = int(m.group(1))
    return a, int(m.group(2) or a)


def iter_words(words, path=(), counts=()):
    """Yield (group path, group counts, word dict, group-level cond/versions) depth first."""
    for w in words or []:
        if isinstance(w, dict) and "group" in w:
            yield from iter_words(w.get("words"), path + (str(w["group"]),), counts + (str(w.get("count") or ""),))
        else:
            yield path, counts, w


def validate(sec: dict, fname: str = "") -> list[str]:
    """Problems of one section dict (empty if fine). Messages starting with 'warning:' are
    things the notes themselves print that way (overlapping bit ranges, LENGTH differing
    from the last word), to be checked against the page but not necessarily wrong."""
    err = []
    p = f"{fname}: " if fname else ""
    for k in ("format", "toc", "kind", "name", "title", "pages"):
        if sec.get(k) in (None, ""):
            err.append(f"{p}missing '{k}'")
    if sec.get("kind") not in KINDS:
        err.append(f"{p}kind {sec.get('kind')!r} not one of {KINDS}")
    for k in set(sec) - SECTION_KEYS:
        err.append(f"{p}unknown key {k!r}")
    pages = sec.get("pages") or []
    if not isinstance(pages, list) or not all(isinstance(x, int) for x in pages):
        err.append(f"{p}pages must be a list of printed page numbers")
    if sec.get("kind") == "text":
        if not sec.get("text"):
            err.append(f"{p}text section without 'text'")
        return err
    variants = sec.get("variants") or []
    if not variants and not sec.get("links") and not sec.get("notes"):
        err.append(f"{p}no variants/words")
    for vi, v in enumerate(variants):
        vs = str(v.get("versions") or "all")
        if not _VERSIONS_RE.match(vs):
            err.append(f"{p}variant {vi}: bad versions {vs!r}")
        _check_words(v.get("words") or [], f"{p}variant {vs}", err)
    for b in sec.get("status_bits") or []:
        if bit_range(b.get("bits")) is None:
            err.append(f"{p}status bits {b.get('bits')!r} not 'n' or 'n-m'")
    for ln in sec.get("links") or []:
        if not isinstance(ln, dict) or ("off" not in ln and "expr" not in ln) or not ln.get("text"):
            err.append(f"{p}link entry needs off or expr, and text: {ln!r}")
        elif "off" in ln and not isinstance(ln["off"], int):
            err.append(f"{p}link off {ln['off']!r} is not an integer")
    hdr = sec.get("header") or {}
    length = str(hdr.get("length") or "").strip()
    if length.isdigit() and variants:
        top = [w.get("to") or w.get("off") for w in (variants[-1].get("words") or [])
               if isinstance(w, dict) and "group" not in w and isinstance(w.get("off"), int)]
        if top and max(top) != int(length):
            err.append(f"warning: {p}LENGTH {length} but last word of variant {variants[-1].get('versions') or 'all'} is +{max(top)}")
    return err


def _check_words(words, where: str, err: list[str], depth=0):
    seen = {}
    prev = 0
    for w in words:
        if not isinstance(w, dict):
            err.append(f"{where}: word entry is not a mapping: {w!r}")
            continue
        if "group" in w:
            for k in set(w) - GROUP_KEYS:
                err.append(f"{where}: group {w['group']!r}: unknown key {k!r}")
            _check_words(w.get("words") or [], f"{where} / {w['group']}", err, depth + 1)
            continue
        for k in set(w) - WORD_KEYS:
            err.append(f"{where}: +{w.get('off')}: unknown key {k!r}")
        off = w.get("off")
        if not isinstance(off, int) or off < 0:
            err.append(f"{where}: bad offset {off!r} ({str(w.get('text'))[:40]!r})")
            continue
        if not w.get("text"):
            err.append(f"{where}: +{off}: no text")
        to = w.get("to")
        if to is not None and (not isinstance(to, int) or to < off):
            err.append(f"{where}: +{off}: bad 'to' {to!r}")
        key = (off, str(w.get("cond") or ""), str(w.get("versions") or ""))
        if key in seen:
            err.append(f"{where}: +{off} appears twice (add cond: or versions: to tell the meanings apart)")
        seen[key] = 1
        if off < prev and not w.get("cond"):
            err.append(f"warning: {where}: +{off} after +{prev} (offsets not increasing)")
        prev = max(prev, to or off)
        ranges = []
        for b in w.get("bits") or []:
            for k in set(b) - BIT_KEYS:
                err.append(f"{where}: +{off}: bits: unknown key {k!r}")
            r = bit_range(b.get("bits"))
            if r is None or not (1 <= r[0] <= r[1] <= 32):
                err.append(f"{where}: +{off}: bad bit range {b.get('bits')!r}")
                continue
            if not b.get("cond") and not b.get("versions"):
                for a, z in ranges:
                    if r[0] <= z and a <= r[1]:
                        err.append(f"warning: {where}: +{off}: bits {b.get('bits')} overlap {a}-{z}")
                ranges.append(r)


def qualname(sec: dict) -> str:
    """PA.MAIN for modules and sub-banks, PILOT(SOS).DAS for status-record blocklets, else the name."""
    name = str(sec["name"]).upper()
    parent = str(sec.get("parent") or "").upper()
    if sec.get("kind") in ("pa_module", "sub_bank") and parent:
        return f"{parent}.{name}"
    if sec.get("kind") == "blocklet" and parent not in ("", "PILOT"):
        return f"{parent}.{name}"
    return name


def _vals(v) -> str | None:
    if not v:
        return None
    if isinstance(v, dict):
        return json.dumps({str(k): str(x) for k, x in v.items()}, ensure_ascii=False)
    return json.dumps(str(v), ensure_ascii=False)


def _vals_text(v) -> str:
    if not v:
        return ""
    if isinstance(v, dict):
        return "; ".join(f"{k} = {x}" for k, x in v.items())
    return str(v)


def load(con: sqlite3.Connection, root: Path | None = None, verbose: bool = True) -> dict:
    """Fill the dst_* tables from the YAML files. Invalid files are reported and skipped,
    validation problems only reported (scripts/check_dst_docs.py lists them all)."""
    root = root or data_root()
    stats = {"formats": 0, "sections": 0, "words": 0, "problems": 0}
    if not root.is_dir():
        return stats
    for fdir in sorted(d for d in root.iterdir() if (d / "_format.yaml").exists()):
        try:
            meta, sections, errors = read_format(fdir)
        except (OSError, yaml.YAMLError) as e:
            print(f"delphi-pam: {fdir}/_format.yaml: {e}", file=sys.stderr)
            continue
        fmt = meta.get("format") or fdir.name
        con.execute("INSERT OR REPLACE INTO dst_formats VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (fmt, meta.get("title"), meta.get("note"), str(meta.get("version") or ""), str(meta.get("date") or ""),
                     meta.get("author"), meta.get("data"), meta.get("url"), meta.get("sha256"),
                     meta.get("page_offset", 0)))
        stats["formats"] += 1
        for path, sec in sections:
            errors += validate(sec, path.name)
            if not sec.get("name") or sec.get("kind") not in KINDS:
                continue
            _insert_section(con, fmt, path, sec, stats)
        errors = [e for e in errors if not e.startswith("warning:")]
        stats["problems"] += len(errors)
        if errors and verbose:
            print(f"delphi-pam: {len(errors)} problem(s) in DST descriptions {fdir.name}/ "
                  "(run scripts/check_dst_docs.py)", file=sys.stderr)
    _build_fts(con)
    return stats


def _insert_section(con, fmt: str, path: Path, sec: dict, stats: dict):
    hdr = sec.get("header") or {}
    cur = con.execute(
        "INSERT INTO dst_sections(format, toc, kind, name, qual, title, ident, parent, pages, access, header,"
        " notes, text, file) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (fmt, str(sec.get("toc")), sec["kind"], str(sec["name"]).upper(), qualname(sec), sec.get("title"),
         None if sec.get("id") is None else str(sec["id"]), (str(sec["parent"]).upper() if sec.get("parent") else None),
         json.dumps(sec.get("pages") or []), sec.get("access"), json.dumps(hdr, ensure_ascii=False) if hdr else None,
         sec.get("notes"), sec.get("text"), f"{path.parent.name}/{path.name}"))
    sid = cur.lastrowid
    stats["sections"] += 1
    for i, ln in enumerate(sec.get("links") or []):
        if isinstance(ln, dict):
            off = ln.get("off")
            con.execute("INSERT INTO dst_links VALUES(?,?,?,?,?)",
                        (sid, i, off if isinstance(off, int) else None, ln.get("expr"), ln.get("text")))
    for i, b in enumerate(sec.get("status_bits") or []):
        con.execute("INSERT INTO dst_status VALUES(?,?,?,?,?,?)",
                    (sid, i, str(b.get("bits")), b.get("text"), _vals(b.get("values")), b.get("cond")))
    seq = 0
    for v in sec.get("variants") or []:
        vs = str(v.get("versions") or "all")
        for gpath, counts, w in _walk(v.get("words")):
            if not isinstance(w, dict) or not isinstance(w.get("off"), int):
                continue
            bits = [{"bits": str(b.get("bits")), "text": b.get("text"), "values": b.get("values"),
                     "cond": b.get("cond"), "versions": b.get("versions")} for b in w.get("bits") or []]
            bits = [{k: x for k, x in b.items() if x is not None} for b in bits]
            text = str(w.get("text") or "") + (f" [{w['unit']}]" if w.get("unit") else "")
            if w.get("notes"):
                text += f" ({w['notes']})"
            con.execute(
                "INSERT INTO dst_words(section_id, seq, variant, group_path, group_count, off, off_to, cond,"
                " versions, text, bits, vals) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (sid, seq, vs, " / ".join(gpath), " / ".join(c for c in counts if c), w["off"], w.get("to"),
                 w.get("cond"), w.get("versions"), text,
                 json.dumps(bits, ensure_ascii=False, default=str) if bits else None, _vals(w.get("values"))))
            seq += 1
            stats["words"] += 1


def _walk(words, path=(), counts=()):
    for w in words or []:
        if isinstance(w, dict) and "group" in w:
            g = str(w["group"])
            if w.get("cond"):
                g += f" ({w['cond']})"
            yield from _walk(w.get("words"), path + (g,), counts + (str(w.get("count") or ""),))
        else:
            yield path, counts, w


def word_key(fmt: str, qual: str, group_path: str, off: int) -> str:
    return f"{fmt}:{qual}" + (f"[{group_path}]" if group_path else "") + f"+{off}"


def _build_fts(con: sqlite3.Connection):
    con.execute("DELETE FROM dst_fts")
    rows = []
    for s in con.execute("SELECT id, format, qual, title, kind, notes, text, access FROM dst_sections").fetchall():
        sid, fmt, qual, title, kind, notes, text, access = s
        head = " ".join(x for x in (title, qual, access or "", notes or "", text or "") if x)
        rows.append((f"{fmt}:{qual}", sid, None, head))
        for off, expr, ltext in con.execute("SELECT off, expr, text FROM dst_links WHERE section_id=?", (sid,)):
            rows.append((f"{fmt}:{qual} link {off if off is not None else expr}", sid, None, f"{title}: link: {ltext}"))
        for bits, btext, vals in con.execute("SELECT bits, text, vals FROM dst_status WHERE section_id=?", (sid,)):
            rows.append((f"{fmt}:{qual} status bits {bits}", sid, None,
                         f"{title}: status bits {bits}: {btext} {_vals_text(json.loads(vals)) if vals else ''}"))
        for gp, off, wtext, bits, vals in con.execute(
                "SELECT group_path, off, text, bits, vals FROM dst_words WHERE section_id=? ORDER BY seq", (sid,)):
            parts = [f"{title}: {gp + ': ' if gp else ''}{wtext}"]
            if vals:
                parts.append(_vals_text(json.loads(vals)))
            for b in json.loads(bits) if bits else []:
                parts.append(f"bits {b.get('bits')}: {b.get('text') or ''} {_vals_text(b.get('values'))}")
            rows.append((word_key(fmt, qual, gp, off), sid, off, "\n".join(parts)))
    con.executemany("INSERT INTO dst_fts(key, section_id, off, text) VALUES(?,?,?,?)", rows)
