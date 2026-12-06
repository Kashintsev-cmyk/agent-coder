from agent_coder.agent.modes import Mode


def test_mode_values_are_stable():
    # Текущие значения пишутся в session.json["mode"].
    # Старые значения chat/audit мигрируют при загрузке сессии.
    assert {m.value for m in Mode} == {"plan", "act"}


def test_prompts_reexports_same_mode():
    from agent_coder.agent import prompts
    from agent_coder.agent.modes import Mode as ModesMode

    assert prompts.Mode is ModesMode
