
## Reasoning — открытые вопросы (из probe 2026-12-12)

- [ ] **Claude `none`**: RouterAI принимает `reasoning:{effort:"none"}` для Fable/Opus/Sonnet/Haiku
  и возвращает `reasoning_tokens=0`. Но фидбек Anthropic говорит «thinking всегда включён».
  Проверить прямым запросом к Anthropic API — реально ли RouterAI скрывает reasoning-токены.
  Если скрывает — оставить `REASONING_NO_NONE_MODELS` как есть. Если нет — убрать Claude из сета.
- [ ] **Haiku `thinking:disabled`**: работает на всех уровнях (low/high/max), rt=0.
  На `high` RouterAI возвращает 167 символов в `reasoning` при rt=0 (баг).
  Не используем; если понадобится — отдельная фича в client.py.
