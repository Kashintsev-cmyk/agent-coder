"""F8: правка AGENTS.md в середине сессии подхватывается без рестарта.

Ключ пересборки system prompt включает (mtime_ns, size) файла, поэтому
изменение правил проекта пересобирает промпт, а отсутствие изменений —
нет (кеш сохраняется).
"""

from __future__ import annotations

from agent_coder.agent.loop import AgentLoop, LoopEvents
from agent_coder.agent.prompts import Mode
from agent_coder.agent.session import Session


class _EmptyRegistry:
    def openai_schemas(self):
        return []

    def get(self, name):
        return None


async def _approve(tc) -> bool:
    return True


def _loop(session: Session) -> AgentLoop:
    return AgentLoop(
        session=session,
        client=None,  # type: ignore[arg-type]
        registry=_EmptyRegistry(),  # type: ignore[arg-type]
        events=LoopEvents(
            on_assistant_text=lambda *a: None,
            on_tool_call=lambda *a: None,
            on_tool_result=lambda *a: None,
            on_usage=lambda *a: None,
            on_error=lambda *a: None,
            request_approval=_approve,
        ),
    )


def test_refresh_system_prompt_picks_up_agents_md_change(tmp_path, monkeypatch) -> None:
    agents = tmp_path / "AGENTS.md"
    agents.write_text("правило A", encoding="utf-8")
    session = Session.new(workspace=str(tmp_path), model="m", mode=Mode.PLAN)
    monkeypatch.setattr(session, "save", lambda: None)
    loop = _loop(session)

    loop._refresh_system_prompt()
    first = session.messages[0]["content"]
    assert "правило A" in first

    # Без изменений файла промпт не пересобирается (кеш держится).
    loop._refresh_system_prompt()
    assert session.messages[0]["content"] == first

    # Правка правил проекта — новый mtime/size, промпт пересобран.
    agents.write_text("правило B: обновлённое правило", encoding="utf-8")
    loop._refresh_system_prompt()
    second = session.messages[0]["content"]
    assert "правило B: обновлённое правило" in second
    assert "правило A" not in second
