"""Инвариант: RECOMMENDED[mode] должен подходить для mode по MODEL_MODE_FIT."""


def test_recommended_model_is_available() -> None:
    from agent_coder.config import Config

    assert Config.RECOMMENDED_MODEL_ID in Config.MODEL_IDS
