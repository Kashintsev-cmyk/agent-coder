"""Offline v2.0.1 repair of read_paths keys only. Dry run by default."""

import argparse
import json
import os
import shutil
import tempfile
from pathlib import Path

OLD = Path("/home/botuser/bots/agent-coder/sessions")
NEW = Path("/home/botuser/.agent-coder/sessions")


def repair(old: Path, new: Path, backup: Path | None = None) -> tuple[int, int]:
    if new.resolve(strict=True) != new or os.path.lexists(old):
        raise ValueError("Expected external session storage and absent old directory")
    if backup is not None:
        if backup.resolve().is_relative_to(new):
            raise ValueError("Backup must be outside sessions")
        backup.mkdir(mode=0o700)
    changed = skipped = 0
    for path in sorted(new.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        raw = path.read_bytes()
        data = json.loads(raw)
        if (
            not isinstance(data, dict)
            or data.get("id") != path.stem
            or not isinstance(data.get("read_paths"), dict)
        ):
            continue
        paths = data["read_paths"]
        dirty = False
        for key in list(paths):
            src = Path(key)
            if not src.is_relative_to(old):
                continue
            dst = new / src.relative_to(old)
            if (
                ".." in src.parts
                or not dst.is_file()
                or dst.resolve() != dst
                or str(dst) in paths
            ):
                skipped += 1
                continue
            paths[str(dst)] = paths.pop(key)
            dirty = True
            changed += 1
        if not dirty or backup is None:
            continue
        shutil.copy2(path, backup / path.name)
        with tempfile.NamedTemporaryFile(dir=new, delete=False) as out:
            out.write(json.dumps(data, ensure_ascii=False, indent=2).encode())
            out.flush()
            os.fsync(out.fileno())
        tmp = Path(out.name)
        try:
            if path.read_bytes() != raw:
                raise RuntimeError("Concurrent session update")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
    return changed, skipped


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply-with-backup", type=Path)
    args = parser.parse_args()
    count, skipped = repair(OLD, NEW, args.apply_with_backup)
    print(
        "Applied" if args.apply_with_backup else "Would repair",
        count,
        "unresolved",
        skipped,
    )
    if skipped:
        raise SystemExit(2)
