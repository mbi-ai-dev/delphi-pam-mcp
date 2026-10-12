"""Where the indexes live and when they are rebuilt.

The SQLite indexes are a cache in $XDG_CACHE_HOME/delphi-pam (fallback /tmp/$USER/delphi-pam,
not ~/.cache, which is on AFS on lxplus), one per source version: an index is named after a
hash of the source files' names and contents, so every DELPHI release or install with the
same sources shares it, wherever it is installed, and different versions can be used in
parallel. The hash is remembered per (resolved path, sizes, mtimes) in keys.json, so the
files are only read again when they change. A fingerprint of the content hash, the indexer
code, the externals CSV and the DST descriptions (data/dst) is stored in the index; a mismatch rebuilds it. Each index
records the source paths it served with a version label (from the path, e.g.
"v30092026-1 dstana/270826", or $DELPHI_PAM_LABEL). Indexes not used for
$DELPHI_PAM_CACHE_DAYS (default 30) days are deleted. $DELPHI_PAM_DB names one explicit
index file instead.

What cannot be rebuilt, LLM summaries and agent notes, is kept as JSON lines in the state
directory ($DELPHI_PAM_STATE, else $XDG_DATA_HOME/delphi-pam or ~/.local/share/delphi-pam)
and loaded into every index.
"""

from __future__ import annotations

import fcntl
import getpass
import hashlib
import json
import os
import sqlite3
import sys
import time
from importlib import resources
from pathlib import Path

from . import dstdoc, indexer
from .labels import source_label

_INDEXER_CODE = ("indexer.py", "patchy.py", "fortran.py", "docs.py", "dstdoc.py", "dstrefs.py")
SUMMARY_FIELDS = ("key", "model", "prompt_version", "source_sha1", "summary", "details", "created")
ANNOTATION_FIELDS = ("key", "text", "author", "created")
_KEYS_MAX = 200  # entries kept in keys.json


def cache_dir() -> Path:
    # not the XDG default ~/.cache: on lxplus the home directory is on AFS
    base = os.environ.get("XDG_CACHE_HOME") or f"/tmp/{getpass.getuser()}"
    return Path(base) / "delphi-pam"


def cache_db(src: Path | None = None) -> Path:
    """The index for the sources in `src`: $DELPHI_PAM_DB if set, else the cached index of
    their content. Without sources, the most recently used index in the cache."""
    env = os.environ.get("DELPHI_PAM_DB")
    if env:
        return Path(env)
    if src is not None:
        return cache_dir() / f"{source_key(src)}.sqlite"
    indexes = sorted(cache_dir().glob("*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
    return indexes[0] if indexes else cache_dir() / "no-index.sqlite"


def ensure_parent(db: Path) -> None:
    """Create the directory of the index database and check that it is writable."""
    parent = db.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise OSError(f"cannot create index directory {parent}: {e.strerror or e}; "
                      "set DELPHI_PAM_DB or XDG_CACHE_HOME to a writable location") from e
    if not os.access(parent, os.W_OK | os.X_OK):
        raise PermissionError(f"index directory {parent} is not writable; "
                              "set DELPHI_PAM_DB or XDG_CACHE_HOME to a writable location")


def source_key(src: Path) -> str:
    """Hash of the source files' names and contents (16 hex digits)."""
    files = indexer._source_files(src)
    sig = hashlib.sha1(json.dumps(
        [str(src.resolve())] + [[p.name, p.stat().st_size, p.stat().st_mtime_ns] for p in files]).encode()).hexdigest()
    memo = cache_dir() / "keys.json"
    try:
        keys = json.loads(memo.read_text())
    except (OSError, ValueError):
        keys = {}
    if sig in keys:
        return keys[sig]
    h = hashlib.sha1()
    for p in files:
        h.update(p.name.encode() + b"\0" + p.read_bytes() + b"\0")
    keys[sig] = key = h.hexdigest()[:16]
    try:  # a lost update only means hashing again
        memo.parent.mkdir(parents=True, exist_ok=True)
        tmp = memo.with_name(f"keys.json.tmp{os.getpid()}")
        tmp.write_text(json.dumps(dict(list(keys.items())[-_KEYS_MAX:])))
        os.replace(tmp, memo)
    except OSError:
        pass
    return key


def _log(*a):
    print(*a, file=sys.stderr, flush=True)


class Store:
    """Append-only JSONL files with the summaries and annotations."""

    FILES = {"summaries": "summaries.jsonl", "annotations": "annotations.jsonl"}

    def __init__(self, path: Path | str | None = None):
        if path is None:
            path = os.environ.get("DELPHI_PAM_STATE") or (
                Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "delphi-pam")
        self.dir = Path(path)

    def _append(self, table: str, row: dict):
        self.dir.mkdir(parents=True, exist_ok=True)
        # one write() per line in append mode, so concurrent writers do not interleave
        with open(self.dir / self.FILES[table], "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def add_summary(self, **row):
        self._append("summaries", {k: row.get(k) for k in SUMMARY_FIELDS})

    def add_annotation(self, **row):
        self._append("annotations", {k: row.get(k) for k in ANNOTATION_FIELDS})

    def read(self, table: str) -> list[dict]:
        path = self.dir / self.FILES[table]
        if not path.exists():
            return []
        rows = []
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                _log(f"warning: {path}:{n}: not valid JSON, skipped")
        return rows

    def stamp(self) -> str:
        parts = []
        for name in self.FILES.values():
            p = self.dir / name
            st = p.stat() if p.exists() else None
            parts.append([name, st.st_size, st.st_mtime_ns] if st else [name])
        return json.dumps(parts)

    def load_into(self, con: sqlite3.Connection):
        """Replace the summaries and annotations tables with the store's contents."""
        stamp = self.stamp()
        con.execute("DELETE FROM summaries")
        # later lines win (re-summarised units)
        con.executemany("INSERT OR REPLACE INTO summaries VALUES(?,?,?,?,?,?,?)",
                        [tuple(r.get(k) for k in SUMMARY_FIELDS) for r in self.read("summaries")])
        con.execute("DELETE FROM annotations")
        con.executemany("INSERT INTO annotations(key, text, author, created) VALUES(?,?,?,?)",
                        [tuple(r.get(k) for k in ANNOTATION_FIELDS) for r in self.read("annotations")])
        con.execute("INSERT OR REPLACE INTO meta VALUES('store', ?)", (stamp,))


def fingerprint(key: str) -> str:
    """Identity of an index: the sources' content key and everything the index is built with."""
    h = hashlib.sha1(indexer.SCHEMA_VERSION.encode())
    h.update(key.encode())
    pkg = Path(__file__).parent
    for name in _INDEXER_CODE:
        h.update((pkg / name).read_bytes())
    h.update(resources.files("delphi_pam_mcp").joinpath("data/externals.csv").read_bytes())
    root = dstdoc.data_root()
    for p in dstdoc.source_files(root):  # the curated DST content descriptions
        h.update(str(p.relative_to(root)).encode() + b"\0" + p.read_bytes())
    return h.hexdigest()


def _meta(db: Path, key: str) -> str | None:
    if not db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            r = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    return r[0] if r else None


def ensure_db(src: Path, db: Path | None = None, store: Store | None = None,
              force: bool = False, verbose: bool = True, label: str | None = None) -> tuple[Path, dict | None]:
    """Make sure `db` (default: the cached index of `src`) is an up-to-date index of `src`
    with the store loaded; unused cached indexes are pruned.

    Returns the database path and the build statistics (None if the index was reused)."""
    if not src.is_dir():
        raise FileNotFoundError(f"DELPHI source directory {src} does not exist")
    explicit = db is not None or bool(os.environ.get("DELPHI_PAM_DB"))
    db = db or cache_db(src)
    store = store or Store()
    ensure_parent(db)
    fp = fingerprint(source_key(src))
    path, label = str(src.resolve()), label or source_label(src)
    stats = None
    # one builder at a time; others wait and then reuse its result
    with open(db.with_name(db.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if force or _meta(db, "fingerprint") != fp:
            if verbose:
                _log(f"delphi-pam: building index of {src} ({label}) -> {db}")
            stats = indexer.build(src, db, verbose=verbose, store=store,
                                  meta={"fingerprint": fp, "sources": json.dumps({path: label})})
            if verbose:
                _log(f"delphi-pam: index built in {stats['seconds']} s")
        else:
            sources = json.loads(_meta(db, "sources") or "{}")
            reload_store = _meta(db, "store") != store.stamp()
            if sources.get(path) != label or reload_store:
                con = sqlite3.connect(db)
                try:
                    if reload_store:
                        store.load_into(con)
                        indexer.refresh_note_fts(con)
                    # the same content can be served from several releases or installs
                    con.execute("INSERT OR REPLACE INTO meta VALUES('sources', ?)",
                                (json.dumps({**sources, path: label}),))
                    con.commit()
                finally:
                    con.close()
        os.utime(db)  # last use, for pruning
    if not explicit:
        prune(keep=db, verbose=verbose)
    return db, stats


def _cache_days() -> float:
    try:
        return float(os.environ.get("DELPHI_PAM_CACHE_DAYS", 30))
    except ValueError:
        return 30


def prune(keep: Path | None = None, days: float | None = None, verbose: bool = True) -> list[Path]:
    """Delete cached indexes not used for `days` days (and stale build leftovers)."""
    days = _cache_days() if days is None else days
    now, removed = time.time(), []
    d = cache_dir()
    for p in list(d.glob("*.sqlite")) + list(d.glob("*.sqlite.tmp*")):
        try:
            age = (now - p.stat().st_mtime) / 86400
        except OSError:
            continue
        if p == keep or age < (1 if ".tmp" in p.name else days):
            continue
        # a server that still has it open keeps reading it until it exits
        for q in (p, p.with_name(p.name + ".lock")):
            q.unlink(missing_ok=True)
        removed.append(p)
        if verbose:
            _log(f"delphi-pam: removed {p.name}, unused for {age:.0f} days")
    return removed


def list_indexes() -> list[dict]:
    """The cached indexes, most recently used first."""
    out = []
    for p in sorted(cache_dir().glob("*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True):
        st = p.stat()
        out.append({"path": p, "size_mb": st.st_size / 1e6, "used": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
                    "built": _meta(p, "built"), "sources": json.loads(_meta(p, "sources") or "{}")})
    return out
