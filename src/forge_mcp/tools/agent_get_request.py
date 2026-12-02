"""`forge_agent_get_request` — the open question a person wrote with "Ask my own agent", with the grammar card and the message to answer. stdio only; takes no token; writes nothing."""
from __future__ import annotations

from typing import Any

from .. import agent_message
from ..vault_registry import VaultNotFoundError, VaultRegistry

TOOL_NAME = "forge_agent_get_request"

INPUT_SCHEMA: dict[str, Any] = {
  "type": "object",
  "properties": {
    "vault": {"type": "string", "description": "Vault name (from FORGE_VAULTS). Optional — defaults to the first-registered vault."},
  },
}

STDIO_ONLY = "The forge_agent_* tools work only over the stdio transport (a server your own agent starts on your machine)."

DESCRIPTION = (
  "Read the open Forge question of a vault (written by the Obsidian command \"Ask my own agent\"): returns the request id, "
  "the grammar card and its version, and the message to answer, as the plugin wrote it. Writes nothing. Answer with forge_agent_put_answer. "
  "stdio transport only."
)


def refusal(text: str) -> dict[str, Any]:
  return {"content": [{"type": "text", "text": text}], "isError": True}


async def run(arguments: dict[str, Any], vault_registry: VaultRegistry, transport: str) -> dict[str, Any]:
  if transport != "stdio":
    return refusal(STDIO_ONLY)
  try:
    vault_fs = vault_registry.get(arguments.get("vault"))
    question = agent_message.read_question(vault_fs.root)
    card, version = agent_message.read_card()
  except (VaultNotFoundError, agent_message.AgentError) as exc:
    return refusal(str(exc))
  request_id = question["id"]
  message = question["message"]          # the plugin's own, as written
  text = (
    f"Forge question {request_id} (grammar card {version}).\n\n"
    f"GRAMMAR CARD (your instructions for this question):\n{card}\n\n"
    f"MESSAGE:\n{message}\n\n"
    "Answer as the card says, with exactly one of lines, question, error or gap, by calling "
    f'forge_agent_put_answer(request_id="{request_id}", agent="<your name>", answer={{...}}) for the same vault. '
    "Write nothing else: the person previews the answer in Obsidian and applies it."
  )
  return {
    "content": [{"type": "text", "text": text}],
    "structuredContent": {"request_id": request_id, "card_version": version, "card": card, "message": message},
    "isError": False,
  }
