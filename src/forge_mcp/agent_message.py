"""A person's own agent answering a Forge question (the two `forge_agent_*` tools).

The Obsidian plugin writes `<vault>/.forge/agent/request.json`, with the exact message the agent answers in its `message` field; the agent reads it with the grammar card; it writes `answer.json`; the plugin previews it. This module reads the question, reads the card, and writes the answer file. Nothing here builds the message: it is the plugin's, handed on as written (2026-12-02-1079, decision 10: this repository is public and holds no code of the private sentence service).

Nothing here calls the network, takes a token or logs anything. The grammar card is private: it is read, never run, from the file `FORGE_GRAMMAR_CARD_FILE` names, and it is not part of this package.
"""
from __future__ import annotations

import ast
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any

CARD_ENV = "FORGE_GRAMMAR_CARD_FILE"
REQUEST_NAME, ANSWER_NAME = "request.json", "answer.json"
ANSWER_KINDS = ("lines", "question", "error", "gap")
AGENT_NAME = re.compile(r"[A-Za-z0-9._-]{1,40}")
_CARD_VERSION = re.compile(r"[A-Za-z0-9._:-]{1,100}")
_CARD_FILE_MAX = 500_000
REQUEST_MAX = 60_000          # characters, as the plugin reads it back
ANSWER_MAX = 8_000            # characters, as the plugin reads it (UTF-16 units)
SENTENCE_MAX = 500
_NOTE_KINDS = ("phrase", "arrangement", "composition", "bar")
_NAME_FIELDS = ("kits", "phrases", "arrangements", "compositions")

NO_QUESTION = 'There is no question in this vault: run "Ask my own agent" in Obsidian first (.forge/agent/request.json).'
BAD_QUESTION = '.forge/agent/request.json is not a question this version reads: run "Ask my own agent" again.'
OUTSIDE = ".forge/agent leads somewhere else than this vault's own folder; nothing was read or written."


class AgentError(Exception):
  """A refusal, in words that hold no card text, no file content and no value of an environment variable."""


# -- the card ---------------------------------------------------------------------------------------------------------------------------------------------------------
def read_card() -> tuple[str, str]:
  """`(card, card_version)`: the two top-level string literals `CARD` and `CARD_VERSION`, each bound exactly once, read with `ast` (the file is never imported or run)."""
  name = os.environ.get(CARD_ENV, "").strip()
  if not name:
    raise AgentError(f"{CARD_ENV} is not set: set it to the grammar_card.py of your sentence service checkout.")
  try:
    path = Path(name).expanduser()
    if not path.is_file() or path.stat().st_size > _CARD_FILE_MAX:
      raise AgentError(f"{CARD_ENV} does not name a readable grammar card file.")
    tree = ast.parse(path.read_text(encoding="utf-8"))
  except AgentError:
    raise
  except (OSError, UnicodeError, SyntaxError, ValueError, RecursionError, MemoryError):
    raise AgentError(f"{CARD_ENV} does not name a readable grammar card file.") from None
  wanted = ("CARD", "CARD_VERSION")
  bound = [n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)) and n.id in wanted]
  found: dict[str, str] = {}
  for node in tree.body:
    if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name) and node.targets[0].id in wanted:
      if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
        found[node.targets[0].id] = node.value.value
  if sorted(bound) != sorted(wanted) or sorted(found) != sorted(wanted) or not found["CARD"].strip() or not _CARD_VERSION.fullmatch(found["CARD_VERSION"]):
    raise AgentError(f"The file {CARD_ENV} names is not a grammar card: CARD and CARD_VERSION must each be one plain string.")
  return found["CARD"], found["CARD_VERSION"]


# -- the vault's two files --------------------------------------------------------------------------------------------------------------------------------------------
def _agent_folder(root: Path) -> Path:
  folder = root / ".forge" / "agent"
  if folder.resolve() != folder:
    raise AgentError(OUTSIDE)
  if not folder.is_dir():
    raise AgentError(NO_QUESTION)
  return folder


def read_question(root: Path) -> dict[str, Any]:
  """The question of the vault at `root` (resolved), checked."""
  path = _agent_folder(root) / REQUEST_NAME
  try:
    handle = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
  except FileNotFoundError:
    raise AgentError(NO_QUESTION) from None
  except OSError:
    raise AgentError(BAD_QUESTION) from None
  with os.fdopen(handle, "rb") as file:
    if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
      raise AgentError(BAD_QUESTION)
    raw = file.read(REQUEST_MAX * 4 + 1)
  try:
    text = raw.decode("utf-8")
    question = json.loads(text)
  except (UnicodeError, ValueError, RecursionError):
    raise AgentError(BAD_QUESTION) from None
  if len(text) > REQUEST_MAX or not _is_question(question):
    raise AgentError(BAD_QUESTION)
  return question


def _is_int(value: Any) -> bool:
  return isinstance(value, int) and not isinstance(value, bool)


def _strings(value: Any, most: int = 2000) -> bool:
  return isinstance(value, list) and len(value) <= most and all(isinstance(item, str) for item in value)


def _is_question(q: Any) -> bool:
  if not (isinstance(q, dict) and _is_int(q.get("v")) and q["v"] == 1 and isinstance(q.get("id"), str) and 0 < len(q["id"]) <= 100 and isinstance(q.get("packet"), dict)):
    return False
  p = q["packet"]
  sentence, previous, count, numbers, names = p.get("sentence"), p.get("previous"), p.get("bar_count"), p.get("bar_numbers", []), p.get("bar_names")
  return (p.get("mode") == "script" and p.get("note_kind") in _NOTE_KINDS
          and isinstance(sentence, str) and 0 < len(sentence.strip()) and len(sentence) <= SENTENCE_MAX
          and _strings(p.get("list"), 200)
          and (count is None or (_is_int(count) and 0 <= count <= 100_000))
          and isinstance(numbers, list) and len(numbers) <= 1000 and all(_is_int(n) for n in numbers)
          and (names is None or _strings(names, 1000))
          and all(_strings(p.get(field, [])) for field in _NAME_FIELDS)
          and (previous is None or (isinstance(previous, dict) and isinstance(previous.get("sentence"), str) and isinstance(previous.get("question"), str)))
          and isinstance(q.get("message"), str) and 0 < len(q["message"].strip()))


def check_answer(answer: Any) -> tuple[str, Any]:
  """`(kind, value)` of an answer holding exactly one of lines, question, error or gap."""
  if not isinstance(answer, dict):
    raise AgentError("`answer` must be an object holding exactly one of lines, question, error or gap.")
  said = [k for k, v in answer.items() if v is not None]
  if len(said) != 1 or any(k not in ANSWER_KINDS for k in answer):
    raise AgentError("`answer` must hold exactly one of lines, question, error or gap, and nothing else.")
  kind = said[0]
  value = answer[kind]
  if kind == "lines":
    if not (_strings(value) and value):
      raise AgentError("`lines` must be a list of at least one sentence.")
  elif kind == "gap":
    texts = isinstance(value, dict) and all(isinstance(value.get(k), str) and value[k].strip() for k in ("wanted", "proposed"))
    if not (texts and (value.get("closest") is None or _strings(value["closest"]))):
      raise AgentError("`gap` must be an object with `wanted` and `proposed` (text) and, if any, `closest` (a list of sentences).")
    value = {"wanted": value["wanted"], "closest": value.get("closest") or [], "proposed": value["proposed"]}
  elif not (isinstance(value, str) and value.strip()):
    raise AgentError(f"`{kind}` must be a non-empty sentence.")
  return kind, value


def write_answer(root: Path, document: dict[str, Any]) -> None:
  """Write `answer.json`, and only it: a new file put in its place in one step, so a link at that name is replaced and never written through."""
  text = json.dumps(document, ensure_ascii=False, indent=1) + "\n"
  try:
    size = len(text.encode("utf-16-le")) // 2
  except UnicodeError:
    raise AgentError("The answer holds characters that cannot be written.") from None
  if size > ANSWER_MAX:
    raise AgentError(f"The answer is too large: the plugin reads at most {ANSWER_MAX} characters.")
  folder = _agent_folder(root)
  handle, temporary = tempfile.mkstemp(dir=folder, prefix=".answer-", suffix=".tmp")
  try:
    with os.fdopen(handle, "w", encoding="utf-8", newline="") as file:
      file.write(text)
    os.replace(temporary, folder / ANSWER_NAME)
  except OSError:
    raise AgentError("answer.json could not be written.") from None
  finally:
    if os.path.lexists(temporary):
      os.unlink(temporary)
