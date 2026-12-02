"""`forge_agent_put_answer` — write the agent's answer to the open question: `.forge/agent/answer.json` and nothing else. No path argument, no git commit, no note touched, no token. stdio only."""
from __future__ import annotations

from typing import Any

from .. import agent_message
from ..vault_registry import VaultNotFoundError, VaultRegistry
from .agent_get_request import STDIO_ONLY, refusal

TOOL_NAME = "forge_agent_put_answer"

INPUT_SCHEMA: dict[str, Any] = {
  "type": "object",
  "required": ["request_id", "agent", "answer"],
  "properties": {
    "vault": {"type": "string", "description": "Vault name (from FORGE_VAULTS). Optional — defaults to the first-registered vault."},
    "request_id": {"type": "string", "description": "The id forge_agent_get_request returned."},
    "agent": {"type": "string", "description": "Your name: letters, digits, dot, dash and underscore, at most 40 (for example claude-code)."},
    "answer": {"type": "object", "description": "Exactly one of: lines (a list of sentences), question (text), error (text), gap ({wanted, closest, proposed})."},
  },
}

DESCRIPTION = (
  "Answer the open Forge question of a vault: writes .forge/agent/answer.json only (no note is changed, nothing is "
  "committed). The person previews the answer in Obsidian with \"Preview my agent's answer\" and applies it. "
  "stdio transport only."
)

ANSWER_PATH = f".forge/agent/{agent_message.ANSWER_NAME}"


async def run(arguments: dict[str, Any], vault_registry: VaultRegistry, transport: str) -> dict[str, Any]:
  if transport != "stdio":
    return refusal(STDIO_ONLY)
  agent, request_id = arguments.get("agent"), arguments.get("request_id")
  try:
    vault_fs = vault_registry.get(arguments.get("vault"))
    question = agent_message.read_question(vault_fs.root)
    if request_id != question["id"]:
      return refusal("That request_id is not the open question's: read it again with forge_agent_get_request.")
    if not (isinstance(agent, str) and agent_message.AGENT_NAME.fullmatch(agent)):
      return refusal("`agent` must be your name: letters, digits, dot, dash and underscore, at most 40.")
    kind, value = agent_message.check_answer(arguments.get("answer"))
    _card, version = agent_message.read_card()
    agent_message.write_answer(vault_fs.root, {"v": 1, "request_id": request_id, "agent": agent, "card_version": version, "answer": {kind: value}})
  except (VaultNotFoundError, agent_message.AgentError) as exc:
    return refusal(str(exc))
  return {
    "content": [{"type": "text", "text": f'Written: {ANSWER_PATH}. Ask the person to run "Preview my agent\'s answer" in Obsidian.'}],
    "structuredContent": {"request_id": request_id, "card_version": version, "written": ANSWER_PATH},
    "isError": False,
  }
