"""MCP server exposing the DELPHI Patchy/Fortran source index.

Usage: delphi-pam-mcp [--src $DELPHI_PAM] [--db PATH] [--label VERSION]
                      [--transport stdio|streamable-http] [--host H] [--port N]

The server answers the MCP handshake at once; the index is checked (and rebuilt if the
sources changed) in a background thread, and tool calls wait for it.
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from starlette.requests import Request
from starlette.responses import JSONResponse

from .cache import Store, cache_db, ensure_db, ensure_parent
from .db import Index
from .indexer import require_fts5
from .labels import source_label

INSTRUCTIONS = """\
Navigate the DELPHI experiment's Fortran 77 sources, organised with Patchy:
car files contain PATCHes (packages) of DECKs (usually one routine each) and KEEPs
(include files, mostly COMMON blocks) pulled in by +CDE/+SEQ. +SELF,IF=flag marks
platform/feature conditional code. +REP/+ADD/+DEL in correction patches patch other
decks by line number (line n = n-th line after the +DECK line).

Good starting points: overview(); find(name) (globs * ? allowed); describe(name) for what
a routine/keep does plus callers/callees/COMMONs; call_tree(name) and call_path(a, b) to
follow call chains; search_docs(topic) to find code by concept; search(text) for code.

All source text is in the index: read it through these tools, not from files on disk.
get_deck/get_keep/get_patch return source by name, read_file(file, start, end) any lines
(also cradles), and grep(pattern) is a regex search (substrings, punctuation, ^+SELF,IF=,
/COMMON/) that labels every hit with file:PATCH/DECK and routine.

Names can be defined more than once (platform variants, copies in several packages):
tools then list the definitions — pass file= (e.g. file="skelana") to choose.
Call resolution tags: unique, same_file, same_patch, linux (variant active on Linux),
non_stub, equivalent (identical copies), ambiguous, external (not in these sources,
typically CERNLIB). In traversals a program's own routines replace library defaults
(e.g. skelana's USER02 instead of PHDST's dummy) and are tagged as override.
Text provenance: 'Author comments' come from the source; [LLM] marks machine summaries;
'Agent note' marks notes stored with annotate(); external (CERNLIB) descriptions name the
writeup they were checked against, or are marked 'guessed' (unverified). Verify important
conclusions against get_deck() source.

DST data content: the meaning of every word of the pilot blocklets (IPILOT), banks and PA
extra-modules of the short, xshort (extended short, LEP2) and long DST is available from the
DELPHI DST content notes (Tz.Spassoff): dst_formats(), dst_section(name) for a layout,
dst_word(section, offset) for one word plus the code reading it, dst_search(text) by meaning,
dst_refs(routine) to decode what a routine reads (Q(LMAIN+8) → PA.MAIN +8 'Charge').
Word +n is Q(L+n)/IQ(L+n) of the bank or module at L, IPILOT(IADDR+n) of a blocklet. Code
links are inferred from the access idioms (LPHPA, IPHPIC, LQ(LDTOP-n)...) and marked so.
"""

# without the annotate tool the instructions must not point to it
READ_ONLY_INSTRUCTIONS = INSTRUCTIONS.replace("stored with annotate()", "stored by earlier agents")


def build_server(index: Index, read_only: bool = False) -> MCPServer:
    mcp = MCPServer(name="delphi-pam", instructions=READ_ONLY_INSTRUCTIONS if read_only else INSTRUCTIONS)
    ro = {"structured_output": False}

    @mcp.tool(**ro)
    def overview() -> str:
        """List all car files with patch/deck/keep counts and titles, and the cradles."""
        return index.overview()

    @mcp.tool(**ro)
    def list_patches(file: str) -> str:
        """List the patches of a car file (e.g. file="skelana" or "skelana.car")."""
        return index.list_patches(file)

    @mcp.tool(**ro)
    def list_decks(file: str, patch: str | None = None, limit: int = 200, offset: int = 0) -> str:
        """List decks of a car file (optionally one patch) with their one-line summaries."""
        return index.list_segments("deck", file, patch, limit, offset)

    @mcp.tool(**ro)
    def list_keeps(file: str | None = None, patch: str | None = None, limit: int = 200, offset: int = 0) -> str:
        """List KEEP sequences (include files), optionally for one file/patch."""
        return index.list_segments("keep", file, patch, limit, offset)

    @mcp.tool(**ro)
    def find(name: str, kind: str | None = None, limit: int = 50) -> str:
        """Find routines, decks, keeps, patches, COMMON blocks or external routines by name.

        name: exact (case-insensitive) or glob, e.g. "PX*", "USER0?".
        kind: optionally one of routine, deck, keep, patch, common, external.
        """
        return index.find(name, kind, limit)

    @mcp.tool(**ro)
    def describe(name: str, file: str | None = None, kind: str | None = None) -> str:
        """What a routine, keep or deck does: author header fields (purpose, inputs, author...),
        LLM summary and agent notes if any, plus callers, callees, includes, COMMON blocks
        and corrections. No source text — use get_deck for that.
        kind: routine | keep | deck to disambiguate."""
        return index.describe(name, file, kind)

    @mcp.tool(**ro)
    def get_deck(name: str, file: str | None = None, patch: str | None = None,
                 with_includes: bool = False, offset: int = 0, max_lines: int = 400) -> str:
        """Source of a deck (a routine name works too) with file line numbers.

        with_includes=True expands +CDE/+SEQ inline with the keep that the include resolves
        to (marked with ':'). Long decks are paged with offset/max_lines."""
        return index.get_source(name, "deck", file, patch, with_includes, offset, max_lines)

    @mcp.tool(**ro)
    def get_keep(name: str, file: str | None = None, offset: int = 0, max_lines: int = 400) -> str:
        """Source of a KEEP sequence (the include file pulled in by +CDE/+SEQ) with line numbers."""
        return index.get_source(name, "keep", file, None, False, offset, max_lines)

    @mcp.tool(**ro)
    def get_patch(patch: str, file: str | None = None, offset: int = 0, max_lines: int = 400) -> str:
        """Full text of a PATCH with file line numbers; the first page starts with its decks,
        keeps and corrections (name@line). Long patches are paged with offset/max_lines."""
        return index.get_patch(patch, file, offset, max_lines)

    @mcp.tool(**ro)
    def read_file(file: str, start: int = 1, end: int | None = None, max_lines: int = 400) -> str:
        """Raw lines start..end of a car, cradle or .f file (e.g. file="skelana", "bsaurus.cra"),
        numbered as in the file. Use it for cradles or to look around a grep hit."""
        return index.read_file(file, start, end, max_lines)

    @mcp.tool(**ro)
    def grep(pattern: str, file: str | None = None, regex: bool = True, ignore_case: bool = True,
             code_only: bool = False, context: int = 0, limit: int = 100) -> str:
        """Line search over all source files (cars, cradles, .f) with a Python regular expression.

        Hits are grouped under their file:PATCH/DECK (and routine) with file line numbers.
        file: name ("skelana") or glob ("*.cra", "ux*"). regex=False for a literal string.
        code_only=True skips Fortran comment lines. context: lines before/after (max 10).
        Use search() for whole identifiers ranked by relevance, grep for exact patterns."""
        return index.grep(pattern, file, regex, ignore_case, code_only, context, limit)

    @mcp.tool(**ro)
    def callees(name: str, file: str | None = None) -> str:
        """Direct calls made by a routine (CALL, function references, EXTERNAL arguments),
        each with its resolved target and one-line summary."""
        return index.callees(name, file)

    @mcp.tool(**ro)
    def callers(name: str, file: str | None = None, limit: int = 100) -> str:
        """Routines that call the given routine (or external name)."""
        return index.callers(name, file, limit)

    @mcp.tool(**ro)
    def call_tree(name: str, file: str | None = None, direction: str = "down", depth: int = 3,
                  include_external: bool = True, max_nodes: int = 200) -> str:
        """Multi-level call tree in one call. direction="down" (callees) or "up" (callers).
        Each node shows file:patch/deck:line and a one-line summary; tags mark external,
        ambiguous, override (program routine replacing a library default), IF= conditions,
        cycles, repeats ([see above]) and the depth limit."""
        return index.call_tree(name, file, direction, depth, include_external, max_nodes)

    @mcp.tool(**ro)
    def call_path(source: str, target: str, source_file: str | None = None,
                  target_file: str | None = None, max_depth: int = 8) -> str:
        """Shortest call chain(s) from routine source to routine target, e.g. how PSMAIN
        reaches PSFULL (through PHDST's user hooks)."""
        return index.call_path(source, target, source_file, target_file, max_depth)

    @mcp.tool(**ro)
    def where_included(keep: str, limit: int = 100) -> str:
        """Decks/routines that include a KEEP via +CDE/+SEQ."""
        return index.where_included(keep, limit)

    @mcp.tool(**ro)
    def common_users(block: str, limit: int = 100) -> str:
        """Where a COMMON block is declared (keeps and decks) and its variables."""
        return index.common_users(block, limit)

    @mcp.tool(**ro)
    def external_info(name: str) -> str:
        """A routine called but not defined in the sources (CERNLIB, system, other DELPHI
        libraries): description with the writeup it was checked against (or 'guessed'),
        and who calls it."""
        return index.external_info(name)

    @mcp.tool(**ro)
    def corrections_for(deck: str, patch: str | None = None) -> str:
        """Patchy corrections (+REP/+ADD/+DEL) from any car/cradle file that modify a deck,
        with the replacement lines and the absolute target lines."""
        return index.corrections_for(deck, patch)

    @mcp.tool(**ro)
    def search(query: str, file: str | None = None, kind: str | None = None, limit: int = 30) -> str:
        """Full-text search over source code, comments and cradles (identifiers, words).
        Words are ANDed; FTS5 syntax (OR, NOT, "phrase", prefix*) is accepted.
        kind: deck | keep | correction."""
        return index.search(query, file, kind, limit)

    @mcp.tool(**ro)
    def search_docs(query: str, limit: int = 20) -> str:
        """Concept search over documentation: author header comments, LLM summaries and
        agent notes (words are ORed and ranked). Use to find code by what it does."""
        return index.search_docs(query, limit)

    @mcp.tool(**ro)
    def dst_formats() -> str:
        """The DST formats described (short, xshort, long) with their notes, versions and the
        pilot blocklets, banks and PA extra-modules each contains."""
        return index.dst_formats()

    @mcp.tool(**ro)
    def dst_section(name: str, format: str | None = None, version: str | None = None,
                    max_lines: int = 400) -> str:
        """Layout of a DST pilot blocklet, bank or PA extra-module: access idiom, header, LINKS,
        STATUS BITS and every data word (+n) with bit fields and value codes, per version.
        name: e.g. "DANA", "PA", "MAIN" or "PA.MAIN", "V0ID", "B_TAGGING", "INTRODUCTION".
        format: short | xshort | long (needed when the name exists in several).
        version: e.g. "1.04" to show only the layout valid for that DST version."""
        return index.dst_section(name, format, version, max_lines)

    @mcp.tool(**ro)
    def dst_word(section: str, offset: int, format: str | None = None) -> str:
        """Meaning of word +offset (or link -offset) of a DST section in each format, and the
        routines that read it (inferred from Q(L+n)/IPILOT(I+n) code)."""
        return index.dst_word(section, offset, format)

    @mcp.tool(**ro)
    def dst_search(query: str, format: str | None = None, limit: int = 25) -> str:
        """Find DST words, bits and value codes by meaning (e.g. "thrust", "impact parameter",
        "muon tight"); words are ORed and ranked."""
        return index.dst_search(query, format, limit)

    @mcp.tool(**ro)
    def dst_refs(name: str, file: str | None = None) -> str:
        """Decode the DST words a routine (or deck) reads or writes: each Q/IQ/IPILOT/LQ access
        with the word's meaning in each DST format. Inferred from the code."""
        return index.dst_refs(name, file)

    if not read_only:
        @mcp.tool(structured_output=False)
        def annotate(name: str, text: str, file: str | None = None, kind: str = "deck") -> str:
            """Store a note about a deck or keep (e.g. what you learned it does) for future
            agents. Notes are shown by describe() labelled as agent notes and survive re-indexing."""
            return index.annotate(name, text, file, kind)

    return mcp


def add_health_routes(mcp: MCPServer, pending: PendingIndex) -> None:
    """/health (liveness) and /ready (index open); neither blocks on the index."""

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    @mcp.custom_route("/ready", methods=["GET"])
    async def ready(request: Request) -> JSONResponse:
        if not pending.is_ready():
            return JSONResponse({"status": "indexing"}, status_code=503)
        err = pending.error()
        if err is not None:
            return JSONResponse({"status": "error", "error": str(err)}, status_code=503)
        return JSONResponse({"status": "ready"})


class PendingIndex:
    """Stands in for the Index while it is being opened; attribute access waits for it."""

    def __init__(self, open_index):
        self._ready = threading.Event()
        self._index = None
        self._error = None
        threading.Thread(target=self._open, args=(open_index,), daemon=True).start()

    def _open(self, open_index):
        try:
            self._index = open_index()
        except BaseException as e:  # reported on every tool call
            self._error = e
            print(f"delphi-pam: index not available: {e}", file=sys.stderr, flush=True)
        finally:
            self._ready.set()

    def is_ready(self) -> bool:
        """True once opening has finished, successfully or not."""
        return self._ready.is_set()

    def error(self) -> BaseException | None:
        return self._error

    def __getattr__(self, name):
        self._ready.wait()
        if self._error is not None:
            raise RuntimeError(f"index not available: {self._error}")
        return getattr(self._index, name)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def main(argv=None):
    ap = argparse.ArgumentParser(description="DELPHI PAM MCP server")
    ap.add_argument("--src", default=os.environ.get("DELPHI_PAM"), help="source dir (default $DELPHI_PAM)")
    ap.add_argument("--db", default=None,
                    help="index database (default $DELPHI_PAM_DB, else one per source version in $XDG_CACHE_HOME/delphi-pam)")
    ap.add_argument("--label", default=None, help="version label of the sources (default from the path or $DELPHI_PAM_LABEL)")
    ap.add_argument("--transport", choices=["stdio", "streamable-http"],
                    default=os.environ.get("DELPHI_PAM_TRANSPORT", "stdio"),
                    help="stdio (default) or streamable-http, served at http://HOST:PORT/mcp")
    ap.add_argument("--host", default=os.environ.get("DELPHI_PAM_HOST", "127.0.0.1"), help="HTTP bind address")
    ap.add_argument("--port", type=int, default=int(os.environ.get("DELPHI_PAM_PORT", "8000")), help="HTTP port")
    ap.add_argument("--read-only", action=argparse.BooleanOptionalAction, default=_env_flag("DELPHI_PAM_READ_ONLY"),
                    help="do not offer the annotate tool (default $DELPHI_PAM_READ_ONLY)")
    a = ap.parse_args(argv)
    db = Path(a.db) if a.db else None
    store = Store()

    def open_index():
        require_fts5()
        # without sources an existing index is used as it is (by default the last one used)
        if a.src:
            path = ensure_db(Path(a.src), db, store, label=a.label)[0]
        else:
            path = db or cache_db()
            ensure_parent(path)
        index = Index(path, store)
        label = a.label or (source_label(Path(a.src)) if a.src else "unknown")
        print(f"delphi-pam: index ready: {path} (sources: {label})", file=sys.stderr, flush=True)
        return index

    pending = PendingIndex(open_index)
    server = build_server(pending, read_only=a.read_only)
    if a.transport == "stdio":
        server.run("stdio")
    else:
        add_health_routes(server, pending)
        server.run("streamable-http", host=a.host, port=a.port)


if __name__ == "__main__":
    main()
