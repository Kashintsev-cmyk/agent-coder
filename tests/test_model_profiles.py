"""Тесты per-model sampling profiles (agent_coder/llm/profiles.py).

Контракты, зафиксированные здесь (см. roadmap, задача per-model profiles):
- sampling-параметры — per-model, профиль важнее явного temperature;
- reasoning_effort — явный выбор пользователя важнее baseline профиля;
- модель вне реестра (get_profile → None) — legacy-поведение.
"""

from __future__ import annotations

from agent_coder.config import config
from agent_coder.llm.client import _build_request_kwargs
from agent_coder.llm.profiles import MODEL_PROFILES, get_profile

MSG = [{"role": "user", "content": "hi"}]


class TestRegistry:
    def test_all_profile_keys_in_model_ids_or_legacy(self) -> None:
        """Profiles belong to a current curated model or a retained legacy ID."""
        legacy_ids = {
            "deepseek/deepseek-v4.1-flash-1017",
            "anthropic/claude-haiku-5.5",
            "openai/gpt-6-luna",
        }
        unknown = set(MODEL_PROFILES) - set(config.MODEL_IDS) - legacy_ids
        assert not unknown, f"Профили без curated/legacy модели: {sorted(unknown)}"

    def test_every_model_id_has_profile(self) -> None:
        """Каждая модель из MODEL_IDS имеет профиль (возможно пустой)."""
        missing = [mid for mid in config.MODEL_IDS if mid not in MODEL_PROFILES]
        assert not missing, (
            f"MODEL_IDS без профиля: {missing}. "
            f"Добавь в MODEL_PROFILES (пустой dict = не отправлять sampling)."
        )

    def test_get_profile_returns_copy(self) -> None:
        """get_profile возвращает копию — мутация не задевает MODEL_PROFILES."""
        p1 = get_profile("deepseek/deepseek-v4.1-flash-1017")
        assert p1 is not None
        p1["_mutated"] = True
        p2 = get_profile("deepseek/deepseek-v4.1-flash-1017")
        assert p2 is not None
        assert "_mutated" not in p2

    def test_get_profile_unknown_returns_none(self) -> None:
        """Модель вне реестра → None (legacy-поведение в _build_request_kwargs)."""
        assert get_profile("some/model-not-in-registry") is None


class TestHaiku5_5:
    """Claude 4.7+: temperature/top_p/top_k не поддерживаются, не-дефолт = 400."""

    def test_profile_contains_request_limits_and_reasoning_metadata(self) -> None:
        profile = MODEL_PROFILES["anthropic/claude-haiku-5.5"]
        assert profile["max_tokens"] == 49152
        assert profile["include_reasoning"] is True

    def test_no_sampling_params_in_request(self) -> None:
        # compression.py:510 передаёт именно temperature=0.0 — не должен уйти.
        kwargs = _build_request_kwargs(
            "anthropic/claude-haiku-5.5", MSG, temperature=0.0
        )
        assert "temperature" not in kwargs
        assert "top_p" not in kwargs
        assert "top_k" not in kwargs

    def test_effort_sent_for_claude_when_catalog_disables_capability(self) -> None:
        # Каталог RouterAI не отражает effort на endpoint'ах Claude 5.5,
        # но клиент доверяет ANTHROPIC_ADAPTIVE_REASONING_MODELS (как и UI).
        kwargs = _build_request_kwargs(
            "anthropic/claude-haiku-5.5", MSG, reasoning_effort="medium"
        )
        assert kwargs["extra_body"]["reasoning"]["effort"] == "medium"

    def test_none_maps_to_low_for_claude(self) -> None:
        # Claude Opus 5.5 не принимает "none" (400) — минимальный уровень low.
        kwargs = _build_request_kwargs(
            "anthropic/claude-opus-5.5", MSG, reasoning_effort="none"
        )
        assert kwargs["extra_body"]["reasoning"]["effort"] == "low"

    def test_no_effort_and_no_baseline_omits_key(self) -> None:
        # Пустой профиль: незаданный effort оставляем дефолту провайдера.
        kwargs = _build_request_kwargs("anthropic/claude-haiku-5.5", MSG)
        assert "reasoning" not in kwargs.get("extra_body", {})


class TestUnknownModel:
    """Модели вне MODEL_PROFILES — legacy-поведение."""

    def test_explicit_temperature_passes_through(self) -> None:
        kwargs = _build_request_kwargs("some/unknown-model", MSG, temperature=0.2)
        assert kwargs["temperature"] == 0.2

    def test_no_explicit_temperature_omits_key(self) -> None:
        kwargs = _build_request_kwargs("some/unknown-model", MSG)
        assert "temperature" not in kwargs

    def test_explicit_reasoning_not_sent_for_unknown_model(self) -> None:
        kwargs = _build_request_kwargs(
            "some/unknown-model", MSG, reasoning_effort="low"
        )
        assert "reasoning" not in kwargs.get("extra_body", {})
