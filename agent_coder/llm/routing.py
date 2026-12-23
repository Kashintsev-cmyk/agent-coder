"""Executor labels and retired model classification."""

LABELS = {
    "agent": "Agent Coder",
    "codex": "Codex",
    "claude": "Claude Code",
}


def executor_for(model: str) -> str:
    """Keep retired provider sessions separate from RouterAI."""
    for provider in ("ollama", "gigachat"):
        if model.startswith(provider + "/"):
            return provider
    return "agent"
