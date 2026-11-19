"""Real native owner proofs; every executed artifact hardcodes loopback binding."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import pytest

from fenric import backend
from fenric.chrome import build_page
from fenric.html_bundle import HtmlBundle, Resource, byte_range, document_policy
from fenric.remote_helper import HelperTransport, _receive, _send
from fenric.session import Session
from fenric.spec import validate_spec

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
    deadline = time.monotonic() + 1
    while True:
        witness = subprocess.run(
            [shutil.which("lsof"), "-nP", "-iTCP:" + str(owned["port"]), "-sTCP:LISTEN", "-Fp"],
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
