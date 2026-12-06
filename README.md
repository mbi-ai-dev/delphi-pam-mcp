# delphi-pam-mcp

An MCP server that lets an agent navigate the DELPHI Patchy/Fortran sources in `$DELPHI_PAM`
(car files). A SQLite index holds patches, decks, KEEPs, routines, resolved calls (including
function references), includes, COMMON blocks, `+SELF,IF=` conditions, Patchy corrections, the
authors' header comments, optional LLM summaries and agent notes.

## Setup (Key4hep)

```bash
source setup.sh                 # Key4hep + .venv (created with uv on first use)
```

`KEY4HEP_RELEASE=2026-04-08` pins the Key4hep release (both `setup.sh` and the launcher).
The venv uses `--system-site-packages`: Key4hep's own packages (anyio, httpx, jsonschema, …)
come first on `PYTHONPATH`, and uv only adds what mcp is missing.

Register with Claude Code:

```bash
claude mcp add delphi-pam -- /afs/cern.ch/work/d/dliko/delphi-pam-mcp/bin/delphi-pam-mcp
```

`bin/delphi-pam-mcp` sources Key4hep (its output goes to stderr, stdout is the MCP channel)
and starts the stdio server. `DELPHI_PAM` must be set in the environment Claude Code runs in.

### Installing elsewhere

The package installs as a normal wheel (Python ≥ 3.11, `mcp>=2.2`) with the three commands
`delphi-pam-mcp`, `delphi-pam-index` and `delphi-pam-summarize`, e.g. into a venv built on
the Key4hep Python:

```bash
source /cvmfs/sw.hsf.org/key4hep/setup.sh
uv venv --system-site-packages --python "$(command -v python3)" ~/venvs/delphi-pam
VIRTUAL_ENV=~/venvs/delphi-pam uv pip install /afs/cern.ch/work/d/dliko/delphi-pam-mcp
claude mcp add delphi-pam -e DELPHI_PAM="$DELPHI_PAM" -- ~/venvs/delphi-pam/bin/delphi-pam-mcp
```

### Without CVMFS

Nothing but the Key4hep setup above depends on CVMFS. Any Python ≥ 3.11 whose SQLite has
FTS5 (python.org, conda and uv builds do; the server says so if not) and a directory with the
car files are enough:

```bash
uv tool install /path/to/delphi-pam-mcp          # or pip install into any venv
claude mcp add delphi-pam -e DELPHI_PAM=/opt/delphi/dstana/src/car -- delphi-pam-mcp
```

Without any DELPHI sources, copy an index (see `delphi-pam-index --list` on lxplus) and
start the server on it: `delphi-pam-mcp --db delphi.sqlite`. The index holds the full text
of every file, so all tools, including `get_deck`, `grep` and `read_file`, work from it.

## Running as a container / on OpenShift

CI builds an image with the package and the DELPHI sources and pushes it to this project's
container registry as `:<short sha>` (pin this one in deployments), plus `:X.Y.Z` and `:latest`
on version tags. The index is rebuilt at startup (a few seconds); until then `/ready` answers 503.

```bash
podman run --rm --user 123456:0 -p 8000:8000 -e DELPHI_PAM_READ_ONLY=1 gitlab-registry.cern.ch/liko/delphi-pam-mcp:<tag>
claude mcp add --transport http delphi-pam http://localhost:8000/mcp
```

The image runs as uid 1001 (group 0) and works under an arbitrary uid as OpenShift assigns it:
everything it writes is under `/tmp`. Notes from `annotate` are lost on restart unless
`DELPHI_PAM_STATE` points to a volume. Logs go to stdout/stderr. The server has no authentication;
keep it on the cluster network. Outside a container the default stays stdio
(`delphi-pam-mcp --transport streamable-http [--host H] [--port N]` serves HTTP).

| Variable | Meaning | Container default |
|---|---|---|
| `DELPHI_PAM_TRANSPORT` | `stdio` or `streamable-http` | `streamable-http` (code default `stdio`) |
| `DELPHI_PAM_HOST` | HTTP bind address | `0.0.0.0` (code default `127.0.0.1`) |
| `DELPHI_PAM_PORT` | HTTP port | `8000` |
| `DELPHI_PAM` | DELPHI PAM source directory | `/opt/delphi/src/car` |
| `DELPHI_PAM_DB` | index database; its directory is created if missing | `/tmp/delphi-pam/pam.db` |
| `DELPHI_PAM_READ_ONLY` | `1`/`true`/`yes`: no `annotate` tool (also `--read-only`) | off |

Endpoints (HTTP transport): `/mcp` (MCP Streamable HTTP), `/health` (liveness: 200 `{"status":"ok"}`),
`/ready` (200 `{"status":"ready"}` once the index is open; 503 `{"status":"indexing"}` while building;
503 `{"status":"error","error":"..."}` if it failed). Use them as liveness and readiness probes.

Host header: the MCP SDK enables its DNS-rebinding (Host/Origin allowlist) protection only when
bound to `127.0.0.1`, `localhost` or `::1`. Bound to `0.0.0.0`, as in the container, any Host is
accepted, so `Host: delphi-pam-mcp:8000` through a Service works and no setting is needed.

If the index directory cannot be created or written, the startup error (also in `/ready`) names the
path; set `DELPHI_PAM_DB` or `XDG_CACHE_HOME` to a writable location.

## Index and state

The SQLite indexes are a cache in `$XDG_CACHE_HOME/delphi-pam`, falling back to
`/tmp/$USER/delphi-pam` (not `~/.cache`: on lxplus the home directory is on AFS), **one per
source version**: an index is named after a hash of the source files' names and contents
(`72f22deef7820b33.sqlite`). Sessions on different DELPHI releases or dstana versions use
their own indexes side by side; releases or installs with identical sources share one,
wherever they are installed. `latest` is resolved, so when it moves on, the next start
builds an index for the new release and leaves the old one to sessions still using it.

On startup the server answers the MCP handshake at once and checks the index in a background
thread: if there is none for these sources, or the indexer code, `externals.csv` or the DST
descriptions (`data/dst`) changed,
it is built (~8 s); otherwise it is reused. Tool calls wait for this check. A lock file keeps
concurrent sessions from building twice. The content hash is remembered per (path, file sizes,
mtimes) in `keys.json`, so the sources are only read again when they change.

Each index records the source paths it served with a version label taken from the path
(`v30092026-1 dstana/270826`), else the path itself; set one with `--label` or
`DELPHI_PAM_LABEL`. `overview()` shows it, and

```bash
delphi-pam-index --list          # cached indexes: size, built, last used, sources
delphi-pam-index --prune 7       # delete those unused for 7 days
```

Indexes unused for `DELPHI_PAM_CACHE_DAYS` (default 30) days are deleted automatically
(~75 MB each). `--db` or `DELPHI_PAM_DB` name one explicit index file instead, which is
never pruned; without sources the server opens it, or else the most recently used index.

LLM summaries and agent notes cannot be rebuilt, so they are kept as JSON lines in
`summaries.jsonl` and `annotations.jsonl` in `$XDG_DATA_HOME/delphi-pam`, by default
`~/.local/share/delphi-pam` (override with `DELPHI_PAM_STATE`, e.g. to share them), and
loaded into every index; they are keyed by `file:patch:kind:name`, so they carry over to
other versions of the same deck. Keep these files.

`delphi-pam-index` does the same check by hand (`--force` rebuilds anyway).

## Tools

| tool | purpose |
|---|---|
| `overview`, `list_patches`, `list_decks`, `list_keeps` | browse the car files |
| `find(name)` | routines/decks/keeps/patches/COMMONs/externals by name or glob |
| `describe(name)` | what it does (author header, LLM summary, notes) + callers, callees, includes, COMMONs |
| `get_deck`, `get_keep`, `get_patch` | source with file line numbers; `with_includes=True` expands `+CDE` inline |
| `read_file(file, start, end)` | raw lines of any car, cradle or `.f` file |
| `grep(pattern)` | regex line search; hits labelled `file:PATCH/DECK (routine)`, optional context |
| `callees`, `callers`, `call_tree`, `call_path` | follow call chains |
| `where_included`, `common_users` | who sees a KEEP / COMMON block |
| `external_info` | routines not in the sources (mostly CERNLIB) |
| `corrections_for(deck)` | `+REP/+ADD/+DEL` from any car/cradle file that patch a deck |
| `search`, `search_docs` | ranked full text over code (whole words); concept search over documentation |
| `annotate` | store a note about a deck for later agents |
| `dst_formats`, `dst_section(name)` | DST formats; layout of a pilot blocklet, bank or PA extra-module |
| `dst_word(section, offset)` | meaning of one DST word, and the routines that read it |
| `dst_search(text)`, `dst_refs(routine)` | DST words by meaning; decode what a routine reads |

All source text is stored in the index, so these tools work without `/cvmfs` and agree with
the call graph. To make an agent use them instead of reading the files itself, deny direct
reads in the analysis project's `.claude/settings.json`:

```json
{ "permissions": { "deny": ["Read(//cvmfs/delphi.cern.ch/**)"] } }
```

## How names are resolved

A call or include can match several definitions (platform variants, copies in several
packages). The index picks one and records how: `unique`, `same_file`, `same_patch`,
`linux` (the variant active with flags UNIX/LINUX; `IF=-X` counts as active, a `*LINUX`
patch as the LINUX variant), `non_stub` (not in a DUMMY/UNUSED/EXAMPLE patch), `equivalent`
(identical apart from comments/whitespace), `same_layout` (keeps with the same COMMON layout),
otherwise `ambiguous`. Undefined names are `external`.

During `call_tree`/`call_path` a program's own routines replace library defaults, as at link
time: starting from skelana's `PSMAIN`, the PHDST hook `USER02` goes to skelana's `USER02`,
not PHDST's dummy. Such steps are tagged `override` (or `?` in paths).

## Meaning of routines

* **Author comments**: extracted at index time from header blocks (`Task :`, `Author :`,
  `Called by :`, JETSET `C...Purpose:`) and `*--` section comments.
* **LLM summaries** (optional), from an OpenAI-compatible endpoint, e.g. Qwen:

  ```bash
  export DELPHI_LLM_BASE_URL=https://…/v1 DELPHI_LLM_MODEL=… DELPHI_LLM_API_KEY=…
  delphi-pam-summarize --dry-run --limit 3     # look at the prompts
  delphi-pam-summarize --limit 20              # try, then check with describe()
  delphi-pam-summarize --workers 8             # the rest; resumable, skips done units
  ```

  Decks are summarised bottom-up along the call graph so prompts include callee summaries.
  By default `chat_template_kwargs={"enable_thinking": false}` is sent (Qwen3 on vLLM/SGLang);
  use `--no-template-kwargs` if the server rejects it.
* **Agent notes** via `annotate`.
* **Externals**: `src/delphi_pam_mcp/data/externals.csv` describes ~200 CERNLIB/system
  routines (93% of external call sites). Written from general knowledge, then checked
  against the [CERNLIB writeups](https://cernlib.web.cern.ch/doc/): 176 entries name the
  short writeup (e.g. `V301`) or manual (HBOOK, ZEBRA, KUIP, CSPACK, …) that confirms package,
  purpose and signature; the rest (system libraries, VMS/VM, and the undocumented `RZPAFF`,
  `RZVERI`, `FILEINF`, `ZITOH`) are shown as *guessed*.

## DST content

The meaning of the data — every word of the pilot record blocklets, the banks and the PA
extra-modules — comes from the three DELPHI DST content notes by Tz.Spassoff (CERN Open Data):

| format | note | |
|---|---|---|
| `short` | DELPHI 97-146 PROG-221, ShortDST v1.05 (LEP1) | [shortdes.pdf](https://opendata.cern.ch/record/80506/files/shortdes.pdf) |
| `xshort` | DELPHI 97-147 PROG-222 Rev.3, Extended ShortDST v1.08 (LEP2) | [xshortdes.pdf](https://opendata.cern.ch/record/80505/files/xshortdes.pdf) |
| `long` | DELPHI 97-148 PROG-223, LongDST v1.05 | [longdes.pdf](https://opendata.cern.ch/record/80507/files/longdes.pdf) |

They were transcribed from the page images (the PDF text layer of the short and long notes
loses Greek letters, ligatures and math) into one YAML file per section in
`src/delphi_pam_mcp/data/dst/<format>/`; the schema is in `data/dst/README.md`. Misprints of
the notes are kept as printed and pointed out in `notes`. Check the files after editing:

```bash
python scripts/check_dst_docs.py                 # schema, TOC and page coverage
python scripts/check_dst_docs.py --pdf-dir DIR   # also compare the +n offsets of each page with the PDFs
```

Offsets are those used in code: word `+n` is `Q(L+n)`/`IQ(L+n)` of the bank or module at `L`,
`IPILOT(IADDR+n)` of a blocklet. At index time the PHDST access idioms are followed per
routine — `L = LPHPA('MAIN', LPA, 0)`, `LPHPAN(LPA, n)`, `IPHPIC('DANA', 0)`, `IPHPIL(8, 0)`,
`LQ(LDTOP-22)`, `LQ(LPV-1)`, `LQ(L)`, and `LDTOP`/`LPV`/`LPA` by name — and the uses
`Q(L+n)`, `IQ(L+n)`, `IPILOT(I+n)`, `LQ(L-n)` and `UCOPY(Q(L+a), X, m)` are linked to the
words (about 2800 access sites in 430 routines). These links are inferred and shown as such;
pointer arithmetic (`L = L + NW` in loops over repeated groups) is not followed. Since all
formats share most bank and module names, a reference is decoded in each format that has it.

## Notes

* Indexed: `*.car`, `*.cra` (full text and corrections only), `*.f`. `kal.car_new` (a variant
  of `kal.car`) is skipped, otherwise every KAL routine would be duplicated.
* Tests: `python -m pytest tests` (in the venv).

## Licence

Apache License 2.0 (`LICENSE`, `NOTICE`), copyright Austrian Academy of Sciences. The DELPHI
sources bundled into the container image are not part of this package and keep their own
licence (GPL-3.0-or-later).
