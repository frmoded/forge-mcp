"""No error text repeats a token, and a reverse proxy in front of a local server.

Prompt 1067zz. (1) A token pasted into the wrong place must not come back in an
error, because the agent's transcript keeps it. (2) The shipped nginx file
forwards the public Host name to a server on 127.0.0.1, which answered 421;
`FORGE_MCP_PUBLIC_HOST` names that one host, and it needs the access token.
Every token here is an invented test value.
"""
from __future__ import annotations

import re
import socket
import threading
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from forge_mcp import server as server_module
from forge_mcp.auth import BearerExtractionError, auth_error_to_tool_result, extract_bearer_from_header

REPO = Path(__file__).resolve().parent.parent
ACCESS = "test-access-token-cccccccccccccccc"
PUBLIC = "mcp.forge.example"
# two halves no message has a reason to contain
A, B = "Qv7hid", "Kx9den"
_NAMES = (
  "FORGE_MCP_HOST", "FORGE_MCP_PORT", "FORGE_MCP_TRANSPORT", "FORGE_MCP_ACCESS_TOKEN", "FORGE_MCP_BEARER",
  "FORGE_MCP_PUBLIC_HOST", "FORGE_VAULTS", "FORGE_VAULT_PATH", "FORGE_TRANSPILE_URL",
)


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
  monkeypatch.setattr(server_module, "_serve_app", lambda app, host, port: calls.append(("gated", (app, host, port))))
  return calls


# -- 1. nothing repeats the header ---------------------------------------------

_BAD_HEADERS = [
  f"{A}{B}",                    # the token alone, the word Bearer forgotten
  f"Basic {A}{B}",              # another scheme
  f"{A}{B} Bearer",             # the wrong way round: the token sits where the scheme goes
  f"{A} {B}",
  f"Bearer {A} {B}",            # a space inside the token
  f"Bearer {A}\n{B}",           # a line break inside the token
  f"Bearer {A}\r{B}",
  f"Bearer {A}\x00{B}",
  f"Bearer {A}\t{B}",
  f"Bearer {A}é{B}",
  f"Bearer\n{A}{B}",
  "Bearer ",
  "",
  "   ",
  None,
]


@pytest.mark.parametrize("header", _BAD_HEADERS)
def test_a_bad_header_is_refused_and_no_part_of_it_comes_back(header: str | None) -> None:
  with pytest.raises(BearerExtractionError) as refused:
    extract_bearer_from_header(header)
  shown = str(refused.value) + str(auth_error_to_tool_result(refused.value))
  assert "Bearer" in shown
  for part in (A, B, "Basic"):
    assert part not in shown, shown


@pytest.mark.parametrize("token", ["secret-token", "a.b-c_d~e+f/g==", "x" * 600])
def test_a_good_token_still_passes(token: str) -> None:
  assert extract_bearer_from_header(f"Bearer {token}").token == token


class _Ctx:
  def __init__(self, headers: dict[str, str] | None) -> None:
    request = None if headers is None else type("Request", (), {"headers": headers})()
    self.request_context = type("RequestContext", (), {"request": request})()


@pytest.mark.parametrize("headers", [None, {}, {"authorization": "Basic zzz"}])
def test_a_broken_server_side_token_is_refused_by_name_and_not_repeated(monkeypatch: pytest.MonkeyPatch, headers: dict | None) -> None:
  monkeypatch.setenv("FORGE_MCP_BEARER", f"{A}\n{B}")
  with pytest.raises(BearerExtractionError) as refused:
    server_module._bearer_from_context(_Ctx(headers))
  assert "FORGE_MCP_BEARER" in str(refused.value)
  assert A not in str(refused.value) and B not in str(refused.value)


@pytest.mark.parametrize("headers", [None, {}])
def test_a_good_server_side_token_is_still_used(monkeypatch: pytest.MonkeyPatch, headers: dict | None) -> None:
  monkeypatch.setenv("FORGE_MCP_BEARER", "  server-side-token \n")
  assert server_module._bearer_from_context(_Ctx(headers)) == "server-side-token"


def _answering_listener() -> tuple[str, socket.socket]:
  listener = socket.socket()
  listener.bind(("127.0.0.1", 0))
  listener.listen(8)

  def serve() -> None:
    while True:
      try:
        connection, _ = listener.accept()
      except OSError:
        return
      connection.recv(65536)
      connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n[]")
      connection.close()

  threading.Thread(target=serve, daemon=True).start()
  return f"http://127.0.0.1:{listener.getsockname()[1]}", listener


def _rpc(client: TestClient, method: str, params: dict, authorization: str | None, **extra: str) -> Any:
  headers = {"accept": "application/json, text/event-stream", "content-type": "application/json", "host": "127.0.0.1:8765", **extra}
  if authorization is not None:
    headers["authorization"] = authorization
  return client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


@pytest.mark.parametrize("call", [
  ("tools/call", {"name": "forge_read_note_catalog", "arguments": {}}),
  ("tools/call", {"name": "forge_compile_recipe", "arguments": {"source": "x"}}),
  ("resources/read", {"uri": "forge-note:///music/x"}),
])
def test_through_the_real_server_a_broken_token_never_reaches_the_answer(monkeypatch: pytest.MonkeyPatch, call: tuple) -> None:
  url, listener = _answering_listener()
  monkeypatch.setenv("FORGE_TRANSPILE_URL", url)
  monkeypatch.setenv("FORGE_MCP_BEARER", f"{A}\n{B}")
  try:
    with TestClient(server_module._make_server().streamable_http_app()) as client:
      answer = _rpc(client, call[0], call[1], None)
    assert answer.status_code == 200, answer.text
    assert A not in answer.text and B not in answer.text, answer.text
    assert "FORGE_MCP_BEARER" in answer.text, answer.text
  finally:
    listener.close()


# -- 2. a reverse proxy in front -----------------------------------------------

_INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}


def _start(started: list) -> Any:
  server_module.main()
  assert len(started) == 1 and started[0][0] == "gated", started
  app, host, port = started[0][1]
  assert (host, port) == ("127.0.0.1", 8765), "the server stays on this machine"
  return app


def test_the_named_public_host_is_answered_and_every_other_name_is_not(monkeypatch: pytest.MonkeyPatch, started: list) -> None:
  monkeypatch.setenv("FORGE_MCP_PUBLIC_HOST", "MCP.Forge.Example")
  monkeypatch.setenv("FORGE_MCP_ACCESS_TOKEN", ACCESS)
  good = f"Bearer {ACCESS}"
  with TestClient(_start(started)) as client:
    for host in (PUBLIC, f"{PUBLIC}:443", "127.0.0.1:8765", "localhost:8765"):
      assert _rpc(client, "initialize", _INIT, good, host=host).status_code == 200, host
    for host in ("evil.example", f"{PUBLIC}.evil.example", f"evil.{PUBLIC}", "testserver"):
      assert _rpc(client, "initialize", _INIT, good, host=host).status_code == 421, host
    assert _rpc(client, "initialize", _INIT, good, host=PUBLIC, origin=f"https://{PUBLIC}").status_code == 200
    for origin in ("https://evil.example", f"http://{PUBLIC}", "null"):
      assert _rpc(client, "initialize", _INIT, good, host=PUBLIC, origin=origin).status_code == 403, origin
    for authorization in (None, "Bearer x", f"Bearer {ACCESS}x", ACCESS):
      assert _rpc(client, "tools/list", {}, authorization, host=PUBLIC).status_code == 401, authorization


@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
@pytest.mark.parametrize("token", [None, "   "])
def test_a_public_host_without_the_access_token_does_not_start(monkeypatch: pytest.MonkeyPatch, started: list, transport: str, token: str | None) -> None:
  monkeypatch.setenv("FORGE_MCP_TRANSPORT", transport)
  monkeypatch.setenv("FORGE_MCP_PUBLIC_HOST", PUBLIC)
  monkeypatch.setenv("FORGE_MCP_BEARER", "server-side-token")
  if token is not None:
    monkeypatch.setenv("FORGE_MCP_ACCESS_TOKEN", token)
  with pytest.raises(SystemExit) as stopped:
    server_module.main()
  assert "FORGE_MCP_PUBLIC_HOST" in str(stopped.value) and "FORGE_MCP_ACCESS_TOKEN" in str(stopped.value)
  assert started == []


@pytest.mark.parametrize("value", [
  f"https://{A}.example", f"{A}.example/mcp", f"{A}.example:443", "*", f"*.{A}.example", f"{A} {B}", f"{A}.example,{B}.example",
  f"-{A}.example", f"{A}..example", f"{A}.example.", f"{A}_{B}",
])
def test_a_public_host_that_is_not_a_bare_name_does_not_start(monkeypatch: pytest.MonkeyPatch, started: list, value: str) -> None:
  monkeypatch.setenv("FORGE_MCP_PUBLIC_HOST", value)
  monkeypatch.setenv("FORGE_MCP_ACCESS_TOKEN", ACCESS)
  with pytest.raises(SystemExit) as stopped:
    server_module.main()
  message = str(stopped.value)
  assert "FORGE_MCP_PUBLIC_HOST" in message and A not in message and B not in message, message
  assert started == []


@pytest.mark.parametrize("value", [None, "", "   "])
def test_without_a_public_host_the_public_name_is_still_refused(monkeypatch: pytest.MonkeyPatch, started: list, value: str | None) -> None:
  if value is not None:
    monkeypatch.setenv("FORGE_MCP_PUBLIC_HOST", value)
  monkeypatch.setenv("FORGE_MCP_ACCESS_TOKEN", ACCESS)
  with TestClient(_start(started)) as client:
    assert _rpc(client, "initialize", _INIT, f"Bearer {ACCESS}", host=PUBLIC).status_code == 421
    assert _rpc(client, "initialize", _INIT, f"Bearer {ACCESS}").status_code == 200


def test_the_public_name_is_not_accepted_by_a_server_built_without_the_access_token(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setenv("FORGE_MCP_PUBLIC_HOST", PUBLIC)
  with TestClient(server_module._make_server().streamable_http_app()) as client:
    assert _rpc(client, "initialize", _INIT, "Bearer x", host=PUBLIC).status_code == 421


def test_stdio_does_not_look_at_the_public_host(monkeypatch: pytest.MonkeyPatch, started: list) -> None:
  monkeypatch.setenv("FORGE_MCP_TRANSPORT", "stdio")
  monkeypatch.setenv("FORGE_MCP_PUBLIC_HOST", "https://not-a-bare-name")
  server_module.main()
  assert started == [("run", "stdio")]


# -- the shipped unit and nginx file agree -------------------------------------

def _unit_environment() -> dict[str, str]:
  lines = (REPO / "deploy/mcp-forge.service").read_text(encoding="utf-8").splitlines()
  return dict(line[len("Environment="):].split("=", 1) for line in lines if line.startswith("Environment="))


def test_the_shipped_unit_and_nginx_file_work_together(monkeypatch: pytest.MonkeyPatch, started: list) -> None:
  unit = (REPO / "deploy/mcp-forge.service").read_text(encoding="utf-8")
  nginx = (REPO / "deploy/mcp.forge.example.nginx.conf").read_text(encoding="utf-8")
  names = set(re.findall(r"^\s*server_name\s+([^;\s]+);", nginx, re.M))
  assert len(names) == 1
  public = names.pop()
  assert re.search(r"^\s*proxy_set_header\s+Host\s+\$host;", nginx, re.M), "the proxy passes the public name through"
  assert re.search(r"^\s*proxy_pass\s+http://127\.0\.0\.1:8765;", nginx, re.M)
  environment = _unit_environment()
  assert environment["FORGE_MCP_HOST"] == "127.0.0.1" and environment["FORGE_MCP_PUBLIC_HOST"] == public
  assert "EnvironmentFile=-/etc/forge-mcp/forge-mcp.env" in unit
  assert "FORGE_MCP_ACCESS_TOKEN" not in environment and "FORGE_MCP_BEARER" not in environment, "no token in the unit"
  for name, value in environment.items():
    if name.startswith("FORGE_MCP_"):
      monkeypatch.setenv(name, value)
  monkeypatch.setenv("FORGE_MCP_ACCESS_TOKEN", ACCESS)
  with TestClient(_start(started)) as client:
    assert _rpc(client, "initialize", _INIT, f"Bearer {ACCESS}", host=public).status_code == 200


def test_the_documents_name_the_public_host_setting_and_the_token_a_proxied_client_sends() -> None:
  readme = (REPO / "README.md").read_text(encoding="utf-8")
  install = (REPO / "docs/install.md").read_text(encoding="utf-8")
  assert "FORGE_MCP_PUBLIC_HOST" in readme and "FORGE_MCP_PUBLIC_HOST" in install
  assert "venv/bin/pip install -e ." in readme
  hosted = install[install.index("## Path A"):install.index("## Path B")]
  assert "<your-forge-mcp-access-token>" in hosted and "<paste-your-forge-transpile-token>" not in hosted
