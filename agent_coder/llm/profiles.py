"""Per-model sampling profiles.

Sampling не задан — провайдерские дефолты. Reasoning управляется
reasoning_effort в client.py при catalog.reasoning_effort=True.

Проверено по докам: 2026-11-04. При смене моделей - перепроверять ссылки.
"""

from __future__ import annotations

from agent_coder.models import MODEL_PROFILES, get_profile

__all__ = ["MODEL_PROFILES", "get_profile"]
