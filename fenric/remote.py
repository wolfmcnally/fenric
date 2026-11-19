"""Operator-configured ephemeral HTTP dialogs on trusted networks."""

from __future__ import annotations

import copy
import ctypes
import http.client
import http.server
import ipaddress
import json
import math
import os
import plistlib
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from fenric import backend
from fenric.chrome import Page
from fenric.html_bundle import MEDIA_TYPES, byte_range, document_policy, valid_member_name
from fenric.serve_guard import stop_group
from fenric.session import Session

SETUP_SECONDS = 4.0
PROBE_SECONDS = 30.0
REQUEST_SECONDS = 2.0
ANNOUNCE_SECONDS = 5.0
TERMINAL_SECONDS = 0.5
MAX_BODY = 65536
MAX_CONFIG = 16384
FIREWALL_TOOL = "/usr/libexec/ApplicationFirewall/socketfilterfw"


class RemoteError(RuntimeError):
    """A fixed, value-free reason remote cannot be used."""


def _kernel_executable() -> str:
    """Identify this macOS process, including interpreter launchers/symlinks."""
    library = ctypes.CDLL("/usr/lib/libproc.dylib")
    query = library.proc_pidpath
    query.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
    query.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(4096)
    if query(os.getpid(), buffer, len(buffer)) <= 0:
        raise OSError
    return os.path.realpath(buffer.value.decode("utf-8"))


def _application_identifier() -> str | None:
    """Read this process's actual bundle identity, never infer one from its name."""
    library = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    library.CFBundleGetMainBundle.restype = ctypes.c_void_p
    library.CFBundleGetIdentifier.argtypes = (ctypes.c_void_p,)
    library.CFBundleGetIdentifier.restype = ctypes.c_void_p
    library.CFStringGetCString.argtypes = (
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_long,
        ctypes.c_uint32,
    )
    library.CFStringGetCString.restype = ctypes.c_bool
    bundle = library.CFBundleGetMainBundle()
    if not bundle:
        return None
    identifier = library.CFBundleGetIdentifier(bundle)
    if not identifier:
        return None
    buffer = ctypes.create_string_buffer(1024)
    if not library.CFStringGetCString(identifier, buffer, len(buffer), 0x08000100):
        raise OSError
    return buffer.value.decode("utf-8")


def _firewall_text(option: str, deadline: float) -> str:
    if option not in {"--getglobalstate", "--getblockall", "--listapps"}:
        raise ValueError
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise OSError
    result = subprocess.run(
        [FIREWALL_TOOL, option],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=min(1, remaining),
        check=False,
    )
    if result.returncode or len(result.stdout) > 1 << 20:
        raise OSError
    return result.stdout.decode("ascii").strip()


def _helper_executable(value: Any) -> Path:
    """Resolve one explicit ordinary backend; never discover or fall back."""
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise ValueError
    try:
        selected = Path(value).resolve(strict=True)
    except (OSError, RuntimeError):
        raise ValueError from None
    if not selected.is_file() or not os.access(selected, os.X_OK):
        raise ValueError
    return selected


def _helper_identity(executable: Path) -> tuple[str, str]:
    """Read a bounded containing app declaration, never claim signature proof."""
    macos = executable.parent
    contents = macos.parent
    bundle = contents.parent
    if macos.name != "MacOS" or contents.name != "Contents" or bundle.suffix != ".app":
        raise ValueError
    metadata = contents / "Info.plist"
    info = metadata.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
        raise ValueError
    with metadata.open("rb") as handle:
        data = handle.read(65537)
    if len(data) > 65536:
        raise ValueError
    value = plistlib.loads(data)
    if (
        not isinstance(value, dict)
        or value.get("CFBundleExecutable") != executable.name
        or not isinstance(value.get("CFBundleIdentifier"), str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,254}", value["CFBundleIdentifier"])
    ):
        raise ValueError
    return str(bundle), value["CFBundleIdentifier"]


def incoming_permission(*, timeout: float = 2, target: Path | None = None) -> dict[str, Any]:
    """Read-only point-in-time macOS preflight, never a peer-reachability proof.

    An explicit allow or disabled firewall is known locally. An unregistered
    app may cause a hidden prompt, even if a local socket probe succeeds.
    """
    result = {
        "platform": sys.platform,
        "executable": None,
        "application_identifier": None,
        "state": "unknown",
        "reason": "inspection-unavailable",
        "reachability": "unverified",
    }
    if target is not None:
        result.update(
            executable=str(target),
            application_path=None,
            identity_basis="unavailable",
            reason="helper-identity-unavailable",
        )
    if sys.platform != "darwin":
        result.update(
            executable=str(target) if target is not None else os.path.realpath(sys.executable),
            state="not-applicable",
            reason="macos-preflight-not-applied",
        )
        return result
    deadline = time.monotonic() + timeout
    # Identity is best-effort; failure must not hide an independently known
    # global block or discard a usable path when only the bundle lookup fails.
    if target is not None:
        try:
            bundle, identifier = _helper_identity(target)
            result.update(
                application_path=bundle,
                application_identifier=identifier,
                identity_basis="declared-bundle-metadata",
                reason="inspection-unavailable",
            )
        except Exception:
            # Plist parsing has several format-specific exceptions; a malformed
            # declaration must stay unknown without hiding independent ALF state.
            pass
    else:
        for field, query in (
            ("executable", _kernel_executable),
            ("application_identifier", _application_identifier),
        ):
            try:
                result[field] = query()
            except (OSError, ValueError, UnicodeError, AttributeError):
                pass
    executable = result["executable"]
    application = result["application_identifier"]
    try:
        state = _firewall_text("--getglobalstate", deadline)
        if state == "Firewall is disabled. (State = 0)":
            result.update(state="allowed", reason="firewall-disabled")
            return result
        if state not in {"Firewall is enabled. (State = 1)", "Firewall is enabled. (State = 2)"}:
            return result
        blocking = _firewall_text("--getblockall", deadline)
        if blocking == "Firewall has block all state set to enabled.":
            result.update(state="blocked", reason="block-all")
            return result
        if blocking != "Firewall has block all state set to disabled.":
            return result
        lines = _firewall_text("--listapps", deadline).splitlines()
        # An absent registration is distinct from a failed/malformed query.
        header = re.fullmatch(r"Total number of apps = (\d+)", lines[0].strip()) if lines else None
        entries = [re.fullmatch(r"\d+ : (.+?)\s*", line.strip()) for line in lines]
        if header is None or sum(entry is not None for entry in entries) != int(header[1]):
            return result
        observations = []
        for index, match in enumerate(entries):
            if match and (
                (match[1].startswith("/") and os.path.realpath(match[1]) == executable)
                or (
                    result.get("application_path") is not None
                    and match[1].startswith("/")
                    and os.path.realpath(match[1]) == result["application_path"]
                )
                or (application is not None and match[1] == application)
            ):
                observed = lines[index + 1].strip() if index + 1 < len(lines) else ""
                observations.append(observed)
        if observations:
            if set(observations) == {"(Allow incoming connections)"}:
                result.update(state="allowed", reason="application-allowed")
            elif set(observations) == {"(Block incoming connections)"}:
                result.update(state="blocked", reason="application-blocked")
            return result
        if (target is None and executable is not None) or application is not None:
            result.update(state="unregistered", reason="application-unregistered")
    except (OSError, ValueError, UnicodeError, AttributeError, subprocess.TimeoutExpired):
        pass
    return result


def config_path(*, native: bool = False, standalone: bool = False) -> Path:
    directory = Path(os.environ.get("FENRIC_CONFIG_DIR", "~/.config/fenric")).expanduser()
    ordinary = directory / "standalone-remote.json"
    if standalone or not native:
        return ordinary
    return directory / "remote.json"


def _json(raw: str | bytes) -> Any:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in items:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    def constant(value: str) -> Any:
        raise ValueError

    return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant)


def read_config(*, native: bool = False) -> dict[str, Any] | None:
    path = config_path(native=native)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise RemoteError("configuration error") from None
    try:
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_size > MAX_CONFIG
        ):
            raise ValueError
        value = _json(path.read_bytes())
        if not isinstance(value, dict) or type(value.get("enabled")) is not bool:
            raise ValueError
        if not value["enabled"] and set(value) == {"enabled"}:
            return value
        direct = value.get("transport") == "http"
        if not native and not direct:
            raise RemoteError(
                "legacy standalone configuration unsupported; run fenric remote setup --host HOST"
            )
        expected = {"enabled", "grace", "announce"} | (
            {"transport", "host"} if direct else {"tailscale", "ports"}
        )
        if not native and direct and "helper" in value:
            expected.add("helper")
            value["helper"] = str(_helper_executable(value["helper"]))
        if not native and direct and "helper_socket" in value:
            expected.add("helper_socket")
            if (
                "helper" not in value
                or not isinstance(value["helper_socket"], str)
                or not Path(value["helper_socket"]).is_absolute()
            ):
                raise ValueError
        if set(value) != expected:
            raise ValueError
        if direct:
            _advertised_host(value["host"])
        elif not isinstance(value["tailscale"], str) or not Path(value["tailscale"]).is_absolute():
            raise ValueError
        ports = value.get("ports")
        if not direct and (
            not isinstance(ports, list)
            or len(ports) != 2
            or any(type(port) is not int for port in ports)
            or not 1024 <= ports[0] <= ports[1] <= 65535
            or ports[1] - ports[0] > 31
        ):
            raise ValueError
        grace = value["grace"]
        if type(grace) not in (int, float) or not math.isfinite(grace) or not 0 <= grace <= 60:
            raise ValueError
        if (
            not isinstance(value["announce"], list)
            or len(value["announce"]) > 64
            or any(
                not isinstance(item, str) or not item or "\0" in item for item in value["announce"]
            )
        ):
            raise ValueError
        return value
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise RemoteError("configuration error") from None


def _save(value: dict[str, Any], *, standalone: bool = False) -> None:
    path = config_path(standalone=standalone)
    scratch: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, scratch = tempfile.mkstemp(prefix=".remote-", dir=path.parent)
        with os.fdopen(fd, "w") as handle:
            json.dump(value, handle)
        os.replace(scratch, path)
    except OSError:
        raise RemoteError("configuration error") from None
    finally:
        if scratch:
            try:
                Path(scratch).unlink(missing_ok=True)
            except OSError:
                pass


def off() -> None:
    # Ordinary CLI configuration never disables the separately admitted native
    # route, even when no standalone override existed before this command.
    _save({"enabled": False}, standalone=True)


def _advertised_host(value: Any) -> str:
    """An operator-selected reachable address/hostname, never a bind wildcard."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 253
        or value in {"0.0.0.0", "255.255.255.255"}
        or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-." for c in value)
        or any(
            not part or len(part) > 63 or part.startswith("-") or part.endswith("-")
            for part in value.split(".")
        )
    ):
        raise ValueError
    final = value.split(".")[-1]
    if final.isdigit() or final.startswith("0x"):
        # WHATWG URL parsing treats numeric final labels as IPv4, including
        # historical integer/octal/hex spellings. Admit only canonical IPv4.
        address = ipaddress.IPv4Address(value)
        if str(address) != value or address.is_unspecified or address.is_multicast:
            raise ValueError
    return value


def _ready_http(transport: Transport, timeout: float) -> bool:
    """Probe only the held local socket, never DNS or an advertised peer."""
    connection = http.client.HTTPConnection("127.0.0.1", transport.port, timeout=timeout)
    try:
        connection.request("GET", transport.path, headers={"Host": transport.authority})
        response = connection.getresponse()
        return response.status == 200 and response.getheader("Content-Type", "").startswith(
            "text/html"
        )
    finally:
        connection.close()


def _command(program: str, *args: str, timeout: float) -> Any:
    child = None
    try:
        child = subprocess.Popen(
            [program, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        output, _ = child.communicate(timeout=timeout)
        if child.returncode or len(output) > 1 << 20:
            raise ValueError
        return _json(output)
    except (OSError, ValueError, subprocess.TimeoutExpired, RecursionError):
        raise RemoteError("tailscale unavailable") from None
    finally:
        if child is not None:
            stop_group(child)


def _identity(program: str, timeout: float) -> tuple[str, str]:
    value = _command(program, "status", "--json", timeout=timeout)
    if not isinstance(value, dict) or value.get("BackendState") != "Running":
        raise RemoteError("tailnet unavailable")
    node = value.get("Self")
    if not isinstance(node, dict) or node.get("Tags"):
        raise RemoteError("owner unavailable")
    user = value.get("User", {}).get(str(node.get("UserID")))
    login = user.get("LoginName") if isinstance(user, dict) else None
    if not isinstance(login, str) or not login or not login.isascii():
        raise RemoteError("owner unavailable")
    host = node.get("DNSName")
    if not isinstance(host, str):
        raise RemoteError("HTTPS unavailable")
    host = host.rstrip(".")
    if (
        not host.endswith(".ts.net")
        or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-." for c in host)
        or host not in (value.get("CertDomains") or [])
    ):
        raise RemoteError("HTTPS unavailable")
    return host, login


def dispatch_action(
    session: Session, raw: bytes, marker: str, subject: str | None, *, replay_only: bool = False
) -> bool:
    """Apply the same strict action grammar for either private transport."""
    try:
        value = _json(raw)
        if not isinstance(value, dict):
            raise ValueError
        kind = value.get("kind")
        if kind == "submit" and set(value) == {"kind", "payload"}:
            return session.submit(
                value["payload"],
                marker=marker,
                surface="remote",
                subject=subject,
                acknowledge_settled=True,
                _replay_only=replay_only,
            )
        if kind in ("touch", "cancel", "expire") and set(value) == {"kind"}:
            if kind == "touch":
                session.touch()
            elif kind == "cancel":
                session.settle(
                    backend.Outcome(backend.CANCELLED),
                    marker=marker,
                    surface="remote",
                    subject=subject,
                )
            else:
                session.expire(surface="remote", subject=subject)
            return True
        raise ValueError
    except (ValueError, UnicodeError, RecursionError, OSError):
        return False
    finally:
        value = None


class _Server(http.server.ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True
    block_on_close = False

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass


class Transport:
    """One capability-scoped endpoint; it never returns submitted values."""

    def __init__(
        self,
        page: Page,
        session: Session,
        authority: str,
        login: str | None,
        *,
        local: bool = False,
        direct: bool = False,
    ) -> None:
        self.session = session
        self.token = secrets.token_urlsafe(32)
        self.path = "/" + self.token
        self.authority = authority
        self.origin = "https://" + authority
        self.local = local
        self.files_path = "/" + page.file_token + "/files/" if page.file_token else None
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def setup(self) -> None:
                super().setup()
                self.connection.settimeout(REQUEST_SECONDS)

            def log_message(self, *args: Any) -> None:
                pass

            def log_error(self, *args: Any) -> None:
                pass

            def send_error(
                self, code: int, message: str | None = None, explain: str | None = None
            ) -> None:
                self.reply(400, b'{"error":"refused"}')

            def reply(
                self,
                code: int,
                data: bytes,
                content: str = "application/json",
                *,
                resource: bool = False,
                range_size: int | None = None,
                content_range: str | None = None,
            ) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                if range_size is not None:
                    self.send_header("Accept-Ranges", "bytes")
                if content_range is not None:
                    self.send_header("Content-Range", content_range)
                if resource:
                    self.send_header(
                        "Content-Security-Policy",
                        document_policy(owner.origin + owner.files_path, page.bundle),
                    )
                    self.send_header("Access-Control-Allow-Origin", "null")
                self.end_headers()
                if self.command == "HEAD":
                    pass
                elif resource:
                    for offset in range(0, len(data), 65536):
                        if owner.session.done.is_set() or owner.session.authority_expired():
                            break
                        self.wfile.write(data[offset : offset + 65536])
                else:
                    self.wfile.write(data)
                self.close_connection = True

            def allowed(self, post: bool = False) -> bool:
                if owner.local:
                    return (
                        not post
                        and len(self.requestline) <= 2048
                        and sum(len(k) + len(v) for k, v in self.headers.items()) <= 8192
                        and self.headers.get_all("Host") == [owner.authority]
                        and not self.headers.get_all("Transfer-Encoding")
                    )
                expected = {"Host": owner.authority}
                if direct:
                    # A trusted-network bearer link establishes possession,
                    # not an account identity. Never accept proxy assertions.
                    if any(
                        self.headers.get_all(name)
                        for name in (
                            "X-Forwarded-Host",
                            "X-Forwarded-Proto",
                            "Tailscale-User-Login",
                        )
                    ):
                        return False
                else:
                    expected.update(
                        {
                            "X-Forwarded-Host": authority,
                            "X-Forwarded-Proto": "https",
                            "Tailscale-User-Login": login,
                        }
                    )
                if post:
                    expected.update({"Origin": owner.origin, "Content-Type": "application/json"})
                markers = self.headers.get_all("Fenric-Request")
                if markers is not None:
                    try:
                        marker = uuid.UUID(markers[0])
                        if len(markers) != 1 or marker.version != 4 or str(marker) != markers[0]:
                            return False
                    except (ValueError, IndexError):
                        return False
                elif post:
                    return False
                return (
                    len(self.requestline) <= 2048
                    and sum(len(k) + len(v) for k, v in self.headers.items()) <= 8192
                    and not self.headers.get_all("Tailscale-Funnel-Request")
                    and not self.headers.get_all("Transfer-Encoding")
                    and all(self.headers.get_all(k) == [v] for k, v in expected.items())
                )

            def refuse(self) -> None:
                self.reply(403, b'{"error":"refused"}')

            def state_reply(self) -> None:
                value = owner.session.state(self.headers.get("Fenric-Request"))
                self.reply(200, json.dumps(value, separators=(",", ":")).encode())

            def do_GET(self) -> None:
                if not self.allowed():
                    self.refuse()
                elif owner.files_path and urlsplit(self.path).path.startswith(owner.files_path):
                    try:
                        name = unquote(
                            urlsplit(self.path).path[len(owner.files_path) :], errors="strict"
                        )
                        if (
                            not valid_member_name(name)
                            or owner.session.done.is_set()
                            or owner.session.authority_expired()
                        ):
                            raise ValueError
                        resource = page.bundle.resources[name]
                        if resource.content_type not in MEDIA_TYPES:
                            self.reply(200, resource.data, resource.content_type, resource=True)
                            return
                        size = len(resource.data)
                        ranges = self.headers.get_all("Range")
                        # No validator is issued for these no-store snapshots. An
                        # If-Range condition therefore cannot match; send the whole file.
                        if (
                            self.command == "GET"
                            and ranges
                            and not self.headers.get_all("If-Range")
                            and all(r.split("=", 1)[0].lower() == "bytes" for r in ranges)
                            and not any("," in r for r in ranges)
                        ):
                            try:
                                if len(ranges) != 1:
                                    raise ValueError
                                start, end = byte_range(
                                    "bytes=" + ranges[0].partition("=")[2], size
                                )
                            except ValueError:
                                self.reply(
                                    416,
                                    b"",
                                    resource.content_type,
                                    resource=True,
                                    range_size=size,
                                    content_range=f"bytes */{size}",
                                )
                                return
                            self.reply(
                                206,
                                resource.data[start : end + 1],
                                resource.content_type,
                                resource=True,
                                range_size=size,
                                content_range=f"bytes {start}-{end}/{size}",
                            )
                        else:
                            self.reply(
                                200,
                                resource.data,
                                resource.content_type,
                                resource=True,
                                range_size=size,
                            )
                    except (KeyError, ValueError, UnicodeError):
                        self.refuse()
                elif owner.local:
                    self.refuse()
                elif self.path == owner.path:
                    if owner.session.done.is_set():
                        self.state_reply()
                    else:
                        self.reply(200, page.html.encode(), "text/html; charset=utf-8")
                elif self.path == owner.path + "/state":
                    self.state_reply()
                else:
                    self.refuse()

            def do_HEAD(self) -> None:
                if owner.files_path and urlsplit(self.path).path.startswith(owner.files_path):
                    self.do_GET()
                else:
                    self.refuse()

            def do_POST(self) -> None:
                if not self.allowed(True) or self.path != owner.path + "/action":
                    self.refuse()
                    return
                lengths = self.headers.get_all("Content-Length")
                if (
                    not lengths
                    or len(lengths) != 1
                    or not lengths[0].isascii()
                    or not lengths[0].isdigit()
                    or not 0 < int(lengths[0]) <= MAX_BODY
                ):
                    self.refuse()
                    return
                try:
                    raw = self.rfile.read(int(lengths[0]))
                except OSError:
                    self.refuse()
                    return
                if not dispatch_action(owner.session, raw, self.headers["Fenric-Request"], login):
                    self.refuse()
                    return
                self.state_reply()

        # The very same bound socket listens until close: no release/rebind
        # interval, Serve interception, fixed public port or shared listener.
        self.server = _Server(("0.0.0.0" if direct else "127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        if local or direct:
            self.authority = f"{authority if direct else '127.0.0.1'}:{self.server.server_port}"
            self.origin = "http://" + self.authority
        self.thread = threading.Thread(
            target=lambda: self.server.serve_forever(poll_interval=0.05), daemon=True
        )
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(1)


class Remote:
    """Prepare asynchronously, report once, then own only this session's resources."""

    def __init__(
        self,
        page: Page,
        session: Session,
        *,
        desktop_only: bool = False,
        callback: Callable[[dict[str, Any]], None] | None = None,
        status_file: str | os.PathLike[str] | None = None,
        config: dict[str, Any] | None = None,
        budget: float | None = None,
        private: bool = False,
        https_only: bool = False,
    ) -> None:
        self.page, self.session = page, session
        self.callback, self.status_file = callback, status_file
        self.config = copy.deepcopy(config)
        self.private = private
        self.https_only = https_only
        self.desktop_only = desktop_only
        self.budget = SETUP_SECONDS if budget is None else budget
        self.transport: Transport | None = None
        self.guard: subprocess.Popen[bytes] | None = None
        self.status: dict[str, Any] | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._announce: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        self._thread.start()

    def _report(
        self,
        reason: str | None = None,
        url: str | None = None,
        *,
        readiness: dict[str, str] | None = None,
    ) -> None:
        if self.status is not None:
            return
        self.status = {
            "status": "available" if url else "unavailable",
            "url": url,
            "reason": reason,
        }
        if readiness is not None:
            self.status["readiness"] = dict(readiness)
        if not self.private:
            print(
                "fenric: remote: " + (url or "unavailable: " + (reason or "setup failed")),
                file=sys.stderr,
            )
            if url and reason:
                print("fenric: remote: warning: " + reason, file=sys.stderr)
        if self.status_file is not None and not self.private:
            try:
                Path(self.status_file).write_text(json.dumps(self.status) + "\n", encoding="utf-8")
            except (OSError, ValueError):
                pass
        if self.callback:
            try:
                self.callback(dict(self.status))
            except Exception:
                pass

    def _run(self) -> None:
        deadline = time.monotonic() + self.budget
        try:
            if self.desktop_only or os.environ.get("FENRIC_DESKTOP_ONLY") == "1":
                raise RemoteError("disabled")
            config = (
                self.config
                if self.config is not None
                else read_config(native=self.private or self.https_only)
            )
            if config is None:
                raise RemoteError("not configured")
            if not config["enabled"]:
                raise RemoteError("disabled")
            direct = config.get("transport") == "http"
            if not direct and not (self.private or self.https_only):
                raise RemoteError(
                    "legacy standalone configuration unsupported; "
                    "run fenric remote setup --host HOST"
                )
            if direct:
                # Bearer links do not establish the principal required by an
                # admitted native interaction. Keep its qualified path separate.
                if self.private or self.https_only:
                    raise RemoteError("surface not admitted")
                helper = _helper_executable(config["helper"]) if "helper" in config else None
                if "helper_socket" in config and (
                    helper is None
                    or not isinstance(config["helper_socket"], str)
                    or not Path(config["helper_socket"]).is_absolute()
                ):
                    raise ValueError
                permission = incoming_permission(
                    timeout=max(0.01, deadline - time.monotonic()),
                    **({"target": helper} if helper is not None else {}),
                )
                if permission["state"] == "blocked":
                    raise RemoteError("incoming connections blocked; run fenric remote check")
                if time.monotonic() >= deadline:
                    raise RemoteError("setup failed")
                host, login = _advertised_host(config["host"]), None
            else:
                host, login = _identity(config["tailscale"], max(0.01, deadline - time.monotonic()))
            if self.private and not self.session.surface_eligible("remote", login):
                raise RemoteError("surface not admitted")
            if self._stop.is_set() or self.session.done.is_set():
                raise RemoteError("session ended")
            if direct:
                if helper is not None:
                    from fenric.remote_helper import HelperTransport

                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RemoteError("setup failed")
                    transport = HelperTransport(
                        self.page,
                        self.session,
                        host,
                        executable=helper,
                        setup_seconds=remaining,
                        service_socket=Path(config["helper_socket"])
                        if "helper_socket" in config
                        else None,
                    )
                else:
                    transport = Transport(self.page, self.session, host, login, direct=True)
                self.transport = transport
                url = transport.origin + transport.path
                if not _ready_http(transport, max(0.01, min(0.5, deadline - time.monotonic()))):
                    raise RemoteError("setup failed")
                if self._stop.is_set() or self.session.done.is_set():
                    raise RemoteError("session ended")
                if time.monotonic() >= deadline:
                    raise RemoteError("setup failed")
                uncertain = permission["state"] not in {"allowed", "not-applicable"}
                self._report(
                    url=url,
                    reason=(
                        "incoming permission unverified; check the receiving screen "
                        "and run fenric remote check"
                        if uncertain
                        else None
                    ),
                    readiness={
                        "scope": "local-listener",
                        "incoming_permission": permission["state"],
                        "peer_reachability": "unverified",
                    },
                )
                if not self.private:
                    self._announcement(config, url)
                return
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            for port in range(config["ports"][0], config["ports"][1] + 1):
                if self._stop.is_set() or time.monotonic() >= deadline:
                    break
                transport = Transport(self.page, self.session, f"{host}:{port}", login)
                self.transport = transport
                guard = subprocess.Popen(
                    [
                        sys.executable,
                        str(Path(__file__).with_name("serve_guard.py")),
                        config["tailscale"],
                        "serve",
                        f"--https={port}",
                        "--yes",
                        f"http://127.0.0.1:{transport.server.server_port}",
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                self.guard = guard
                url = transport.origin + transport.path
                while not self._stop.is_set() and time.monotonic() < deadline:
                    if guard.poll() is not None:
                        break
                    try:
                        with opener.open(
                            url, timeout=min(0.5, max(0.01, deadline - time.monotonic()))
                        ) as response:
                            if response.status == 200 and response.headers.get(
                                "Content-Type", ""
                            ).startswith("text/html"):
                                if self._stop.is_set() or self.session.done.is_set():
                                    raise RemoteError("session ended")
                                if time.monotonic() >= deadline:
                                    raise RemoteError("setup failed")
                                self._report(url=url)
                                if not self.private:
                                    self._announcement(config, url)
                                return
                    except (OSError, ValueError):
                        pass
                    self._stop.wait(0.05)
                self._cleanup()
            if self._stop.is_set() or self.session.done.is_set():
                raise RemoteError("session ended")
            if time.monotonic() >= deadline:
                raise RemoteError("setup failed")
            raise RemoteError("ports unavailable")
        except RemoteError as exc:
            self._report(str(exc))
        except Exception:
            self._report("setup failed")
        finally:
            if self.status is None or self.status["status"] != "available":
                self._cleanup()

    def _announcement(self, config: dict[str, Any], url: str) -> None:
        if (
            self._stop.wait(config["grace"])
            or self.session.state()["touched"]
            or self.session.done.is_set()
        ):
            return
        if config["announce"]:
            try:
                self._announce = subprocess.Popen(
                    config["announce"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                self._announce.communicate(url.encode(), timeout=ANNOUNCE_SECONDS)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                if self._announce is not None and self._announce.poll() is None:
                    stop_group(self._announce)
            finally:
                if self._announce is not None:
                    stop_group(self._announce)
                self._announce = None

    def _cleanup(self) -> None:
        guard, self.guard = self.guard, None
        if guard:
            if guard.stdin:
                guard.stdin.close()
            try:
                guard.wait(timeout=9)
            except subprocess.TimeoutExpired:
                # A broken guard is a fixed failure, never a global Serve reset.
                guard.kill()
                guard.wait(timeout=1)
        transport, self.transport = self.transport, None
        if transport:
            transport.close()

    def close(self) -> None:
        if self.transport and self.status and self.status["status"] == "available":
            self._stop.wait(TERMINAL_SECONDS)
        self._stop.set()
        announce = self._announce
        if announce is not None and announce.poll() is None:
            try:
                os.killpg(announce.pid, signal.SIGINT)
            except ProcessLookupError:
                # Natural exit may win between the check and the signal.
                pass
        self._thread.join(self.budget + ANNOUNCE_SECONDS + 10)
        self._cleanup()


def setup(
    *,
    host: str | None = None,
    grace: float = 3,
    announce: str | None = None,
    helper: str | None = None,
    helper_socket: str | None = None,
) -> None:
    try:
        command = shlex.split(announce) if announce else []
        if command:
            executable = shutil.which(command[0])
            if not executable:
                raise ValueError
            command[0] = str(Path(executable).resolve())
        config = {
            "enabled": True,
            "grace": grace,
            "announce": command,
            "transport": "http",
            "host": _advertised_host(host),
        }
        if helper is not None:
            config["helper"] = str(_helper_executable(helper))
        if helper_socket is not None:
            if helper is None or not Path(helper_socket).is_absolute():
                raise ValueError
            config["helper_socket"] = helper_socket
        if not math.isfinite(grace) or not 0 <= grace <= 60:
            raise ValueError
    except (ValueError, OSError):
        raise RemoteError("configuration error") from None
    session = Session(None, lambda value: value, lambda value: "ok")
    page = Page("Fenric setup", "<!doctype html><title>Fenric setup</title>", None, 520)
    probe = Remote(page, session, config=dict(config, announce=[]), budget=PROBE_SECONDS)
    probe.start()
    # Verify the owned listener before saving. Off-host reachability is separate.
    deadline = time.monotonic() + PROBE_SECONDS + 1
    while probe.status is None and time.monotonic() < deadline:
        time.sleep(0.05)
    probe.close()
    if not probe.status or probe.status["status"] != "available":
        raise RemoteError(probe.status["reason"] if probe.status else "setup failed")
    _save(config, standalone=True)


def check() -> dict[str, Any]:
    """Inspect the configured ordinary listener owner, never a native route."""
    config = read_config()
    if config is None or not config["enabled"]:
        label = "not-configured" if config is None else "disabled"
        return {"state": label, "reason": label, "executable": None, "reachability": "unverified"}
    return incoming_permission(**({"target": Path(config["helper"])} if "helper" in config else {}))
