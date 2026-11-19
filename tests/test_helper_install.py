"""Signed-helper lifecycle through disposable files and closed command doubles."""

import importlib.util
import json
import os
import plistlib
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE = Path(__file__).resolve().parents[1] / "native/remote-helper/install.py"
spec = importlib.util.spec_from_file_location("helper_installer", MODULE)
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
TEAM = "ABCDEFGHIJ"


class System:
    def __init__(self):
        self.calls = []
        self.registered = False
        self.mismatch = False
        self.query_error = False
        self.bootstrap_fail = False
        self.bootout_fail = False
        self.bootout_unknown = False
        self.signature_fail = False
        self.quiesced = False
        self.workers = 0
        self.responsive = True

    def run(self, args, **options):
        self.calls.append(args)
        assert options["timeout"] == 10 and options["stdin"] is not None
        result = SimpleNamespace(returncode=0, stdout="", stderr="")
        if args[0] == "/usr/bin/codesign":
            assert args[1] in ("--verify", "-d")
            if self.signature_fail:
                result.returncode = 1
            elif args[1] == "-d":
                result.stderr = (
                    f"Identifier={installer.LABEL}\nTeamIdentifier={TEAM}\n"
                    f'designated => identifier "{installer.LABEL}" and anchor apple generic\n'
                )
            return result
        assert args[0] == "/bin/launchctl" and args[1] in ("print", "bootstrap", "bootout")
        assert args[2].startswith("gui/") and "system" not in args
        if args[1] == "print":
            if self.query_error:
                result.returncode, result.stderr = 5, "synthetic query failure"
            elif not self.registered:
                result.returncode, result.stderr = 113, "Could not find service"
            else:
                program = "/foreign/program" if self.mismatch else self.program
                result.stdout = (
                    f'{args[2]} = {{\n program = {program}\n sockets = {{\n  "Control" = {{\n'
                    f"   type = stream\n   path = {self.socket}\n   mode = 600\n"
                    "   owner uid = 501\n   group id = 20\n   sockets = {\n"
                    "    29 (no bytes to read)\n   }\n   active = 0\n   passive = 1\n  }\n }\n}"
                )
        elif args[1] == "bootstrap":
            if self.bootstrap_fail:
                result.returncode = 5
            else:
                self.registered = True
                definition = plistlib.loads(Path(args[3]).read_bytes())
                self.program = definition["ProgramArguments"][0]
                self.socket = definition["Sockets"]["Control"]["SockPathName"]
                assert not any(
                    key in definition for key in ("KeepAlive", "RunAtLoad", "AbandonProcessGroup")
                )
                assert definition["Sockets"]["Control"]["SockPathMode"] == 0o600
        elif self.bootout_fail:
            result.returncode = 5
        elif self.bootout_unknown:
            self.query_error = True
        else:
            self.registered = False
        return result

    def control(self, endpoint, operation):
        assert operation in ("status", "quiesce", "resume")
        if not self.responsive:
            raise OSError("unavailable is not idle")
        if operation == "quiesce":
            if self.workers:
                raise OSError("busy")
            self.quiesced = True
        elif operation == "resume":
            self.quiesced = False
        return {"quiesced": self.quiesced, "workers": self.workers}


@pytest.fixture
def setup():
    with tempfile.TemporaryDirectory(prefix="fenric-install-", dir="/tmp") as directory:
        root = Path(directory).resolve()
        home = root / "home"
        home.mkdir()
        source = root / "Signed.app"
        executable = source / installer.EXECUTABLE
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b"synthetic signed helper bytes")
        executable.chmod(0o755)
        (source / "Contents/Info.plist").write_bytes(
            plistlib.dumps(
                {
                    "CFBundleIdentifier": installer.LABEL,
                    "CFBundleExecutable": "FenricHelper",
                }
            )
        )
        system = System()
        owner = installer.Installer(home, run=system.run, control=system.control)
        yield owner, source, system


def test_install_idempotence_status_owned_removal_and_backup(setup):
    owner, source, system = setup
    assert owner.status()["state"] == "absent"
    assert owner.install(source, TEAM)["state"] == "installed"
    before = owner.receipt.read_bytes()
    assert owner.install(source, TEAM)["state"] == "installed"
    assert owner.receipt.read_bytes() == before
    assert sum(call[1] == "bootstrap" for call in system.calls) == 1
    assert owner.plist.stat().st_mode & 0o777 == 0o600
    assert owner.state.stat().st_mode & 0o777 == 0o700
    result = owner.uninstall()
    backup = Path(result["backup"])
    assert result["state"] == "removed" and owner.status()["state"] == "absent"
    assert (backup / "app" / installer.EXECUTABLE).read_bytes() == (
        source / installer.EXECUTABLE
    ).read_bytes()
    receipt = json.loads((backup / "state/receipt.json").read_bytes())
    assert receipt["backup"]["state"] == str(backup / "state")
    assert (backup / "plist").exists() and not owner.app.exists()


@pytest.mark.parametrize("conflict", ["app", "plist", "state", "registered", "parent-symlink"])
def test_unknown_existing_paths_or_registration_never_adopted(setup, conflict):
    owner, source, system = setup
    if conflict == "registered":
        system.registered, system.program, system.socket = True, "/unknown", "/unknown"
    elif conflict == "parent-symlink":
        foreign = owner.home / "foreign"
        foreign.mkdir()
        owner.app.parent.symlink_to(foreign)
    else:
        target = getattr(owner, conflict)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.mkdir() if conflict in ("app", "state") else target.write_text("unowned")
    with pytest.raises((installer.Refused, OSError)):
        owner.install(source, TEAM)
    assert not any(call[1] == "bootstrap" for call in system.calls)


def test_signature_failure_and_different_bytes_are_refused(setup):
    owner, source, system = setup
    system.signature_fail = True
    with pytest.raises(installer.Refused):
        owner.install(source, TEAM)
    assert not owner.state.exists()
    system.signature_fail = False
    owner.install(source, TEAM)
    original = (owner.app / installer.EXECUTABLE).read_bytes()
    (source / installer.EXECUTABLE).write_bytes(b"different signed release")
    with pytest.raises(installer.Refused, match="idle uninstall"):
        owner.install(source, TEAM)
    assert (owner.app / installer.EXECUTABLE).read_bytes() == original


def test_bootstrap_partial_is_honest_and_identical_retry_recovers(setup):
    owner, source, system = setup
    system.bootstrap_fail = True
    with pytest.raises(installer.Refused, match="bootstrap failed"):
        owner.install(source, TEAM)
    assert owner.read_receipt()["phase"] == "files-ready"
    assert owner.status()["state"] == "partial"
    system.bootstrap_fail = False
    assert owner.install(source, TEAM)["state"] == "installed"


@pytest.mark.parametrize(
    "failure", ["busy", "unresponsive", "foreign-job", "failed-bootout", "uncertain-bootout"]
)
def test_uninstall_refuses_without_proved_idle_and_removal(setup, failure):
    owner, source, system = setup
    owner.install(source, TEAM)
    if failure == "busy":
        system.workers = 1
    elif failure == "unresponsive":
        system.responsive = False
    elif failure == "foreign-job":
        system.mismatch = True
    elif failure == "failed-bootout":
        system.bootout_fail = True
    else:
        system.bootout_unknown = True
    with pytest.raises((installer.Refused, OSError)):
        owner.uninstall()
    assert owner.app.exists() and owner.plist.exists() and owner.receipt.exists()
    assert "backup" not in owner.read_receipt()
    if "bootout" in failure:
        assert not system.quiesced  # Failed/uncertain removal resumes the retained broker.
    assert not any(owner.state.parent.glob("fenric-helper-backup-*"))


def test_interrupted_backup_records_exact_partial_recovery(setup, monkeypatch):
    owner, source, system = setup
    owner.install(source, TEAM)
    original = os.rename

    def fail_second(source, destination):
        if source == owner.plist:
            raise OSError("synthetic interrupted move")
        return original(source, destination)

    monkeypatch.setattr(installer.os, "rename", fail_second)
    with pytest.raises(installer.Refused) as refused:
        owner.uninstall()
    recovery = refused.value.recovery
    assert recovery["backup_present"] == {"app": True, "plist": False, "state": False}
    assert recovery["original_present"] == {"app": False, "plist": True, "state": True}
    assert owner.status()["recovery"] == owner.read_receipt()["backup"]


def test_copy_failure_and_symlink_members_never_become_success(setup, monkeypatch):
    owner, source, system = setup
    (source / "link").symlink_to(source / installer.EXECUTABLE)
    with pytest.raises(installer.Refused):
        owner.install(source, TEAM)
    assert not owner.state.exists()
    (source / "link").unlink()
    monkeypatch.setattr(
        installer.shutil, "copytree", lambda *a, **k: (_ for _ in ()).throw(OSError())
    )
    with pytest.raises(OSError):
        owner.install(source, TEAM)
    assert owner.read_receipt()["phase"] == "preparing"
    assert owner.status()["state"] == "partial"


def test_query_error_never_becomes_absence_or_idle(setup):
    owner, source, system = setup
    system.query_error = True
    assert owner.status()["state"] == "partial"
    with pytest.raises(installer.Refused):
        owner.install(source, TEAM)


def test_directory_members_count_toward_incremental_inventory_bound(setup):
    owner, source, system = setup
    for index in range(4096):
        (source / f"empty-{index}").mkdir()
    with pytest.raises(installer.Refused, match="inventory exceeds bound"):
        installer.snapshot(source)
    assert not owner.state.exists() and system.calls == []


def test_nested_launchctl_socket_diagnostics_and_opaque_environment(setup):
    owner, _, system = setup
    system.registered = True
    system.program, system.socket = str(owner.app / installer.EXECUTABLE), str(owner.socket)
    observed = system.run(["/bin/launchctl", "print", owner.service], timeout=10, stdin=-3).stdout
    assert "29 (no bytes to read)" in observed
    # These are synthetic strings, never an actual process environment. Nested
    # keys cannot become registration evidence or duplicate direct job fields.
    opaque = (
        " inherited environment = {\n  program = /foreign/program\n"
        '  sockets = {\n   "Control" = {\n    path = /foreign/socket\n   }\n  }\n }\n'
    )
    text = observed.replace(" sockets = {", opaque + " sockets = {", 1)
    owner.run = lambda *a, **k: SimpleNamespace(returncode=0, stdout=text, stderr="")
    assert owner.registered() == {"present": True, "matching": True}
    text = text.replace(" program = " + system.program + "\n", "", 1)
    assert owner.registered()["present"] is None


@pytest.mark.parametrize(
    "mutation",
    [
        "duplicate-program",
        "duplicate-program-block",
        "duplicate-path",
        "duplicate-control",
        "duplicate-sockets",
        "foreign-header",
        "unbalanced",
        "missing-path",
        "oversized",
    ],
)
def test_registration_parser_refuses_ambiguous_or_unknown_shapes(setup, mutation):
    owner, _, system = setup
    system.registered = True
    system.program, system.socket = str(owner.app / installer.EXECUTABLE), str(owner.socket)
    text = system.run(["/bin/launchctl", "print", owner.service], timeout=10, stdin=-3).stdout
    if mutation == "duplicate-program":
        text = text.replace(" program = ", f" program = {system.program}\n program = ", 1)
    elif mutation == "duplicate-program-block":
        text = text.replace(" program = ", " program = {\n }\n program = ", 1)
    elif mutation == "duplicate-path":
        text = text.replace("   path = ", f"   path = {system.socket}\n   path = ", 1)
    elif mutation == "duplicate-control":
        text = text.replace('  "Control" = {', '  "Control" = {\n  }\n  "Control" = {', 1)
    elif mutation == "duplicate-sockets":
        text = text.replace(" sockets = {", " sockets = {\n }\n sockets = {", 1)
    elif mutation == "foreign-header":
        text = text.replace(owner.service, "gui/999/unowned", 1)
    elif mutation == "unbalanced":
        text = text.replace("   }\n", "", 1)
    elif mutation == "missing-path":
        text = text.replace(f"   path = {system.socket}\n", "", 1)
    else:
        text += "x" * (1 << 20)
    owner.run = lambda *a, **k: SimpleNamespace(returncode=0, stdout=text, stderr="")
    assert owner.registered() == {"present": None, "error": "registration-shape-unrecognized"}


@pytest.mark.parametrize("field", ["program", "socket"])
def test_nested_registration_reports_foreign_binding_without_matching(setup, field):
    owner, _, system = setup
    system.registered = True
    system.program, system.socket = str(owner.app / installer.EXECUTABLE), str(owner.socket)
    setattr(system, field, "/foreign/target")
    assert owner.registered() == {"present": True, "matching": False}
