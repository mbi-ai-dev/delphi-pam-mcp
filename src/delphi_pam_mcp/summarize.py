"""Generate LLM summaries of decks and keeps with an OpenAI-compatible endpoint (e.g. Qwen).

Decks are processed bottom-up along the call graph so that each prompt can include the
one-line summaries of the routines it calls. Results are appended to summaries.jsonl in the state dir
(the permanent record, see cache.py) and stored in the index's `summaries` table, keyed by
the segment key, model and prompt version; a unit whose source hash, model and prompt
version already have a summary is skipped, so the run can be interrupted and resumed, and
re-running after a source update only redoes changed decks.

Configuration (environment or options):
  DELPHI_LLM_BASE_URL  e.g. https://llm.example.org/v1   (or OPENAI_BASE_URL)
  DELPHI_LLM_MODEL     model name as the server knows it
  DELPHI_LLM_API_KEY   bearer token, if required          (or OPENAI_API_KEY)

Examples:
  delphi-pam-summarize --dry-run --limit 3          # print prompts, no requests
  delphi-pam-summarize --limit 20                   # try 20 units, inspect with describe()
  delphi-pam-summarize --workers 8                  # everything
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path

from .cache import Store, cache_db, ensure_db

PROMPT_VERSION = "v1"

SYSTEM_PROMPT = """\
You document legacy Fortran 77 code of the DELPHI experiment at CERN's LEP collider
(1989-2000). The code is organised with the Patchy tool: a DECK is a compilation unit
(usually one routine); +CDE,NAME. / +SEQ,NAME. include KEEP sequences (mostly COMMON block
declarations); +SELF,IF=FLAG. starts platform- or option-dependent code. ZEBRA (banks,
links LQ/IQ/Q) and HBOOK are CERN libraries used throughout.

Describe what the code does for a physicist or programmer who has to work with it.
Base every statement on the code and comments shown; do not invent physics details. If
the purpose is unclear, say so. Answer with a single JSON object and nothing else:
{"summary": "<one line, at most 25 words, what it does>",
 "details": "<3 to 6 sentences: purpose, main inputs and outputs (arguments, COMMON
 blocks read or written), notable side effects, and how it fits with its callees>"}"""


def _config(args):
    base = args.base_url or os.environ.get("DELPHI_LLM_BASE_URL") or os.environ.get("OPENAI_BASE_URL")
    model = args.model or os.environ.get("DELPHI_LLM_MODEL")
    key = os.environ.get("DELPHI_LLM_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""
    return base, model, key


class Units:
    """Decks and keeps to summarise, with the context each prompt needs."""

    def __init__(self, con: sqlite3.Connection):
        self.con = con
        con.row_factory = sqlite3.Row

    def load(self, kind: str | None, file: str | None):
        sql = ("SELECT s.id, s.kind, s.name, s.key, s.sha1, s.text, s.line_start, s.line_end, s.condition,"
               " f.name file, p.name patch, s.implicit FROM segments s JOIN files f ON f.id=s.file_id"
               " LEFT JOIN patches p ON p.id=s.patch_id WHERE s.kind IN ('deck','keep')")
        args = []
        if kind:
            sql += " AND s.kind=?"
            args.append(kind)
        if file:
            sql += " AND (f.name=? OR f.name=?)"
            args += [file, file + ".car"]
        rows = self.con.execute(sql, args).fetchall()
        units = []
        for r in rows:
            has_routine = self.con.execute("SELECT 1 FROM routines WHERE segment_id=? LIMIT 1", (r["id"],)).fetchone()
            code = [ln for ln in r["text"].split("\n")[1:] if ln.strip() and ln[:1] not in "Cc*!+"]
            if r["kind"] == "deck" and not has_routine and len(code) < 3:
                continue  # documentation-only / empty decks
            if r["kind"] == "keep" and not code:
                continue
            units.append(r)
        return units

    def deck_order(self, units) -> list[list]:
        """Group units into levels: level 0 calls nothing inside the set; level n calls only
        lower levels (strongly connected components share a level)."""
        ids = {u["id"] for u in units}
        edges = defaultdict(set)
        for r in self.con.execute(
                "SELECT DISTINCT c.segment_id src, t.segment_id dst FROM calls c JOIN routines t ON t.id=c.target_id"
                " WHERE c.target_id IS NOT NULL"):
            if r["src"] in ids and r["dst"] in ids and r["src"] != r["dst"]:
                edges[r["src"]].add(r["dst"])
        comp = _tarjan(list(ids), edges)
        cedges = defaultdict(set)
        for a, bs in edges.items():
            for b in bs:
                if comp[a] != comp[b]:
                    cedges[comp[a]].add(comp[b])
        level: dict[int, int] = {}

        def lvl(c):
            # iterative post-order to avoid recursion limits
            stack = [(c, iter(cedges.get(c, ())))]
            while stack:
                node, it = stack[-1]
                nxt = next(it, None)
                if nxt is None:
                    stack.pop()
                    level[node] = 1 + max((level[x] for x in cedges.get(node, ())), default=-1)
                elif nxt not in level:
                    stack.append((nxt, iter(cedges.get(nxt, ()))))
            return level[c]

        by_level = defaultdict(list)
        for u in units:
            c = comp[u["id"]]
            if c not in level:
                lvl(c)
            by_level[level[c] if u["kind"] == "deck" else -1].append(u)  # keeps first
        return [by_level[k] for k in sorted(by_level)]

    def prompt(self, u, max_chars: int) -> str:
        con = self.con
        parts = [f"{'Deck' if u['kind'] == 'deck' else 'KEEP sequence'} {u['name']} in {u['file']}, "
                 f"patch {u['patch'] or '-'} (lines {u['line_start']}-{u['line_end']})"
                 + (f", compiled only IF={u['condition']}" if u["condition"] else "") + "."]
        rts = con.execute("SELECT id, name, kind, type, args FROM routines WHERE segment_id=? ORDER BY line", (u["id"],)).fetchall()
        if rts:
            parts.append("Routines: " + "; ".join(
                f"{(r['type'] + ' ') if r['type'] else ''}{r['kind']} {r['name']}({r['args'] or ''})" for r in rts))
        d = con.execute("SELECT * FROM docs WHERE owner_kind='segment' AND owner_id=?", (u["id"],)).fetchone()
        if d and d["header"]:
            parts.append("Author's header comment (extracted):\n" + d["header"][:1500])
        incs = con.execute("SELECT DISTINCT i.keep_name, i.target_id FROM includes i WHERE i.segment_id=?", (u["id"],)).fetchall()
        if incs:
            lines = []
            for i in incs:
                s = ""
                if i["target_id"]:
                    dd = con.execute("SELECT summary FROM docs WHERE owner_kind='segment' AND owner_id=?", (i["target_id"],)).fetchone()
                    s = dd["summary"] if dd and dd["summary"] else ""
                    if not s:
                        k = con.execute("SELECT key FROM segments WHERE id=?", (i["target_id"],)).fetchone()["key"]
                        ss = con.execute("SELECT summary FROM summaries WHERE key=? ORDER BY created DESC LIMIT 1", (k,)).fetchone()
                        s = ss["summary"] if ss else ""
                    blocks = [b["block"] for b in con.execute("SELECT block FROM commons WHERE segment_id=?", (i["target_id"],))]
                    if blocks:
                        s = (s + " " if s else "") + "COMMON " + ",".join(f"/{b}/" for b in blocks)
                lines.append(f"  {i['keep_name']}" + (f": {s}" if s else ""))
            parts.append("Included KEEPs:\n" + "\n".join(lines[:40]))
        calls = con.execute(
            "SELECT DISTINCT c.callee, c.kind, c.target_id, c.resolution FROM calls c WHERE c.segment_id=?", (u["id"],)).fetchall()
        if calls:
            lines = []
            for c in calls:
                s = ""
                if c["target_id"]:
                    t = con.execute("SELECT r.id, r.segment_id, s.key FROM routines r JOIN segments s ON s.id=r.segment_id"
                                    " WHERE r.id=?", (c["target_id"],)).fetchone()
                    dd = con.execute("SELECT summary FROM docs WHERE owner_kind='routine' AND owner_id=?", (t["id"],)).fetchone()
                    s = dd["summary"] if dd and dd["summary"] else ""
                    if not s:
                        ss = con.execute("SELECT summary FROM summaries WHERE key=? ORDER BY created DESC LIMIT 1", (t["key"],)).fetchone()
                        s = ss["summary"] if ss else ""
                elif c["resolution"] == "external":
                    e = con.execute("SELECT package, purpose FROM externals WHERE name=?", (c["callee"],)).fetchone()
                    if e:
                        s = f"{e['package']}: {e['purpose']}"
                kind = " (function)" if c["kind"] == "func" else " (passed as EXTERNAL)" if c["kind"] == "external_arg" else ""
                lines.append(f"  {c['callee']}{kind}" + (f": {s}" if s else ""))
            parts.append("Calls:\n" + "\n".join(lines[:60]))
        src = u["text"]
        if len(src) > max_chars:
            src = src[:max_chars] + f"\n[... truncated, {len(u['text']) - max_chars} more characters]"
        parts.append("Source:\n" + src)
        return "\n\n".join(parts)


def _tarjan(nodes, edges):
    index, low, comp, stack, on = {}, {}, {}, [], set()
    counter = [0]
    for root in nodes:
        if root in index:
            continue
        work = [(root, iter(edges.get(root, ())))]
        index[root] = low[root] = counter[0]
        counter[0] += 1
        stack.append(root)
        on.add(root)
        while work:
            v, it = work[-1]
            w = next(it, None)
            if w is not None:
                if w not in index:
                    index[w] = low[w] = counter[0]
                    counter[0] += 1
                    stack.append(w)
                    on.add(w)
                    work.append((w, iter(edges.get(w, ()))))
                elif w in on:
                    low[v] = min(low[v], index[w])
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == index[v]:
                while True:
                    w = stack.pop()
                    on.discard(w)
                    comp[w] = v
                    if w == v:
                        break
    return comp


_THINK_RE = re.compile(r"<think>.*?</think>", re.S)


def parse_reply(text: str) -> tuple[str, str]:
    text = _THINK_RE.sub("", text).strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            return str(obj.get("summary", "")).strip(), str(obj.get("details", "")).strip()
        except json.JSONDecodeError:
            pass
    first = text.strip().split("\n", 1)
    return first[0][:300], (first[1].strip() if len(first) > 1 else "")


def chat(base: str, model: str, key: str, prompt: str, timeout: float, template_kwargs: bool,
         max_tokens: int, retries: int = 3) -> str:
    body = {
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": prompt}],
        "temperature": 0.2,
        "max_tokens": max_tokens,
    }
    if template_kwargs:
        # Qwen3 on vLLM/SGLang: answer directly instead of emitting a long reasoning trace.
        body["chat_template_kwargs"] = {"enable_thinking": False}
    data = json.dumps(body).encode()
    url = base.rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    delay = 2.0
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                obj = json.loads(resp.read())
            return obj["choices"][0]["message"]["content"] or ""
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")[:300]
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(delay)
                delay *= 2
                continue
            raise RuntimeError(f"HTTP {e.code}: {msg}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < retries:
                time.sleep(delay)
                delay *= 2
                continue
            raise RuntimeError(f"request failed: {e}") from None
    raise RuntimeError("unreachable")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=None)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--model", default=None)
    ap.add_argument("--kind", choices=["deck", "keep"], default=None)
    ap.add_argument("--file", default=None, help="only this car file, e.g. skelana")
    ap.add_argument("--limit", type=int, default=None, help="at most N units (after skipping done ones)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--max-chars", type=int, default=16000, help="source characters per prompt")
    ap.add_argument("--max-tokens", type=int, default=600)
    ap.add_argument("--timeout", type=float, default=180)
    ap.add_argument("--no-template-kwargs", action="store_true",
                    help="do not send chat_template_kwargs={'enable_thinking': false}")
    ap.add_argument("--force", action="store_true", help="redo units that already have a summary")
    ap.add_argument("--dry-run", action="store_true", help="print prompts, send nothing")
    a = ap.parse_args(argv)

    db = Path(a.db) if a.db else None
    store = Store()
    if os.environ.get("DELPHI_PAM"):
        db = ensure_db(Path(os.environ["DELPHI_PAM"]), db, store)[0]
    db = db or cache_db()
    con = sqlite3.connect(db, check_same_thread=False)
    base, model, key = _config(a)
    if not a.dry_run and not (base and model):
        ap.error("set DELPHI_LLM_BASE_URL and DELPHI_LLM_MODEL (or --base-url/--model)")
    model = model or "dry-run"
    U = Units(con)
    units = U.load(a.kind, a.file)
    levels = U.deck_order(units)
    done = {(r[0], r[1]) for r in con.execute(
        "SELECT key, source_sha1 FROM summaries WHERE model=? AND prompt_version=?", (model, PROMPT_VERSION))}
    todo_levels = [[u for u in lv if a.force or (u["key"], u["sha1"]) not in done] for lv in levels]
    total = sum(len(lv) for lv in todo_levels)
    if a.limit is not None:
        remaining = a.limit
        limited = []
        for lv in todo_levels:
            limited.append(lv[:remaining])
            remaining -= len(limited[-1])
        todo_levels = limited
    n_run = sum(len(lv) for lv in todo_levels)
    print(f"{len(units)} units, {total} to do, running {n_run} with model {model} ({PROMPT_VERSION})", file=sys.stderr)

    if a.dry_run:
        for lv in todo_levels:
            for u in lv:
                print("=" * 100)
                print(f"[{u['key']}]")
                print(SYSTEM_PROMPT if u is todo_levels[0][0] else "(system prompt as above)")
                print("-" * 100)
                print(U.prompt(u, a.max_chars))
        return

    ok = err = 0
    t0 = time.time()
    with cf.ThreadPoolExecutor(max_workers=a.workers) as pool:
        for li, lv in enumerate(todo_levels):
            if not lv:
                continue
            # prompts are built in the main thread (sqlite), requests run in the pool
            futs = {pool.submit(chat, base, model, key, U.prompt(u, a.max_chars), a.timeout,
                                not a.no_template_kwargs, a.max_tokens): u for u in lv}
            for f in cf.as_completed(futs):
                u = futs[f]
                try:
                    summary, details = parse_reply(f.result())
                except Exception as e:  # keep going; report at the end
                    err += 1
                    print(f"  error {u['key']}: {e}", file=sys.stderr)
                    if err >= 20 and ok == 0:
                        sys.exit("too many errors and no success; check the endpoint settings")
                    continue
                if not summary:
                    err += 1
                    print(f"  empty reply for {u['key']}", file=sys.stderr)
                    continue
                now = time.strftime("%Y-%m-%d %H:%M:%S")
                store.add_summary(key=u["key"], model=model, prompt_version=PROMPT_VERSION,
                                  source_sha1=u["sha1"], summary=summary, details=details, created=now)
                con.execute("INSERT OR REPLACE INTO summaries VALUES(?,?,?,?,?,?,?)",
                            (u["key"], model, PROMPT_VERSION, u["sha1"], summary, details, now))
                con.execute("DELETE FROM docs_fts WHERE key=? AND source=?", (u["key"], "llm:" + model))
                con.execute("INSERT INTO docs_fts(key, source, text) VALUES(?,?,?)",
                            (u["key"], "llm:" + model, summary + "\n" + details))
                ok += 1
                if ok % 20 == 0:
                    con.commit()
                    rate = ok / (time.time() - t0)
                    print(f"  {ok}/{n_run} done ({rate:.2f}/s, level {li})", file=sys.stderr)
            con.commit()
    con.commit()
    print(f"done: {ok} summaries stored, {err} errors, {time.time() - t0:.0f}s", file=sys.stderr)


if __name__ == "__main__":
    main()
