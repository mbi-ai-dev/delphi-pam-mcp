"""Unit tests on synthetic Patchy/Fortran snippets covering the quirks seen in DELPHI code."""

import textwrap
from pathlib import Path

import pytest

from delphi_pam_mcp import docs
from delphi_pam_mcp.fortran import parse_common, scan, statements
from delphi_pam_mcp.indexer import build, condition_active
from delphi_pam_mcp.patchy import parse_directive, parse_file


def car(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / name
    p.write_text(textwrap.dedent(text).lstrip("\n"))
    return p


# -- directives ---------------------------------------------------------------------------
@pytest.mark.parametrize("line,kw,names,opts,comment", [
    ("+KEEP,AACBSD.         BEAM SPOT DEFAULTS.", "KEEP", ["AACBSD"], {}, "BEAM SPOT DEFAULTS."),
    ("+KEEP, PSDSTYPE", "KEEP", ["PSDSTYPE"], {}, ""),
    ("+cde, phcde.", "CDE", ["PHCDE"], {}, ""),
    ("+CDE,PHCMAS,PXCEPS.", "CDE", ["PHCMAS", "PXCEPS"], {}, ""),
    ("+CDE,EVIOTD.!Vdcommon", "CDE", ["EVIOTD"], {}, "!Vdcommon"),
    ("+CDE,UXLINK,UXCDIV,UXCOM.UX26.CARP=UXCDES.", "CDE", ["UXLINK", "UXCDIV", "UXCOM"], {}, "UX26.CARP=UXCDES."),
    ("+SEQ, CFORVEC, T=PASS.", "SEQ", ["CFORVEC"], {"T": ["PASS"]}, ""),
    ("+SELF,IF=UNIX,VAXVMS.", "SELF", [], {"IF": ["UNIX", "VAXVMS"]}, ""),
    ("+SELF,IF=IBMVM,IF=-VSOLD.", "SELF", [], {"IF": ["IBMVM", "-VSOLD"]}, ""),
    ("+DECK , EXBDCA, IF=-HPUX , IF=-IBMRT.", "DECK", ["EXBDCA"], {"IF": ["-HPUX", "-IBMRT"]}, ""),
    ("+PAM,11,T=A,C, R=PHDSTCDE, IF=UNIX.  (DELPHI_PAM)/phdstxx.car", "PAM", ["11"],
     {"T": ["A", "C"], "R": ["PHDSTCDE"], "IF": ["UNIX"]}, "(DELPHI_PAM)/phdstxx.car"),
    ("+REP, P=ERICHCDE, D=BLANK, C=470.", "REP", [], {"P": ["ERICHCDE"], "D": ["BLANK"], "C": ["470"]}, ""),
])
def test_directive(line, kw, names, opts, comment):
    d = parse_directive(line, 1)
    assert d.keyword == kw
    assert d.names == names
    assert d.options == opts
    assert d.comment == comment


def test_bare_plus_is_not_a_directive():
    assert parse_directive("+", 1) is None
    assert parse_directive("+++", 1) is None


# -- structure ------------------------------------------------------------------------------
SAMPLE = """
+PATCH, LICENSE.
C SPDX-License-Identifier: GPL-3.0-or-later
+TITLE.
C Sample Program  Version 1.0
+PATCH,MAIN.======================
+DECK,MAIN.
      PROGRAM MAIN
+CDE, CONST.
      CALL WORK(1)
      END
+DECK,WORK.
      SUBROUTINE WORK(N)
*     Name  :  WORK
*     Task  :  Does the work for N items.
+CDE, CONST.
      INTEGER N
      REAL V(10)
      X = LEN2(N) + V(2)
+SELF,IF=IBMVM.
      CALL IBMONLY
+SELF.
      IF (N.GT.0) CALL HFILL(1,X,0.,1.)
      END
      FUNCTION LEN2(N)
      LEN2 = 2*N
      END
+PATCH,CDES.
+KEEP,CONST.   Constants
      REAL PI
      COMMON /CONST/ PI, TWOPI(2)
+PATCH,FIX.
+REP,MAIN,WORK,4.   fix the call
      CALL WORK(2)
+EOD
this is ignored
"""


def test_structure(tmp_path):
    cf = parse_file(car(tmp_path, "s.car", SAMPLE))
    assert [p.name for p in cf.patches] == ["LICENSE", "MAIN", "CDES", "FIX"]
    assert cf.title == "Sample Program  Version 1.0"
    decks = {d.name: d for d in cf.decks}
    assert set(decks) >= {"MAIN", "WORK"}
    assert decks["WORK"].patch == "MAIN"
    assert [k.name for k in cf.keeps] == ["CONST"]
    assert len(cf.corrections) == 1
    c = cf.corrections[0]
    assert (c.op, c.target_patch, c.target_deck, c.line1) == ("REP", "MAIN", "WORK", 4)
    # conditional region recorded
    assert decks["WORK"].conditions and decks["WORK"].conditions[0][0] == "IBMVM"
    # nothing after +EOD belongs to a segment
    assert all("ignored" not in s.text for s in cf.segments)


def test_fortran_scan(tmp_path):
    cf = parse_file(car(tmp_path, "s.car", SAMPLE))
    work = next(d for d in cf.decks if d.name == "WORK")
    sc = scan(statements(work.code_lines()))
    assert [(r.name, r.kind) for r in sc.routines] == [("WORK", "SUBROUTINE"), ("LEN2", "FUNCTION")]
    calls = {(c.name, c.condition) for c in sc.calls[0]}
    assert ("IBMONLY", "IBMVM") in calls
    assert ("HFILL", None) in calls  # IF (...) CALL X
    cands = {c.name for c in sc.candidate_funcs[0]}
    assert "LEN2" in cands and "V" in cands  # V is filtered later as an array
    assert "V" in sc.arrays[0]


def test_continuation_after_cde_is_not_joined():
    lines = [(1, "      SUBROUTINE EXCINI", None), (2, None, None),
             (3, "     +, DIV12(NS)", None), (4, "      CALL FOO", None)]
    st = statements(lines)
    assert [s.text for s in st] == ["SUBROUTINE EXCINI", "CALL FOO"]


def test_tab_and_continuation():
    lines = [(1, "\tCALL FOO(A,", None), (2, "\t1 B)", None), (3, "      x = 'CALL BAR'", None)]
    st = statements(lines)
    assert st[0].text == "CALL FOO(A, B)"
    assert "BAR" not in st[1].text  # strings are blanked


def test_common_parsing():
    assert parse_common("COMMON /A/ X(3),Y /B/ Z") == [("A", ["X", "Y"]), ("B", ["Z"])]
    assert parse_common("COMMON // W") == [("", ["W"])]


def test_condition_active():
    assert condition_active("UNIX")
    assert condition_active("LINUX,DARWIN")
    assert not condition_active("IBMVM")
    assert condition_active("-FITDST")
    assert not condition_active("VAXVMS,ALPHAVMS")
    assert condition_active("*LINUX")


def test_docs_fields():
    block = [
        "************************************************************************",
        "*     Name           :  JETKAL                                         *",
        "*     Called by      :  APMC                                           *",
        "*     Author         :  Anders W. Borgland                             *",
        "*     Task           :  Transform particle id from the Jetset          *",
        "*                       convention to the one used by KAL.             *",
        "************************************************************************",
    ]
    d = docs.parse_block(block)
    assert d.fields["author"] == "Anders W. Borgland"
    assert d.fields["called_by"] == "APMC"
    assert d.summary == "Transform particle id from the Jetset convention to the one used by KAL."


def test_docs_jetset_style():
    d = docs.parse_block(["C...Purpose: to connect a sequence of partons with colour flow indices,",
                          "C...as required for subsequent shower evolution."])
    assert d.summary.endswith("shower evolution.")


# -- end to end index ------------------------------------------------------------------------
OTHER = """
+PATCH,LIB.
+DECK,WORK.
      SUBROUTINE WORK(N)
      END
+DECK,HELPER.
      SUBROUTINE HELPER
      CALL WORK(3)
      END
"""


def test_index_resolution(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    car(src, "a.car", SAMPLE)
    car(src, "b.car", OTHER)
    db = tmp_path / "t.sqlite"
    build(src, db, verbose=False)
    import sqlite3
    con = sqlite3.connect(db)
    rows = dict(con.execute(
        "SELECT f.name || ':' || c.callee || ':' || c.kind, c.resolution FROM calls c JOIN segments s ON s.id=c.segment_id"
        " JOIN files f ON f.id=s.file_id").fetchall())
    assert rows["a.car:WORK:call"] == "same_file"  # MAIN calls its own file's WORK
    assert rows["b.car:WORK:call"] == "same_file"
    assert rows["a.car:LEN2:func"] == "unique"
    assert rows["a.car:HFILL:call"] == "external"
    assert "a.car:V:func" not in rows  # array access is not a call
    inc = con.execute("SELECT resolution FROM includes WHERE keep_name='CONST'").fetchall()
    assert inc and all(r[0] == "unique" for r in inc)
    corr = con.execute("SELECT target_segment_id IS NOT NULL, n_targets FROM corrections").fetchone()
    assert corr == (1, 1)


def test_raw_text_tools(tmp_path):
    from delphi_pam_mcp.db import Index

    src = tmp_path / "src"
    src.mkdir()
    car(src, "a.car", SAMPLE)
    car(src, "b.car", OTHER)
    db = tmp_path / "t.sqlite"
    build(src, db, verbose=False)
    idx = Index(db)

    # hits are placed in patch/deck and routine, with file line numbers
    out = idx.grep(r"CALL\s+WORK")
    assert out.startswith("3 matching lines in 2 files")
    assert "deck a.car:MAIN/MAIN (MAIN)\n       9| " in out
    assert "correction a.car:FIX/REP\n      33| " in out
    assert "deck b.car:LIB/HELPER (HELPER)\n       7| " in out
    assert "deck a.car:MAIN/WORK (LEN2)\n      25| " in idx.grep("LEN2 =", regex=False, file="a")
    assert "keep a.car:CDES/CONST\n      30| " in idx.grep("/CONST/")
    assert "car a.car:FIX\n      35| this is ignored" in idx.grep("ignored")  # after +EOD, in no segment
    assert "Task" not in idx.grep("work", file="a.car", code_only=True)
    ctx = idx.grep("IBMONLY", context=1)
    assert "19- +SELF,IF=IBMVM." in ctx and "20| " in ctx and "21- +SELF." in ctx
    assert idx.grep("SUBROUTINE", limit=1).startswith("3 matching lines in 2 files; showing the first 1")
    assert idx.grep("(").startswith("Bad regular expression")
    assert idx.grep("x", file="zz*").startswith("No file")

    out = idx.get_patch("MAIN")
    assert out.splitlines()[0].startswith("patch a.car:MAIN  lines 5-26")
    assert "2 decks: MAIN@6 WORK@11" in out and "    26|       END" in out
    page = idx.get_patch("MAIN", offset=3, max_lines=2)
    assert "     8| +CDE, CONST." in page and "decks:" not in page and "(offset=5)" in page

    out = idx.read_file("a", 12, 14)
    assert out.splitlines()[0] == "a.car lines 12-14 of 35; line 12 is in deck a.car:MAIN/WORK (WORK)"
    assert "    14| *     Task  :  Does the work for N items." in out
    assert "(start=3)" in idx.read_file("a.car", 1, 10, max_lines=2)
    assert "has only" in idx.read_file("a", 99)


def test_cache_per_source_version(tmp_path, monkeypatch):
    import json
    import os
    import time

    from delphi_pam_mcp import cache
    from delphi_pam_mcp.db import Index

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("DELPHI_PAM_DB", raising=False)
    monkeypatch.delenv("DELPHI_PAM_LABEL", raising=False)
    store = cache.Store(tmp_path / "state")
    # two releases with the same dstana sources, one with different ones, one plain install
    rel = tmp_path / "releases"
    v1, v2, v3 = (rel / v / "dstana" / "270826" / "src" / "car" for v in ("v01072026-1", "v30092026-1", "v01102026"))
    plain = tmp_path / "opt" / "delphi"
    for d, text in ((v1, SAMPLE), (v2, SAMPLE), (v3, OTHER), (plain, SAMPLE)):
        d.mkdir(parents=True)
        car(d, "a.car", text)
    (rel / "latest").symlink_to("v30092026-1")
    latest = rel / "latest" / "dstana" / "270826" / "src" / "car"

    assert cache.source_label(latest) == "v30092026-1 dstana/270826"
    assert cache.source_label(plain) == str(plain.resolve())
    # identical content shares one index, wherever it is installed
    assert cache.cache_db(v1) == cache.cache_db(v2) == cache.cache_db(latest) == cache.cache_db(plain)
    assert cache.cache_db(v3) != cache.cache_db(v1)

    db1, built = cache.ensure_db(v1, store=store, verbose=False)
    assert built is not None
    assert cache.ensure_db(latest, store=store, verbose=False)[1] is None  # reused
    monkeypatch.setenv("DELPHI_PAM_LABEL", "my-install")
    assert cache.ensure_db(plain, store=store, verbose=False)[1] is None
    monkeypatch.delenv("DELPHI_PAM_LABEL")
    sources = json.loads(cache._meta(db1, "sources"))
    assert sources == {str(v1): "v01072026-1 dstana/270826", str(v2): "v30092026-1 dstana/270826",
                       str(plain.resolve()): "my-install"}
    assert "v30092026-1 dstana/270826 (" in Index(db1).overview().splitlines()[0]

    # another version gets its own index; both stay usable side by side
    db3, built = cache.ensure_db(v3, store=store, verbose=False)
    assert built is not None and db3 != db1 and db1.exists()
    assert [r["path"] for r in cache.list_indexes()] == [db3, db1]
    assert cache.cache_db() == db3  # without sources: the last one used

    # an edited source makes a new version; the content key is remembered per path/size/mtime
    car(v3, "a.car", OTHER + "C changed\n")
    assert cache.cache_db(v3) != db3
    assert len(json.loads((tmp_path / "cache" / "delphi-pam" / "keys.json").read_text())) == 5

    # indexes unused for DELPHI_PAM_CACHE_DAYS are pruned, never the one in use
    old = time.time() - 40 * 86400
    os.utime(db1, (old, old))
    os.utime(db3, (old, old))
    db1b, _ = cache.ensure_db(v1, store=store, verbose=False)  # touches db1 again
    assert db1b == db1 and db1.exists() and not db3.exists()
    monkeypatch.setenv("DELPHI_PAM_CACHE_DAYS", "0")
    assert cache.prune(verbose=False) == [db1]


def test_cache_rebuild_and_store(tmp_path, monkeypatch):
    import os
    import sqlite3

    from delphi_pam_mcp.cache import Store, ensure_db
    from delphi_pam_mcp.db import Index

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    src = tmp_path / "src"
    src.mkdir()
    car(src, "a.car", SAMPLE)
    db, store = tmp_path / "cache" / "t.sqlite", Store(tmp_path / "state")
    assert ensure_db(src, db, store, verbose=False)[1] is not None  # built
    assert ensure_db(src, db, store, verbose=False)[1] is None      # reused

    # notes go to the store and survive a rebuild from scratch
    idx = Index(db, store)
    assert idx.annotate("WORK", "checked by hand").startswith("Note stored")
    idx.con.close()
    store.add_summary(key="a.car:MAIN:deck:MAIN", model="m", prompt_version="v1",
                      source_sha1="x", summary="main program", details="", created="now")
    db.unlink()
    assert ensure_db(src, db, store, verbose=False)[1] is not None
    con = sqlite3.connect(db)
    assert con.execute("SELECT text FROM annotations").fetchall() == [("checked by hand",)]
    assert con.execute("SELECT count(*) FROM docs_fts WHERE docs_fts MATCH 'hand'").fetchone() == (1,)

    # a store written elsewhere (another node) is loaded without a rebuild
    store.add_annotation(key="a.car:MAIN:deck:MAIN", text="second note", author="agent", created="now")
    assert ensure_db(src, db, store, verbose=False)[1] is None
    assert con.execute("SELECT count(*) FROM annotations").fetchone() == (2,)

    # a touched but unchanged source file does not, a changed one does trigger a rebuild
    p = src / "a.car"
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    assert ensure_db(src, db, store, verbose=False)[1] is None
    p.write_text(p.read_text() + "C changed\n")
    assert ensure_db(src, db, store, verbose=False)[1] is not None
