"""DST content descriptions: YAML loading/validation, the code -> bank word resolver, the tools."""

import textwrap
from pathlib import Path

import pytest

from delphi_pam_mcp import dstdoc
from delphi_pam_mcp.db import Index
from delphi_pam_mcp.indexer import build


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"))
    return path


def mini_dst(root: Path) -> Path:
    """A one-format description with a blocklet, two banks, DTOP's V0ID link and two PA modules."""
    f = root / "mini"
    write(f / "_format.yaml", """
        format: mini
        title: Mini DST
        note: TEST 1
        version: "1.0"
        page_offset: 2
        toc:
          - {toc: "2.01", title: Blocklet DANA (8.0), page: 1, file: 2.01_DANA.yaml}
          - {toc: "3.01", title: DTOP BANK, page: 2, file: 3.01_DTOP.yaml}
          - {toc: "3.04.01", title: PA extra-module MAIN(0), page: 3, file: 3.04.01_MAIN.yaml}
          - {toc: "3.04.02", title: PA extra-module TRAC(8), page: 3, file: 3.04.02_TRAC.yaml}
          - {toc: "3.10", title: V0ID BANK(22), page: 4, file: 3.10_V0ID.yaml}
        """)
    write(f / "2.01_DANA.yaml", """
        format: mini
        toc: "2.01"
        kind: blocklet
        name: DANA
        title: Blocklet DANA (8.0)
        id: "8.0"
        parent: PILOT
        pages: [1]
        variants:
          - words:
              - {off: 1, text: Wordcount}
              - {off: 13, text: Energy in the centre of mass from LEP (MeV)}
        """)
    write(f / "3.01_DTOP.yaml", """
        format: mini
        toc: "3.01"
        kind: bank
        name: DTOP
        title: DTOP BANK
        pages: [2]
        links:
          - {off: -1, text: PV banks}
          - {off: -22, text: Reconstructed V0s}
        variants:
          - words:
              - {off: 1, text: Date of processing}
        """)
    write(f / "3.04.01_MAIN.yaml", """
        format: mini
        toc: "3.04.01"
        kind: pa_module
        name: MAIN
        title: PA extra-module MAIN(0)
        id: "0"
        parent: PA
        pages: [3]
        header: {length: "8"}
        variants:
          - versions: "<=1.03"
            words:
              - {off: 1, text: Label of the module (=0)}
              - {off: 7, text: Momentum}
              - {off: 8, text: Charge, values: {0: neutral, 1: positive, 2: negative}}
          - versions: ">=1.04"
            words:
              - {off: 1, text: Label of the module (=0)}
              - {off: 7, text: "P, momentum"}
              - {off: 8, text: Charge, values: {0: neutral, 1: positive, 2: negative}}
        """)
    write(f / "3.04.02_TRAC.yaml", """
        format: mini
        toc: "3.04.02"
        kind: pa_module
        name: TRAC
        title: PA extra-module TRAC(8)
        id: "8"
        parent: PA
        pages: [3]
        variants:
          - words:
              - {off: 1, text: Label (=8)}
              - {off: 2, text: ε impact parameter}
              - {off: 7, to: 21, text: Weight matrix}
        """)
    write(f / "3.10_V0ID.yaml", """
        format: mini
        toc: "3.10"
        kind: bank
        name: V0ID
        title: V0ID BANK(22)
        id: "-22"
        parent: DTOP
        pages: [4]
        access: "Link LV0ID = LQ(LDTOP-22); word +n is Q(L+n)"
        variants:
          - words:
              - {off: 1, text: Number of reconstructed V0s}
              - group: For each V0
                count: word +1
                words:
                  - off: 1
                    text: Packed word
                    bits:
                      - {bits: "1-10", text: Number of words}
                      - {bits: "15-20", text: Tagging flag, values: {0: loose, 1: tight}}
        """)
    return root


CODE = """
    +PATCH,USER.
    +DECK,USDST.
          SUBROUTINE USDST(LPA)
    +CDE, PHCDE.
          INTEGER LPA, LMAIN, LTRAC, LPHPA, IPHPIC, IDANA, LV0, NV0, LPV, LP
          REAL CH, V(20), ECM
          LMAIN = LPHPA('MAIN', LPA, 0)
          CH = Q(LMAIN+8)
          LTRAC = LPHPA ('TRAC', LPA, 0)
          CALL UCOPY(Q(LTRAC + 2), V, 20)
          IDANA = IPHPIC('DANA', 0)
          ECM = IPILOT(IDANA+13)
          LV0 = LQ(LDTOP-22)
          NV0 = IQ(LV0+1)
          LPV = LQ(LDTOP-1)
          LP = LQ(LPV-1)
          CH = Q(LP+1)
          LMAIN = LMAIN + 5
          CH = Q(LMAIN+8)
          END
    """


@pytest.fixture
def idx(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    write(src / "u.car", CODE)
    db = tmp_path / "t.sqlite"
    build(src, db, verbose=False, dst_root=mini_dst(tmp_path / "dst"))
    ix = Index(db)
    yield ix
    ix.con.close()


def test_off_key_is_not_a_boolean(tmp_path):
    # YAML 1.1 reads a bare `off` as False; the loader must keep it a key
    meta, sections, errors = dstdoc.read_format(mini_dst(tmp_path) / "mini")
    assert not errors
    main = dict((p.name, s) for p, s in sections)["3.04.01_MAIN.yaml"]
    assert main["variants"][0]["words"][0]["off"] == 1
    assert all(not dstdoc.validate(s, p.name) for p, s in sections)


def test_validate_reports_problems():
    sec = {"format": "x", "toc": "1", "kind": "bank", "name": "B", "title": "B", "pages": [1],
           "variants": [{"words": [{"off": 2, "text": "a"}, {"off": 2, "text": "b"},
                                   {"off": 3, "text": "c", "bits": [{"bits": "1-40", "text": "x"}]}]}]}
    errs = dstdoc.validate(sec)
    assert any("appears twice" in e for e in errs)
    assert any("bad bit range" in e for e in errs)
    sec["variants"][0]["words"][1]["cond"] = "or"
    assert not any("appears twice" in e for e in dstdoc.validate(sec))


def test_resolver(idx):
    rows = idx.q("SELECT r.target, r.off, r.off_to, r.how, s.name FROM dst_refs r "
                 "LEFT JOIN dst_sections s ON s.id=r.section_id ORDER BY r.line")
    got = [(r["target"], r["off"], r["off_to"], r["name"]) for r in rows]
    assert ("PA.MAIN", 8, None, "MAIN") in got
    assert ("PA.TRAC", 2, 21, "TRAC") in got            # UCOPY of 20 words
    assert ("PILOT.DANA", 13, None, "DANA") in got
    assert ("DTOP link -22", 1, None, "V0ID") in got
    assert ("DTOP", -22, None, "DTOP") in got            # the link itself
    assert ("PA", 1, None, None) in got                  # LQ(LPV-1): PA bank, not in the mini format
    # after L = L + 5 the variable is no longer the module address
    assert sum(1 for g in got if g[:2] == ("PA.MAIN", 8)) == 1


def test_tools(idx):
    sec = idx.dst_section("PA.MAIN")
    assert "DATA (versions <=1.03)" in sec and "Charge" in sec and "= 2: negative" in sec
    assert "(1 routines)" in sec
    assert "versions >=1.04" not in idx.dst_section("MAIN", version="1.02")
    w = idx.dst_word("MAIN", 8)
    assert "Charge" in w and "USDST" in w and "Q(LMAIN+8)" in w
    v0 = idx.dst_section("V0ID")
    assert "For each V0" in v0 and "bits 15-20: Tagging flag" in v0
    r = idx.dst_refs("USDST")
    assert "→ PA.MAIN +8" in r and "mini: Charge" in r
    assert "mini: Momentum (versions <=1.03)" not in r       # +8 is the same in both versions
    assert "mini: Energy in the centre of mass" in r
    assert "mini:PA.TRAC+2" in idx.dst_search("impact")
    assert "PA.MAIN +8" in idx.describe("USDST")
    assert "DST content descriptions also match" in idx.search_docs("tagging flag")


def test_fingerprint_follows_dst_files(tmp_path, monkeypatch):
    from delphi_pam_mcp import cache

    root = mini_dst(tmp_path / "dst")
    monkeypatch.setattr(dstdoc, "data_root", lambda: root)
    fp = cache.fingerprint("k")
    p = root / "mini" / "2.01_DANA.yaml"
    p.write_text(p.read_text().replace("Wordcount", "Word count"))
    assert cache.fingerprint("k") != fp


def test_shipped_descriptions_are_valid():
    """The curated short/xshort/long transcriptions load and have no schema errors."""
    root = dstdoc.data_root()
    formats = sorted(d.name for d in root.iterdir() if (d / "_format.yaml").exists())
    assert formats == ["long", "short", "xshort"]
    for fmt in formats:
        meta, sections, errors = dstdoc.read_format(root / fmt)
        files = {p.name for p, _ in sections}
        errors += [f"missing {e['file']}" for e in meta["toc"] if e.get("file") and e["file"] not in files]
        for p, s in sections:
            errors += [e for e in dstdoc.validate(s, p.name) if not e.startswith("warning:")]
        assert not errors, (fmt, errors[:10])
