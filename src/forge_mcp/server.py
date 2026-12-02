"""forge-mcp server bootstrap.

Wire the two read-only tools and the forge-note resource template onto a
FastMCP instance, then serve via Streamable HTTP.

SDK choice: FastMCP from `mcp.server.fastmcp`. Chosen because the decorator
model gives us clean tool registration without hand-authoring the JSON-RPC
dispatch, and it ships Streamable HTTP transport out of the box
(`run(transport="streamable-http")`).

Env:
  FORGE_MCP_PORT — port to bind. Default 8765.
  FORGE_MCP_PUBLIC_HOST — the one public host name a reverse proxy on this
    machine forwards to a 127.0.0.1 server. Needs FORGE_MCP_ACCESS_TOKEN.
  FORGE_MCP_HOST — host to bind. Default 127.0.0.1 (this machine only). Any
    other host is refused at start unless FORGE_MCP_ACCESS_TOKEN is set.
  FORGE_MCP_ACCESS_TOKEN — forge-mcp's OWN token (you invent it). When set,
    every HTTP request must carry it as `Authorization: Bearer <token>`; the
    forge-transpile token is then taken from FORGE_MCP_BEARER on the server and
    the access token is never passed on. Not used by the stdio transport.
  FORGE_MCP_BEARER — DEV FALLBACK ONLY. Used when the incoming Streamable
    HTTP request has no Authorization header (e.g., a locally-run test
    without a full MCP client). CW-MCP-1-B extracts per-request Bearer
    from `Context.request_context.request.headers['authorization']` in
    production; the env var lets the smoke script authenticate against a
    live forge-transpile without wiring a full MCP client.
"""
from __future__ import annotations

import hmac
import ipaddress
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import Context, FastMCP  # type: ignore[import-untyped]
from mcp.server.transport_security import TransportSecuritySettings  # type: ignore[import-untyped]
from mcp.types import CallToolResult, TextContent

from . import __version__
from .auth import (
  BearerExtractionError,
  auth_error_to_tool_result,
  checked_token,
  extract_bearer_from_request,
)
from .resources.artifact_uri import read_artifact_resource
from .resources.note_uri import parse_forge_note_uri, read_note_resource
from .resources.recipe_uri import read_recipe_resource
from .tools import (
  agent_get_request,
  agent_put_answer,
  check_git_lock,
  commit_recipe,
  compile_recipe,
  copy_asset,
  create_asset,
  create_directory,
  create_markdown_note,
  create_note,
  delete_directory,
  delete_note,
  edit_markdown_note,
  get_run_result,
  list_directory,
  list_vaults,
  move_asset,
  read_messages,
  read_note,
  read_note_catalog,
  read_notes_in_vault,
  register_vault,
  rename_note,
  render_music,
  render_viz,
  run_recipe,
  save_image_from_url,
  unregister_vault,
  write_message,
)
from .vault_fs import VaultFS, VaultFSError
from .vault_registry import VaultRegistry, VaultRegistryError

log = logging.getLogger("forge-mcp")


def _to_call_tool_result(payload: dict[str, Any]) -> CallToolResult:
  """Convert an internal `{content, structuredContent, isError}` dict
  (the shape every tool's `run()` returns) into a `CallToolResult`
  object.

  Drain 2026-07-14-1225 — pre-drain, tool handlers returned this dict
  directly to FastMCP, which then treated the WHOLE dict as the
  structured payload and wrapped it again → clients saw
  `structuredContent.structuredContent.<field>` nesting. FastMCP's
  `FuncMetadata.convert_result` (mcp/server/fastmcp/utilities/
  func_metadata.py L114) passes `CallToolResult` instances through
  UNCHANGED, so returning one from the wrapper collapses the double-
  wrap.

  Text content items in `payload["content"]` follow the
  `{type: "text", text: str}` shape — convert each to `TextContent`.
  """
  raw_content = payload.get("content", []) or []
  content_blocks: list[Any] = []
  for item in raw_content:
    if isinstance(item, dict) and item.get("type") == "text":
      content_blocks.append(TextContent(type="text", text=item.get("text", "")))
    else:
      # Defensive — pre-drain shape only ever produced text items;
      # future non-text (image / resource) items would fall through
      # untouched, but at present we don't emit them.
      content_blocks.append(item)
  return CallToolResult(
    content=content_blocks,
    structuredContent=payload.get("structuredContent"),
    isError=bool(payload.get("isError", False)),
  )


def _agent_transport(ctx: Context) -> str:
  """The transport the forge_agent_* tools see: `stdio` only when this server was started for stdio AND the call carries no HTTP request."""
  try:
    request = ctx.request_context.request
  except (AttributeError, LookupError, ValueError):
    request = None
  if request is not None:
    return "streamable-http"
  return os.environ.get("FORGE_MCP_TRANSPORT", "streamable-http").strip().lower()


def _env_bearer() -> str:
  """FORGE_MCP_BEARER, empty when unset. A value that cannot travel in a header
  is refused here, by the variable's name and without repeating it."""
  return checked_token(
    os.environ.get("FORGE_MCP_BEARER", "").strip(),
    where="FORGE_MCP_BEARER is malformed: it",
  )


def _bearer_from_context(ctx: Context) -> str:
  """Extract the per-request Bearer, falling back to FORGE_MCP_BEARER.

  Raises BearerExtractionError when neither the request's Authorization
  header nor the env fallback provide a token. Tool handlers translate
  that exception via `auth_error_to_tool_result` so the agent sees a
  clean `isError: true` with an actionable message.

  Design (CW-MCP-1-B): per-request extraction is the primary path so a
  single forge-mcp instance can serve multiple agents each with their
  own token. The env fallback is dev-only for smoke scripts.
  """
  req_ctx = getattr(ctx, "request_context", None)
  request = getattr(req_ctx, "request", None) if req_ctx else None
  if request is not None:
    try:
      return extract_bearer_from_request(request).token
    except BearerExtractionError:
      # Try the env fallback before propagating the failure — cohort
      # smoke scripts may hit forge-mcp locally without a full MCP
      # client that sets Authorization.
      env_bearer = _env_bearer()
      if env_bearer:
        return env_bearer
      raise
  # No request context available (shouldn't happen with Streamable HTTP,
  # but be defensive). Fall back to env or raise.
  env_bearer = _env_bearer()
  if env_bearer:
    return env_bearer
  from .auth import BearerMissingError

  raise BearerMissingError(
    "No Authorization header on the request and FORGE_MCP_BEARER is not "
    "set. Configure your MCP client with 'Bearer <token>' — see "
    "docs/install.md."
  )


# ---------------------------------------------------------------------------
# Where the HTTP transports listen, and who may call them
# ---------------------------------------------------------------------------
# forge-mcp does not validate the forge-transpile token, and its local tools
# (read, write, delete, register a vault) need no upstream call. So a server
# reachable from another machine must check a token of its own on every request.

_DEFAULT_HOST = "127.0.0.1"
# Forwarded instead of a forge-transpile token when none is configured: local
# tools work, and a tool that calls the service gets its plain rejection.
_UPSTREAM_UNSET = "FORGE_MCP_BEARER-not-set"


def _bind_host(host: str | None = None) -> str:
  return host or os.environ.get("FORGE_MCP_HOST", "").strip() or _DEFAULT_HOST


def _is_this_machine_only(host: str) -> bool:
  """True for `localhost` and loopback addresses; any other name or address
  counts as reachable from elsewhere."""
  name = host.strip().strip("[]").lower()
  if name == "localhost":
    return True
  try:
    return ipaddress.ip_address(name).is_loopback
  except ValueError:
    return False


# One public name a reverse proxy on this machine may forward to a server that
# listens on 127.0.0.1 (the MCP library answers any other Host name with 421).
_PUBLIC_HOST_PART = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_PUBLIC_HOST = re.compile(rf"{_PUBLIC_HOST_PART}(?:\.{_PUBLIC_HOST_PART})*")


def _public_host() -> str:
  """FORGE_MCP_PUBLIC_HOST in lower case, empty when unset."""
  name = os.environ.get("FORGE_MCP_PUBLIC_HOST", "").strip().lower()
  if name and not (len(name) <= 253 and _PUBLIC_HOST.fullmatch(name)):
    raise SystemExit(
      "forge-mcp did not start: FORGE_MCP_PUBLIC_HOST must be a bare host name "
      "such as mcp.example.org (no scheme, port, path, spaces, list or "
      "wildcard)."
    )
  return name


def _transport_security(host: str, public_host: str) -> TransportSecuritySettings | None:
  """The library's Host and Origin check, with the proxy's public name added.
  None leaves the library's own default."""
  if not public_host or not _is_this_machine_only(host):
    return None
  local = ("127.0.0.1", "localhost", "[::1]")
  return TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=[f"{name}:*" for name in local] + [public_host, f"{public_host}:*"],
    allowed_origins=[f"http://{name}:*" for name in local]
    + [f"https://{public_host}", f"https://{public_host}:*"],
  )


class AccessTokenGate:
  """ASGI wrapper used when FORGE_MCP_ACCESS_TOKEN is set.

  Every HTTP request must carry the access token as `Authorization: Bearer
  <token>`; anything else gets 401 before the MCP app sees it. On an accepted
  request the header is REPLACED with the forge-transpile token configured on
  the server, so the access token is never passed on.
  """

  def __init__(self, app: Any, *, access_token: str, upstream_bearer: str) -> None:
    self._app = app
    self._token = access_token.encode("utf-8")
    self._upstream = (upstream_bearer or _UPSTREAM_UNSET).encode("utf-8")

  def _carries_token(self, headers: list[tuple[bytes, bytes]]) -> bool:
    given = [value for name, value in headers if name.lower() == b"authorization"]
    if len(given) != 1:
      return False
    scheme, _, token = given[0].partition(b" ")
    return scheme.lower() == b"bearer" and hmac.compare_digest(token.strip(), self._token)

  async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
    if scope["type"] == "lifespan":
      await self._app(scope, receive, send)
      return
    if scope["type"] != "http":
      await send({"type": "websocket.close", "code": 1008})
      return
    if not self._carries_token(scope["headers"]):
      body = (
        b"forge-mcp refused this request: send this server's access token "
        b"(the value of FORGE_MCP_ACCESS_TOKEN) as 'Authorization: Bearer "
        b"<access token>'.\n"
      )
      await send({
        "type": "http.response.start",
        "status": 401,
        "headers": [
          (b"content-type", b"text/plain; charset=utf-8"),
          (b"content-length", str(len(body)).encode("ascii")),
          (b"www-authenticate", b"Bearer"),
        ],
      })
      await send({"type": "http.response.body", "body": body})
      return
    headers = [(n, v) for n, v in scope["headers"] if n.lower() != b"authorization"]
    headers.append((b"authorization", b"Bearer " + self._upstream))
    await self._app({**scope, "headers": headers}, receive, send)


def _serve_app(app: Any, host: str, port: int) -> None:
  import uvicorn

  uvicorn.run(app, host=host, port=port, log_level="info")


def _make_server(
  host: str | None = None,
  port: int | None = None,
  vault_registry: VaultRegistry | None = None,
) -> FastMCP:
  # CW-MCP-multi-vault-create-dir: construct the registry once at
  # startup, thread through to every vault-touching tool. If the caller
  # (tests) injects one, use that; otherwise parse from env.
  if vault_registry is None:
    try:
      vault_registry = VaultRegistry.from_env()
    except VaultRegistryError as exc:
      # Fatal — server can't serve vault tools without a usable registry.
      log.error("Vault registry unavailable: %s", exc)
      raise
  # Local capture so nested handlers keep type-narrow reference.
  registry: VaultRegistry = vault_registry
  # The public name is accepted only on a server that also checks its own token
  # (main() refuses to start with one and not the other). stdio has no Host.
  stdio = os.environ.get("FORGE_MCP_TRANSPORT", "").strip().lower() == "stdio"
  guarded = bool(os.environ.get("FORGE_MCP_ACCESS_TOKEN", "").strip())
  public_host = _public_host() if guarded and not stdio else ""
  server: FastMCP = FastMCP(
    name="forge-mcp",
    instructions=(
      "forge-mcp exposes the Forge E-- library note catalog + vault as tools "
      "and library notes as forge-note:///domain/name resources."
    ),
    host=_bind_host(host),
    port=port or int(os.environ.get("FORGE_MCP_PORT", "8765")),
    stateless_http=True,
    transport_security=_transport_security(_bind_host(host), public_host),
  )

  # ---------------------------------------------------------------------------
  # Tools
  # ---------------------------------------------------------------------------

  # Drain 2026-07-14-1225 — every tool wrapper returns a
  # `CallToolResult` (built from the internal `run()`'s dict envelope
  # via `_to_call_tool_result`) so FastMCP passes it through unchanged
  # instead of double-wrapping. The `run()` functions themselves keep
  # returning the dict envelope so existing per-tool unit tests
  # (which call `run()` directly) stay stable.
  @server.tool(
    name=read_note_catalog.TOOL_NAME,
    description=read_note_catalog.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_read_note_catalog(
    ctx: Context,
    domain: str | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    result = await read_note_catalog.run(
      arguments={"domain": domain} if domain is not None else {},
      bearer=bearer,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=compile_recipe.TOOL_NAME,
    description=compile_recipe.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_compile_recipe(
    ctx: Context,
    source: str,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    result = await compile_recipe.run(
      arguments={"source": source},
      bearer=bearer,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=run_recipe.TOOL_NAME,
    description=run_recipe.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_run_recipe(
    ctx: Context,
    source: str,
    domains: list[str] | None = None,
    resolve_slot: dict[str, str] | None = None,
    vault: str | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"source": source}
    if domains is not None:
      args["domains"] = domains
    # CW-forge-mcp-wire-resolve-slot-at-fastmcp-wrapper (drain 1200).
    # Drain 1405 landed resolve_slot in tools/run_recipe.py's INPUT_SCHEMA
    # + run() body but forgot this wrapper — FastMCP generates the wire
    # schema from THIS function's signature, so without the param here
    # the value never reached the adapter.
    if resolve_slot is not None:
      args["resolve_slot"] = resolve_slot
    # Drain 2026-07-27-1400 — vault param resolves wikilink closures
    # via VaultRegistry; passed through to tools/run_recipe.py::run.
    if vault is not None:
      args["vault"] = vault
    result = await run_recipe.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=get_run_result.TOOL_NAME,
    description=get_run_result.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_get_run_result(
    ctx: Context,
    run_id: str,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    result = await get_run_result.run(arguments={"run_id": run_id}, bearer=bearer)
    return _to_call_tool_result(result)

  # Drain CW-MCP-2-E — LOCAL VaultFS-backed handler (no forge-transpile
  # HTTP roundtrip). Bearer still extracted so mis-configured clients
  # fail loudly at the same layer as every other tool; not threaded
  # downstream because the local read has no upstream service to hit.
  # CW-MCP-multi-vault-create-dir — `vault` param routes through the
  # registry.
  @server.tool(
    name=read_notes_in_vault.TOOL_NAME,
    description=read_notes_in_vault.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_read_notes_in_vault(
    ctx: Context,
    filter: str | None = None,
    vault: str | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {}
    if filter is not None:
      args["filter"] = filter
    if vault is not None:
      args["vault"] = vault
    result = await read_notes_in_vault.run(
      arguments=args,
      bearer=bearer,
      vault_registry=registry,
    )
    return _to_call_tool_result(result)

  # Drain CW-MCP-2-C — commit_recipe writes to the LOCAL vault fs
  # directly (Option C — see drain §Architecture Question). Bearer is
  # still extracted so a mis-configured client can't invoke commit; the
  # bearer is threaded to the internal `forge_run_recipe` call that
  # produces artifacts.
  @server.tool(
    name=commit_recipe.TOOL_NAME,
    description=commit_recipe.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_commit_recipe(
    ctx: Context,
    source: str,
    note_id: str,
    expected_version: int | None = None,
    vault: str | None = None,
    message: str | None = None,
    inputs: list[str] | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"source": source, "note_id": note_id}
    if expected_version is not None:
      args["expected_version"] = expected_version
    if vault is not None:
      args["vault"] = vault
    if message is not None:
      args["message"] = message
    # CW-forge-mcp-commit-recipe-accept-inputs-param (drain 2026-07-27-2005).
    # None means "leave existing frontmatter inputs untouched"; empty
    # list means "clear to inputs: []". The tool-layer distinguishes.
    if inputs is not None:
      args["inputs"] = inputs
    result = await commit_recipe.run(
      arguments=args,
      bearer=bearer,
      vault_registry=registry,
    )
    return _to_call_tool_result(result)

  # ---------------------------------------------------------------------------
  # Multi-vault + create tools (CW-MCP-multi-vault-create-dir)
  # ---------------------------------------------------------------------------

  @server.tool(
    name=list_vaults.TOOL_NAME,
    description=list_vaults.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_list_vaults(ctx: Context) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    result = await list_vaults.run(
      arguments={}, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  # A person's own agent answering a Forge question (stdio only; no bearer is asked or read: they call nothing upstream).
  @server.tool(
    name=agent_get_request.TOOL_NAME,
    description=agent_get_request.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_agent_get_request(
    ctx: Context,
    vault: str | None = None,
  ) -> CallToolResult:
    args: dict[str, Any] = {}
    if vault is not None:
      args["vault"] = vault
    result = await agent_get_request.run(args, vault_registry=registry, transport=_agent_transport(ctx))
    return _to_call_tool_result(result)

  @server.tool(
    name=agent_put_answer.TOOL_NAME,
    description=agent_put_answer.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_agent_put_answer(
    ctx: Context,
    request_id: str,
    agent: str,
    answer: dict[str, Any],
    vault: str | None = None,
  ) -> CallToolResult:
    args: dict[str, Any] = {"request_id": request_id, "agent": agent, "answer": answer}
    if vault is not None:
      args["vault"] = vault
    result = await agent_put_answer.run(args, vault_registry=registry, transport=_agent_transport(ctx))
    return _to_call_tool_result(result)

  @server.tool(
    name=check_git_lock.TOOL_NAME,
    description=check_git_lock.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_check_git_lock(
    ctx: Context,
    vault: str | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {}
    if vault is not None:
      args["vault"] = vault
    result = await check_git_lock.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=create_directory.TOOL_NAME,
    description=create_directory.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_create_directory(
    ctx: Context,
    path: str,
    vault: str | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"path": path}
    if vault is not None:
      args["vault"] = vault
    result = await create_directory.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=list_directory.TOOL_NAME,
    description=list_directory.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_list_directory(
    ctx: Context,
    path: str,
    vault: str | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"path": path}
    if vault is not None:
      args["vault"] = vault
    result = await list_directory.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=delete_directory.TOOL_NAME,
    description=delete_directory.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_delete_directory(
    ctx: Context,
    path: str,
    vault: str | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"path": path}
    if vault is not None:
      args["vault"] = vault
    result = await delete_directory.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=move_asset.TOOL_NAME,
    description=move_asset.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_move_asset(
    ctx: Context,
    source_path: str,
    dest_path: str,
    vault: str | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"source_path": source_path, "dest_path": dest_path}
    if vault is not None:
      args["vault"] = vault
    result = await move_asset.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=copy_asset.TOOL_NAME,
    description=copy_asset.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_copy_asset(
    ctx: Context,
    source_path: str,
    dest_path: str,
    vault: str | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"source_path": source_path, "dest_path": dest_path}
    if vault is not None:
      args["vault"] = vault
    result = await copy_asset.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=create_asset.TOOL_NAME,
    description=create_asset.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_create_asset(
    ctx: Context,
    content: str,
    dest_path: str,
    content_encoding: str,
    vault: str | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {
      "content": content,
      "dest_path": dest_path,
      "content_encoding": content_encoding,
    }
    if vault is not None:
      args["vault"] = vault
    result = await create_asset.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=create_note.TOOL_NAME,
    description=create_note.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_create_note(
    ctx: Context,
    note_id: str,
    description: str | None = None,
    vault: str | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"note_id": note_id}
    if description is not None:
      args["description"] = description
    if vault is not None:
      args["vault"] = vault
    result = await create_note.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=rename_note.TOOL_NAME,
    description=rename_note.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_rename_note(
    ctx: Context,
    old_note_id: str,
    new_note_id: str,
    vault: str | None = None,
    message: str | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {
      "old_note_id": old_note_id,
      "new_note_id": new_note_id,
    }
    if vault is not None:
      args["vault"] = vault
    if message is not None:
      args["message"] = message
    result = await rename_note.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=delete_note.TOOL_NAME,
    description=delete_note.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_delete_note(
    ctx: Context,
    note_id: str,
    vault: str | None = None,
    message: str | None = None,
    is_asset: bool = False,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    # Drain 2026-08-03-1105 — `is_asset` must be in THIS signature, not
    # just delete_note.py's INPUT_SCHEMA; FastMCP builds the wire schema
    # from here. tests/test_server_wrapper_schema_parity.py (drain 1110)
    # now enforces that.
    args: dict[str, Any] = {"note_id": note_id, "is_asset": is_asset}
    if vault is not None:
      args["vault"] = vault
    if message is not None:
      args["message"] = message
    result = await delete_note.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  # ---------------------------------------------------------------------------
  # Runtime vault add / remove (CW-MCP-runtime-vault-registration)
  # ---------------------------------------------------------------------------
  # In-memory only — runtime registrations do NOT persist across
  # server restart. Use FORGE_VAULTS for durable configuration.

  @server.tool(
    name=register_vault.TOOL_NAME,
    description=register_vault.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_register_vault(
    ctx: Context,
    name: str,
    path: str,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    result = await register_vault.run(
      arguments={"name": name, "path": path},
      bearer=bearer,
      vault_registry=registry,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=unregister_vault.TOOL_NAME,
    description=unregister_vault.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_unregister_vault(
    ctx: Context,
    name: str,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    result = await unregister_vault.run(
      arguments={"name": name},
      bearer=bearer,
      vault_registry=registry,
    )
    return _to_call_tool_result(result)

  # ---------------------------------------------------------------------------
  # Read a single vault note (CW-MCP-read-note)
  # ---------------------------------------------------------------------------

  @server.tool(
    name=read_note.TOOL_NAME,
    description=read_note.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_read_note(
    ctx: Context,
    note_id: str,
    vault: str | None = None,
    offset: int | None = None,
    limit: int | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"note_id": note_id}
    if vault is not None:
      args["vault"] = vault
    if offset is not None:
      args["offset"] = offset
    if limit is not None:
      args["limit"] = limit
    result = await read_note.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  # ---------------------------------------------------------------------------
  # Vanilla markdown notes (CW-mcp-and-plugin-support-vanilla-notes,
  # drain 2026-07-26-1200) — create/edit .md files with arbitrary body
  # and no Forge-managed frontmatter.
  # ---------------------------------------------------------------------------

  @server.tool(
    name=create_markdown_note.TOOL_NAME,
    description=create_markdown_note.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_create_markdown_note(
    ctx: Context,
    note_id: str,
    body: str | None = None,
    vault: str | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"note_id": note_id}
    if body is not None:
      args["body"] = body
    if vault is not None:
      args["vault"] = vault
    result = await create_markdown_note.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  # ---------------------------------------------------------------------------
  # Music rendering (CW-forge-mcp-render-music-tool, drain 2026-07-29-1000)
  # — POSTs forge-transpile's /render-music, decodes the base64 MIDI
  # payload, and writes it into the target vault at target_path. MVP
  # MIDI-only; SVG deferred pending LilyPond binary deployment.
  # ---------------------------------------------------------------------------

  @server.tool(
    name=render_music.TOOL_NAME,
    description=render_music.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_render_music(
    ctx: Context,
    pitches: list[str],
    target_path: str,
    vault: str | None = None,
    format: str | None = None,
    tempo_bpm: int | None = None,
    duration_quarters: float | None = None,
    simultaneous: bool | None = None,
    overwrite: bool | None = None,
    max_size_mb: float | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"pitches": pitches, "target_path": target_path}
    if vault is not None:
      args["vault"] = vault
    if format is not None:
      args["format"] = format
    if tempo_bpm is not None:
      args["tempo_bpm"] = tempo_bpm
    if duration_quarters is not None:
      args["duration_quarters"] = duration_quarters
    # Drain 2026-09-24-2200 — this was declared in the signature above but
    # never forwarded, so `run` always saw the default False and every chord
    # request rendered as a sequence.
    if simultaneous is not None:
      args["simultaneous"] = simultaneous
    if overwrite is not None:
      args["overwrite"] = overwrite
    if max_size_mb is not None:
      args["max_size_mb"] = max_size_mb
    result = await render_music.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  # ---------------------------------------------------------------------------
  # Pedagogical diagram rendering (CW-forge-render-viz-mcp-tool,
  # drain 2026-07-31-1050) — sibling to render_music. That one renders
  # pitches to staff notation via music21/LilyPond; this renders
  # parameters to a physics/notation SVG via pure-Python generators, so
  # it has no binary dependency and stays up when the music toolchain
  # is broken.
  # ---------------------------------------------------------------------------

  @server.tool(
    name=render_viz.TOOL_NAME,
    description=render_viz.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_render_viz(
    ctx: Context,
    kind: str,
    target_path: str,
    params: dict[str, Any] | None = None,
    vault: str | None = None,
    overwrite: bool | None = None,
    max_size_mb: float | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"kind": kind, "target_path": target_path}
    if params is not None:
      args["params"] = params
    if vault is not None:
      args["vault"] = vault
    if overwrite is not None:
      args["overwrite"] = overwrite
    if max_size_mb is not None:
      args["max_size_mb"] = max_size_mb
    result = await render_viz.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  # ---------------------------------------------------------------------------
  # Image asset download (CW-forge-mcp-save-image-from-url-tool,
  # drain 2026-07-28-1400) — download an HTTP(S) URL, validate content-
  # type + size, save into a vault at a caller-specified relative path.
  # For vanilla theory notes that embed images via ![[path]].
  # ---------------------------------------------------------------------------

  # ---------------------------------------------------------------------------
  # Cross-cowork messaging (CW-forge-mcp-write-message-tool,
  # drain 2026-07-29-0900) — writes markdown files under
  # $FORGE_MCP_MESSAGES_ROOT (default ~/projects/forge-moda-bootstrap/
  # messages/). Gives blind-lane wizard a scoped write channel matching
  # CCQA's existing file-based messaging convention.
  # ---------------------------------------------------------------------------

  # ---------------------------------------------------------------------------
  # Read half of the cross-cowork messaging channel
  # (CW-forge-mcp-read-message-tool, drain 2026-07-29-1300). Companion to
  # forge_write_message. Wizard reads its own inbox — replies from
  # forge-reviewer, requests from driver — without driver copy-paste.
  # Read-tracking: move file to `done/` (matches existing CCQA convention).
  # ---------------------------------------------------------------------------

  @server.tool(
    name=read_messages.TOOL_READ_NAME,
    description=read_messages.READ_DESCRIPTION,
    structured_output=True,
  )
  async def _forge_read_messages(
    ctx: Context,
    to: str,
    since: str | None = None,
    unread_only: bool | None = None,
    limit: int | None = None,
    max_body_kb: float | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"to": to}
    if since is not None:
      args["since"] = since
    if unread_only is not None:
      args["unread_only"] = unread_only
    if limit is not None:
      args["limit"] = limit
    if max_body_kb is not None:
      args["max_body_kb"] = max_body_kb
    result = await read_messages.run_read(arguments=args, bearer=bearer)
    return _to_call_tool_result(result)

  @server.tool(
    name=read_messages.TOOL_MARK_NAME,
    description=read_messages.MARK_DESCRIPTION,
    structured_output=True,
  )
  async def _forge_mark_message_read(
    ctx: Context,
    path: str,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    result = await read_messages.run_mark(
      arguments={"path": path}, bearer=bearer,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=write_message.TOOL_NAME,
    description=write_message.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_write_message(
    ctx: Context,
    to: str,
    body: str,
    from_: str | None = None,
    slug: str | None = None,
    max_size_kb: float | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"to": to, "body": body}
    # Accept both `from` (JSON-schema name, MCP-facing) and `from_`
    # (Python reserved-word workaround) — FastMCP surfaces the schema
    # via this signature so `from_` is the callable kwarg name.
    if from_ is not None:
      args["from"] = from_
    if slug is not None:
      args["slug"] = slug
    if max_size_kb is not None:
      args["max_size_kb"] = max_size_kb
    result = await write_message.run(arguments=args, bearer=bearer)
    return _to_call_tool_result(result)

  @server.tool(
    name=save_image_from_url.TOOL_NAME,
    description=save_image_from_url.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_save_image_from_url(
    ctx: Context,
    url: str,
    target_path: str,
    vault: str | None = None,
    overwrite: bool | None = None,
    insecure: bool | None = None,
    max_size_mb: float | None = None,
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    args: dict[str, Any] = {"url": url, "target_path": target_path}
    if vault is not None:
      args["vault"] = vault
    if overwrite is not None:
      args["overwrite"] = overwrite
    if insecure is not None:
      args["insecure"] = insecure
    if max_size_mb is not None:
      args["max_size_mb"] = max_size_mb
    result = await save_image_from_url.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  @server.tool(
    name=edit_markdown_note.TOOL_NAME,
    description=edit_markdown_note.DESCRIPTION,
    structured_output=True,
  )
  async def _forge_edit_markdown_note(
    ctx: Context,
    note_id: str,
    body: str,
    vault: str | None = None,
    facet: Literal["body", "description"] = "body",
  ) -> CallToolResult:
    try:
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      return _to_call_tool_result(auth_error_to_tool_result(exc))
    # Drain 2026-08-02-1815. `facet` MUST appear in this signature —
    # FastMCP derives the advertised inputSchema from the wrapper's
    # signature, not from the tool module's INPUT_SCHEMA dict. Drain
    # 1350 added `facet` to edit_markdown_note.py's INPUT_SCHEMA and to
    # run() but not here, so MCP clients stripped the argument before it
    # left the client and every action-note edit was refused as if
    # facet defaulted to "body". Same bug shape as drain 1405's
    # resolve_slot (see the note above _forge_run_recipe's args build).
    # Always forwarded, never conditional: run() validates the value and
    # "body" is its own default anyway.
    args: dict[str, Any] = {"note_id": note_id, "body": body, "facet": facet}
    if vault is not None:
      args["vault"] = vault
    result = await edit_markdown_note.run(
      arguments=args, bearer=bearer, vault_registry=registry,
    )
    return _to_call_tool_result(result)

  # ---------------------------------------------------------------------------
  # Resources — forge-note:///{domain}/{name}
  # ---------------------------------------------------------------------------

  @server.resource(
    "forge-note:///{domain}/{name}",
    name="forge-note",
    description="Library note fetched from the Forge catalog.",
    mime_type="application/vnd.forge.note+json",
  )
  async def _read_forge_note(domain: str, name: str) -> str:
    # FastMCP's resource decorator with a URI template doesn't currently
    # inject a Context param — it treats every param as a path variable.
    # For CW-MCP-1-B we resolve the bearer via the ambient request-scoped
    # context that FastMCP maintains during request handling. This uses
    # `FastMCP.get_context()` inside the running request scope; it raises
    # if called outside a request, which is exactly what we want for
    # bare imports.
    try:
      # Late binding — need the enclosing server instance to reach
      # `get_context()`. Server is captured in the closure via `nonlocal`
      # not being available; use the module-level singleton once we
      # attach it below.
      ctx = server.get_context()
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      # Resource read failures surface via a plain-text `contents` entry
      # so the URI still resolves in the MCP client — the agent sees the
      # rejection text and can rotate its token.
      import json as _json

      return _json.dumps(
        {
          "contents": [
            {
              "uri": f"forge-note:///{domain}/{name}",
              "mimeType": "text/plain",
              "text": str(exc),
            }
          ]
        }
      )
    uri = f"forge-note:///{domain}/{name}"
    # Round-trip through the parser to validate the reconstructed URI.
    parse_forge_note_uri(uri)
    payload = await read_note_resource(uri=uri, bearer=bearer)
    contents = payload.get("contents", [])
    if contents and "text" in contents[0]:
      return contents[0]["text"]
    return "{}"

  # ---------------------------------------------------------------------------
  # Resources — forge-artifact:///{run_id}/{artifact_name}   (CW-MCP-2-B)
  # ---------------------------------------------------------------------------

  @server.resource(
    "forge-artifact:///{run_id}/{artifact_name}",
    name="forge-artifact",
    description=(
      "Binary artifact produced by a forge_run_recipe call. "
      "MusicXML / MIDI / PNG / etc. Text mimes return via `text`; "
      "binaries return base64 via `blob`."
    ),
    # Placeholder — actual mime is per-artifact and set on the
    # returned contents block below.
    mime_type="application/octet-stream",
  )
  async def _read_forge_artifact(run_id: str, artifact_name: str) -> str:
    # Same context escape as _read_forge_note (see CW-MCP-1-B L47 #3).
    try:
      ctx = server.get_context()
      bearer = _bearer_from_context(ctx)
    except BearerExtractionError as exc:
      import json as _json

      return _json.dumps(
        {
          "contents": [
            {
              "uri": f"forge-artifact:///{run_id}/{artifact_name}",
              "mimeType": "text/plain",
              "text": str(exc),
            }
          ]
        }
      )
    uri = f"forge-artifact:///{run_id}/{artifact_name}"
    payload = await read_artifact_resource(uri=uri, bearer=bearer)
    contents = payload.get("contents", [])
    if not contents:
      return "{}"
    # Return the first content block as a JSON string; MCP clients
    # unwrap this into the resource-read response envelope.
    import json as _json

    return _json.dumps(contents[0])

  # ---------------------------------------------------------------------------
  # Resources — forge-recipe:///{note_id}/v{n}   (CW-MCP-2-C)
  # ---------------------------------------------------------------------------
  #
  # Versioned Recipe artifact — reads the Recipe body as it was at git
  # commit vN of the note. Requires the vault to be git-tracked; when
  # it isn't (drain §6 out-of-scope), returns a "history unavailable"
  # text so the agent knows why the version isn't available rather than
  # seeing a protocol 404.
  #
  # No Bearer required — reads local vault git history, same trust
  # boundary as the forge-mcp process itself.

  @server.resource(
    "forge-recipe:///{note_id}/v{version}",
    name="forge-recipe",
    description=(
      "Versioned Recipe body at commit v{n} of the note. Requires a "
      "git-tracked vault; returns 'history unavailable' text otherwise."
    ),
    mime_type="text/plain",
  )
  async def _read_forge_recipe(note_id: str, version: str) -> str:
    uri = f"forge-recipe:///{note_id}/v{version}"
    # Vault path is env-driven (defaults to bluh). Fresh construction
    # per request so `FORGE_VAULT_PATH` changes take effect without a
    # server restart during smoke.
    try:
      vault_fs = VaultFS(root=Path(os.environ.get("FORGE_VAULT_PATH", "~/forge-vaults/bluh")).expanduser())
    except VaultFSError as exc:
      payload = {
        "contents": [
          {"uri": uri, "mimeType": "text/plain", "text": f"Vault unavailable: {exc}"}
        ]
      }
    else:
      payload = read_recipe_resource(uri=uri, vault_fs=vault_fs)
    contents = payload.get("contents", [])
    if contents and "text" in contents[0]:
      return contents[0]["text"]
    return "{}"

  return server


def main() -> None:
  # Drain CW-MCP-cc-integration — support both transports so the same
  # `forge-mcp` entry point works for Claude Code (stdio subprocess)
  # AND the pre-existing Docker/systemd deployment (streamable-http).
  # `FORGE_MCP_TRANSPORT` picks; default is streamable-http for
  # back-compat with every install path that predates this drain.
  transport = os.environ.get("FORGE_MCP_TRANSPORT", "streamable-http").strip().lower()
  if transport not in ("stdio", "streamable-http", "sse"):
    raise SystemExit(
      f"FORGE_MCP_TRANSPORT={transport!r} is not one of "
      "{'stdio', 'streamable-http', 'sse'}. Use 'stdio' for Claude Code "
      "subprocess installs, 'streamable-http' for hosted deployments."
    )

  # Claude Code spawns a stdio subprocess and speaks JSON-RPC over
  # stdin/stdout — any stray logging on stdout corrupts the protocol
  # stream. Force logs to stderr in stdio mode.
  log_stream = sys.stderr if transport == "stdio" else None
  logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=log_stream,
  )
  log.info("Starting forge-mcp v%s (transport=%s)", __version__, transport)
  access_token = os.environ.get("FORGE_MCP_ACCESS_TOKEN", "").strip()
  if transport != "stdio":
    host = _bind_host()
    if not _is_this_machine_only(host) and not access_token:
      raise SystemExit(
        f"forge-mcp did not start: FORGE_MCP_HOST={host} lets other machines "
        "reach it, and FORGE_MCP_ACCESS_TOKEN is not set. Anyone who could "
        "reach it could read, change and delete notes. Either leave "
        "FORGE_MCP_HOST unset (it then listens on 127.0.0.1, this machine "
        "only), or set FORGE_MCP_ACCESS_TOKEN to a long random value and give "
        "it to your clients."
      )
    if _public_host() and not access_token:
      raise SystemExit(
        "forge-mcp did not start: FORGE_MCP_PUBLIC_HOST lets a reverse proxy "
        "pass other machines' requests to it, and FORGE_MCP_ACCESS_TOKEN is not "
        "set. Anyone who could reach the proxy could read, change and delete "
        "notes. Either unset FORGE_MCP_PUBLIC_HOST (this machine only), or set "
        "FORGE_MCP_ACCESS_TOKEN to a long random value and give it to your "
        "clients."
      )
  server = _make_server()
  if transport != "stdio" and access_token:
    app = server.streamable_http_app() if transport == "streamable-http" else server.sse_app()
    gate = AccessTokenGate(
      app,
      access_token=access_token,
      upstream_bearer=os.environ.get("FORGE_MCP_BEARER", "").strip(),
    )
    _serve_app(gate, server.settings.host, server.settings.port)
    return
  # mypy: FastMCP.run has a Literal-typed transport param, but the
  # `if transport not in (...)` guard above already restricts it to
  # exactly that literal set.
  server.run(transport=transport)  # type: ignore[arg-type]


if __name__ == "__main__":
  main()
