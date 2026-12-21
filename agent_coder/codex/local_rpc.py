"""Bounded Linux Unix-socket RPC; never a network listener."""

import asyncio
import fcntl
import json
import os
import socket
import stat
import struct
from contextlib import suppress
from pathlib import Path

from agent_coder.image_attachment import MAX_IMAGE_REQUEST

MAX_REQUEST = MAX_IMAGE_REQUEST + 32 * 1024
MAX_RESPONSE = 512 * 1024


class RpcError(RuntimeError):
    def __init__(self, message: str, status: int = 503):
        super().__init__(message)
        self.status = status


def private_socket_path(path: Path) -> None:
    parent = path.parent
    info = parent.lstat()
    if (
        parent.resolve(strict=True) != parent
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise RpcError("Unsafe Codex socket directory")


def check_peer(writer: asyncio.StreamWriter) -> None:
    sock = writer.get_extra_info("socket")
    if sock is None:
        raise RpcError("Missing peer", 403)
    _, uid, _ = struct.unpack(
        "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    )
    if uid != os.getuid():
        raise RpcError("Wrong socket owner", 403)


def wire(value, limit: int) -> bytes:
    data = (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")
    if len(data) > limit:
        raise RpcError("RPC message too large", 413)
    return data


async def read(reader: asyncio.StreamReader, limit: int) -> dict:
    try:
        data = await reader.readline()
        if not data.endswith(b"\n") or len(data) > limit:
            raise ValueError
        value = json.loads(data)
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, UnicodeError) as exc:
        raise RpcError("Invalid RPC message", 400) from exc


class LocalServer:
    def __init__(self, path: Path, dispatch):
        self.path = path
        self.dispatch = dispatch
        self.server: asyncio.Server | None = None
        self.clients: set[asyncio.Task] = set()
        self.identity: tuple[int, int] | None = None
        self.lock_fd: int | None = None

    async def start(self) -> None:
        private_socket_path(self.path)
        fd = os.open(self.path.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RpcError("Codex socket already active") from exc
            if os.path.lexists(self.path):
                info = self.path.lstat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                    raise RpcError("Unexpected socket path")
                try:
                    _, writer = await asyncio.wait_for(
                        asyncio.open_unix_connection(self.path), 1
                    )
                except ConnectionRefusedError:
                    self.path.unlink()
                else:
                    writer.close()
                    with suppress(ConnectionError):
                        await writer.wait_closed()
                    raise RpcError("Codex socket already active")
            self.server = await asyncio.start_unix_server(
                self.handle, path=self.path, limit=MAX_REQUEST
            )
            os.chmod(self.path, 0o600)
            info = self.path.lstat()
            self.identity = (info.st_dev, info.st_ino)
            self.lock_fd = fd
        except BaseException:
            if self.server is not None:
                self.server.close()
                await self.server.wait_closed()
                self.server = None
            os.close(fd)
            raise

    async def handle(self, reader, writer):
        current = asyncio.current_task()
        if not (current is not None):
            raise RuntimeError("RPC task unavailable")
        self.clients.add(current)
        try:
            check_peer(writer)
            if len(self.clients) > 16:
                raise RpcError("Too many RPC clients")
            request = await asyncio.wait_for(read(reader, MAX_REQUEST), 5)
            async with asyncio.timeout(35):
                data = await self.dispatch(request)
                writer.write(wire({"ok": True, "data": data}, MAX_RESPONSE))
                await writer.drain()
        except (RpcError, TimeoutError) as exc:
            status = exc.status if isinstance(exc, RpcError) else 504
            message = str(exc) if isinstance(exc, RpcError) else "Codex RPC timeout"
            with suppress(OSError):
                writer.write(
                    wire(
                        {"ok": False, "status": status, "error": message}, MAX_RESPONSE
                    )
                )
                await writer.drain()
        except Exception:
            with suppress(OSError):
                writer.write(
                    wire(
                        {"ok": False, "status": 500, "error": "Codex operation failed"},
                        MAX_RESPONSE,
                    )
                )
                await writer.drain()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
            self.clients.discard(current)

    async def close(self):
        if self.server is None:
            return
        self.server.close()
        await self.server.wait_closed()
        clients = list(self.clients)
        for task in clients:
            task.cancel()
        await asyncio.gather(*clients, return_exceptions=True)
        with suppress(FileNotFoundError):
            info = self.path.lstat()
            if (info.st_dev, info.st_ino) == self.identity:
                self.path.unlink()
        self.server = None
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None


async def call(path: Path, request: dict):
    writer = None
    try:
        private_socket_path(path)
        info = path.lstat()
        if (
            not stat.S_ISSOCK(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise RpcError("Unsafe Codex socket")
        async with asyncio.timeout(40):
            reader, writer = await asyncio.open_unix_connection(
                path, limit=MAX_RESPONSE
            )
            check_peer(writer)
            writer.write(wire(request, MAX_REQUEST))
            await writer.drain()
            response = await read(reader, MAX_RESPONSE)
        if response.get("ok") is not True:
            status = response.get("status", 503)
            if status not in {400, 401, 403, 404, 409, 413, 500, 503, 504}:
                status = 503
            raise RpcError(str(response.get("error", "Codex unavailable")), status)
        return response.get("data")
    except (OSError, TimeoutError) as exc:
        raise RpcError("Codex service unavailable") from exc
    finally:
        if writer is not None:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
