#!/usr/bin/env python3
"""Удалить устаревшие сессии из SESSIONS_DIR.

Сессия удаляется, если выполнено хотя бы одно условие:
  * возраст (created_at) больше --max-age-days (по умолчанию 30);
  * модель сессии не входит в config.CURATED_MODEL_IDS (дефолты из кода).

Использование:
    python scripts/cleanup_stale_sessions.py --dry-run   # только показать
    python scripts/cleanup_stale_sessions.py             # удалить (с бэкапом)

Удаление идёт через Session.delete() (json, audit-отчёты, media, архив
истории, sidecar-индекс). Перед удалением json копируется в бэкап-каталог
(по умолчанию SESSIONS_DIR/.cleanup-backup-<ts>/) — откат: скопировать
*.json обратно в SESSIONS_DIR.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agent_coder.agent.session import Session  # noqa: E402
from agent_coder.config import config  # noqa: E402

SECONDS_PER_DAY = 86400


def _reasons(session: Session, cutoff: float, allowed: set[str]) -> list[str]:
    reasons: list[str] = []
    if session.created_at < cutoff:
        reasons.append("старше срока")
    if session.model not in allowed:
        reasons.append(f"модель {session.model} вне списка")
    return reasons


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-age-days", type=float, default=30.0)
    parser.add_argument("--backup-dir", default="")
    parser.add_argument("--no-backup", action="store_true")
    args = parser.parse_args()

    now = time.time()
    cutoff = now - args.max_age_days * SECONDS_PER_DAY
    allowed = set(config.CURATED_MODEL_IDS)

    all_meta = Session.list_all()
    targets: list[tuple[str, list[str]]] = []
    for meta in all_meta:
        session = Session.load(meta.id)
        if session is None:
            continue
        reasons = _reasons(session, cutoff, allowed)
        if reasons:
            targets.append((meta.id, reasons))

    print(
        f"Каталог: {config.SESSIONS_DIR}\n"
        f"Всего сессий: {len(all_meta)}\n"
        f"К удалению: {len(targets)}\n"
        f"Лимит возраста: {args.max_age_days} дн.; "
        f"модели из CURATED_MODEL_IDS: {len(allowed)}"
    )
    for sid, reasons in targets[:20]:
        print(f"  {sid}  {'; '.join(reasons)}")
    if len(targets) > 20:
        print(f"  … и ещё {len(targets) - 20}")

    if args.dry_run:
        print(f"\n[dry-run] Ничего не удалено. К удалению: {len(targets)}")
        return 0
    if not targets:
        print("Устаревших сессий нет.")
        return 0

    backup_dir: Path | None = None
    if not args.no_backup:
        backup_dir = (
            Path(args.backup_dir)
            if args.backup_dir
            else config.SESSIONS_DIR / f".cleanup-backup-{int(now)}"
        )
        backup_dir.mkdir(parents=True, exist_ok=True)

    removed = 0
    removed_files = 0
    errors = 0
    for sid, _reasons_list in targets:
        session = Session.load(sid)
        if session is None:
            continue
        try:
            if backup_dir is not None:
                shutil.copy2(
                    config.SESSIONS_DIR / f"{sid}.json", backup_dir / f"{sid}.json"
                )
            removed_files += session.delete()
            removed += 1
        except OSError as e:
            errors += 1
            print(f"  ! ошибка удаления {sid}: {e}", file=sys.stderr)

    print(f"\nУдалено сессий: {removed}, файлов: {removed_files}")
    if backup_dir is not None:
        print(f"Бэкап json: {backup_dir}")
    if errors:
        print(f"Ошибок: {errors}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
