# DST content descriptions (curated)

Structured transcriptions of the three DELPHI DST content notes by Tz.Spassoff:

| dir | note | version |
|---|---|---|
| `short/`  | DELPHI 97-146 PROG-221 — ShortDST (LEP1) | 1.05 |
| `xshort/` | DELPHI 97-147 PROG-222 Rev.3 — Extended ShortDST (LEP2) | 1.08 |
| `long/`   | DELPHI 97-148 PROG-223 — LongDST | 1.05 |

The PDFs are not stored here; `_format.yaml` gives URL and sha256. The section files were transcribed
from the page images (the PDF text layer of the short/long notes drops Greek letters, ligatures and
math) and are checked by `scripts/check_dst_docs.py`. Fix errors by editing the YAML; the index
picks the change up automatically (the files feed the index fingerprint).

## Files

- `_format.yaml` — format metadata and the table of contents. Every TOC entry with a `file:` key must
  have that file in the directory. Entries without `file:` are pure headings.
- `<toc>_<NAME>.yaml` — one section (intro text, blocklet, bank, PA extra-module, sub-bank, status record).

## Section schema

```yaml
format: short                 # short | xshort | long
toc: "3.04.01"                # TOC number, as in _format.yaml
kind: pa_module               # text | blocklet | bank | pa_module | sub_bank
name: MAIN                    # mnemonic used in code: blocklet name (DANA), module name (MAIN),
                              # bank name (DTOP, PV, PA, V0ID, PXPC, BTAG ...). Upper case, no blanks.
title: "PA extra-module MAIN(0)"   # heading as printed
id: "0"                       # blocklet "8.0" | module label "0" | DTOP link "-22" | omit if none
parent: PA                    # PA for modules, DTOP for banks hanging from DTOP, enclosing bank for sub-banks
pages: [38, 39, 40]           # PRINTED page numbers (PDF page index = printed + 2)
access: "L = LPHPA('MAIN', LPA, 0); word +n is Q(L+n)"   # access idiom; for banks the 'Link ...' line
header:                       # bank/module header block, strings as printed; omit keys not given
  structural_links: "0"
  reference_links: "4"
  data_format: "3B I F"
  length: "32"                # LENGTH: line of modules ("variable" allowed)
  link: "LPA = LQ(LPV-1)"
links:                        # LINKS table
  - {off: 0, text: "Next PA bank"}
  - {off: -1, text: "PV bank of the end vertex (if any)"}
  - {expr: "LQ(LV0ID-2I+1)", text: "PA bank of the 1st decay product of the I-th V0"}
status_bits:                  # STATUS BITS table (ZEBRA status word of the bank)
  - {bits: "1", text: "track is discarded"}
  - {bits: "16-17", text: "D0/D* tagging", values: {1: "K candidate from D0 → Kπ"}, cond: "if a D0 or D* is tagged"}
variants:                     # DATA CONTENT; one variant unless the note gives version-dependent layouts
  - versions: ">=1.04"        # omit or "all" when unversioned; forms: "<=1.03", ">=1.04", "1.02-1.03"
    words:
      - {off: 1, text: "Label of the module (=0)"}
      - {off: 8, text: "Charge", values: {0: neutral, 1: positive, 2: negative, 3: undefined}}
      - {off: 13, to: 18, text: "Error matrix on Px, Py, Pz (at the beam pipe inner surface)"}
      - off: 3
        text: "Mass ambiguity code (bitted word)"
        bits:
          - {bits: "1", text: "very loose μ"}
          - {bits: "7-9", text: "Electron identification", values: {0: "no identification run", 2: "very loose electron"}}
      - {off: 31, text: "χ² of the VD hits associated with the track", versions: ">=1.05"}
      - {off: 26, text: "Number of hits common to 2 tracks + 1000×number of saturated hits", cond: "modules longer than 25 words, word 29 > 0"}
      - group: "For each hypothesis"    # repeated block; offsets restart at +1 inside the group
        count: "bits 11-14 of word +1 of the V0"   # what gives the repetition count, as printed
        words:
          - {off: 1, text: "..."}
notes: |                      # footnotes and remarks that do not belong to one word
  ...
text: |                       # kind: text only — the prose, in Markdown, faithfully transcribed
  ...
```

Rules:
- `off` is the integer after `+` in the note. It is exactly the offset used in code: `Q(L+off)`, `IQ(L+off)`, `IPILOT(IADDR+off)`.
- Use `to:` for a word range that the note prints as a single entry, e.g. `+13 … +18`.
- Use `cond:` when the note gives alternative meanings for the same offset ("If a D0 is tagged:", "or").
  An `(off, cond, versions)` combination must be unique within a group.
- `values:` maps a numeric code to its meaning. `bits:` splits a bitted word; bit 1 is the least significant bit, as in the note.
- Keep units, scale factors (×100, ×1000) and expected values ("(12 or 14)") in `text`.
- Use Unicode for symbols: χ², θ, φ, π, μ, σ, ×, ≥, ≤, →, ±, ε, Λ, γ.
- Transcribe what is printed. Do not invent meanings. If a glyph is unreadable, write `[?]`.
  Misprints (overlapping bit ranges, duplicated offsets) stay as printed and are pointed out in `notes`.
- `versions:` and `cond:` may also be given on a group or on a `bits:` entry.
- Offsets printed as expressions (`+8+m`, `2N_h+2`) become a group whose offsets restart at +1.
  The printed form goes into the group title or `count`.
- `off:` may be written unquoted. The loader (`dstdoc._load_yaml`) only treats true/false as
  booleans, whereas a plain `yaml.safe_load` reads a bare `off` as False.
