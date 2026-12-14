"""``apimend mcp``: apimend as an MCP server, so Claude (or any MCP client) can use it.

Runs over stdio, which is how Claude Code and Claude Desktop start local
servers::

    claude mcp add apimend -- apimend mcp            # Claude Code
    claude mcp add apimend -- apimend -c path/to/apimend.yaml mcp

Each tool runs the same code as the matching CLI command, in the directory the
server was started in. Tools carry MCP annotations so hosts know which ones
only read (``scan``, ``check``, ``diff``...) and which change files
(``snapshot``, ``heal``, ``accept``). ``check`` and ``snapshot`` call the live
APIs and MCP servers named in ``apimend.yaml``, exactly as the CLI does.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

from . import __version__

SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
INSTRUCTIONS = (
    "apimend watches the APIs, GraphQL schemas and MCP servers this project depends on, "
    "and reports what changed since a recorded baseline. Start with `list_apis` (or `scan` "
    "when there is no apimend.yaml yet). `check` reports drift graded breaking / warning / info; "
    "explain breaking changes first, name the code they affect, and propose fixes. `heal` writes "
    "repair plans for a human to review; never `accept` a new baseline unless the user asks."
)

_STR_LIST = {"type": "array", "items": {"type": "string"}}
_APIS = {**_STR_LIST, "description": "Only these API names from apimend.yaml (default: all)"}


def _tool(name: str, title: str, description: str, props: dict, required: list[str] | None = None,
          *, read_only: bool, destructive: bool = False, open_world: bool = False) -> dict:
    schema: dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        schema["required"] = required
    ann = {"title": title, "readOnlyHint": read_only, "openWorldHint": open_world}
    if not read_only:
        ann["destructiveHint"] = destructive
        ann["idempotentHint"] = False
    return {"name": name, "title": title, "description": description, "inputSchema": schema, "annotations": ann}


TOOLS = [
    _tool("list_apis", "List watched APIs",
          "List the APIs, GraphQL schemas and MCP servers in apimend.yaml, with their type, owner, "
          "and whether a baseline has been recorded.", {}, read_only=True),
    _tool("scan", "Find API dependencies",
          "Scan source directories for the APIs, GraphQL operations and MCP servers the code depends on. "
          "Returns an inventory with evidence (files and lines); writes nothing and calls no API.",
          {"paths": {**_STR_LIST, "description": "Directories to scan (default: the project)"},
           "include_local": {"type": "boolean", "description": "Keep localhost URLs"}},
          read_only=True),
    _tool("check", "Check for drift",
          "Fetch the current state of each API and compare it with the baseline. Returns every change "
          "graded breaking / warning / info, with where it is and whether it can be auto-fixed. "
          "Calls the live endpoints and MCP servers configured in apimend.yaml unless offline is true.",
          {"apis": _APIS,
           "offline": {"type": "boolean", "description": "Reuse the last fetched data instead of calling APIs"},
           "include_info": {"type": "boolean", "description": "Also return info-level changes (default false)"}},
          read_only=True, open_world=True),
    _tool("diff", "Compare two API descriptions",
          "Compare two OpenAPI/Swagger specs, GraphQL schemas or MCP tool lists (files or URLs) and grade "
          "the changes from the consumer's side.",
          {"old": {"type": "string", "description": "Old spec: path or URL"},
           "new": {"type": "string", "description": "New spec: path or URL"},
           "operations": {**_STR_LIST, "description": "GraphQL only: globs of operation files to validate"}},
          ["old", "new"], read_only=True, open_world=True),
    _tool("last_report", "Read the last drift report",
          "Return the report written by the most recent check (no network).", {}, read_only=True),
    _tool("snapshot", "Record a baseline",
          "Record the current state of the APIs as the baseline that later checks compare against. "
          "Overwrites the existing baseline for the named APIs.",
          {"apis": _APIS}, read_only=False, destructive=True, open_world=True),
    _tool("heal", "Write repair plans",
          "From the last check, write reviewable repair plans for REST responses (renames, type coercions) "
          "and alias-based fixes for GraphQL operations. With apply=true it also edits the GraphQL "
          "operation files.",
          {"apis": _APIS, "apply": {"type": "boolean", "description": "Apply GraphQL fixes to the files"}},
          read_only=False, destructive=False),
    _tool("get_plan", "Read a repair plan",
          "Return the repair plan for one live endpoint, so it can be reviewed or edited.",
          {"api": {"type": "string"}, "endpoint": {"type": "string"}}, ["api", "endpoint"], read_only=True),
    _tool("verify", "Verify repair plans",
          "Replay current responses through the repair plans and re-validate GraphQL operations; "
          "says what still fails and why.", {"apis": _APIS}, read_only=True),
    _tool("accept", "Accept the current API as baseline",
          "Make the current state the new baseline and delete the repair plans for the named APIs. "
          "Only do this when the user says their code has been updated.",
          {"apis": {**_STR_LIST, "description": "API names to accept (required, to avoid accepting everything)"}},
          ["apis"], read_only=False, destructive=True),
    _tool("rollup", "Org-wide drift summary",
          "Combine report.json files from many repositories into one view by owner and by API.",
          {"paths": {**_STR_LIST, "description": "report.json files or directories to search"}},
          ["paths"], read_only=True),
]

PROMPTS = [
    {
        "name": "triage_drift",
        "title": "Triage API drift",
        "description": "Check every watched API and walk through what broke, who owns it and how to fix it.",
        "arguments": [{"name": "api", "description": "Only this API (optional)", "required": False}],
    },
]


class ToolError(Exception):
    pass


class Server:
    def __init__(self, config: str = "apimend.yaml", cwd: str | None = None):
        self.config = config
        self.cwd = Path(cwd or Path.cwd())
        self.handlers: dict[str, Callable[[dict], tuple[str, Any]]] = {
            "list_apis": self.list_apis, "scan": self.scan, "check": self.check, "diff": self.diff,
            "last_report": self.last_report, "snapshot": self.snapshot, "heal": self.heal,
            "get_plan": self.get_plan, "verify": self.verify, "accept": self.accept, "rollup": self.rollup,
        }

    # ------------------------------------------------------------- running the CLI

    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        """Run a CLI command in-process; stdout is the MCP channel, so capture everything."""
        from .cli import main

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), _chdir(self.cwd):
            try:
                code = main(["-c", self.config, *argv])
            except SystemExit as e:  # argparse errors
                code = e.code if isinstance(e.code, int) else 2
        return code, out.getvalue(), err.getvalue()

    def _cfg(self):
        from .config import ConfigError, load_config

        with _chdir(self.cwd):
            try:
                return load_config(self.config)
            except ConfigError as e:
                raise ToolError(f"{e}. Use the `scan` tool to find this project's APIs, then "
                                "`apimend scan` in a terminal writes the config.") from e

    @staticmethod
    def _apis(args: dict) -> list[str]:
        apis = args.get("apis") or []
        if not isinstance(apis, list) or not all(isinstance(a, str) for a in apis):
            raise ToolError("`apis` must be a list of API names")
        return apis

    # ----------------------------------------------------------------------- tools

    def list_apis(self, args: dict) -> tuple[str, Any]:
        from .store import Store

        cfg = self._cfg()
        store = Store(cfg.store)
        rows = []
        for a in cfg.apis:
            kind = "mcp" if a.mcp else "graphql" if a.graphql or a.operations else \
                "openapi" if a.spec else "live"
            rows.append({"name": a.name, "type": kind, "owner": a.owner,
                         "source": a.spec or a.graphql or (a.mcp if isinstance(a.mcp, str) else
                                                           " ".join(a.mcp or [])) or None,
                         "endpoints": [e.name for e in a.endpoints], "operations": a.operations,
                         "baseline": store.has_baseline(a.name)})
        data = {"config": str(cfg.path), "fail_on": cfg.fail_on, "waivers": len(cfg.waivers), "apis": rows}
        lines = [f"{len(rows)} API(s) in {cfg.path.name} (fail_on: {cfg.fail_on}):"]
        for r in rows:
            lines.append(f"- {r['name']} ({r['type']}{', owner ' + r['owner'] if r['owner'] else ''})"
                         + ("" if r["baseline"] else " - no baseline yet"))
        return "\n".join(lines), data

    def scan(self, args: dict) -> tuple[str, Any]:
        paths = args.get("paths") or ["."]
        argv = ["scan", *paths, "--format", "json"] + (["--include-local"] if args.get("include_local") else [])
        code, out, err = self._run(argv)
        if code != 0:
            raise ToolError(err.strip() or out.strip() or f"scan failed ({code})")
        data = json.loads(out)
        ready = sum(1 for a in data["apis"] if a["ready"])
        summary = [f"Scanned {data['files_scanned']} file(s): {len(data['apis'])} API(s), {ready} ready to watch."]
        for a in data["apis"]:
            summary.append(f"- {a['name']} ({a['kind']}; found via {', '.join(a['sources'])})"
                           + ("" if a["ready"] else " - needs setup"))
        return "\n".join(summary), data

    def check(self, args: dict) -> tuple[str, Any]:
        argv = ["check", *self._apis(args), "--format", "json", "--fail-on", "never"]
        if args.get("offline"):
            argv.append("--offline")
        code, out, err = self._run(argv)
        if not out.strip():
            raise ToolError(err.strip() or f"check failed ({code})")
        data = json.loads(out)
        if not args.get("include_info"):
            for a in data["apis"]:
                a["changes"] = [c for c in a["changes"] if c["severity"] != "info"]
        return _summarize(data), data

    def diff(self, args: dict) -> tuple[str, Any]:
        argv = ["diff", args["old"], args["new"], "--format", "json", "--fail-on", "never"]
        for op in args.get("operations") or []:
            argv += ["--operations", op]
        code, out, err = self._run(argv)
        if code == 2 or not out.strip():
            raise ToolError(err.strip() or f"diff failed ({code})")
        data = json.loads(out)
        return _summarize(data), data

    def last_report(self, args: dict) -> tuple[str, Any]:
        from .store import Store

        data = Store(self._cfg().store).load_report()
        if data is None:
            raise ToolError("no report yet; run the `check` tool first")
        return _summarize(data), data

    def snapshot(self, args: dict) -> tuple[str, Any]:
        return self._text(["snapshot", *self._apis(args)])

    def heal(self, args: dict) -> tuple[str, Any]:
        return self._text(["heal", *self._apis(args)] + (["--apply"] if args.get("apply") else []))

    def verify(self, args: dict) -> tuple[str, Any]:
        code, out, err = self._run(["verify", *self._apis(args)])
        if code == 2:
            raise ToolError(err.strip() or out.strip())
        return out.strip() + ("\n" + err.strip() if err.strip() else ""), {"passed": code == 0}

    def accept(self, args: dict) -> tuple[str, Any]:
        apis = self._apis(args)
        if not apis:
            raise ToolError("name the APIs to accept")
        return self._text(["accept", *apis])

    def get_plan(self, args: dict) -> tuple[str, Any]:
        from .store import Store

        p = Store(self._cfg().store).plan_path(args["api"], args["endpoint"])
        if not p.exists():
            raise ToolError(f"no plan for {args['api']}/{args['endpoint']}; run `check` then `heal`")
        plan = json.loads(p.read_text(encoding="utf-8"))
        return json.dumps(plan, indent=2), plan

    def rollup(self, args: dict) -> tuple[str, Any]:
        code, out, err = self._run(["rollup", *args["paths"], "--format", "json"])
        if code == 2 or not out.strip():
            raise ToolError(err.strip() or "rollup failed")
        data = json.loads(out)
        s = data["summary"]
        text = (f"{s['apis']} API(s) in {s['repos']} repo(s): {s['breaking_apis']} with breaking drift, "
                f"{s['healthy_apis']} healthy, {s['waived']} change(s) waived.")
        return text, data

    def _text(self, argv: list[str]) -> tuple[str, Any]:
        code, out, err = self._run(argv)
        text = (out.strip() + ("\n" + err.strip() if err.strip() else "")).strip()
        if code == 2:
            raise ToolError(text or f"{argv[0]} failed")
        return text, None

    # ------------------------------------------------------------------- protocol

    def handle(self, msg: dict) -> dict | None:
        method, id_ = msg.get("method"), msg.get("id")
        if id_ is None:
            return None  # notifications need no answer
        try:
            result = self._dispatch(method, msg.get("params") or {})
        except _RpcError as e:
            return {"jsonrpc": "2.0", "id": id_, "error": {"code": e.code, "message": str(e)}}
        return {"jsonrpc": "2.0", "id": id_, "result": result}

    def _dispatch(self, method: str | None, params: dict) -> dict:
        if method == "initialize":
            asked = params.get("protocolVersion")
            return {
                "protocolVersion": asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                "capabilities": {"tools": {}, "prompts": {}},
                "serverInfo": {"name": "apimend", "title": "apimend: API drift", "version": __version__},
                "instructions": INSTRUCTIONS,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            return self.call_tool(params.get("name"), params.get("arguments") or {})
        if method == "prompts/list":
            return {"prompts": PROMPTS}
        if method == "prompts/get":
            return self.get_prompt(params.get("name"), params.get("arguments") or {})
        raise _RpcError(-32601, f"method not found: {method}")

    def call_tool(self, name: str | None, args: dict) -> dict:
        handler = self.handlers.get(name or "")
        if handler is None:
            raise _RpcError(-32602, f"unknown tool: {name}")
        spec = next(t for t in TOOLS if t["name"] == name)
        missing = [k for k in spec["inputSchema"].get("required", []) if k not in args]
        if missing:
            return _error_result(f"missing argument(s): {', '.join(missing)}")
        try:
            text, data = handler(args)
        except ToolError as e:
            return _error_result(str(e))
        except Exception as e:  # report, don't crash the server
            return _error_result(f"{type(e).__name__}: {e}")
        result: dict[str, Any] = {"content": [{"type": "text", "text": text or "(no output)"}], "isError": False}
        if data is not None:
            result["content"].append({"type": "text", "text": json.dumps(data, indent=2)})
            result["structuredContent"] = data if isinstance(data, dict) else {"result": data}
        return result

    def get_prompt(self, name: str | None, args: dict) -> dict:
        if name != "triage_drift":
            raise _RpcError(-32602, f"unknown prompt: {name}")
        scope = f"the `{args['api']}` API" if args.get("api") else "every API in apimend.yaml"
        text = (
            f"Use the apimend tools to triage drift for {scope}.\n"
            "1. Call `check`. If it reports errors (no baseline, fetch failures), explain how to fix them.\n"
            "2. For each breaking change: say what changed, which code in this repository reads or sends it "
            "(search the code), and the smallest fix. Group changes that share a cause, such as a rename.\n"
            "3. For warnings, separate deadlines (deprecations, sunset dates) from the rest, earliest first.\n"
            "4. If changes are marked auto-fixable, offer to run `heal` and show the plan.\n"
            "5. Name the owner of each API when the report has one. Do not call `accept`."
        )
        return {"description": PROMPTS[0]["description"],
                "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


class _RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _error_result(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def _summarize(report: dict) -> str:
    s = report.get("summary", {})
    lines = [f"{s.get('breaking', 0)} breaking, {s.get('warning', 0)} warning, {s.get('info', 0)} info"
             + (f", {s['waived']} waived" if s.get("waived") else "")
             + (f", {s['errors']} error(s)" if s.get("errors") else "")]
    for a in report.get("apis", []):
        for e in a.get("errors", []):
            lines.append(f"! {a['name']}: {e}")
        for c in a.get("changes", []):
            if c.get("waived"):
                continue
            lines.append(f"[{c['severity']}] {a['name']} · {c['location']}: {c['message']}")
    return "\n".join(lines)


@contextlib.contextmanager
def _chdir(path: Path):
    old = Path.cwd()
    try:
        os.chdir(path)
        yield
    finally:
        os.chdir(old)


def serve(config: str = "apimend.yaml", stdin=None, stdout=None) -> int:
    """Read JSON-RPC messages, one per line, and answer them until stdin closes."""
    stdin = stdin or sys.stdin
    if stdout is None:
        # stdout is the protocol channel. Anything else that writes to file descriptor 1
        # (a child process, a C extension) would corrupt it, so keep a private copy of the
        # channel and point fd 1 at stderr.
        stdout = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
        sys.stdout.flush()
        os.dup2(2, 1)
    server = Server(config)
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            if isinstance(msg, list):  # batches (older protocol versions)
                replies = [r for r in (server.handle(m) for m in msg if isinstance(m, dict)) if r]
                reply = replies or None
            elif isinstance(msg, dict):
                reply = server.handle(msg)
            else:
                reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
        if reply is not None:
            try:
                stdout.write(json.dumps(reply) + "\n")
                stdout.flush()
            except (BrokenPipeError, ValueError):  # the client went away
                with contextlib.suppress(Exception):
                    stdout.close()
                return 0
    return 0
