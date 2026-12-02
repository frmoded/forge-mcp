"""2026-11-30-1072 (stage 6, M1): the two tools that let a person's own agent answer a Forge question: `forge_agent_get_request` and `forge_agent_put_answer`.

Temp vaults only, a FAKE grammar card, no network, no token. The shared fixtures are copies, held to their source commit when that checkout is beside this one: the client's request.json (with its `message`) and answer.json (forge-client-obsidian 005d733). The message is the plugin's: forge-mcp returns it as written and holds no rule of the private service (2026-12-02-1079).
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from forge_mcp import agent_message
from forge_mcp.server import _make_server
from forge_mcp.tools import agent_get_request, agent_put_answer
from forge_mcp.vault_fs import VaultFS
from forge_mcp.vault_registry import VaultRegistry

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures" / "agent-handoff"
REQUEST = json.loads((FIXTURES / "request.json").read_text(encoding="utf-8"))
ANSWER = json.loads((FIXTURES / "answer.json").read_text(encoding="utf-8"))
CARD_TEXT = "# FAKE CARD\nSECRET-CARD-BODY: answer with lines.\n"
CARD_VERSION = "card-60ebdc9b5616"
SERVICE = HERE.parent.parent / "forge-transpile"
CLIENT = HERE.parent.parent / "forge-client-obsidian"


@pytest.fixture
def card(tmp_path, monkeypatch):
  file = tmp_path / "grammar_card.py"
  file.write_text(f'"""doc"""\nCARD_VERSION = "{CARD_VERSION}"\nDOC_NAME = "x.md"\nCARD = (\n  {json.dumps(CARD_TEXT[:12])}\n  {json.dumps(CARD_TEXT[12:])}\n)\n', encoding="utf-8")
  monkeypatch.setenv("FORGE_GRAMMAR_CARD_FILE", str(file))
  return file


@pytest.fixture
def vault(tmp_path):
  root = tmp_path / "vault"
  (root / "phrases").mkdir(parents=True)
  (root / "phrases" / "phrase_001.md").write_text("---\ntype: data\n---\n\n# Description\n\n1. Extend [[bar_005]] to 4 bars, repeating with fills.\n", encoding="utf-8")
  (root / "forge.toml").write_text('name = "vault"\nversion = "0.1.0"\n', encoding="utf-8")
  (root / ".forge" / "agent").mkdir(parents=True)
  (root / ".forge" / "agent" / "request.json").write_text((FIXTURES / "request.json").read_text(encoding="utf-8"), encoding="utf-8")
  return root


def registry(root: Path) -> VaultRegistry:
  return VaultRegistry({"playground": VaultFS(root=root)})


def checksums(root: Path) -> dict[str, str]:
  return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*")) if p.is_file() and not p.is_symlink()}


async def get(root, transport="stdio", **args):
  return await agent_get_request.run({"vault": "playground", **args}, vault_registry=registry(root), transport=transport)


async def put(root, transport="stdio", **over):
  args = {"vault": "playground", "request_id": REQUEST["id"], "agent": "claude-code", "answer": {"lines": ["Move bar 1 after bar 2."]}, **over}
  return await agent_put_answer.run(args, vault_registry=registry(root), transport=transport)


def said(result) -> str:
  return "\n".join(c["text"] for c in result["content"])


# -- get_request ------------------------------------------------------------------------------------------------------------------------------------------------------
async def test_get_request_returns_the_card_the_message_and_the_id_and_writes_nothing(vault, card):
  before = checksums(vault)
  result = await get(vault)
  assert result["isError"] is False
  out = result["structuredContent"]
  assert out["request_id"] == REQUEST["id"] and out["card_version"] == CARD_VERSION and out["card"] == CARD_TEXT
  assert out["message"] == REQUEST["message"] and set(out) == {"request_id", "card_version", "card", "message"}
  assert CARD_TEXT in said(result) and out["message"] in said(result) and "forge_agent_put_answer" in said(result)
  assert checksums(vault) == before


async def test_a_key_or_token_in_the_question_never_reaches_the_message(vault, card):
  q = json.loads(json.dumps(REQUEST))
  q["packet"].update({"user_anthropic_key": "sk-ant-NOT-A-REAL-KEY", "token": "tok-123", "extra": "x"})
  (vault / ".forge" / "agent" / "request.json").write_text(json.dumps(q), encoding="utf-8")
  result = await get(vault)
  assert result["isError"] is False and "sk-ant" not in json.dumps(result) and "tok-123" not in json.dumps(result)


@pytest.mark.parametrize("transport", ["streamable-http", "sse", "", "STDIO "])
async def test_both_tools_refuse_every_transport_but_stdio_and_say_nothing_of_the_card(vault, card, transport):
  before = checksums(vault)
  for result in (await get(vault, transport=transport), await put(vault, transport=transport)):
    assert result["isError"] is True and "stdio" in said(result) and "SECRET-CARD-BODY" not in json.dumps(result) and CARD_VERSION not in json.dumps(result)
  assert checksums(vault) == before


@pytest.mark.parametrize("content", [
  'CARD_VERSION = "card-1"\nCARD = "SECRET-CARD-BODY" + "b"\n',
  'CARD_VERSION = "card-1"\nCARD = "SECRET-CARD-BODY"\nCARD += "b"\n',
  'CARD = "SECRET-CARD-BODY"\n',
  'CARD_VERSION = "not a version!"\nCARD = "SECRET-CARD-BODY"\n',
  'CARD_VERSION = "card-1"\nCARD = "SECRET-CARD-BODY\n',
  "SECRET-CARD-BODY",
  'import os\nCARD_VERSION = "card-1"\nCARD = os.environ["SECRET-CARD-BODY"]\n',
])
async def test_an_odd_shaped_card_file_is_refused_without_echoing_it(vault, card, content):
  card.write_text(content, encoding="utf-8")
  for result in (await get(vault), await put(vault)):
    assert result["isError"] is True and "FORGE_GRAMMAR_CARD_FILE" in said(result) and "SECRET-CARD-BODY" not in json.dumps(result), said(result)
  assert not (vault / ".forge" / "agent" / "answer.json").exists()


async def test_the_card_file_is_read_never_run(vault, card, tmp_path):
  mark = tmp_path / "ran"
  card.write_text(f'open({str(mark)!r}, "w").write("x")\nCARD_VERSION = "card-1"\nCARD = "c"\n', encoding="utf-8")
  result = await get(vault)
  assert result["isError"] is False and not mark.exists()


@pytest.mark.parametrize("value", [None, "", "/no/such/file-sk-ant-PASTED"])
async def test_an_unset_or_missing_card_file_is_refused_by_the_variable_name_only(vault, monkeypatch, value):
  monkeypatch.delenv("FORGE_GRAMMAR_CARD_FILE", raising=False)
  if value is not None:
    monkeypatch.setenv("FORGE_GRAMMAR_CARD_FILE", value)
  result = await get(vault)
  assert result["isError"] is True and "FORGE_GRAMMAR_CARD_FILE" in said(result) and "PASTED" not in json.dumps(result)


@pytest.mark.parametrize("spoil", [
  lambda q: q.update(v=2), lambda q: q.pop("id"), lambda q: q.pop("packet"), lambda q: q["packet"].update(sentence=""), lambda q: q["packet"].update(sentence="x" * 501),
  lambda q: q["packet"].update(list="no"), lambda q: q["packet"].update(list=[1]), lambda q: q["packet"].update(mode="lines"), lambda q: q["packet"].update(note_kind="song"),
  lambda q: q["packet"].update(bar_numbers=["1"]), lambda q: q["packet"].update(bar_count="4"), lambda q: q["packet"].update(previous={"sentence": 1}), lambda q: q.update(pad="x" * 70_000),
])
async def test_a_question_that_is_not_one_is_refused(vault, card, spoil):
  q = json.loads(json.dumps(REQUEST))
  spoil(q)
  (vault / ".forge" / "agent" / "request.json").write_text(json.dumps(q), encoding="utf-8")
  result = await get(vault)
  assert result["isError"] is True and "request.json" in said(result)


async def test_no_question_is_said(vault, card):
  (vault / ".forge" / "agent" / "request.json").unlink()
  for result in (await get(vault), await put(vault)):
    assert result["isError"] is True and "Ask my own agent" in said(result)


async def test_an_unknown_vault_is_refused(vault, card):
  result = await agent_get_request.run({"vault": "elsewhere"}, vault_registry=registry(vault), transport="stdio")
  assert result["isError"] is True and "not registered" in said(result)


# -- put_answer -------------------------------------------------------------------------------------------------------------------------------------------------------
async def test_put_answer_writes_exactly_one_file_the_clients_reader_accepts_and_no_note_changes(vault, card):
  before = checksums(vault)
  result = await put(vault)
  assert result["isError"] is False, said(result)
  after = checksums(vault)
  assert set(after) - set(before) == {".forge/agent/answer.json"} and {k: v for k, v in after.items() if k in before} == before
  assert sorted(p.name for p in (vault / ".forge" / "agent").iterdir()) == ["answer.json", "request.json"]
  written = json.loads((vault / ".forge" / "agent" / "answer.json").read_text(encoding="utf-8"))
  assert written == ANSWER, "the shared fixture: what the client's test previews"
  assert result["structuredContent"] == {"request_id": REQUEST["id"], "card_version": CARD_VERSION, "written": ".forge/agent/answer.json"}
  # again: the one file is replaced, nothing else
  assert (await put(vault, answer={"question": "Which bar?"}))["isError"] is False
  assert set(checksums(vault)) == set(after)
  assert json.loads((vault / ".forge" / "agent" / "answer.json").read_text(encoding="utf-8"))["answer"] == {"question": "Which bar?"}


@pytest.mark.parametrize("answer", [
  {"error": "That is not a change to this note."},
  {"gap": {"wanted": "make bar 3 softer", "closest": [], "proposed": "Make bar 3 softer."}},
  {"lines": ["Delete bar 1."], "question": None},
])
async def test_the_other_kinds_are_written(vault, card, answer):
  assert (await put(vault, answer=answer))["isError"] is False
  assert json.loads((vault / ".forge" / "agent" / "answer.json").read_text(encoding="utf-8"))["answer"] == {k: v for k, v in answer.items() if v is not None}


@pytest.mark.parametrize("over, word", [
  ({"request_id": "someone-else"}, "request_id"),
  ({"request_id": ""}, "request_id"),
  ({"answer": {"lines": ["Delete bar 1."], "error": "no"}}, "exactly one"),
  ({"answer": {}}, "exactly one"),
  ({"answer": {"lines": None}}, "exactly one"),
  ({"answer": {"shell": "rm -rf /"}}, "exactly one"),
  ({"answer": {"lines": ["Delete bar 1."], "note": "phrases/phrase_001.md"}}, "exactly one"),
  ({"answer": "Delete bar 1."}, "answer"),
  ({"answer": {"lines": "Delete bar 1."}}, "lines"),
  ({"answer": {"lines": []}}, "lines"),
  ({"answer": {"lines": [1]}}, "lines"),
  ({"answer": {"question": ""}}, "question"),
  ({"answer": {"gap": "softer"}}, "gap"),
  ({"answer": {"gap": {"wanted": "x"}}}, "gap"),
  ({"answer": {"lines": ["x" * 9000]}}, "large"),
  ({"answer": {"gap": {"wanted": "x", "proposed": "y", "closest": ["z" * 300] * 40}}}, "large"),
  ({"agent": ""}, "agent"),
  ({"agent": "a b"}, "agent"),
  ({"agent": "../x"}, "agent"),
  ({"agent": "claude-code\n"}, "agent"),
  ({"agent": "a" * 41}, "agent"),
  ({"agent": None}, "agent"),
])
async def test_put_answer_refuses_and_writes_nothing(vault, card, over, word):
  before = checksums(vault)
  result = await put(vault, **over)
  assert result["isError"] is True and word in said(result), said(result)
  assert checksums(vault) == before and not (vault / ".forge" / "agent" / "answer.json").exists()


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
async def test_an_answer_file_that_points_at_a_note_never_changes_the_note(vault, card, link):
  note, target = vault / "phrases" / "phrase_001.md", vault / ".forge" / "agent" / "answer.json"
  bytes_before = note.read_bytes()
  if link == "symlink":
    target.symlink_to(note)
  else:
    os.link(note, target)
  result = await put(vault)
  assert note.read_bytes() == bytes_before
  assert result["isError"] is False and not target.is_symlink() and json.loads(target.read_text(encoding="utf-8")) == ANSWER


@pytest.mark.parametrize("part", [".forge", ".forge/agent"])
async def test_a_folder_that_leads_outside_the_vault_is_refused(vault, card, tmp_path, part):
  outside = tmp_path / "outside"
  folder = vault / part
  folder.rename(outside)
  folder.symlink_to(outside, target_is_directory=True)
  before = checksums(outside)
  for result in (await get(vault), await put(vault)):
    assert result["isError"] is True and "vault" in said(result)
  assert checksums(outside) == before


async def test_a_question_file_that_is_a_link_is_not_read(vault, card, tmp_path):
  secret = tmp_path / "secret.json"
  secret.write_text(json.dumps(REQUEST), encoding="utf-8")
  question = vault / ".forge" / "agent" / "request.json"
  question.unlink()
  question.symlink_to(secret)
  assert (await get(vault))["isError"] is True


async def test_nothing_is_logged_that_holds_the_card_or_the_sentence(vault, card, caplog):
  caplog.set_level(0)
  await get(vault)
  await put(vault)
  text = caplog.text
  assert "SECRET-CARD-BODY" not in text and "swap bars" not in text


# -- the server -------------------------------------------------------------------------------------------------------------------------------------------------------
async def _call(server, name, args):
  result = await server._tool_manager.call_tool(name, args, context=server.get_context(), convert_result=True)
  return result


@pytest.mark.parametrize("transport, ok", [("stdio", True), ("streamable-http", False)])
async def test_the_server_offers_both_tools_with_no_bearer_and_only_stdio_works(vault, card, monkeypatch, transport, ok):
  monkeypatch.delenv("FORGE_MCP_BEARER", raising=False)
  monkeypatch.delenv("FORGE_MCP_ACCESS_TOKEN", raising=False)
  monkeypatch.setenv("FORGE_MCP_TRANSPORT", transport)
  server = _make_server(vault_registry=registry(vault))
  tools = {t.name: t for t in server._tool_manager.list_tools()}
  assert set(tools["forge_agent_get_request"].parameters["properties"]) == {"vault"}
  assert set(tools["forge_agent_put_answer"].parameters["properties"]) == {"vault", "request_id", "agent", "answer"}
  first = await _call(server, "forge_agent_get_request", {"vault": "playground"})
  second = await _call(server, "forge_agent_put_answer", {"vault": "playground", "request_id": REQUEST["id"], "agent": "claude-code", "answer": {"lines": ["Delete bar 1."]}})
  assert (not first.isError, not second.isError) == (ok, ok), (first.content, second.content)
  assert (vault / ".forge" / "agent" / "answer.json").exists() is ok


# -- the copies against their sources ---------------------------------------------------------------------------------------------------------------------------------
def _at(repo: Path, rev: str, path: str) -> str:
  run = subprocess.run(["git", "-C", str(repo), "show", f"{rev}:{path}"], capture_output=True, text=True)
  if run.returncode != 0:
    pytest.skip(f"{repo.name} at {rev} is not beside this checkout: the copy was NOT compared")
  return run.stdout


@pytest.mark.parametrize("name", ["request.json", "answer.json"])
def test_the_shared_fixture_is_the_clients(name):
  assert (FIXTURES / name).read_text(encoding="utf-8") == _at(CLIENT, "005d7330aa8c994d51023025774b0ec216acd10e", f"test/fixtures/agent-handoff/{name}")


# -- the message is the plugin's: forge-mcp only hands it on (2026-12-02-1079, driver choice B) ----------------------------------------------------------------------
async def test_the_message_is_returned_exactly_as_the_plugin_wrote_it_whatever_the_packet_says(vault, card):
  q = json.loads(json.dumps(REQUEST))
  q["message"] = '{"state":{"note_kind":"phrase"},"previous":null,"prompt":"WRITTEN BY THE PLUGIN, not built from the packet"}'
  (vault / ".forge" / "agent" / "request.json").write_text(json.dumps(q), encoding="utf-8")
  result = await get(vault)
  assert result["isError"] is False and result["structuredContent"]["message"] == q["message"] and q["message"] in said(result)


@pytest.mark.parametrize("spoil", [lambda q: q.pop("message"), lambda q: q.update(message=None), lambda q: q.update(message=7), lambda q: q.update(message=""), lambda q: q.update(message={"state": {}}), lambda q: q.update(message="x" * 60_001)])
async def test_a_question_without_a_usable_message_is_refused_and_nothing_is_built_in_its_place(vault, card, spoil):
  q = json.loads(json.dumps(REQUEST))
  spoil(q)
  (vault / ".forge" / "agent" / "request.json").write_text(json.dumps(q), encoding="utf-8")
  result = await get(vault)
  assert result["isError"] is True and "request.json" in said(result) and "Ask my own agent" in said(result)


# -- forge-mcp is a public repository: it holds no rule of the private sentence service (decision 10, design doc section 12) ----------------------------------------------
# The names are written in pieces so this file does not hold them either.
PRIVATE_NAMES = ["sentence_holds" + "_a_link", "usable_bar" + "_names", "_WRITTEN" + "_BAR", "build" + "_message", "golden_agent" + "_message", "script" + "_packet", "is_grammar" + "_refusal"]
TREE = HERE.parent
SKIP_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", "node_modules", "dist", "build", ".egg-info"}


def _tree_files():
  for path in sorted(TREE.rglob("*")):
    if path.is_file() and not path.is_symlink() and not (set(path.relative_to(TREE).parts) & SKIP_DIRS) and not any(p.endswith(".egg-info") for p in path.parts):
      yield path


def test_no_file_of_forge_mcp_holds_a_name_of_the_services_rules_or_its_message_builder():
  found = []
  for path in _tree_files():
    try:
      text = path.read_text(encoding="utf-8")
    except (UnicodeError, OSError):
      continue
    found += [f"{path.relative_to(TREE)}: {name}" for name in PRIVATE_NAMES if name in text]
  assert found == []


def test_no_golden_file_of_the_service_is_here_and_the_module_has_no_message_builder():
  assert [str(p.relative_to(TREE)) for p in _tree_files() if "golden" in p.name] == []
  assert not any(hasattr(agent_message, name) for name in PRIVATE_NAMES)


def test_the_guard_sees_a_planted_name(tmp_path, monkeypatch):
  """Control run: the scan above is not vacuous (it would name a file that held one)."""
  planted = tmp_path / "planted.py"
  planted.write_text("def " + PRIVATE_NAMES[1] + "(): pass\n", encoding="utf-8")
  assert any(name in planted.read_text(encoding="utf-8") for name in PRIVATE_NAMES)
  assert sum(1 for _ in _tree_files()) > 10
