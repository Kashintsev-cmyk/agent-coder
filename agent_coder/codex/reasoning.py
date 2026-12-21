"""Public reasoning summaries from Codex protocol events."""

from agent_coder.codex.history import public_text


def extract_summary(event: dict) -> str:
    """Extract a completed public summary, never raw reasoning."""
    if event.get("method") != "item/completed":
        return ""

    params = event.get("params")
    if not isinstance(params, dict):
        return ""

    item = params.get("item")
    if not isinstance(item, dict):
        return ""

    if item.get("type") != "reasoning":
        return ""

    summary = item.get("summary")
    if not isinstance(summary, list):
        return ""

    parts = [part.strip() for part in summary if isinstance(part, str) and part.strip()]

    if not parts:
        return ""

    limit = 12000
    suffix_size = len("\n[Текст ограничен]".encode())
    return public_text(
        "\n\n".join(parts),
        limit=limit - suffix_size,
    ).strip()
