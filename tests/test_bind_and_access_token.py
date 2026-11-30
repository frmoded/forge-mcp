"""Where forge-mcp listens, and what it takes to listen beyond this machine.

Prompt 1067: the default host is 127.0.0.1; any other host needs an explicit
setting AND an access token (`FORGE_MCP_ACCESS_TOKEN`) that every request must
carry; stdio is unchanged; no document sends people to the Obsidian plugin's
settings file for a token. Every token here is an invented test value.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from forge_mcp import server as server_module
from forge_mcp.server import _make_server

REPO = Path(__file__).resolve().parent.parent
ACCESS = "test-access-token-aaaaaaaaaaaaaaaa"
UPSTREAM = "test-upstream-token-bbbbbbbbbbbbbbbb"
_NAMES = ("FORGE_MCP_HOST", "FORGE_MCP_PORT", "FORGE_MCP_TRANSPORT", "FORGE_MCP_ACCESS_TOKEN", "FORGE_MCP_BEARER", "FORGE_VAULTS", "FORGE_VAULT_PATH")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
  for name in _NAMES:
    monkeypatch.delenv(name, raising=False)
  vault = tmp_path / "vault"
  vault.mkdir()
  (vault / "hello.md").write_text("hello\n", encoding="utf-8")
  monkeypatch.setenv("FORGE_VAULT_PATH", str(vault))


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
  """Record how main() would serve, without opening a socket."""
  calls: list[tuple[str, Any]] = []
  from mcp.server.fastmcp import FastMCP

  monkeypatch.setattr(FastMCP, "run", lambda self, transport="stdio", **kw: calls.append(("run", transport)))
  monkeypatch.setattr(server_module, "_serve_app", lambda app, host, port: calls.append(("gated", (app, host, port))), raising=False)
  return calls


# -- the default ---------------------------------------------------------------

@pytest.mark.parametrize("value", [None, "", "   "])
def test_the_default_host_is_this_machine_only(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
  if value is not None:
    monkeypatch.setenv("FORGE_MCP_HOST", value)
  assert _make_server().settings.host == "127.0.0.1"


def test_an_explicit_host_is_still_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setenv("FORGE_MCP_HOST", "0.0.0.0")
  assert _make_server().settings.host == "0.0.0.0"


# -- refusing to start ---------------------------------------------------------

@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.20", "my-laptop.local"])
@pytest.mark.parametrize("token", [None, "", "   "])
def test_beyond_this_machine_without_a_token_it_does_not_start(
  monkeypatch: pytest.MonkeyPatch, started: list, transport: str, host: str, token: str | None,
) -> None:
  monkeypatch.setenv("FORGE_MCP_TRANSPORT", transport)
  monkeypatch.setenv("FORGE_MCP_HOST", host)
  monkeypatch.setenv("FORGE_MCP_BEARER", UPSTREAM)  # the upstream token is not an access token
  if token is not None:
    monkeypatch.setenv("FORGE_MCP_ACCESS_TOKEN", token)
  with pytest.raises(SystemExit) as stopped:
    server_module.main()
  message = str(stopped.value)
  assert host in message and "FORGE_MCP_ACCESS_TOKEN" in message and "127.0.0.1" in message
  assert UPSTREAM not in message
  assert started == []


@pytest.mark.parametrize("transport", [None, "streamable-http", "sse"])
@pytest.mark.parametrize("host", [None, "127.0.0.1", "127.0.0.2", "localhost", "LocalHost", "::1"])
def test_on_this_machine_it_starts_without_a_token(
  monkeypatch: pytest.MonkeyPatch, started: list, transport: str | None, host: str | None,
) -> None:
  if transport:
    monkeypatch.setenv("FORGE_MCP_TRANSPORT", transport)
  if host:
    monkeypatch.setenv("FORGE_MCP_HOST", host)
  server_module.main()
  assert started == [("run", transport or "streamable-http")]


def test_stdio_is_unchanged(monkeypatch: pytest.MonkeyPatch, started: list) -> None:
  monkeypatch.setenv("FORGE_MCP_TRANSPORT", "stdio")
  monkeypatch.setenv("FORGE_MCP_HOST", "0.0.0.0")
  monkeypatch.setenv("FORGE_MCP_ACCESS_TOKEN", ACCESS)
  server_module.main()
  assert started == [("run", "stdio")]


# -- the token is enforced on every request ------------------------------------

def _start_open(monkeypatch: pytest.MonkeyPatch, started: list, transport: str = "streamable-http", upstream: str | None = UPSTREAM) -> Any:
  monkeypatch.setenv("FORGE_MCP_TRANSPORT", transport)
  monkeypatch.setenv("FORGE_MCP_HOST", "0.0.0.0")
  monkeypatch.setenv("FORGE_MCP_ACCESS_TOKEN", ACCESS)
  if upstream:
    monkeypatch.setenv("FORGE_MCP_BEARER", upstream)
  server_module.main()
  assert len(started) == 1 and started[0][0] == "gated"
  app, host, port = started[0][1]
  assert (host, port) == ("0.0.0.0", 8765)
  return app


def _rpc(client: TestClient, method: str, params: dict, authorization: str | None) -> Any:
  headers = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
  if authorization is not None:
    headers["authorization"] = authorization
  return client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


_INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
_REFUSED = [None, "", "Bearer", "Bearer x", f"Bearer {UPSTREAM}", f"Bearer {ACCESS}x", f"Bearer {ACCESS[:-1]}", f"Basic {ACCESS}", ACCESS]


def test_every_request_without_the_access_token_is_refused_before_any_tool(monkeypatch: pytest.MonkeyPatch, started: list) -> None:
  app = _start_open(monkeypatch, started)
  with TestClient(app) as client:
    for authorization in _REFUSED:
      for method, params in [("initialize", _INIT), ("tools/list", {}), ("tools/call", {"name": "forge_list_vaults", "arguments": {}}), ("resources/read", {"uri": "forge-note:///a/b"})]:
        answer = _rpc(client, method, params, authorization)
        assert answer.status_code == 401, (authorization, method, answer.status_code)
        assert "FORGE_MCP_ACCESS_TOKEN" in answer.text
        assert ACCESS not in answer.text and UPSTREAM not in answer.text
    assert client.get("/mcp").status_code == 401
    assert client.get("/anything-else").status_code == 401


@pytest.mark.parametrize("upstream", [UPSTREAM, None])
def test_with_the_access_token_the_tools_work(monkeypatch: pytest.MonkeyPatch, started: list, upstream: str | None) -> None:
  app = _start_open(monkeypatch, started, upstream=upstream)
  with TestClient(app) as client:
    assert _rpc(client, "initialize", _INIT, f"Bearer {ACCESS}").status_code == 200
    answer = _rpc(client, "tools/call", {"name": "forge_list_vaults", "arguments": {}}, f"Bearer {ACCESS}")
    assert answer.status_code == 200 and "default" in answer.text and '"isError":false' in answer.text.replace(" ", "")


@pytest.mark.parametrize("upstream", [UPSTREAM, None])
def test_the_access_token_is_never_passed_on(upstream: str | None) -> None:
  seen: list[list[tuple[bytes, bytes]]] = []

  async def inner(scope: Any, receive: Any, send: Any) -> None:
    seen.append(list(scope["headers"]))
    await send({"type": "http.response.start", "status": 204, "headers": []})
    await send({"type": "http.response.body", "body": b""})

  gate = server_module.AccessTokenGate(inner, access_token=ACCESS, upstream_bearer=upstream or "")
  assert TestClient(gate).get("/", headers={"authorization": f"Bearer {ACCESS}", "x-kept": "yes"}).status_code == 204
  headers = dict(seen[0])
  assert headers[b"x-kept"] == b"yes"
  assert headers[b"authorization"] == f"Bearer {upstream or 'FORGE_MCP_BEARER-not-set'}".encode()
  assert not any(ACCESS.encode() in value for _, value in seen[0])
  assert sum(1 for name, _ in seen[0] if name == b"authorization") == 1


def test_a_token_on_this_machine_is_enforced_too(monkeypatch: pytest.MonkeyPatch, started: list) -> None:
  monkeypatch.setenv("FORGE_MCP_ACCESS_TOKEN", ACCESS)
  server_module.main()
  assert started[0][0] == "gated" and started[0][1][1] == "127.0.0.1"


# -- the documents -------------------------------------------------------------

def _documents() -> list[Path]:
  listed = subprocess.run(["git", "ls-files", "*.md", "*.example", "Dockerfile", "server.json", "deploy"], cwd=REPO, capture_output=True, text=True, check=True).stdout.split()
  return [REPO / name for name in listed]


def test_no_document_sends_anyone_to_the_plugin_settings_file_for_a_token() -> None:
  documents = _documents()
  assert any(path.name == "README.md" for path in documents) and len(documents) >= 6
  for path in documents:
    text = path.read_text(encoding="utf-8").lower()
    for pointer in ("data.json", "transpileservicetoken", "plugin settings", "obsidian/plugins"):
      assert pointer not in text, f"{path.relative_to(REPO)} points at {pointer!r}"


def test_the_documents_say_the_default_and_name_both_tokens() -> None:
  readme = (REPO / "README.md").read_text(encoding="utf-8")
  assert "Default: `127.0.0.1`" in readme and "Default: `0.0.0.0`" not in readme
  assert "FORGE_MCP_ACCESS_TOKEN" in readme and "FORGE_TRANSPILE_SECRET" in readme and "FORGE_MCP_BEARER" in readme
  assert "FORGE_MCP_HOST=127.0.0.1" in (REPO / ".env.example").read_text(encoding="utf-8")
  for path in _documents():
    for line in path.read_text(encoding="utf-8").splitlines():
      assert "-p 8765:8765" not in line, f"{path.relative_to(REPO)} publishes the port on every interface: {line.strip()}"
