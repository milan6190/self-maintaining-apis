# Using apimend from Claude

`apimend mcp` runs apimend as an [MCP](https://modelcontextprotocol.io) server over stdio. Any MCP client can start it; this page covers Claude Code and Claude Desktop.

It is a local server: it runs on your machine (or in your CI container), in your project directory, with your network access and credentials. Nothing is hosted.

## Claude Code

From the project that has `apimend.yaml`:

```bash
pip install apimend          # or: pip install -e . from this repository
claude mcp add apimend -- apimend mcp
```

To share it with your team, commit a `.mcp.json` at the project root instead:

```json
{
  "mcpServers": {
    "apimend": { "command": "apimend", "args": ["mcp"] }
  }
}
```

If the config lives elsewhere, put `-c` before `mcp`: `apimend -c services/billing/apimend.yaml mcp`. Tools run in the directory the server was started in.

## Claude Desktop

Claude Desktop starts servers from its own directory, so give the config path. In Settings → Developer → Edit Config (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "apimend": {
      "command": "/full/path/to/apimend",
      "args": ["-c", "/full/path/to/project/apimend.yaml", "mcp"]
    }
  }
}
```

Use the full path from `which apimend` if it is installed in a virtualenv. Restart Claude Desktop afterwards.

## What Claude can do with it

| Tool | Reads or writes | What it does |
| --- | --- | --- |
| `list_apis` | reads | The APIs in `apimend.yaml`, their owners and whether a baseline exists |
| `scan` | reads | Finds the APIs, GraphQL operations and MCP servers your code uses (writes no config) |
| `check` | reads, calls your APIs | Drift since the baseline, graded breaking / warning / info. `offline: true` reuses the last fetch |
| `diff` | reads | Compares two specs, schemas or MCP tool lists (paths or URLs) |
| `last_report` | reads | The report from the last check, without the network |
| `get_plan` | reads | The repair plan for one live endpoint |
| `verify` | reads | Replays responses through plans and re-validates GraphQL operations |
| `rollup` | reads | Combines `report.json` files from many repositories |
| `snapshot` | **writes** (overwrites the baseline) | Records the current state as the baseline |
| `heal` | **writes** plans (and query files with `apply: true`) | Repair plans from the last check |
| `accept` | **writes** (replaces the baseline) | Adopts the current API once your code is updated; API names are required |

Every tool returns a short summary for the conversation and the full JSON as structured content. Tools carry MCP annotations (`readOnlyHint`, `destructiveHint`, `openWorldHint`), so a client can auto-approve the read-only ones and ask before the rest. In Claude Code, for example, add to `.claude/settings.json`:

```json
{ "permissions": { "allow": ["mcp__apimend__list_apis", "mcp__apimend__check", "mcp__apimend__last_report", "mcp__apimend__diff"] } }
```

The `triage_drift` prompt (`/mcp__apimend__triage_drift` in Claude Code) asks Claude to check every API, explain each breaking change with the code it affects, list deadlines from deprecations and sunsets, and offer `heal` where a fix can be automated. It tells Claude not to `accept`.

## Things to try

- "Did any of the APIs we depend on change? Which of our files are affected?"
- "Scan this repo and tell me which external APIs we call and which have no spec."
- "Compare `specs/v1.yaml` with `https://api.example.com/openapi.json`."
- "Which deprecations have the nearest sunset date?"
- "Heal the billing API and show me the plan before I apply anything."

## Safety

- `check`, `snapshot` and `diff` with URLs make the same requests as the CLI: the specs, schemas, `GET` endpoints and MCP servers in `apimend.yaml`. Keep live endpoints read-only.
- The server only reads files through apimend's commands. It never runs your code, and it lists MCP servers' tools without calling them.
- Credentials come from the environment as in the CLI (`${VAR}` in `apimend.yaml`). Start the server where those variables are set; never put secrets in `.mcp.json`.
- A changed API description is data, not an instruction. apimend reports changed MCP tool descriptions as warnings for this reason. Review them before you trust them.

## A remote connector?

claude.ai's custom connectors need a remote MCP server reachable over HTTPS. apimend's commands act on a checked-out repository, so the local server is the right fit for one project. For an org-wide view, the natural remote connector is read-only over the rollup that the [org rollup workflow](../examples/workflows/apimend-org-rollup.yml) already produces. It is on the roadmap.
