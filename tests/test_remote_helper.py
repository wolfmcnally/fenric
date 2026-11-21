"""Real native owner proofs; every executed artifact hardcodes loopback binding."""

from __future__ import annotations

import ctypes
import http.client
import json
import os
import plistlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

import pytest

from fenric import backend, remote
from fenric.chrome import build_page
from fenric.cli import main
from fenric.engine import run
from fenric.html_bundle import HtmlBundle, Resource, byte_range, document_policy
from fenric.remote_helper import HelperTransport, _receive, _send, service_control
from fenric.session import Session
from fenric.spec import validate_spec

from .test_remote import WaitingBackend, wait_for

PROJECT = Path(__file__).resolve().parents[1]
SWIFTC = Path(
    "/Applications/Xcode.app/Contents/Developer/Toolchains/XcodeDefault.xctoolchain/usr/bin/swiftc"
)
SDK = Path(
    "/Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk"
)


@pytest.fixture(scope="module")
def executable(tmp_path_factory):
    if sys.platform != "darwin" or not SWIFTC.exists() or not SDK.exists():
        pytest.skip("native Darwin helper compilation requires the existing Xcode toolchain")
    folder = tmp_path_factory.mktemp("native-helper")
    for name, flags in (("production-compile-only", []), ("loopback", ["--test-loopback"])):
        subprocess.run(
            [
                sys.executable,
                PROJECT / "native/remote-helper/build.py",
                "--swiftc",
                SWIFTC,
                "--sdk",
                SDK,
                "--target",
                "arm64-apple-macosx15.0",
                "--output",
                folder / name,
                *flags,
            ],
            check=True,
            capture_output=True,
        )
    return folder / "loopback"


@pytest.fixture
def page():
    return build_page(validate_spec({"verb": "confirm", "message": "Proceed?"}))


@pytest.fixture
def launch(executable, page):
    transports = []

    def start(selected=page, *, finish=lambda value: "ok", validate=lambda value: value):
        session = Session(3600, validate, finish)
        transport = HelperTransport(selected, session, "127.0.0.1", executable=executable)
        assert transport.bound_address == "127.0.0.1"  # Native getsockname, never monkeypatched.
        transports.append(transport)
        return transport

    yield start
    for transport in transports:
        transport.close()
        assert transport._process.poll() is not None
        assert not Path(transport._directory).exists()


def exchange(transport, target=None, *, method="GET", raw=None, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", transport.port, timeout=3)
    supplied = {"Host": transport.authority}
    if method == "POST":
        supplied.update(
            {
                "Origin": transport.origin,
                "Content-Type": "application/json",
                "Fenric-Request": str(uuid.uuid4()),
            }
        )
    supplied.update(headers or {})
    try:
        connection.request(method, target or transport.path, body=raw, headers=supplied)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def test_native_pid_exclusively_owns_listener_and_parallel_lifetimes(launch, page):
    first, second = launch(), launch()
    assert first.port != second.port
    lsof = shutil.which("lsof")
    assert lsof, "OS socket ownership witness is required"
    result = subprocess.run(
        [lsof, "-nP", "-iTCP:" + str(first.port), "-sTCP:LISTEN", "-Fp"],
        capture_output=True,
        text=True,
        check=True,
    )
    owners = {int(line[1:]) for line in result.stdout.splitlines() if line.startswith("p")}
    assert owners == {first._process.pid}
    assert os.getpid() not in owners
    assert exchange(first)[2] == page.html.encode()
    first.close()
    first.close()
    with pytest.raises(OSError):
        exchange(first)
    assert exchange(second)[0] == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "untrusted.example"},
        {"X-Forwarded-Host": "127.0.0.1"},
        {"X-Forwarded-Proto": "http"},
        {"Tailscale-User-Login": "untrusted"},
        {"Tailscale-Funnel-Request": "1"},
        {"Transfer-Encoding": "chunked"},
        {"Fenric-Request": str(uuid.uuid1())},
        {"Fenric-Request": str(uuid.uuid4()).upper()},
    ],
)
def test_capability_and_sensitive_headers(launch, headers):
    transport = launch()
    assert exchange(transport, headers=headers)[0] == 403
    assert exchange(transport, "/unknown")[0] == 403
    assert not transport.session.done.is_set()


def test_duplicates_origin_body_and_strict_raw_json(launch):
    transport = launch()
    marker = str(uuid.uuid4())
    for name, value in (
        ("Host", transport.authority),
        ("Fenric-Request", marker),
        ("Content-Length", "2"),
        ("Origin", transport.origin),
        ("Content-Type", "application/json"),
    ):
        connection = http.client.HTTPConnection("127.0.0.1", transport.port, timeout=3)
        connection.putrequest("POST", transport.path + "/action", skip_host=True)
        for key, item in {
            "Host": transport.authority,
            "Fenric-Request": marker,
            "Origin": transport.origin,
            "Content-Type": "application/json",
            "Content-Length": "2",
        }.items():
            connection.putheader(key, item)
        connection.putheader(name, value)
        connection.endheaders(b"{}")
        assert connection.getresponse().status == 403
        connection.close()
    for raw in (
        b'{"kind":"touch","kind":"cancel"}',
        b'{"kind":"submit","payload":NaN}',
        b'{"kind":"touch","extra":1}',
        b"[]",
        b'{"kind":"unknown"}',
        b"\xff",
    ):
        assert exchange(transport, transport.path + "/action", method="POST", raw=raw)[0] == 403
    assert (
        exchange(
            transport,
            transport.path + "/action",
            method="POST",
            raw=b"{}",
            headers={"Origin": "http://wrong.example"},
        )[0]
        == 403
    )
    assert not transport.session.done.is_set()


def test_one_sink_replay_and_no_answer_response(launch):
    calls = []
    transport = launch(finish=lambda value: calls.append(value) or "ok")
    marker = str(uuid.uuid4())
    action = transport.path + "/action"
    for _ in range(2):
        code, headers, body = exchange(
            transport,
            action,
            method="POST",
            raw=b'{"kind":"submit","payload":"private-sentinel"}',
            headers={"Fenric-Request": marker},
        )
        assert code == 200 and json.loads(body)["status"] == "ok"
        assert b"private-sentinel" not in body
        assert headers["Cache-Control"] == "no-store"
    assert calls == ["private-sentinel"]
    assert json.loads(exchange(transport, transport.path + "/state")[2])["settled_elsewhere"]


def test_slow_sink_keeps_state_revocation_and_close_responsive(launch, page):
    entered, release = threading.Event(), threading.Event()

    def finish(value):
        entered.set()
        assert release.wait(3)
        return "ok"

    def validate(value):
        from fenric.result import ResultError

        if type(value) is not bool:
            raise ResultError("answer", "must be boolean")
        return value

    transport = launch(finish=finish, validate=validate)
    errors = []
    winner = str(uuid.uuid4())

    def submit():
        try:
            exchange(
                transport,
                transport.path + "/action",
                method="POST",
                raw=b'{"kind":"submit","payload":true}',
                headers={"Fenric-Request": winner},
            )
        except OSError as exc:
            errors.append(type(exc))

    thread = threading.Thread(target=submit)
    thread.start()
    try:
        assert entered.wait(1)
        started = time.monotonic()
        assert exchange(transport, transport.path + "/state")[0] == 200
        for marker in (winner, str(uuid.uuid4()), str(uuid.uuid4())):
            code, _, body = exchange(
                transport,
                transport.path + "/action",
                method="POST",
                raw=b'{"kind":"submit","payload":false}',
                headers={"Fenric-Request": marker},
            )
            assert code == 200
            assert json.loads(body)["settled_elsewhere"] is (marker != winner)
        assert (
            exchange(
                transport,
                transport.path + "/action",
                method="POST",
                raw=b'{"kind":"submit","payload":false}',
            )[0]
            == 200
        )
        assert (
            exchange(
                transport,
                transport.path + "/action",
                method="POST",
                raw=b'{"kind":"submit","payload":"invalid"}',
            )[0]
            == 403
        )
        transport.session._authority_deadline = time.monotonic() - 1
        assert transport._closed.wait(1)
        assert time.monotonic() - started < 1
    finally:
        release.set()
        thread.join(3)
    assert not thread.is_alive()


@pytest.mark.parametrize("kind", ["audio/wav", "video/mp4", "video/webm"])
def test_selected_resource_ranges_policy_and_snapshot(launch, page, kind):
    name = {"audio/wav": "tone.wav", "video/mp4": "film.mp4", "video/webm": "film.webm"}[kind]
    data = b"0123456789" * 10
    resources = {
        "index.html": Resource(b"<script>dynamic()</script>", "text/html; charset=utf-8"),
        name: Resource(data, kind),
    }
    bundle = HtmlBundle("index.html", resources)
    transport = launch(replace(page, bundle=bundle, file_token="selected-file-capability"))
    resources[name] = Resource(b"changed", kind)
    target = transport.files_path + name
    for value in (
        "bytes=1-3",
        "bytes=-4",
        "bytes=97-",
        "bytes=98-999",
        "bytes=0-0",
        "bytes=-0000000000000000000000000000000000000000000000000000000000000000004",
    ):
        start, end = byte_range(value, len(data))
        code, headers, body = exchange(transport, target, headers={"Range": value})
        assert code == 206 and body == data[start : end + 1]
        assert headers["Content-Range"] == f"bytes {start}-{end}/{len(data)}"
        assert headers["Content-Security-Policy"] == document_policy(
            transport.origin + transport.files_path,
            replace(
                bundle,
                resources={
                    "index.html": Resource(b"", "text/html; charset=utf-8"),
                    name: Resource(data, kind),
                },
            ),
        )
    for value in ("bytes=-0", "bytes=100-", "bytes=3-1", "bytes=nonsense"):
        code, headers, body = exchange(transport, target, headers={"Range": value})
        assert code == 416 and not body and headers["Content-Range"] == "bytes */100"
    for headers in (
        {"Range": "items=1-3"},
        {"Range": "bytes=1-3,7-9"},
        {"Range": "bytes=1-3", "If-Range": "unmatched"},
    ):
        assert exchange(transport, target, headers=headers)[2] == data
    code, headers, body = exchange(transport, target, method="HEAD", headers={"Range": "bytes=1-3"})
    assert code == 200 and not body and headers["Content-Length"] == "100"
    assert exchange(transport, transport.files_path + "%2e%2e/" + name)[0] == 403
    assert exchange(transport, "/wrong/files/" + name)[0] == 403
    transport.session.settle(backend.Outcome(backend.CANCELLED))
    assert exchange(transport, target)[0] == 403


def test_full_dynamic_outer_html_unchanged_and_no_added_policy(launch, page):
    # Generated chart documents deliberately have real browser networking and no CSP.
    html = (
        '<html><script>fetch("https://example.invalid/data")</script>'
        '<iframe sandbox="allow-scripts" '
    )
    html += (
        'srcdoc="&lt;script&gt;dynamicChart()&lt;/script&gt;"></iframe>' + "x" * 200000 + "</html>"
    )
    transport = launch(replace(page, html=html))
    code, headers, body = exchange(transport)
    assert code == 200 and body == html.encode()
    assert "Content-Security-Policy" not in headers


def test_selected_names_use_exact_utf8_not_unicode_equivalence(launch, page):
    composed, decomposed = "caf\u00e9.html", "cafe\u0301.html"
    first, second = b"selected composed bytes", b"selected decomposed bytes"
    kind = "text/html; charset=utf-8"
    # Synthetic snapshots avoid filesystem normalization changing the fixture.
    single = HtmlBundle(composed, {composed: Resource(first, kind)})
    transport = launch(replace(page, bundle=single, file_token="single-file-capability"))
    assert exchange(transport, transport.files_path + quote(composed))[2] == first
    assert exchange(transport, transport.files_path + quote(decomposed))[0] == 403
    both = HtmlBundle(
        composed,
        {
            composed: Resource(first, kind),
            decomposed: Resource(second, kind),
        },
    )
    transport = launch(replace(page, bundle=both, file_token="both-file-capability"))
    assert exchange(transport, transport.files_path + quote(composed))[2] == first
    assert exchange(transport, transport.files_path + quote(decomposed))[2] == second


def test_eof_helper_death_and_bounded_initialization_failure(launch, page, executable, tmp_path):
    transport = launch()
    transport._channel.shutdown(socket.SHUT_RDWR)
    transport._process.wait(timeout=1)
    transport.close()
    transport = launch()
    transport._process.terminate()
    transport._process.wait(timeout=1)
    deadline = time.monotonic() + 1
    while not transport._closed.wait(0.01) and time.monotonic() < deadline:
        pass
    assert transport._closed.is_set()
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="native helper unavailable"):
        HelperTransport(
            page,
            Session(3600, lambda x: x, lambda x: "ok"),
            "127.0.0.1",
            executable=Path("/usr/bin/false"),
            setup_seconds=0.1,
        )
    assert time.monotonic() - started < 1


def test_control_frame_corruption_closes_only_own_helper(launch):
    first, second = launch(), launch()
    _send(first._channel, 99, 0)
    first._process.wait(timeout=1)
    first.close()
    assert exchange(second)[0] == 200


def test_actual_owner_process_exit_revokes_native_listener(executable, tmp_path):
    child_source = tmp_path / "owner.py"
    child_source.write_text(
        "import json,os,sys\nfrom pathlib import Path\n"
        "from fenric.chrome import build_page\nfrom fenric.spec import validate_spec\n"
        "from fenric.session import Session\nfrom fenric.remote_helper import HelperTransport\n"
        "page=build_page(validate_spec({'verb':'confirm','message':'Synthetic'}))\n"
        "owner=HelperTransport(page,Session(3600,lambda x:x,lambda x:'ok'),"
        "'127.0.0.1',executable=Path(sys.argv[1]))\n"
        "assert owner.bound_address=='127.0.0.1'\n"
        "print(json.dumps({'port':owner.port,'pid':owner._process.pid}),flush=True)\n"
        "os._exit(0)\n"
    )
    child = subprocess.run(
        [sys.executable, child_source, executable],
        env={**os.environ, "PYTHONPATH": str(PROJECT)},
        capture_output=True,
        text=True,
        timeout=3,
        check=True,
    )
    owned = json.loads(child.stdout)
    try:
        deadline = time.monotonic() + 1
        while True:
            witness = subprocess.run(
                [
                    shutil.which("lsof"),
                    "-nP",
                    "-a",
                    "-p",
                    str(owned["pid"]),
                    "-iTCP:" + str(owned["port"]),
                    "-sTCP:LISTEN",
                    "-Fp",
                ],
                capture_output=True,
                text=True,
                timeout=1,
            )
            if witness.returncode == 1 and not witness.stdout and not witness.stderr:
                break
            assert witness.returncode == 0, witness.stderr
            assert time.monotonic() < deadline, "owner death left the native socket alive"
            time.sleep(0.01)
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", owned["port"]), timeout=0.1)
    finally:
        # A deliberately broken revocation path must not leave this disposable
        # child behind the guarded runner. Observe natural exit only: no signal,
        # process-group retry, or authority over a different executable/account.
        reap_deadline = time.monotonic() + 2
        while True:
            observed = subprocess.run(
                ["/bin/ps", "-o", "uid=,comm=", "-p", str(owned["pid"])],
                capture_output=True,
                text=True,
                timeout=1,
            )
            if observed.returncode == 1 and not observed.stdout and not observed.stderr:
                break
            assert observed.returncode == 0, observed.stderr
            uid, command = observed.stdout.strip().split(maxsplit=1)
            assert int(uid) == os.getuid() and command == str(executable)
            assert time.monotonic() < reap_deadline, "owned synthetic child did not exit"
            time.sleep(0.01)


@pytest.mark.parametrize("failure", ["duplicate", "small-file-bound", "count-bound", "frame-bound"])
def test_native_initialization_rejects_invalid_snapshot(executable, failure):
    with tempfile.TemporaryDirectory(prefix="fenric-init-", dir="/tmp") as directory:
        listener = socket.socket(socket.AF_UNIX)
        endpoint = str(Path(directory) / "control")
        listener.bind(endpoint)
        os.chmod(endpoint, 0o600)
        listener.listen(1)
        listener.settimeout(2)
        child = subprocess.Popen([executable, endpoint, "a" * 64])
        stream = None
        try:
            stream, _ = listener.accept()
            stream.settimeout(2)
            tag, identifier, fields = _receive(stream)
            assert tag == 1 and identifier == 0 and fields[3] == b"127.0.0.1"
            _send(stream, 2, 0, b"127.0.0.1:" + fields[2], b"/page", b"/files/", b"fixed policy")
            if failure == "duplicate":
                _send(stream, 4, 0, b"index.html", b"text/html; charset=utf-8")
                _send(stream, 4, 0, b"index.html", b"text/html; charset=utf-8")
            elif failure == "small-file-bound":
                _send(stream, 4, 0, b"large.html", b"text/html; charset=utf-8")
                for _ in range(257):
                    _send(stream, 5, 0, b"x" * 65536)
            elif failure == "count-bound":
                for index in range(4097):
                    _send(stream, 4, 0, f"{index}.html".encode(), b"text/html; charset=utf-8")
            else:
                stream.sendall(b"\x00\x02\x00\x01")
            assert child.wait(timeout=1) != 0
        finally:
            if stream is not None:
                stream.close()
            listener.close()
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=1)


@pytest.mark.parametrize("raw", [b"\x00\x02\x00\x01", b"\x00\x00\x00\x06\x01\x00\x00\x00\x00\x00"])
def test_binary_decoder_rejects_unbounded_or_truncated_fields(raw):
    first, second = socket.socketpair()
    try:
        first.sendall(raw)
        first.shutdown(socket.SHUT_WR)
        with pytest.raises((ValueError, OSError)):
            _receive(second)
    finally:
        first.close()
        second.close()


def test_normal_cli_setup_and_engine_use_selected_helper_only(executable, monkeypatch, capsys):
    from fenric import remote_helper

    targets = []
    owned = []
    original_helper = remote_helper.HelperTransport

    def native_backend(*args, **options):
        transport = original_helper(*args, **options)
        assert transport.bound_address == "127.0.0.1"
        owned.append(transport)
        return transport

    def preflight(**options):
        targets.append(options["target"])
        return {"state": "allowed"}

    def no_python_listener(*args, **kwargs):
        pytest.fail("explicit native backend must never create a Python listener")

    monkeypatch.setattr(remote, "incoming_permission", preflight)
    monkeypatch.setattr(remote_helper, "HelperTransport", native_backend)
    monkeypatch.setattr(remote, "_Server", no_python_listener)
    monkeypatch.setattr(remote, "TERMINAL_SECONDS", 0.1)
    assert (
        main(
            ["remote", "setup", "--host", "127.0.0.1", "--helper", str(executable), "--grace", "0"]
        )
        == 0
    )
    assert remote.read_config()["helper"] == str(executable.resolve())
    assert capsys.readouterr().out == "ok\n"
    renderer, answers, statuses = WaitingBackend(), [], []
    thread = threading.Thread(
        target=lambda: answers.append(
            run(
                {"verb": "confirm", "message": "Synthetic helper choice"},
                backend=renderer,
                remote_status=statuses.append,
            )
        )
    )
    thread.start()
    try:
        wait_for(lambda: bool(statuses))
        assert renderer.ready.wait(1)
        parsed = urlsplit(statuses[0]["url"])
        endpoint = SimpleNamespace(
            port=parsed.port,
            authority=parsed.netloc,
            origin="http://" + parsed.netloc,
            path=parsed.path,
        )
        code, _, body = exchange(
            endpoint,
            endpoint.path + "/action",
            method="POST",
            raw=b'{"kind":"submit","payload":{"action":"yes","values":{}}}',
        )
        assert code == 200 and b'"ok"' in body
        thread.join(2)
        assert not thread.is_alive() and answers[0].value is True
        assert targets == [executable.resolve(), executable.resolve()]
        assert all(item._process.poll() is not None for item in owned)
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", parsed.port), timeout=0.1)
    finally:
        if renderer.session is not None:
            renderer.session.settle(backend.Outcome(backend.CANCELLED))
        thread.join(2)


def test_selected_helper_failure_and_budget_have_no_python_fallback(page, monkeypatch):
    monkeypatch.setattr(remote, "_Server", lambda *a, **k: pytest.fail("Python fallback"))
    monkeypatch.setattr(remote, "incoming_permission", lambda **k: {"state": "allowed"})
    config = {
        "enabled": True,
        "transport": "http",
        "host": "127.0.0.1",
        "grace": 0,
        "announce": [],
        "helper": "/usr/bin/false",
    }
    instance = remote.Remote(
        page, Session(3600, lambda v: v, lambda v: "ok"), config=config, budget=0.1
    )
    instance.start()
    try:
        wait_for(lambda: instance.status is not None)
        assert instance.status["status"] == "unavailable" and instance.status["url"] is None
        assert instance.transport is None
    finally:
        instance.close()


def test_failed_selected_helper_setup_preserves_configuration(monkeypatch):
    remote.off()
    original = remote.config_path().read_bytes()
    monkeypatch.setattr(remote, "incoming_permission", lambda **k: {"state": "allowed"})
    monkeypatch.setattr(remote, "_Server", lambda *a, **k: pytest.fail("Python fallback"))
    monkeypatch.setattr(remote, "PROBE_SECONDS", 0.1)
    assert main(["remote", "setup", "--host", "127.0.0.1", "--helper", "/usr/bin/false"]) == 3
    assert remote.config_path().read_bytes() == original


def test_resolved_selection_is_same_for_preflight_and_launch(
    executable, page, monkeypatch, tmp_path
):
    selected = tmp_path / "selected-helper"
    selected.symlink_to(executable)
    observed = []

    def preflight(**options):
        observed.append(options["target"])
        selected.unlink()
        selected.symlink_to("/usr/bin/false")
        return {"state": "allowed"}

    monkeypatch.setattr(remote, "incoming_permission", preflight)
    monkeypatch.setattr(remote, "_Server", lambda *a, **k: pytest.fail("Python fallback"))
    monkeypatch.setattr(remote, "TERMINAL_SECONDS", 0)
    config = {
        "enabled": True,
        "transport": "http",
        "host": "127.0.0.1",
        "grace": 0,
        "announce": [],
        "helper": str(selected),
    }
    instance = remote.Remote(page, Session(3600, lambda v: v, lambda v: "ok"), config=config)
    instance.start()
    try:
        wait_for(lambda: instance.status is not None)
        assert instance.status["status"] == "available"
        assert instance.transport.bound_address == "127.0.0.1"
        assert observed == [executable.resolve()]
        assert instance.transport._process.args[0] == str(observed[0])
    finally:
        instance.close()


def test_selected_helper_gets_only_remaining_setup_budget(executable, page, monkeypatch):
    from fenric import remote_helper

    budgets = []
    original = remote_helper.HelperTransport

    def slow_preflight(**options):
        time.sleep(0.05)
        return {"state": "allowed"}

    def observed_helper(*args, **options):
        budgets.append(options["setup_seconds"])
        transport = original(*args, **options)
        assert transport.bound_address == "127.0.0.1"
        return transport

    def late_probe(*args, **options):
        time.sleep(0.1)
        return True

    monkeypatch.setattr(remote, "incoming_permission", slow_preflight)
    monkeypatch.setattr(remote_helper, "HelperTransport", observed_helper)
    monkeypatch.setattr(remote, "_ready_http", late_probe)
    monkeypatch.setattr(remote, "_Server", lambda *a, **k: pytest.fail("Python fallback"))
    config = {
        "enabled": True,
        "transport": "http",
        "host": "127.0.0.1",
        "grace": 0,
        "announce": [],
        "helper": str(executable),
    }
    instance = remote.Remote(
        page, Session(3600, lambda v: v, lambda v: "ok"), config=config, budget=0.12
    )
    instance.start()
    try:
        wait_for(lambda: instance.status is not None)
        assert instance.status == {"status": "unavailable", "url": None, "reason": "setup failed"}
        assert len(budgets) == 1 and 0 < budgets[0] < 0.09
    finally:
        instance.close()


@pytest.mark.parametrize(
    "selection", [None, "relative/helper", "/missing/helper", "directory", "not-executable"]
)
def test_helper_config_rejects_invalid_explicit_selection(selection, tmp_path):
    if selection in {"directory", "not-executable"}:
        item = tmp_path / selection
        item.mkdir() if selection == "directory" else item.write_text("inert")
        selection = str(item)
    config = {
        "enabled": True,
        "transport": "http",
        "host": "127.0.0.1",
        "grace": 0,
        "announce": [],
        "helper": selection,
    }
    remote._save(config)
    with pytest.raises(remote.RemoteError, match="configuration error"):
        remote.read_config()


def test_helper_config_native_preservation_and_python_reselection(executable, monkeypatch):
    from .test_remote import save_native_fixture

    native = {
        "enabled": True,
        "tailscale": "/synthetic/native-tool",
        "ports": [8443, 8445],
        "grace": 0,
        "announce": [],
    }
    save_native_fixture(native)
    original = remote.config_path(native=True).read_bytes()
    config = {
        "enabled": True,
        "transport": "http",
        "host": "127.0.0.1",
        "grace": 0,
        "announce": [],
        "helper": str(executable),
    }
    remote._save(config)
    assert remote.read_config()["helper"] == str(executable.resolve())
    assert remote.read_config(native=True) == native
    monkeypatch.setattr(remote, "incoming_permission", lambda **k: {"state": "allowed"})
    monkeypatch.setattr(remote, "_ready_http", lambda *a: True)
    original_server = remote._Server
    monkeypatch.setattr(
        remote, "_Server", lambda address, handler: original_server(("127.0.0.1", 0), handler)
    )
    monkeypatch.setattr(remote, "TERMINAL_SECONDS", 0)
    assert main(["remote", "setup", "--host", "127.0.0.1"]) == 0
    assert "helper" not in remote.read_config()
    assert remote.config_path(native=True).read_bytes() == original
    remote.config_path(native=True).write_text(json.dumps(dict(native, helper=str(executable))))
    with pytest.raises(remote.RemoteError, match="configuration error"):
        remote.read_config(native=True)
    remote.config_path(native=True).write_bytes(original)


def test_remote_check_requires_valid_enabled_ordinary_config(monkeypatch, capsys):
    monkeypatch.setattr(
        remote, "incoming_permission", lambda **k: pytest.fail("no selected backend")
    )
    assert main(["remote", "check"]) == 4
    assert json.loads(capsys.readouterr().out)["state"] == "not-configured"
    remote.off()
    assert main(["remote", "check"]) == 4
    assert json.loads(capsys.readouterr().out)["state"] == "disabled"
    remote.config_path().write_text("invalid")
    assert main(["remote", "check"]) == 3
    assert "configuration error" in capsys.readouterr().err


@pytest.fixture
def declared_helper(tmp_path):
    executable = tmp_path / "FenricHelper.app/Contents/MacOS/FenricHelper"
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"inert metadata fixture; never execute")
    executable.chmod(0o700)
    metadata = executable.parent.parent / "Info.plist"
    metadata.write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "com.wolfmcnally.fenric.helper",
                "CFBundleExecutable": "FenricHelper",
            }
        )
    )
    return executable, metadata


@pytest.mark.parametrize("helper_allowed", [False, True])
@pytest.mark.parametrize("registration", ["executable", "bundle", "identifier"])
def test_firewall_attribution_is_to_selected_helper_not_python(
    declared_helper,
    monkeypatch,
    capsys,
    helper_allowed,
    registration,
):
    executable, _ = declared_helper
    python = "/synthetic/python"
    selector = {
        "executable": str(executable),
        "bundle": str(executable.parents[2]),
        "identifier": "com.wolfmcnally.fenric.helper",
    }[registration]
    allow, block = "(Allow incoming connections)", "(Block incoming connections)"
    output = {
        "--getglobalstate": "Firewall is enabled. (State = 1)",
        "--getblockall": "Firewall has block all state set to disabled.",
        "--listapps": f"Total number of apps = 2\n0 : {python}\n "
        f"{block if helper_allowed else allow}\n1 : {selector}\n "
        f"{allow if helper_allowed else block}",
    }
    monkeypatch.setattr(remote.sys, "platform", "darwin")
    monkeypatch.setattr(remote, "_firewall_text", lambda option, deadline: output[option])
    monkeypatch.setattr(remote, "_kernel_executable", lambda: python)
    monkeypatch.setattr(remote, "_application_identifier", lambda: "synthetic.python")
    assert remote.incoming_permission()["state"] == ("blocked" if helper_allowed else "allowed")
    monkeypatch.setattr(remote, "_kernel_executable", lambda: pytest.fail("borrowed Python path"))
    monkeypatch.setattr(
        remote, "_application_identifier", lambda: pytest.fail("borrowed CF identity")
    )
    config = {
        "enabled": True,
        "transport": "http",
        "host": "127.0.0.1",
        "grace": 0,
        "announce": [],
        "helper": str(executable),
    }
    remote._save(config)
    assert main(["remote", "check"]) == (0 if helper_allowed else 4)
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == ("allowed" if helper_allowed else "blocked")
    assert result["executable"] == str(executable)
    assert result["application_identifier"] == "com.wolfmcnally.fenric.helper"
    assert result["identity_basis"] == "declared-bundle-metadata"


@pytest.mark.parametrize(
    "damage", ["missing", "invalid", "broken-xml", "large", "mismatch", "misplaced"]
)
def test_malformed_helper_identity_stays_unknown_but_exact_path_and_global_block_survive(
    declared_helper,
    monkeypatch,
    damage,
):
    executable, metadata = declared_helper
    if damage == "missing":
        metadata.unlink()
    elif damage == "invalid":
        metadata.write_bytes(b"not a plist")
    elif damage == "broken-xml":
        metadata.write_bytes(b'<?xml version="1.0"?><plist><dict>')
    elif damage == "large":
        metadata.write_bytes(b"x" * 65537)
    elif damage == "mismatch":
        metadata.write_bytes(
            plistlib.dumps(
                {"CFBundleIdentifier": "unrelated.app", "CFBundleExecutable": "SomeOtherBinary"}
            )
        )
    else:
        misplaced = executable.parent / "misplaced/FenricHelper"
        misplaced.parent.mkdir()
        executable.rename(misplaced)
        executable = misplaced
    output = {
        "--getglobalstate": "Firewall is enabled. (State = 1)",
        "--getblockall": "Firewall has block all state set to disabled.",
        "--listapps": "Total number of apps = 0",
    }
    monkeypatch.setattr(remote.sys, "platform", "darwin")
    monkeypatch.setattr(remote, "_firewall_text", lambda option, deadline: output[option])
    result = remote.incoming_permission(target=executable)
    assert result["state"] == "unknown" and result["application_identifier"] is None
    assert result["identity_basis"] == "unavailable"
    output["--listapps"] = (
        f"Total number of apps = 1\n0 : {executable}\n (Allow incoming connections)"
    )
    assert remote.incoming_permission(target=executable)["state"] == "allowed"
    output["--getblockall"] = "Firewall has block all state set to enabled."
    assert remote.incoming_permission(target=executable)["reason"] == "block-all"


def test_helper_nonmac_preflight_uses_selected_path_only(declared_helper, monkeypatch):
    executable, _ = declared_helper
    monkeypatch.setattr(remote.sys, "platform", "linux")
    monkeypatch.setattr(remote, "_firewall_text", lambda *a: pytest.fail("macOS query on Linux"))
    result = remote.incoming_permission(target=executable)
    assert result["state"] == "not-applicable" and result["executable"] == str(executable)


def test_compile_only_app_bundle_metadata_and_existing_output(executable, tmp_path):
    bundle = tmp_path / "FenricHelper.app"
    command = [
        sys.executable,
        PROJECT / "native/remote-helper/build.py",
        "--swiftc",
        SWIFTC,
        "--sdk",
        SDK,
        "--target",
        "arm64-apple-macosx15.0",
        "--bundle-output",
        bundle,
        "--test-loopback",
    ]
    subprocess.run(command, capture_output=True, check=True)
    binary = bundle / "Contents/MacOS/FenricHelper"
    original = binary.read_bytes()
    assert original and os.access(binary, os.X_OK)
    metadata = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
    assert metadata["CFBundleIdentifier"] == "com.wolfmcnally.fenric.helper"
    assert metadata["CFBundleExecutable"] == binary.name
    assert metadata["LSMinimumSystemVersion"] == "15.0"
    repeated = subprocess.run(command, capture_output=True)
    assert repeated.returncode != 0 and b"output already exists" in repeated.stderr
    assert binary.read_bytes() == original
    rejected_target = subprocess.run(
        [
            *command[: command.index("--target") + 1],
            "arm64-apple-macosx14.0",
            "--bundle-output",
            tmp_path / "WrongTarget.app",
        ],
        capture_output=True,
    )
    assert rejected_target.returncode != 0 and not (tmp_path / "WrongTarget.app").exists()


def test_compile_failure_removes_only_new_partial_bundle_and_never_signs(tmp_path):
    compiler = tmp_path / "synthetic-compiler"
    record = tmp_path / "compiler-arguments.jsonl"
    compiler.write_text(
        f"#!{sys.executable}\nimport json,pathlib,sys\n"
        f"with pathlib.Path({str(record)!r}).open('a') as out: "
        "out.write(json.dumps(sys.argv[1:])+'\\n')\n"
        "if sys.argv[1:]==['--version']: print('synthetic compiler'); sys.exit(0)\n"
        "pathlib.Path(sys.argv[sys.argv.index('-o')+1]).write_text('partial')\n"
        "sys.exit(7)\n"
    )
    compiler.chmod(0o700)
    bundle = tmp_path / "Failed.app"
    result = subprocess.run(
        [
            sys.executable,
            PROJECT / "native/remote-helper/build.py",
            "--swiftc",
            compiler,
            "--sdk",
            tmp_path,
            "--target",
            "arm64-apple-macosx15.0",
            "--bundle-output",
            bundle,
        ],
        capture_output=True,
    )
    assert result.returncode != 0 and not bundle.exists()
    calls = [json.loads(line) for line in record.read_text().splitlines()]
    assert len(calls) == 2 and calls[0] == ["--version"]
    assert calls[1][-2:] == ["-o", str(bundle / "Contents/MacOS/FenricHelper")]
    assert not any("sign" in item or "security" in item for call in calls for item in call)


@pytest.fixture
def broker_service(executable):
    with tempfile.TemporaryDirectory(prefix="fenric-broker-", dir="/tmp") as directory:
        endpoint = Path(directory) / "control"
        binary = Path(directory) / "helper"
        shutil.copy2(executable, binary)
        marker = Path(directory) / "unrelated-descriptor"
        marker.write_text("synthetic inherited descriptor")
        unrelated = os.open(marker, os.O_RDONLY)
        child = subprocess.Popen(
            [binary, "--launchd", str(endpoint)],
            pass_fds=(unrelated,),
            start_new_session=True,
        )
        try:

            def ready():
                assert child.poll() is None, "resident broker exited during startup"
                try:
                    return service_control(endpoint, "status")["workers"] == 0
                except (OSError, ValueError):
                    return False

            wait_for(ready)
            yield endpoint, binary, child
            if child.poll() is None:
                wait_for(lambda: service_control(endpoint, "status")["workers"] == 0)
            else:
                assert child.returncode == 0
        finally:
            # This disposable broker and every worker share this new group;
            # no operator window or unrelated process can be downstream.
            if child.poll() is None:
                os.killpg(child.pid, 15)
                child.wait(timeout=2)
            os.close(unrelated)


def test_service_worker_ownership_reaping_and_atomic_idle_quiesce(broker_service, page):
    endpoint, binary, broker = broker_service
    transport = HelperTransport(
        page,
        Session(3600, lambda v: v, lambda v: "ok"),
        "127.0.0.1",
        executable=binary,
        service_socket=endpoint,
    )
    try:
        assert transport.bound_address == "127.0.0.1" and transport._process is None
        assert exchange(transport)[2] == page.html.encode()
        status = service_control(endpoint, "status")
        assert status == {"quiesced": False, "workers": 1}
        witness = subprocess.run(
            [shutil.which("lsof"), "-nP", "-iTCP:" + str(transport.port), "-sTCP:LISTEN", "-Fp"],
            capture_output=True,
            text=True,
            check=True,
        )
        pid = next(int(line[1:]) for line in witness.stdout.splitlines() if line.startswith("p"))
        assert pid != broker.pid and pid != os.getpid()
        parent = subprocess.run(
            ["/bin/ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True, check=True
        )
        assert int(parent.stdout) == broker.pid
        descriptors = subprocess.run(
            [shutil.which("lsof"), "-a", "-p", str(pid), "-Fn"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "unrelated-descriptor" not in descriptors.stdout
        assert "broker.lock" not in descriptors.stdout
        with pytest.raises((OSError, ValueError)):
            service_control(endpoint, "quiesce")
        assert not service_control(endpoint, "status")["quiesced"]
    finally:
        transport.close()
    wait_for(lambda: service_control(endpoint, "status")["workers"] == 0)
    assert service_control(endpoint, "quiesce") == {"quiesced": True, "workers": 0}
    with pytest.raises(RuntimeError):
        HelperTransport(
            page,
            Session(3600, lambda v: v, lambda v: "ok"),
            "127.0.0.1",
            executable=binary,
            service_socket=endpoint,
            setup_seconds=0.2,
        )
    assert service_control(endpoint, "resume") == {"quiesced": False, "workers": 0}
    idle = subprocess.run(
        [shutil.which("lsof"), "-a", "-p", str(broker.pid), "-iTCP", "-sTCP:LISTEN"],
        capture_output=True,
    )
    assert idle.returncode == 1 and not idle.stdout


def test_service_spawn_failure_and_malformed_client_leave_no_worker(broker_service, page):
    endpoint, binary, _ = broker_service
    original_mode = binary.stat().st_mode & 0o777
    binary.chmod(0o600)
    try:
        with pytest.raises(RuntimeError):
            HelperTransport(
                page,
                Session(3600, lambda v: v, lambda v: "ok"),
                "127.0.0.1",
                executable=binary,
                service_socket=endpoint,
                setup_seconds=0.2,
            )
    finally:
        binary.chmod(original_mode)
    assert service_control(endpoint, "status")["workers"] == 0


def test_service_concurrent_starts_and_quiesce_share_one_boundary(broker_service, page):
    endpoint, binary, _ = broker_service
    barrier = threading.Barrier(5)
    transports = []
    guard = threading.Lock()

    def start():
        barrier.wait()
        try:
            value = HelperTransport(
                page,
                Session(3600, lambda v: v, lambda v: "ok"),
                "127.0.0.1",
                executable=binary,
                service_socket=endpoint,
            )
            assert value.bound_address == "127.0.0.1"
            with guard:
                transports.append(value)
            return True
        except RuntimeError:
            return False

    def quiesce():
        barrier.wait()
        try:
            return service_control(endpoint, "quiesce")["quiesced"]
        except OSError:
            return False

    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            starts = [pool.submit(start) for _ in range(4)]
            stopped = pool.submit(quiesce).result(timeout=3)
            successful = [item.result(timeout=3) for item in starts]
        if stopped:
            assert not any(successful) and not transports
        else:
            assert any(successful) and not service_control(endpoint, "status")["quiesced"]
        assert len({item.port for item in transports}) == len(transports)
        for item in transports:
            assert exchange(item)[0] == 200
    finally:
        for item in transports:
            item.close()
        wait_for(lambda: service_control(endpoint, "status")["workers"] == 0)
        service_control(endpoint, "resume")
    with socket.socket(socket.AF_UNIX) as client:
        client.connect(str(endpoint))
        client.sendall(b"\x00")
        client.settimeout(2)
        assert client.recv(1) == b""
    assert service_control(endpoint, "status")["workers"] == 0


def test_normal_cli_explicit_service_selection_has_no_direct_fallback(
    broker_service, page, monkeypatch
):
    endpoint, binary, _ = broker_service
    from fenric import remote_helper

    monkeypatch.setattr(remote, "incoming_permission", lambda **k: {"state": "allowed"})
    monkeypatch.setattr(remote, "_Server", lambda *a, **k: pytest.fail("Python fallback"))
    monkeypatch.setattr(
        remote_helper.subprocess, "Popen", lambda *a, **k: pytest.fail("direct fallback")
    )
    monkeypatch.setattr(remote, "TERMINAL_SECONDS", 0)
    assert (
        main(
            [
                "remote",
                "setup",
                "--host",
                "127.0.0.1",
                "--helper",
                str(binary),
                "--helper-socket",
                str(endpoint),
            ]
        )
        == 0
    )
    assert remote.read_config()["helper_socket"] == str(endpoint)
    instance = remote.Remote(page, Session(3600, lambda v: v, lambda v: "ok"))
    instance.start()
    try:
        wait_for(lambda: instance.status is not None)
        assert instance.status["status"] == "available"
        assert instance.transport.bound_address == "127.0.0.1"
        assert exchange(instance.transport)[0] == 200
    finally:
        instance.close()
    remote._save(dict(remote.read_config(), helper_socket=str(endpoint.parent / "missing")))
    instance = remote.Remote(page, Session(3600, lambda v: v, lambda v: "ok"))
    instance.start()
    try:
        wait_for(lambda: instance.status is not None)
        assert instance.status["status"] == "unavailable" and instance.status["url"] is None
    finally:
        instance.close()


def test_socket_selection_requires_explicit_helper(page, monkeypatch):
    monkeypatch.setattr(remote, "_Server", lambda *a, **k: pytest.fail("Python fallback"))
    config = {
        "enabled": True,
        "transport": "http",
        "host": "127.0.0.1",
        "grace": 0,
        "announce": [],
        "helper_socket": "/missing/control",
    }
    remote._save(config)
    with pytest.raises(remote.RemoteError):
        remote.read_config()
    instance = remote.Remote(page, Session(3600, lambda v: v, lambda v: "ok"), config=config)
    instance.start()
    try:
        wait_for(lambda: instance.status is not None)
        assert instance.status["status"] == "unavailable"
    finally:
        instance.close()


def test_resident_broker_idle_pid_cpu_rss_and_no_tcp(broker_service):
    endpoint, _, broker = broker_service

    def measurement():
        result = subprocess.run(
            ["/bin/ps", "-o", "pid=,rss=,time=", "-p", str(broker.pid)],
            capture_output=True,
            text=True,
            check=True,
        )
        pid, rss, cpu = result.stdout.split()
        parts = [float(value) for value in cpu.split(":")]
        seconds = sum(value * 60**index for index, value in enumerate(reversed(parts)))
        return int(pid), int(rss), seconds

    before = measurement()
    time.sleep(3)
    after = measurement()
    assert broker.poll() is None and before[0] == after[0] == broker.pid
    assert before[1] > 0 and after[1] > 0 and after[2] >= before[2]
    assert service_control(endpoint, "status") == {"quiesced": False, "workers": 0}
    children = subprocess.run(["/usr/bin/pgrep", "-P", str(broker.pid)], capture_output=True)
    assert children.returncode == 1 and not children.stdout
    sockets = subprocess.run(
        [shutil.which("lsof"), "-a", "-p", str(broker.pid), "-iTCP"], capture_output=True
    )
    assert sockets.returncode == 1 and not sockets.stdout
    print(
        json.dumps(
            {
                "resident_idle_seconds": 3,
                "cpu_seconds_delta": after[2] - before[2],
                "rss_kib_before": before[1],
                "rss_kib_after": after[1],
            }
        )
    )


@contextmanager
def resident_process(binary, endpoint):
    child = subprocess.Popen([binary, "--launchd", str(endpoint)], start_new_session=True)
    try:

        def ready():
            assert child.poll() is None, "resident startup refused"
            try:
                return service_control(endpoint, "status")["workers"] == 0
            except (OSError, ValueError):
                return False

        wait_for(ready)
        yield child
    finally:
        if child.poll() is None:
            child.terminate()
            assert child.wait(timeout=2) == 0


@pytest.mark.parametrize(
    "conflict",
    [
        "regular",
        "symlink",
        "wrong-mode",
        "live",
        "parent-mode",
        "lock-mode",
        "lock-symlink",
        "lock-fifo",
        "lock-hardlink",
    ],
)
def test_resident_refuses_conflicting_endpoint_or_lock_without_mutation(executable, conflict):
    with tempfile.TemporaryDirectory(prefix="fenric-refusal-", dir="/tmp") as directory:
        parent = Path(directory)
        endpoint, lock = parent / "control", parent / "broker.lock"
        listener = None
        if conflict == "regular":
            endpoint.write_bytes(b"unowned regular bytes")
        elif conflict == "symlink":
            (parent / "target").write_bytes(b"retained")
            endpoint.symlink_to(parent / "target")
        elif conflict in ("wrong-mode", "live"):
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(str(endpoint))
            os.chmod(endpoint, 0o644 if conflict == "wrong-mode" else 0o600)
            if conflict == "live":
                listener.listen(1)
        elif conflict == "parent-mode":
            parent.chmod(0o755)
        elif conflict == "lock-mode":
            lock.write_bytes(b"retained lock")
            lock.chmod(0o644)
        elif conflict == "lock-symlink":
            (parent / "target").write_bytes(b"retained")
            lock.symlink_to(parent / "target")
        elif conflict == "lock-fifo":
            os.mkfifo(lock, 0o600)
        else:
            (parent / "target").write_bytes(b"retained")
            (parent / "target").chmod(0o600)
            os.link(parent / "target", lock)
        prior = {
            item.name: (item.lstat().st_ino, item.lstat().st_mode) for item in parent.iterdir()
        }
        try:
            result = subprocess.run(
                [executable, "--launchd", str(endpoint)], capture_output=True, timeout=2
            )
            assert result.returncode == 1  # Ordinary refusal, never a crash/restart signal.
            for name, identity in prior.items():
                actual = parent / name
                assert (actual.lstat().st_ino, actual.lstat().st_mode) == identity
            if conflict == "regular":
                assert endpoint.read_bytes() == b"unowned regular bytes"
        finally:
            parent.chmod(0o700)
            if listener is not None:
                listener.close()


def test_resident_recovers_only_stale_socket_and_retains_lock(executable):
    with tempfile.TemporaryDirectory(prefix="fenric-stale-", dir="/tmp") as directory:
        endpoint = Path(directory) / "control"
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(endpoint))
        os.chmod(endpoint, 0o600)
        with resident_process(executable, endpoint):
            assert service_control(endpoint, "status")["workers"] == 0
            lock = endpoint.parent / "broker.lock"
            identity = lock.stat().st_ino
            assert endpoint.stat().st_mode & 0o777 == 0o600
        assert not endpoint.exists() and lock.stat().st_ino == identity
        with resident_process(executable, endpoint):
            assert lock.stat().st_ino == identity


def test_resident_lifetime_lock_and_inode_only_cleanup(broker_service):
    endpoint, binary, broker = broker_service
    original = endpoint.stat().st_ino
    lock = endpoint.parent / "broker.lock"
    lock_identity = lock.stat().st_ino
    refused = subprocess.run([binary, "--launchd", str(endpoint)], capture_output=True, timeout=2)
    assert refused.returncode == 1 and endpoint.stat().st_ino == original
    assert service_control(endpoint, "status")["workers"] == 0
    endpoint.unlink()
    with socket.socket(socket.AF_UNIX) as replacement:
        replacement.bind(str(endpoint))
        os.chmod(endpoint, 0o600)
        replacement.listen(1)
        replaced = endpoint.stat().st_ino
        broker.terminate()
        assert broker.wait(timeout=2) == 0
        assert endpoint.stat().st_ino == replaced
    assert lock.stat().st_ino == lock_identity


@pytest.mark.parametrize("observed", [0, os.getuid() + 1])
def test_nonmatching_client_and_server_uid_observations_are_refused(
    executable, monkeypatch, observed
):
    # Policy/observation fixtures do not create privileged or other-user peers.
    # Real same-UID bidirectional sockets are covered by all resident starts.
    from fenric.remote_helper import _peer

    client = subprocess.run(
        [executable, "--test-peer-uid", str(observed)], capture_output=True, timeout=2
    )
    assert client.returncode == 1

    def getpeereid(descriptor, uid, gid):
        ctypes.cast(uid, ctypes.POINTER(ctypes.c_uint))[0] = observed
        return 0

    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: SimpleNamespace(getpeereid=getpeereid))
    first, second = socket.socketpair()
    try:
        with pytest.raises(ValueError, match="peer refused"):
            _peer(first)
    finally:
        first.close()
        second.close()


@pytest.mark.parametrize("member", ["parent", "socket"])
def test_service_rejects_wrong_owner_metadata_observation(monkeypatch, member):
    from fenric.remote_helper import _service_connect

    with tempfile.TemporaryDirectory(prefix="fenric-owner-", dir="/tmp") as directory:
        endpoint = Path(directory) / "control"
        with socket.socket(socket.AF_UNIX) as selected:
            selected.bind(str(endpoint))
        os.chmod(endpoint, 0o600)
        target = endpoint.parent if member == "parent" else endpoint
        original = Path.lstat

        def wrong_owner(item):
            info = original(item)
            return SimpleNamespace(st_mode=info.st_mode, st_uid=0) if item == target else info

        monkeypatch.setattr(Path, "lstat", wrong_owner)
        with pytest.raises(ValueError, match="invalid helper socket"):
            _service_connect(endpoint, 0.1)
