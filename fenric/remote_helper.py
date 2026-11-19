"""Explicit native transport for a configured ordinary-dialog backend.

The child owns HTTP. This process retains only a private, single-admission
domain channel and the existing Session's authority and answer handling.
"""

from __future__ import annotations

import os
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from fenric.chrome import Page
from fenric.html_bundle import document_policy
from fenric.remote import MAX_BODY, TERMINAL_SECONDS, _advertised_host, dispatch_action
from fenric.session import Session

FRAME_LIMIT = 131072
CHUNK = 65536


def _peer(stream: socket.socket) -> None:
    import ctypes

    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    libc = ctypes.CDLL(None, use_errno=True)
    if (
        libc.getpeereid(stream.fileno(), ctypes.byref(uid), ctypes.byref(gid))
        or uid.value != os.getuid()
    ):
        raise ValueError("helper peer refused")


def _service_connect(endpoint: Path, timeout: float) -> socket.socket:
    if not endpoint.is_absolute():
        raise ValueError("invalid helper socket")
    for item, kind, mode in (
        (endpoint.parent, stat.S_ISDIR, 0o700),
        (endpoint, stat.S_ISSOCK, 0o600),
    ):
        info = item.lstat()
        if (
            not kind(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != mode
        ):
            raise ValueError("invalid helper socket")
    stream = socket.socket(socket.AF_UNIX)
    try:
        stream.settimeout(timeout)
        stream.connect(str(endpoint))
        _peer(stream)
        return stream
    except BaseException:
        stream.close()
        raise


def service_control(endpoint: Path, operation: str, *, timeout: float = 2) -> dict:
    """Closed, same-UID lifecycle operations; never starts a dialog worker."""
    tag = {"status": 31, "quiesce": 32, "resume": 33}[operation]
    nonce = secrets.token_hex(32).encode()
    with _service_connect(endpoint, timeout) as stream:
        _send(stream, tag, 0, b"1", nonce)
        response, identifier, fields = _receive(stream)
        if (
            response != 35
            or identifier != 0
            or len(fields) != 4
            or fields[:2] != [b"1", nonce]
            or fields[2] not in (b"0", b"1")
            or not fields[3].isdigit()
            or not 0 <= int(fields[3]) <= 32
        ):
            raise ValueError("invalid helper status")
        return {"quiesced": fields[2] == b"1", "workers": int(fields[3])}


def _exact(stream: socket.socket, size: int) -> bytes:
    result = bytearray()
    while len(result) < size:
        chunk = stream.recv(size - len(result))
        if not chunk:
            raise OSError("helper channel closed")
        result.extend(chunk)
    return bytes(result)


def _receive(stream: socket.socket) -> tuple[int, int, list[bytes]]:
    size = struct.unpack("!I", _exact(stream, 4))[0]
    if not 5 <= size <= FRAME_LIMIT:
        raise ValueError("invalid helper frame")
    raw = _exact(stream, size)
    tag, identifier = struct.unpack("!BI", raw[:5])
    fields = []
    offset = 5
    while offset < size:
        if size - offset < 4:
            raise ValueError("invalid helper field")
        count = struct.unpack("!I", raw[offset : offset + 4])[0]
        offset += 4
        if count > size - offset:
            raise ValueError("invalid helper field")
        fields.append(raw[offset : offset + count])
        offset += count
    return tag, identifier, fields


def _send(stream: socket.socket, tag: int, identifier: int, *fields: bytes) -> None:
    body = struct.pack("!BI", tag, identifier) + b"".join(
        struct.pack("!I", len(field)) + field for field in fields
    )
    if len(body) > FRAME_LIMIT:
        raise ValueError("invalid helper frame")
    stream.sendall(struct.pack("!I", len(body)) + body)


class HelperTransport:
    """One explicitly supplied executable, one immutable page, one Session.

    Ordinary configuration selects the executable. This class adds no discovery,
    launch service, fallback or installation. Construction must finish within
    the setup deadline; close reaps the child.
    """

    def __init__(
        self,
        page: Page,
        session: Session,
        authority: str,
        *,
        executable: Path,
        setup_seconds: float = 4,
        service_socket: Path | None = None,
    ) -> None:
        authority = _advertised_host(authority)
        self.session = session
        self.path = "/" + secrets.token_urlsafe(32)
        self.files_path = "/" + page.file_token + "/files/" if page.file_token else ""
        self._directory = None
        self._listener = None
        self._channel: socket.socket | None = None
        self._process: subprocess.Popen | None = None
        self._closed = threading.Event()
        self._write_lock = threading.Lock()
        self._action_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self.thread: threading.Thread | None = None
        deadline = time.monotonic() + setup_seconds
        self._setup_deadline = deadline
        try:
            nonce = secrets.token_hex(32)
            if service_socket is not None:
                self._channel = _service_connect(
                    service_socket, max(0.001, deadline - time.monotonic())
                )
                _send(self._channel, 30, 0, b"1", nonce.encode())
                if _receive(self._channel) != (34, 0, [b"1", nonce.encode()]):
                    raise ValueError("helper service refused")
            else:
                self._directory = tempfile.mkdtemp(prefix="fenric-helper-")
                os.chmod(self._directory, 0o700)
                channel_path = str(Path(self._directory) / "control")
                self._listener = socket.socket(socket.AF_UNIX)
                self._listener.bind(channel_path)
                os.chmod(channel_path, 0o600)
                self._listener.listen(1)
                self._listener.settimeout(max(0.001, deadline - time.monotonic()))
                self._process = subprocess.Popen(
                    [str(executable), channel_path, nonce],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                )
                self._channel, _ = self._listener.accept()
                self._listener.close()
            _peer(self._channel)
            self._channel.settimeout(max(0.001, deadline - time.monotonic()))
            tag, identifier, fields = _receive(self._channel)
            if (
                tag != 1
                or identifier != 0
                or len(fields) != 4
                or fields[:2] != [b"1", nonce.encode()]
                or fields[3] not in (b"127.0.0.1", b"0.0.0.0")
                or not fields[2].isdigit()
                or not 0 < int(fields[2]) <= 65535
            ):
                raise ValueError("helper admission refused")
            self.port = int(fields[2])
            self.bound_address = fields[3].decode("ascii")
            self.authority = f"{authority}:{self.port}"
            self.origin = "http://" + self.authority
            policy = document_policy(self.origin + self.files_path, page.bundle)
            _send(
                self._channel,
                2,
                0,
                self.authority.encode(),
                self.path.encode(),
                self.files_path.encode(),
                policy.encode(),
            )
            self._stream(3, page.html.encode())
            if page.bundle:
                for name, resource in page.bundle.resources.items():
                    _send(self._channel, 4, 0, name.encode(), resource.content_type.encode())
                    self._stream(5, resource.data)
            _send(self._channel, 6, 0)
            if _receive(self._channel) != (7, 0, []):
                raise ValueError("helper initialization refused")
            if time.monotonic() >= deadline:
                raise TimeoutError("helper initialization expired")
            self._channel.settimeout(None)
            self.thread = threading.Thread(target=self._serve, daemon=True)
            self.thread.start()
            threading.Thread(target=self._watch, daemon=True).start()
        except (OSError, ValueError, TimeoutError):
            self.close()
            raise RuntimeError("native helper unavailable") from None

    def _stream(self, tag: int, data: bytes) -> None:
        assert self._channel is not None
        for offset in range(0, len(data), CHUNK):
            remaining = self._setup_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("helper initialization expired")
            self._channel.settimeout(remaining)
            _send(self._channel, tag, 0, data[offset : offset + CHUNK])

    def _state(self, marker: str | None) -> list[bytes]:
        value = self.session.state(marker)
        return [
            b"1" if value["touched"] else b"0",
            str(value["remaining"]).encode() if value["remaining"] is not None else b"",
            (value["status"] or "").encode(),
            b"1" if value["settled_elsewhere"] else b"0",
        ]

    def _reply(self, tag: int, identifier: int, *fields: bytes) -> None:
        with self._write_lock:
            if not self._closed.is_set():
                assert self._channel is not None
                _send(self._channel, tag, identifier, *fields)

    def _action(self, identifier: int, marker: str, raw: bytes) -> None:
        try:
            accepted = dispatch_action(self.session, raw, marker, None)
            self._reply(21, identifier, b"1" if accepted else b"0", *self._state(marker))
        except OSError:
            self.close()
        finally:
            self._action_lock.release()

    def _serve(self) -> None:
        try:
            assert self._channel is not None
            while not self._closed.is_set():
                tag, identifier, fields = _receive(self._channel)
                if identifier == 0:
                    raise ValueError("invalid helper request")
                if tag == 10 and len(fields) == 1:
                    marker = fields[0].decode("ascii") or None
                    self._reply(20, identifier, *self._state(marker))
                elif tag == 11 and len(fields) == 2 and 0 < len(fields[1]) <= MAX_BODY:
                    marker = fields[0].decode("ascii")
                    if self._action_lock.acquire(blocking=False):
                        threading.Thread(
                            target=self._action, args=(identifier, marker, fields[1]), daemon=True
                        ).start()
                    else:
                        accepted = dispatch_action(
                            self.session, fields[1], marker, None, replay_only=True
                        )
                        self._reply(
                            21, identifier, b"1" if accepted else b"0", *self._state(marker)
                        )
                elif tag == 12 and not fields:
                    eligible = (
                        not self.session.done.is_set() and not self.session.authority_expired()
                    )
                    self._reply(22, identifier, b"1" if eligible else b"0")
                else:
                    raise ValueError("invalid helper request")
        except (OSError, ValueError, UnicodeError):
            pass
        finally:
            self.close()

    def _watch(self) -> None:
        while not self._closed.wait(0.02):
            if self.session.done.is_set():
                self._closed.wait(TERMINAL_SECONDS)
                self.close()
                return
            if self.session.authority_expired():
                self.close()
                return

    def close(self) -> None:
        with self._close_lock:
            if self._closed.is_set():
                return
            self._closed.set()
            if self._listener is not None:
                self._listener.close()
            if self._channel is not None:
                try:
                    self._channel.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self._channel.close()
            if self._process is not None:
                try:
                    self._process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    self._process.terminate()
                    try:
                        self._process.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        self._process.kill()
                        self._process.wait(timeout=0.5)
            if self._directory is not None:
                shutil.rmtree(self._directory)
