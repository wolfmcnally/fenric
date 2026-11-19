"""Explicit per-user signed-helper lifecycle; never signs or grants permission.

Run with Python 3.11+ from a reviewed source checkout. The installer does not
select this backend in ordinary dialog configuration or alter native hooks.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import plistlib
import re
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import sys
import time
import uuid
from pathlib import Path

LABEL = "com.wolfmcnally.fenric.helper"
EXECUTABLE = "Contents/MacOS/FenricHelper"
STARTUP_SECONDS = 4.0


class Refused(RuntimeError):
    def __init__(self, message: str, recovery: dict | None = None):
        super().__init__(message)
        self.recovery = recovery


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot(root: Path) -> dict:
    """Exact bounded regular-file inventory; symlinks and special files refuse."""
    result = {}

    def visit(entry: Path, depth: int = 0) -> None:
        if len(result) >= 4096 or depth > 64:
            raise Refused("app inventory exceeds bound")
        info = entry.lstat()
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise Refused("unsupported app member")
        name = str(entry.relative_to(root))
        record = {"mode": stat.S_IMODE(info.st_mode), "directory": stat.S_ISDIR(info.st_mode)}
        if not record["directory"]:
            if info.st_size > 128 * 1024 * 1024:
                raise Refused("app inventory exceeds bound")
            with entry.open("rb") as handle:
                record["sha256"] = hashlib.file_digest(handle, "sha256").hexdigest()
        result[name] = record
        if record["directory"]:
            with os.scandir(entry) as children:
                for child in children:
                    visit(Path(child.path), depth + 1)

    visit(root)
    return result


def private(path: Path, kind, mode: int) -> None:
    info = path.lstat()
    if not kind(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != mode:
        raise Refused("owned path verification failed")


def registration_values(text: str, subject: str) -> tuple[str, list[str], bool | None]:
    """Extract exact job/program/ordered arguments; unrelated blocks stay opaque."""
    if len(text.encode()) > 1 << 20:
        raise ValueError
    lines = text.splitlines()
    if not lines or len(lines) > 16384:
        raise ValueError

    def indentation(line):
        return line[: len(line) - len(line.lstrip(" \t"))]

    def closing(start, limit):
        prefix = indentation(lines[start])
        for index in range(start + 1, limit):
            if indentation(lines[index]) == prefix and lines[index].strip() == "}":
                return index
        raise ValueError

    def children(start, end, parent_prefix=None):
        nonempty = next((index for index in range(start, end) if lines[index].strip()), None)
        if nonempty is None:
            return
        prefix = indentation(lines[nonempty])
        if parent_prefix is not None and (
            not prefix.startswith(parent_prefix) or len(prefix) <= len(parent_prefix)
        ):
            raise ValueError
        index = start
        while index < end:
            line = lines[index]
            if not line.strip():
                index += 1
                continue
            if indentation(line) != prefix:
                raise ValueError
            value = line.strip()
            if value.endswith(" = {"):
                last = closing(index, end)
                yield value[:-4].strip().strip('"'), index + 1, last, prefix
                index = last + 1
            else:
                yield value, None, None, prefix
                index += 1

    first = next((index for index, line in enumerate(lines) if line.strip()), None)
    if first is None:
        raise ValueError
    if lines[first].strip() != subject + " = {":
        raise ValueError
    end = closing(first, len(lines))
    if any(line.strip() for line in lines[end + 1 :]):
        raise ValueError
    root = children(first + 1, end, indentation(lines[first]))
    programs, argument_blocks, states = [], [], []
    for value, start, end, prefix in root:
        if value == "program" and start is not None:
            raise ValueError
        if value.startswith("program = ") and start is None:
            programs.append(value[len("program = ") :])
        elif value == "arguments" and start is not None:
            argument_blocks.append((start, end, prefix))
        elif value.startswith("arguments = "):
            raise ValueError
        elif value.startswith("state = ") and start is None:
            states.append(value[len("state = ") :])
    if len(programs) != 1 or len(argument_blocks) != 1 or len(states) > 1:
        raise ValueError
    arguments = []
    for value, start, _, _ in children(*argument_blocks[0]):
        if start is not None:
            raise ValueError
        arguments.append(value)
    if not arguments:
        raise ValueError
    running = None
    if states == ["running"]:
        running = True
    elif states == ["not running"]:
        running = False
    return programs[0], arguments, running


def service_control(endpoint: Path, operation: str, *, timeout: float = 2) -> dict:
    """Standalone stdlib client for the three closed lifecycle operations."""
    private(endpoint.parent, stat.S_ISDIR, 0o700)
    private(endpoint, stat.S_ISSOCK, 0o600)
    nonce = secrets.token_hex(32).encode()
    tag = {"status": 31, "quiesce": 32, "resume": 33}[operation]
    body = struct.pack("!BI", tag, 0) + struct.pack("!I", 1) + b"1" + struct.pack("!I", 64) + nonce
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX) as stream:
        stream.settimeout(max(0.001, deadline - time.monotonic()))
        stream.connect(str(endpoint))
        uid, gid = ctypes.c_uint(), ctypes.c_uint()
        if (
            ctypes.CDLL(None).getpeereid(stream.fileno(), ctypes.byref(uid), ctypes.byref(gid))
            or uid.value != os.getuid()
        ):
            raise Refused("service peer refused")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Refused("service startup deadline expired")
        stream.settimeout(remaining)
        stream.sendall(struct.pack("!I", len(body)) + body)

        def exact(count):
            data = b""
            while len(data) < count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Refused("service startup deadline expired")
                stream.settimeout(remaining)
                chunk = stream.recv(count - len(data))
                if not chunk:
                    raise Refused("service unavailable or busy")
                data += chunk
            return data

        size = struct.unpack("!I", exact(4))[0]
        if not 5 <= size <= 256:
            raise Refused("invalid service response")
        raw = exact(size)
        if raw[:5] != struct.pack("!BI", 35, 0):
            raise Refused("invalid service response")
        fields, offset = [], 5
        while offset < size:
            if size - offset < 4:
                raise Refused("invalid service response")
            count = struct.unpack("!I", raw[offset : offset + 4])[0]
            offset += 4
            if count > size - offset:
                raise Refused("invalid service response")
            fields.append(raw[offset : offset + count])
            offset += count
        if (
            len(fields) != 4
            or fields[:2] != [b"1", nonce]
            or fields[2] not in (b"0", b"1")
            or not fields[3].isdigit()
            or not 0 <= int(fields[3]) <= 32
        ):
            raise Refused("invalid service response")
        return {"quiesced": fields[2] == b"1", "workers": int(fields[3])}


class Installer:
    """Fixed user scope; injected runner/control are isolated test seams only."""

    def __init__(self, home: Path, *, run=subprocess.run, control=service_control):
        self.home = home.absolute()
        self.app = self.home / "Applications/FenricHelper.app"
        self.plist = self.home / "Library/LaunchAgents" / (LABEL + ".plist")
        self.state = self.home / ".local/state/fenric-helper"
        self.receipt = self.state / "receipt.json"
        self.socket = self.state / "control"
        self.run = run
        self.control = control
        self.domain = f"gui/{os.getuid()}"
        self.service = self.domain + "/" + LABEL
        if len(os.fsencode(self.socket)) > 103:
            raise Refused("service socket path exceeds platform bound")

    def command(self, *args: str, deadline: float | None = None):
        remaining = 10 if deadline is None else deadline - time.monotonic()
        if remaining <= 0:
            raise Refused("service startup deadline expired")
        return self.run(
            list(args),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=min(10, remaining),
            check=False,
        )

    def signature(self, app: Path, team: str) -> dict:
        if not re.fullmatch(r"[A-Z0-9]{10}", team):
            raise Refused("invalid team selector")
        snapshot(app)  # Reject symlinks before invoking an external verifier.
        info_path = app / "Contents/Info.plist"
        if info_path.stat().st_size > 65536:
            raise Refused("bundle metadata exceeds bound")
        metadata = plistlib.loads(info_path.read_bytes())
        if (
            metadata.get("CFBundleIdentifier") != LABEL
            or metadata.get("CFBundleExecutable") != "FenricHelper"
        ):
            raise Refused("unexpected helper bundle")
        if not os.access(app / EXECUTABLE, os.X_OK):
            raise Refused("helper is not executable")
        verified = self.command("/usr/bin/codesign", "--verify", "--strict", str(app))
        displayed = self.command("/usr/bin/codesign", "-d", "--verbose=4", "-r-", str(app))
        if verified.returncode or displayed.returncode:
            raise Refused("signature verification failed")
        fields = {}
        for line in (displayed.stdout + "\n" + displayed.stderr).splitlines():
            if line.startswith("Identifier=") or line.startswith("TeamIdentifier="):
                key, value = line.split("=", 1)
                if key in fields:
                    raise Refused("ambiguous signature metadata")
                fields[key] = value
            elif line.startswith("designated => "):
                if "requirement" in fields:
                    raise Refused("ambiguous signature requirement")
                fields["requirement"] = line[len("designated => ") :]
        if (
            fields.get("Identifier") != LABEL
            or fields.get("TeamIdentifier") != team
            or not fields.get("requirement")
        ):
            raise Refused("signature identity mismatch")
        return fields

    def plist_bytes(self) -> bytes:
        return plistlib.dumps(
            {
                "Label": LABEL,
                "ProgramArguments": self.arguments(),
                "RunAtLoad": True,
                "KeepAlive": {"Crashed": True},
                "ProcessType": "Background",
            },
            sort_keys=True,
        )

    def arguments(self) -> list[str]:
        return [str(self.app / EXECUTABLE), "--launchd", str(self.socket)]

    def registered(self, *, deadline: float | None = None) -> dict:
        result = self.command("/bin/launchctl", "print", self.service, deadline=deadline)
        if result.returncode:
            if "Could not find service" in result.stderr:
                return {"present": False}
            return {"present": None, "error": "registration-query-failed"}
        # launchctl print is diagnostic text. Unknown shapes are errors, never
        # proof of absence or of our registered program/socket.
        try:
            program, arguments, running = registration_values(result.stdout, self.service)
        except ValueError:
            return {"present": None, "error": "registration-shape-unrecognized"}
        return {
            "present": True,
            "matching": program == str(self.app / EXECUTABLE) and arguments == self.arguments(),
            "running": running,
        }

    def read_receipt(self) -> dict:
        private(self.state, stat.S_ISDIR, 0o700)
        private(self.receipt, stat.S_ISREG, 0o600)
        if self.receipt.stat().st_size > 2 * 1024 * 1024:
            raise Refused("receipt exceeds bound")
        value = json.loads(self.receipt.read_bytes())
        if value.get("version") != 1 or value.get("paths") != self.paths():
            raise Refused("receipt scope mismatch")
        return value

    def paths(self) -> dict:
        return {"app": str(self.app), "plist": str(self.plist), "state": str(self.state)}

    def write_receipt(self, value: dict) -> None:
        temporary = self.state / (".receipt-" + uuid.uuid4().hex)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w") as output:
                json.dump(value, output, sort_keys=True)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.receipt)
        finally:
            temporary.unlink(missing_ok=True)

    def verify_disk(self, receipt: dict) -> None:
        if receipt.get("backup"):
            raise Refused("interrupted removal requires recovery")
        if snapshot(self.app) != receipt["app"]:
            raise Refused("installed app changed")
        for entry in [self.app, *self.app.rglob("*")]:
            if entry.lstat().st_uid != os.getuid():
                raise Refused("installed app owner changed")
        private(self.plist, stat.S_ISREG, 0o600)
        if (
            digest(self.plist.read_bytes()) != receipt["plist"]
            or self.plist.read_bytes() != self.plist_bytes()
        ):
            raise Refused("installed agent changed")
        if self.signature(self.app, receipt["team"]) != receipt["signature"]:
            raise Refused("installed signature changed")
        allowed = {"receipt.json", "control", "broker.lock"}
        if any(entry.name not in allowed for entry in self.state.iterdir()):
            raise Refused("unrecognized state contents")
        if os.path.lexists(self.socket):
            private(self.socket, stat.S_ISSOCK, 0o600)
        lock = self.state / "broker.lock"
        if os.path.lexists(lock):
            private(lock, stat.S_ISREG, 0o600)
            if lock.stat().st_nlink != 1:
                raise Refused("unsupported lock identity")

    def status(self) -> dict:
        registered = self.registered()
        present = [
            name
            for name, path in (("app", self.app), ("plist", self.plist), ("state", self.state))
            if os.path.lexists(path)
        ]
        result = {
            "state": "absent" if not present and registered["present"] is False else "partial",
            "present": present,
            "registration": registered,
            "responsive": False,
        }
        if not present:
            return result
        try:
            receipt = self.read_receipt()
            result["phase"] = receipt["phase"]
            if receipt.get("backup"):
                result["recovery"] = receipt["backup"]
                return result
            self.verify_disk(receipt)
            result["disk_matching"] = True
            if registered.get("matching"):
                result.update(
                    self.control(self.socket, "status"),
                    responsive=True,
                    state="installed" if receipt["phase"] == "installed" else "partial",
                )
        except Exception:
            result["reason"] = "ownership-or-service-unproved"
        return result

    def install(self, source: Path, team: str) -> dict:
        if source.is_symlink():
            raise Refused("source app symlink refused")
        source = source.resolve(strict=True)
        signature = self.signature(source, team)
        desired = snapshot(source)
        existing = os.path.lexists(self.state)
        if existing:
            receipt = self.read_receipt()
            if receipt.get("app") != desired or receipt.get("signature") != signature:
                raise Refused("different bytes require idle uninstall before installation")
            self.verify_disk(receipt)
        else:
            registration = self.registered()
            if registration["present"] is not False or any(
                os.path.lexists(p) for p in (self.app, self.plist)
            ):
                raise Refused("existing installation or registration is not owned")
            for parent in (self.app.parent, self.plist.parent, self.state.parent):
                for ancestor in (parent, *parent.parents):
                    if ancestor.is_symlink():
                        raise Refused("installation ancestor symlink refused")
                parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                if parent.is_symlink() or not parent.is_dir():
                    raise Refused("unsupported installation parent")
            self.state.mkdir(mode=0o700)
            receipt = {
                "version": 1,
                "paths": self.paths(),
                "team": team,
                "signature": signature,
                "app": desired,
                "plist": digest(self.plist_bytes()),
                "phase": "preparing",
            }
            self.write_receipt(receipt)
            shutil.copytree(source, self.app, copy_function=shutil.copy2)
            descriptor = os.open(self.plist, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as output:
                output.write(self.plist_bytes())
            self.verify_disk(receipt)
            receipt["phase"] = "files-ready"
            self.write_receipt(receipt)
        deadline = time.monotonic() + STARTUP_SECONDS
        registered = self.registered(deadline=deadline)
        if registered["present"] is False:
            bootstrapped = self.command(
                "/bin/launchctl", "bootstrap", self.domain, str(self.plist), deadline=deadline
            )
            if bootstrapped.returncode:
                raise Refused("bootstrap failed; owned files retained for status/retry")
            registered = self.registered(deadline=deadline)
        elif existing and registered.get("matching") and registered.get("running") is False:
            # One explicit non-force start of a proved owned stopped job. No -k,
            # kill, automatic retry, or fresh startup allowance is introduced.
            started = self.command("/bin/launchctl", "kickstart", self.service, deadline=deadline)
            if started.returncode:
                raise Refused("owned service start failed; inspect status before retry")
        if not registered.get("matching"):
            raise Refused("agent registration unavailable or mismatched; owned files retained")
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Refused("service startup deadline expired; inspect owned partial state")
            try:
                ready = self.control(self.socket, "status", timeout=remaining)
                break
            except (OSError, ValueError, Refused):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Refused(
                        "service startup deadline expired; inspect owned partial state"
                    ) from None
                time.sleep(min(0.05, remaining))
        registered = self.registered(deadline=deadline)
        if not registered.get("matching") or time.monotonic() >= deadline:
            raise Refused("service readiness or startup deadline unproved")
        receipt["phase"] = "installed"
        self.write_receipt(receipt)
        if time.monotonic() >= deadline:
            raise Refused("service startup deadline expired")
        return {
            "state": "installed",
            "present": ["app", "plist", "state"],
            "phase": "installed",
            "disk_matching": True,
            "registration": registered,
            "responsive": True,
            **ready,
        }

    def resume(self) -> dict:
        receipt = self.read_receipt()
        self.verify_disk(receipt)
        if not self.registered().get("matching"):
            raise Refused("registered ownership unproved")
        return self.control(self.socket, "resume")

    def uninstall(self) -> dict:
        receipt = self.read_receipt()
        self.verify_disk(receipt)
        if not self.registered().get("matching"):
            raise Refused("registered ownership unproved")
        idle = self.control(self.socket, "quiesce")
        if idle != {"quiesced": True, "workers": 0}:
            raise Refused("service is not proved idle")
        bootout_attempted = False
        try:
            self.verify_disk(receipt)
            if not self.registered().get("matching"):
                raise Refused("registered ownership changed")
            bootout_attempted = True
            result = self.command("/bin/launchctl", "bootout", self.service)
            removed = self.registered()
            if result.returncode or removed["present"] is not False:
                raise Refused("bootout failed or unproved; files retained; resume required")
        except Exception as error:
            resumed = False
            try:
                if bootout_attempted or self.registered().get("matching"):
                    resumed = self.control(self.socket, "resume")["quiesced"] is False
            except Exception:
                pass
            raise Refused(
                "removal refused; owned files retained",
                {"paths": self.paths(), "resume_proved": resumed},
            ) from error
        backup = self.state.parent / ("fenric-helper-backup-" + uuid.uuid4().hex)
        backup.mkdir(mode=0o700)
        receipt["backup"] = {name: str(backup / name) for name in ("app", "plist", "state")}
        receipt["phase"] = "removing"
        self.write_receipt(receipt)  # Durable exact recovery destinations before any move.
        try:
            for name, original in (("app", self.app), ("plist", self.plist), ("state", self.state)):
                os.rename(original, backup / name)
        except OSError:
            raise Refused(
                "partial removal; do not retry blindly",
                {
                    "backup": receipt["backup"],
                    "original": self.paths(),
                    "original_present": {
                        name: os.path.lexists(path) for name, path in self.paths().items()
                    },
                    "backup_present": {
                        name: os.path.lexists(path) for name, path in receipt["backup"].items()
                    },
                },
            ) from None
        return {"state": "removed", "backup": str(backup)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("install", "status", "uninstall", "resume"))
    parser.add_argument("--app", type=Path)
    parser.add_argument("--team")
    args = parser.parse_args()
    try:
        if sys.platform != "darwin" or os.getuid() == 0:
            raise Refused("requires a logged-in non-root macOS account")
        installer = Installer(Path.home())
        if args.operation == "install":
            if args.app is None or args.team is None:
                parser.error("install requires --app and --team")
            result = installer.install(args.app, args.team)
        else:
            if args.app is not None or args.team is not None:
                parser.error("source selectors apply only to install")
            result = getattr(installer, args.operation)()
        print(json.dumps(result, sort_keys=True))
        return (
            0
            if result.get("state") in {"installed", "absent", "removed"}
            or args.operation == "resume"
            else 4
        )
    except Exception as error:
        # Fixed messages only; unexpected library/OS diagnostics can contain paths.
        print(
            json.dumps(
                {
                    "state": "error",
                    "reason": str(error)
                    if isinstance(error, Refused)
                    else "operation failed; owned partial state may remain",
                    "recovery": getattr(error, "recovery", None),
                }
            )
        )
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
