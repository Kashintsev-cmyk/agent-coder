"""Public assistant messages from the Codex protocol."""

from dataclasses import dataclass

from agent_coder.codex.history import public_text


@dataclass(frozen=True)
class PublicMessage:
    item_id: str
    text: str
    phase: str | None


def extract_message(event: dict) -> PublicMessage | None:
    if event.get("method") != "item/completed":
        return None

    params = event.get("params")
    if not isinstance(params, dict):
        return None

    item = params.get("item")
    if not isinstance(item, dict):
        return None

    if item.get("type") != "agentMessage":
        return None

    moderation = item.get("moderation")
    if moderation is not None:
        if not isinstance(moderation, dict):
            return None
        display = moderation.get("display")
        if display is not None:
            if not isinstance(display, dict) or display.get("mode") != "show":
                return None
        elif moderation.get("moderated"):
            return None

    item_id = item.get("id")
    text = item.get("text")
    phase = item.get("phase")

    if not isinstance(item_id, str) or not item_id:
        return None
    if not isinstance(text, str) or not text.strip():
        return None

    # Unknown phases remain compatible with legacy providers.
    if phase not in ("commentary", "partial_answer", "final_answer"):
        phase = None

    return PublicMessage(item_id, public_text(text), phase)
