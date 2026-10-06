#!/usr/bin/env python3
"""Talk MCP over stdio to a delphi-pam-mcp server and check a few real answers.

Usage: scripts/mcp_smoke.py [--timeout S] COMMAND [ARG...]

Starts COMMAND (e.g. an installed delphi-pam-mcp), does the handshake, lists the
tools and calls find/describe/call_tree on skelana's PSMAIN and annotate on it, and the
DST content tools on PA.MAIN word +8 (charge) and skelana's PSHTRA.
The server is expected to find $DELPHI_PAM and to build or reuse its index itself.
Standard library only, so it runs with any Python.
"""

from __future__ import annotations

import argparse
import json
import queue
import subprocess
import sys
import threading
import time


class Client:
    def __init__(self, cmd: list[str], timeout: float):
        self.timeout = timeout
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.lines: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.next_id = 0

    def _read(self):
        for line in self.proc.stdout:
            self.lines.put(line)

    def send(self, msg: dict):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", **msg}) + "\n")
        self.proc.stdin.flush()

    def call(self, method: str, params: dict | None = None) -> dict:
        self.next_id += 1
        self.send({"id": self.next_id, "method": method, "params": params or {}})
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                msg = json.loads(self.lines.get(timeout=max(0.1, deadline - time.monotonic())))
            except queue.Empty:
                sys.exit(f"mcp_smoke: no answer to {method} within {self.timeout} s")
            if msg.get("id") == self.next_id:
                if "error" in msg:
                    sys.exit(f"mcp_smoke: {method} failed: {msg['error']}")
                return msg["result"]

    def tool(self, name: str, /, **args) -> str:
        t0 = time.monotonic()
        res = self.call("tools/call", {"name": name, "arguments": args})
        text = "\n".join(c.get("text", "") for c in res.get("content", []))
        if res.get("isError"):
            sys.exit(f"mcp_smoke: {name}{args} returned an error:\n{text}")
        print(f"ok: {name}({', '.join(f'{k}={v!r}' for k, v in args.items())})"
              f"  {time.monotonic() - t0:.1f} s, {len(text)} chars")
        return text

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def expect(cond: bool, what: str, text: str):
    if not cond:
        sys.exit(f"mcp_smoke: expected {what}, got:\n{text[:2000]}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--timeout", type=float, default=300, help="seconds per request (the first may build the index)")
    ap.add_argument("command", nargs=argparse.REMAINDER)
    a = ap.parse_args(argv)
    if not a.command:
        ap.error("no server command given")

    c = Client(a.command, a.timeout)
    try:
        t0 = time.monotonic()
        init = c.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "mcp_smoke", "version": "0"}})
        c.send({"method": "notifications/initialized"})
        tools = {t["name"] for t in c.call("tools/list")["tools"]}
        print(f"ok: handshake with {init['serverInfo']['name']}, {len(tools)} tools, {time.monotonic() - t0:.1f} s")
        missing = {"overview", "find", "describe", "call_tree", "annotate", "grep", "get_patch", "read_file",
                   "dst_formats", "dst_section", "dst_word", "dst_search", "dst_refs"} - tools
        expect(not missing, f"tools {sorted(missing)}", ", ".join(sorted(tools)))

        text = c.tool("find", name="PSMAIN")
        expect("skelana" in text and "PSMAIN" in text, "PSMAIN in skelana", text)
        text = c.tool("describe", name="PSMAIN")
        expect("USER02" in text or "PHDST" in text, "PSMAIN's callees in describe()", text)
        text = c.tool("call_tree", name="PSMAIN", depth=3)  # PSMAIN → PHDST → PHPROC → USER02
        expect("USER02" in text, "USER02 in PSMAIN's call tree", text)
        text = c.tool("grep", pattern=r"CALL\s+PHDST", file="skelana")
        expect("skelana.car:PSMAIN/PSMAIN" in text, "the PHDST call placed in deck PSMAIN", text)
        text = c.tool("get_patch", patch="PSMAIN", file="skelana", max_lines=20)
        expect("USER02@" in text and "PROGRAM PSMAIN" in text, "patch PSMAIN with its decks", text)
        text = c.tool("read_file", file="skelana.car", start=1, end=5)
        expect(text.startswith("skelana.car lines 1-5"), "the first lines of skelana.car", text)
        text = c.tool("dst_formats")
        expect("short" in text and "xshort" in text and "long" in text, "the three DST formats", text)
        text = c.tool("dst_section", name="PA.MAIN", format="short")
        expect("Charge" in text and "LPHPA('MAIN'" in text, "the short DST MAIN module layout", text)
        text = c.tool("dst_word", section="MAIN", offset=8)
        expect("Charge" in text and "PSHTRA" in text, "MAIN +8 read by skelana's PSHTRA", text)
        text = c.tool("dst_refs", name="PSHTRA")
        expect("PA.MAIN +8" in text, "PSHTRA's MAIN accesses decoded", text)
        text = c.tool("dst_search", query="thrust")
        expect("THRUST" in text.upper(), "thrust words found", text)
        text = c.tool("annotate", name="PSMAIN", text="mcp_smoke test note", file="skelana")
        expect(text.startswith("Note stored"), "the note to be stored", text)
    finally:
        c.close()
    print("mcp_smoke: all checks passed")


if __name__ == "__main__":
    main()
