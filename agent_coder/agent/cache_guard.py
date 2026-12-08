"""Защита от пропадания кеша промпта у провайдера.

Чистая логика без I/O: получает usage каждого запроса и решает, пора ли
остановить сессию. Вся политика — здесь (ядро), адаптеры только показывают
результат (см. AGENTS.md: «единое ядро»).

Правило «плохого» запроса:
- в предыдущем запросе кеш был (cache_read или cache_write > 0);
- текущий промпт достаточно большой (input >= min_input);
- cache_read упал ниже ratio от предыдущего cache_read (или cache_write, если чтения не было).

Подряд `streak` плохих запросов → trip. Хороший запрос сбрасывает серию.
Провайдер без кеша (все поля 0) «плохим» не считается — защита не трогает.
После сжатия истории (compress) вызывать reset(): префикс законно меняется.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class _Snapshot:
    input_tokens: int
    cache_read: int
    cache_write: int


class CacheGuard:
    def __init__(
        self,
        *,
        min_input: int,
        ratio: float,
        streak: int,
        low_hit_ratio: float = 0.15,
        low_hit_streak: int = 5,
    ) -> None:
        if streak < 1:
            raise ValueError("streak должен быть >= 1")
        self.min_input = min_input
        self.ratio = ratio
        self.streak = streak
        self.low_hit_ratio = low_hit_ratio
        self.low_hit_streak = low_hit_streak
        self._prev: _Snapshot | None = None
        self._bad_run = 0
        self._low_hit_run = 0

    @property
    def bad_run(self) -> int:
        """Сколько плохих запросов подряд сейчас (для логов/диагностики)."""
        return self._bad_run

    @property
    def low_hit_run(self) -> int:
        """Сколько запросов подряд с почти неработающим кешем."""
        return self._low_hit_run

    def reset(self) -> None:
        """Сбросить историю наблюдений (после compress или смены сессии)."""
        self._prev = None
        self._bad_run = 0
        self._low_hit_run = 0

    def observe(self, input_tokens: int, cache_read: int, cache_write: int) -> bool:
        """Учесть usage очередного запроса. True — пора останавливаться."""
        cur = _Snapshot(input_tokens, cache_read, cache_write)
        prev, self._prev = self._prev, cur
        # Наблюдаемость считаем и на первом запросе: критерий зависит только
        # от текущего usage, а не от предыдущего.
        if cur.input_tokens >= self.min_input and cur.cache_read < (
            self.low_hit_ratio * cur.input_tokens
        ):
            self._low_hit_run += 1
        else:
            self._low_hit_run = 0
        if prev is None:
            self._bad_run = 0
            return False

        # Аварийный сброс прогретого кеша: почти весь предыдущий prompt
        # читался из кеша, а теперь большая часть входа записывается заново.
        # Останавливаемся сразу, не оплачивая второй такой запрос.
        hard_cache_reset = (
            prev.input_tokens >= self.min_input
            and prev.cache_read >= 0.8 * prev.input_tokens
            and prev.cache_write <= 0.05 * prev.input_tokens
            and cur.input_tokens >= self.min_input
            and cur.cache_read < 0.2 * prev.cache_read
            and cur.cache_write >= 0.5 * cur.input_tokens
        )
        if hard_cache_reset:
            self._bad_run = self.streak
            return True

        # Сравниваем с предыдущим объёмом кеш-хита, а не со всем input:
        # input включает и изменившийся/заново записанный хвост контекста.
        # Если предыдущий запрос только записывал кеш, используем запись
        # как базу для проверки следующего запроса.
        previous_cached_prefix = prev.cache_read or prev.cache_write
        bad = (
            previous_cached_prefix > 0
            and cur.input_tokens >= self.min_input
            and cur.cache_read < self.ratio * previous_cached_prefix
        )
        self._bad_run = self._bad_run + 1 if bad else 0

        return self._bad_run >= self.streak
