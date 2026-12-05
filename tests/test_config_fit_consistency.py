"""Инвариант: RECOMMENDED[mode] должен подходить для mode по MODEL_MODE_FIT."""


def test_recommended_models_fit_their_mode():
    """🎯 не должен указывать на модель, которой нет в FIT[mode]."""
    from agent_coder.config import Config

    for mode, model in Config.RECOMMENDED_MODEL_BY_MODE.items():
        if mode == "verify":
            continue
        fits = Config.MODEL_MODE_FIT.get(model, [])
        assert mode in fits, (
            f"RECOMMENDED[{mode!r}]={model!r} не подходит: FIT={fits!r}"
        )
