# forge-mcp

**Author, compile, run, and commit generative-music E-- Recipes directly from any MCP-capable agent (Claude Desktop, Cursor, …).** forge-mcp exposes the Forge E-- library note catalog + vault as an MCP server and closes the authoring loop end-to-end: the agent picks a chip from the catalog, drafts a Recipe, verifies it parses, runs it in a sandbox, previews the artifact, and commits the finished Recipe to a vault note. All 6 tools ship today.

```
[library note catalog] → [compile] → [run] → [commit] → [vault note with recipe_version bump]
```

## Install into Claude Code

**Fastest path** — Claude Code spawns forge-mcp as a stdio subprocess. Full walkthrough at [docs/claude-code-install.md](docs/claude-code-install.md).

```bash
# 1. Install from PyPI (https://pypi.org/project/forge-recipe-mcp/)
pip install forge-recipe-mcp

# 2. Export your forge-transpile token (see "The two tokens" below)
export FORGE_MCP_BEARER=<your-forge-transpile-token>

# 3. Register with Claude Code
claude mcp add forge-mcp \
  -e FORGE_MCP_BEARER=$FORGE_MCP_BEARER \
  -e FORGE_TRANSPILE_URL=https://forge.thecodingarena.com \
  -e FORGE_VAULT_PATH=$HOME/forge-vaults/bluh \
  -e FORGE_MCP_TRANSPORT=stdio \
  -- forge-mcp

# 4. Start Claude Code and ask "list the notes in my forge music library."
```

## Install (other clients)

Full walkthrough (Claude Desktop config, forge-transpile Bearer acquisition, verification smoke, troubleshooting): [docs/install.md](docs/install.md).

Quick paths:

```bash
# From source (pip + editable install for development)
pip install -e ".[dev]"
python -m forge_mcp.server

# Docker
docker build -t forge-mcp:latest .
# The container listens on all its own interfaces, so it needs an access token.
export FORGE_MCP_ACCESS_TOKEN=$(openssl rand -hex 32)
docker run --rm -p 127.0.0.1:8765:8765 \
    -e FORGE_MCP_ACCESS_TOKEN \
    -e FORGE_MCP_BEARER \
    -e FORGE_TRANSPILE_URL=https://forge.thecodingarena.com \
    -e FORGE_VAULT_PATH=/path/to/your/vault \
    forge-mcp:latest
```

Environment:

- `FORGE_TRANSPILE_URL` — base URL of the forge-transpile service. Default: `http://localhost:8000`.
- `FORGE_VAULT_PATH` — local vault directory for `forge_read_notes_in_vault` + `forge_commit_recipe`. Default: `~/forge-vaults/bluh`.
- `FORGE_MCP_HOST` — host to bind. Default: `127.0.0.1` (this machine only). Any other host needs `FORGE_MCP_ACCESS_TOKEN`.
- `FORGE_MCP_ACCESS_TOKEN` — forge-mcp's own token; see "The two tokens". Unset by default.
- `FORGE_MCP_PUBLIC_HOST` — the one public host name a reverse proxy on this machine forwards (a bare name such as `mcp.example.org`). Unset by default; any other name is answered 421. Needs `FORGE_MCP_ACCESS_TOKEN`.
- `FORGE_MCP_PORT` — port to bind. Default: `8765`.
- `FORGE_MCP_BEARER` — the forge-transpile token held by the server. Used by stdio installs, when a request on this machine has no `Authorization` header, and (with an access token) for every call to the service.

## Claude Desktop config

Add to `~/Library/Application Support/Claude/claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "forge-mcp": {
      "url": "http://localhost:8765/mcp",
      "headers": {
        "Authorization": "Bearer <your-forge-transpile-token>"
      }
    }
  }
}
```

Which token goes there: see "The two tokens" below.

## Tools

**Read** (no side effects):

- `forge_read_note_catalog({domain?})` — list Forge library notes; every entry carries the E-- signature the agent needs to `Call` it.
- `forge_read_notes_in_vault({filter?})` — list vault notes with a `has_recipe` + `recipe_version` summary. Backed by a local filesystem walk (CW-MCP-2-E).

**Author** (deterministic — no LLM, no vault write):

- `forge_compile_recipe({source})` — Recipe → Python. Returns compiled source + unresolved slot count, OR a structured parse error with line/column (per drain CW-recipe-parser-line-info).
- `forge_run_recipe({source, domains?})` — compile + execute in a resource-limited server sandbox. Returns a short preview + a `run_id`; artifacts (MusicXML / MIDI / PNGs) accessible via the `forge-artifact://` resource.
- `forge_get_run_result({run_id})` — fetch full stdout/stderr + artifact manifest of a previous run. 7-day TTL, per-Bearer isolation.

**Commit**:

- `forge_commit_recipe({source, note_id, expected_version?})` — persist Recipe to a vault note (facet-scoped — Description + Python + frontmatter survive byte-for-byte). Bumps `recipe_version` in the note's frontmatter. Optimistic-concurrency via `expected_version`; version-conflict returns `isError:true` with expected + current numbers.

**Your own agent** (stdio only; no token; see "Let your own agent answer a Forge question"):

- `forge_agent_get_request({vault?})` — the question the Obsidian command "Ask my own agent" wrote: its id, the grammar card and its version, and the `message` to answer, exactly as the plugin wrote it into `request.json` (this server builds no message). Writes nothing.
- `forge_agent_put_answer({vault?, request_id, agent, answer})` — writes `<vault>/.forge/agent/answer.json` and nothing else. `answer` holds exactly one of `lines`, `question`, `error` or `gap`.

## Let your own agent answer a Forge question

For a person who runs the Forge sentence service from their own checkout: your agent reads the question, you preview its answer in Obsidian ("Preview my agent's answer"), and the note changes only when you press Enter there. What the agent reads (the grammar card, your sentence and the note's lines) goes to that agent's model provider.

These two tools work over **stdio only** and refuse every other transport. They need no token and call no service. The grammar card is read (never run) from the file `FORGE_GRAMMAR_CARD_FILE` names, the `grammar_card.py` of your service checkout; it is not part of this package.

Set it up from an empty folder (not inside a vault), so the agent has no other reason to touch your notes:

```bash
mkdir -p ~/forge-agent-session && cd ~/forge-agent-session
claude mcp add forge-agent \
  -e FORGE_MCP_TRANSPORT=stdio \
  -e "FORGE_VAULTS=my-vault:$HOME/path/to/my-vault" \
  -e "FORGE_GRAMMAR_CARD_FILE=$HOME/path/to/service-checkout/grammar_card.py" \
  -- forge-mcp
```

**Allow the agent only the two `forge_agent_*` tools.** This server also offers tools that write and delete notes. Start the session with no built-in tools and with nothing else allowed (anything not listed is refused without asking):

```bash
claude --tools "" --permission-mode dontAsk \
  --allowedTools "mcp__forge-agent__forge_agent_get_request,mcp__forge-agent__forge_agent_put_answer"
```

Allow rules in your own Claude Code settings still apply; check that none of them covers another tool of this server. Do not give this server a token for this use.

## Resources

- `forge-note:///{domain}/{name}` — library note content.
- `forge-artifact:///{run_id}/{artifact_name}` — on-demand binary fetch for run artifacts. Text mimes return via `text`; binaries via base64 `blob`.
- `forge-recipe:///{note_id}/v{n}` — Recipe body at a specific `recipe_version` (git-tracked vaults only; returns "history unavailable" text otherwise).

## The two tokens

- **The forge-transpile token** — the service's token, the value its operator set as `FORGE_TRANSPILE_SECRET`. forge-mcp forwards it on the calls that reach the service; it comes from your client's `Authorization` header, or from `FORGE_MCP_BEARER`. Get it from whoever runs the service you point `FORGE_TRANSPILE_URL` at (for your own service, it is the value you set). Do not copy it out of another app's files.
- **forge-mcp's access token** — `FORGE_MCP_ACCESS_TOKEN`, a value you invent (for example the output of `openssl rand -hex 32`). Needed when forge-mcp listens beyond this machine or sits behind a reverse proxy. Clients then send **this** token as `Authorization: Bearer <access token>`, and the server takes the forge-transpile token from its own `FORGE_MCP_BEARER`.

## Auth

By default forge-mcp listens on `127.0.0.1`, so only this machine can reach it. It does not validate the forge-transpile token itself — forge-transpile is the source of truth. A 401 or 403 from forge-transpile surfaces as `isError: true` with an actionable message the agent can read (drain CW-MCP-1-B). The local tools (read, write, delete, register a vault) make no call to the service, so on this machine any non-empty bearer reaches them.

On any other host, or with `FORGE_MCP_PUBLIC_HOST` set, forge-mcp refuses to start without `FORGE_MCP_ACCESS_TOKEN`, and with it every HTTP request must carry that token. The token travels in a header: use TLS (a reverse proxy) if the network is not yours. The stdio transport is not affected.

A token must be visible ASCII with no spaces or line breaks. forge-mcp's error messages never repeat a token.

Rotation: change `FORGE_TRANSPILE_SECRET` on forge-transpile, then update the token in your client or in `FORGE_MCP_BEARER`.

## Developing

Run the tests with `venv/bin/python -m pytest -q`. The version the package reports comes from the installed metadata, so after the version in `pyproject.toml` changes, `venv/bin/pip install -e .` refreshes it; until then `test_version_matches_pyproject_when_installed` fails.

## Related repos

- **[forge](https://github.com/frmoded/forge)** — the E-- parser + transpiler + core music library. forge-mcp vendors a snapshot of `forge/recipe/` per the CW-MCP-2-A architecture; drift is caught by `scripts/check-recipe-drift.sh` in the forge-transpile repo.
- **[forge-transpile](https://github.com/frmoded/forge-transpile)** — the FastAPI service exposing `/compile` / `/run` / `/catalog` etc. that forge-mcp's tools proxy for the transpile + sandboxed-run paths. Vault reads + commits are LOCAL and don't hit forge-transpile.
- **forge-client-obsidian** — the Obsidian plugin end of the same authoring loop. forge-mcp writes to the SAME vault the plugin reads/renders; both share the note-file format.

<!-- mcp-name: io.github.frmoded/forge-mcp -->
