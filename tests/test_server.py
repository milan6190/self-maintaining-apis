"""`apimend mcp`: apimend served as MCP tools."""

import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from apimend import __version__
from apimend.mcp import list_tools_stdio
from apimend.server import TOOLS, Server, serve

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


@pytest.fixture
def project(tmp_path):
    dst = tmp_path / "agent-tools"
    shutil.copytree(EXAMPLES / "agent-tools", dst, ignore=shutil.ignore_patterns(".apimend"))
    return dst


def call(server, name, **args):
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": name, "arguments": args}})
    return reply["result"]


def test_any_mcp_client_can_list_the_tools(project):
    # apimend's own MCP client lists apimend's MCP server: the two sides agree.
    doc = list_tools_stdio([sys.executable, "-m", "apimend", "mcp"], cwd=str(project))
    assert doc["server"]["name"] == "apimend"
    assert doc["server"]["version"] == __version__
    assert set(doc["tools"]) == {t["name"] for t in TOOLS}
    assert doc["tools"]["check"]["annotations"]["readOnlyHint"] is True
    assert doc["tools"]["accept"]["annotations"]["destructiveHint"] is True
    assert "triage_drift" in doc.get("prompts", {})


def test_stdio_round_trip_keeps_stdout_clean(project):
    msgs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "snapshot", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_apis", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "nope"},
    ]
    r = subprocess.run([sys.executable, "-m", "apimend", "mcp"], cwd=project, capture_output=True, text=True,
                       input="".join(json.dumps(m) + "\n" for m in msgs), timeout=60)
    replies = [json.loads(line) for line in r.stdout.splitlines()]  # every stdout line is JSON-RPC
    assert [x["id"] for x in replies] == [1, 2, 3, 4]
    assert replies[0]["result"]["serverInfo"]["name"] == "apimend"
    assert replies[1]["result"]["isError"] is False
    assert "baseline saved" in replies[1]["result"]["content"][0]["text"]
    apis = replies[2]["result"]["structuredContent"]["apis"]
    assert apis[0]["name"] == "shipping-tools" and apis[0]["baseline"] is True and apis[0]["type"] == "mcp"
    assert replies[3]["error"]["code"] == -32601


def test_check_heal_flow_in_process(project, monkeypatch):
    s = Server(cwd=str(project))
    monkeypatch.setenv("TOOLS_VERSION", "v1")
    assert not call(s, "snapshot")["isError"]

    monkeypatch.setenv("TOOLS_VERSION", "v2")
    r = call(s, "check")
    assert not r["isError"]
    data = r["structuredContent"]
    assert data["summary"]["breaking"] > 0
    assert all(c["severity"] != "info" for a in data["apis"] for c in a["changes"])
    assert r["content"][0]["text"].startswith(f"{data['summary']['breaking']} breaking")
    assert "[breaking] shipping-tools" in r["content"][0]["text"]

    last = call(s, "last_report")["structuredContent"]
    assert last["summary"] == data["summary"]

    # offline check reuses the fetched v2 data even with v1 in the environment
    monkeypatch.setenv("TOOLS_VERSION", "v1")
    assert call(s, "check", offline=True)["structuredContent"]["summary"]["breaking"] == data["summary"]["breaking"]


def test_diff_and_rollup(project, tmp_path):
    old, new = tmp_path / "old.json", tmp_path / "new.json"
    base = {"openapi": "3.0.0", "info": {"title": "t", "version": "1"}, "paths": {"/a": {"get": {
        "responses": {"200": {"description": "ok", "content": {"application/json": {"schema": {
            "type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}}}}}}}}}
    old.write_text(json.dumps(base))
    gone = json.loads(json.dumps(base))
    gone["paths"] = {}
    new.write_text(json.dumps(gone))
    s = Server(cwd=str(project))
    r = call(s, "diff", old=str(old), new=str(new))
    assert r["structuredContent"]["summary"]["breaking"] == 1

    assert call(s, "rollup", paths=[str(tmp_path / "missing")])["isError"]


def test_errors_are_tool_results_not_crashes(tmp_path):
    s = Server(cwd=str(tmp_path))  # no apimend.yaml here
    r = call(s, "list_apis")
    assert r["isError"] and "not found" in r["content"][0]["text"]
    assert call(s, "accept")["isError"]  # apis is required
    assert call(s, "get_plan", api="x", endpoint="y")["isError"]
    assert call(s, "diff", old="/nope.json", new="/nope2.json")["isError"]
    reply = s.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "rm_rf"}})
    assert reply["error"]["code"] == -32602


def test_scan_reports_dependencies(tmp_path):
    shutil.copytree(EXAMPLES / "scan-demo", tmp_path / "scan-demo")
    s = Server(cwd=str(tmp_path / "scan-demo"))
    r = call(s, "scan")
    names = {a["name"] for a in r["structuredContent"]["apis"]}
    assert {"shipping-tools", "docs-search-mcp"} <= names
    assert not (tmp_path / "scan-demo" / "apimend.yaml").exists()  # read-only: writes nothing


def test_prompt_and_protocol_basics():
    s = Server()
    init = s.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
    assert init["result"]["protocolVersion"] == "2024-11-05"
    odd = s.handle({"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}})
    assert odd["result"]["protocolVersion"] == "2025-06-18"
    p = s.handle({"jsonrpc": "2.0", "id": 3, "method": "prompts/get",
                  "params": {"name": "triage_drift", "arguments": {"api": "billing"}}})
    assert "`billing`" in p["result"]["messages"][0]["content"]["text"]
    assert s.handle({"jsonrpc": "2.0", "method": "notifications/cancelled"}) is None


def test_serve_handles_bad_lines_and_batches():
    out = io.StringIO()
    lines = "not json\n" + json.dumps([{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                       {"jsonrpc": "2.0", "method": "notifications/x"}]) + "\n"
    serve(stdin=io.StringIO(lines), stdout=out)
    first, second = [json.loads(x) for x in out.getvalue().splitlines()]
    assert first["error"]["code"] == -32700
    assert second == [{"jsonrpc": "2.0", "id": 1, "result": {}}]
