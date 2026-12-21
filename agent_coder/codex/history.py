"""Bounded, private display history for completed Codex turns."""

import hashlib
import json
import os
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from agent_coder.log_safety import PUBLIC_SECRET_ENV_NAMES
from agent_coder.log_safety import public_text as public_text

DISPLAY_TURNS = 8
SESSION_TURNS = 30
TOTAL_TURNS = 1000
MESSAGE_BYTES = 8000
OUTPUT_BYTES = 48000


def stream_snapshot(text: str) -> str:
    """Never expose a partial, whitespace-delimited token from a delta."""
    if any(
        any(ch.isspace() for ch in os.getenv(name, ""))
        for name in PUBLIC_SECRET_ENV_NAMES
    ):
        return ""
    end = len(text)
    while end and not text[end - 1].isspace():
        end -= 1
    return public_text(text[:end])


class History:
    def __init__(self, path: Path):
        self.path = path

    def _prepare(self) -> None:
        parent = self.path.parent
        parent.mkdir(mode=0o700, exist_ok=True)
        info = parent.lstat()
        if (
            parent.resolve(strict=True) != parent
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise PermissionError("Unsafe Codex history directory")
        fd = os.open(
            self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_nlink != 1
            ):
                raise PermissionError("Unsafe Codex history file")
        finally:
            os.close(fd)

    def _connect(self) -> sqlite3.Connection:
        self._prepare()
        db = sqlite3.connect(self.path, timeout=0.5)
        try:
            db.execute("""
                CREATE TABLE IF NOT EXISTS turns (
                    seq INTEGER PRIMARY KEY,
                    owner TEXT NOT NULL,
                    profile TEXT NOT NULL,
                    sid TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    answer TEXT NOT NULL,
                    UNIQUE(owner, profile, sid, request_id)
                )
            """)
        except BaseException:
            db.close()
            raise
        return db

    def record(self, owner, profile, sid, request_id, prompt, answer) -> None:
        prompt = public_text(prompt, MESSAGE_BYTES)
        answer = public_text(answer, MESSAGE_BYTES)
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO turns "
                "(owner, profile, sid, request_id, prompt, answer) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (owner, profile, sid, request_id, prompt, answer),
            )
            db.execute(
                "DELETE FROM turns WHERE owner=? AND profile=? AND sid=? "
                "AND seq NOT IN (SELECT seq FROM turns "
                "WHERE owner=? AND profile=? AND sid=? "
                "ORDER BY seq DESC LIMIT ?)",
                (owner, profile, sid, owner, profile, sid, SESSION_TURNS),
            )
            db.execute(
                "DELETE FROM turns WHERE seq NOT IN "
                "(SELECT seq FROM turns ORDER BY seq DESC LIMIT ?)",
                (TOTAL_TURNS,),
            )

    @staticmethod
    def _revision(db, owner, profile, sid) -> str:
        rows = db.execute(
            "SELECT seq, request_id, prompt, answer FROM turns "
            "WHERE owner=? AND profile=? AND sid=? "
            "ORDER BY seq DESC LIMIT ?",
            (owner, profile, sid, DISPLAY_TURNS),
        ).fetchall()

        payload = json.dumps(rows, ensure_ascii=True, separators=(",", ":")).encode(
            "utf-8"
        )

        return hashlib.sha256(payload).hexdigest()

    def revision(self, owner, profile, sid) -> str:
        """Fingerprint of the bounded display history."""
        with closing(self._connect()) as db:
            return self._revision(db, owner, profile, sid)

    def read(self, owner, profile, sid, exclude_request=None) -> list[dict[str, str]]:
        messages, _ = self.read_with_revision(owner, profile, sid, exclude_request)
        return messages

    def read_with_revision(
        self, owner, profile, sid, exclude_request=None, *, include_ids=False
    ) -> tuple[list[dict[str, str]], str]:
        """Read messages and revision from one SQLite snapshot."""
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            revision = self._revision(db, owner, profile, sid)
            rows = db.execute(
                "SELECT request_id, prompt, answer FROM turns WHERE owner=? AND profile=? "
                "AND sid=? AND (? IS NULL OR request_id<>?) ORDER BY seq DESC LIMIT ?",
                (owner, profile, sid, exclude_request, exclude_request, DISPLAY_TURNS),
            ).fetchall()
        result = []
        for request_id, prompt, answer in reversed(rows):
            user_message = {
                "role": "user",
                "content": public_text(prompt, MESSAGE_BYTES),
            }
            if include_ids:
                user_message["request_id"] = request_id
            result.append(user_message)

            if answer:
                assistant_message = {
                    "role": "assistant",
                    "content": public_text(answer, MESSAGE_BYTES),
                }
                if include_ids:
                    assistant_message["request_id"] = request_id
                result.append(assistant_message)
        return result, revision
