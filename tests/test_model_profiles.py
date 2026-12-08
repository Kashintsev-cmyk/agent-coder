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
            "deepseek/deepseek-v4.1-flash",
            "qwen/qwen3.7-flash",
            "z-ai/glm-5.3-flash",
            "openai/gpt-6-luna",
            "mistralai/mistral-nemo",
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
        p1 = get_profile("deepseek/deepseek-v4.1-flash")
        assert p1 is not None
        p1["_mutated"] = True
        p2 = get_profile("deepseek/deepseek-v4.1-flash")
        assert p2 is not None
        assert "_mutated" not in p2

    def test_get_profile_unknown_returns_none(self) -> None:
        """Модель вне реестра → None (legacy-поведение в _build_request_kwargs)."""
        assert get_profile("some/model-not-in-registry") is None


class TestHaiku5_5:
    """Claude 4.7+: temperature/top_p/top_k не поддерживаются, не-дефолт = 400."""

    def test_profile_is_empty(self) -> None:
        assert MODEL_PROFILES["anthropic/claude-haiku-5.5"] == {}

    def test_no_sampling_params_in_request(self) -> None:
        # compression.py:510 передаёт именно temperature=0.0 — не должен уйти.
        kwargs = _build_request_kwargs(
            "anthropic/claude-haiku-5.5", MSG, temperature=0.0
        )
        assert "temperature" not in kwargs
        assert "top_p" not in kwargs
        assert "top_k" not in kwargs

    def test_explicit_reasoning_effort_sent_despite_capability(self) -> None:
        # supported_parameters у RouterAI неполны: явный выбор пользователя
        # передаём, даже если /endpoints показывает reasoning_effort 0/5.
        kwargs = _build_request_kwargs(
            "anthropic/claude-haiku-5.5", MSG, reasoning_effort="medium"
        )
        assert kwargs["extra_body"]["reasoning"] == {"effort": "medium"}

    def test_explicit_none_uses_low_for_model_that_requires_reasoning(self) -> None:
        # Claude 5.5 не отключает reasoning через `none`; используем low.
        kwargs = _build_request_kwargs(
            "anthropic/claude-haiku-5.5", MSG, reasoning_effort="none"
        )
        assert kwargs["extra_body"]["reasoning"] == {"effort": "low"}

    def test_no_effort_and_no_baseline_omits_key(self) -> None:
        # Пустой профиль: незаданный effort оставляем дефолту провайдера.
        kwargs = _build_request_kwargs("anthropic/claude-haiku-5.5", MSG)
        assert "reasoning" not in kwargs.get("extra_body", {})


class TestDeepSeekV4_1Flash:
    """Thinking mode: temperature/penalties игнорируются, только reasoning_effort."""

    def test_profile_has_no_sampling(self) -> None:
        profile = MODEL_PROFILES["deepseek/deepseek-v4.1-flash"]
        assert "temperature" not in profile
        assert "top_p" not in profile
        assert "top_k" not in profile

    def test_no_baseline_reasoning_effort(self) -> None:
        # Незаданный effort оставляем дефолту провайдера: свой "high" не навязываем.
        for model_id in (
            "deepseek/deepseek-v4.1-flash",
            "deepseek/deepseek-v4.1-flash-1017",
        ):
            assert "reasoning_effort" not in MODEL_PROFILES[model_id]
            kwargs = _build_request_kwargs(model_id, MSG)
            assert "reasoning" not in kwargs.get("extra_body", {})

    def test_explicit_reasoning_sent(self) -> None:
        kwargs = _build_request_kwargs(
            "deepseek/deepseek-v4.1-flash", MSG, reasoning_effort="low"
        )
        assert kwargs["extra_body"]["reasoning"] == {"effort": "low"}

    def test_explicit_none_sent(self) -> None:
        # Для endpoint 1017 reasoning_effort не заменяет явный выбор thinking.
        kwargs = _build_request_kwargs(
            "deepseek/deepseek-v4.1-flash-1017", MSG, reasoning_effort="none"
        )
        assert "thinking" not in kwargs.get("extra_body", {})
        assert "reasoning" not in kwargs.get("extra_body", {})

    def test_explicit_effort_sent_when_capability_false(self, monkeypatch) -> None:
        # Неполные supported_parameters не повод отбрасывать явный выбор.
        from agent_coder.llm import client as llm_client

        monkeypatch.setattr(llm_client, "_supports", lambda model, cap: False)
        kwargs = _build_request_kwargs(
            "deepseek/deepseek-v4.1-flash-1017", MSG, reasoning_effort="medium"
        )
        assert "thinking" not in kwargs.get("extra_body", {})
        assert "reasoning" not in kwargs.get("extra_body", {})

    def test_explicit_none_sent_when_capability_missing(self, monkeypatch) -> None:
        from agent_coder.llm import client as llm_client

        monkeypatch.setattr(llm_client, "_supports", lambda model, cap: None)
        kwargs = _build_request_kwargs(
            "zz-ai/unlisted-model", MSG, reasoning_effort="none"
        )
        assert kwargs["extra_body"]["reasoning"] == {"effort": "none"}

    def test_explicit_effort_sent_for_probed_gpt_luna(self) -> None:
        # Fallback-каталог помечает GPT-6 Luna как не поддерживающую effort,
        # но прямой probe подтвердил none на маршруте OpenAI.
        kwargs = _build_request_kwargs(
            "openai/gpt-6-luna", MSG, reasoning_effort="none"
        )
        assert kwargs["extra_body"]["reasoning"] == {"effort": "none"}

    def test_explicit_none_sent_to_other_effort_model(self) -> None:
        kwargs = _build_request_kwargs(
            "z-ai/glm-5.3-flash", MSG, reasoning_effort="none"
        )
        assert kwargs["extra_body"]["reasoning"] == {"effort": "none"}

    def test_explicit_temperature_ignored(self) -> None:
        # loop.py передаёт 0.2 — для thinking mode это игнор, профиль важнее.
        kwargs = _build_request_kwargs(
            "deepseek/deepseek-v4.1-flash", MSG, temperature=0.2
        )
        assert "temperature" not in kwargs


class TestQwen3_7Flash:
    def test_profile_sampling_applied_even_with_explicit(self) -> None:
        # loop.py передаёт temperature=0.2 — профиль важнее (0.6).
        kwargs = _build_request_kwargs("qwen/qwen3.7-flash", MSG, temperature=0.2)
        assert kwargs["temperature"] == 0.6
        assert kwargs["top_p"] == 0.95
        # top_k — в extra_body, не в top-level (SDK отвергает, RouterAI — нет).
        assert "top_k" not in kwargs
        assert kwargs["extra_body"]["top_k"] == 20


class TestGlm5_3Flash:
    def test_profile_applied(self) -> None:
        kwargs = _build_request_kwargs("z-ai/glm-5.3-flash", MSG)
        assert kwargs["temperature"] == 1.0
        assert kwargs["top_p"] == 0.95
        # Baseline reasoning убран: выключено по умолчанию, выбор — за пользователем.
        assert "reasoning" not in kwargs.get("extra_body", {})

    def test_explicit_reasoning_sent(self) -> None:
        # Пользователь выбрал "medium" — уходит как есть.
        kwargs = _build_request_kwargs(
            "z-ai/glm-5.3-flash", MSG, reasoning_effort="medium"
        )
        assert kwargs["extra_body"]["reasoning"] == {"effort": "medium"}


class TestMistralNemo:
    def test_profile_temperature(self) -> None:
        kwargs = _build_request_kwargs("mistralai/mistral-nemo", MSG)
        assert kwargs["temperature"] == 0.35


class TestUnknownModel:
    """Модели вне MODEL_PROFILES — legacy-поведение."""

    def test_explicit_temperature_passes_through(self) -> None:
        kwargs = _build_request_kwargs("some/unknown-model", MSG, temperature=0.2)
        assert kwargs["temperature"] == 0.2

    def test_no_explicit_temperature_omits_key(self) -> None:
        kwargs = _build_request_kwargs("some/unknown-model", MSG)
        assert "temperature" not in kwargs

    def test_explicit_reasoning_passes_through(self) -> None:
        kwargs = _build_request_kwargs(
            "some/unknown-model", MSG, reasoning_effort="low"
        )
        assert kwargs["extra_body"]["reasoning"] == {"effort": "low"}
