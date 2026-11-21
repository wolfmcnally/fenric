"""Remote public contracts over real loopback HTTP and owned process boundaries."""

from __future__ import annotations

import http.client
import json
import os
import select
import shlex
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from fenric import backend, remote
from fenric.chrome import build_page
from fenric.cli import main
from fenric.engine import run
from fenric.session import CallerSignals, Session
from fenric.spec import validate_spec

from .support import submits

PROJECT = Path(__file__).resolve().parents[1]
LOGIN, HOST = "operator@example.com", "host.tail123.ts.net"
SENTINEL = "private-value-DO-NOT-ECHO"
CONFIRM = {"verb": "confirm", "message": "Proceed?"}


@pytest.mark.parametrize(
    "global_state,block_all,apps,expected",
    [
        ("Firewall is disabled. (State = 0)", "", "", "allowed"),
        (
            "Firewall is enabled. (State = 1)",
            "Firewall has block all state set to enabled.",
            "",
            "blocked",
        ),
        (
            "Firewall is enabled. (State = 1)",
            "Firewall has block all state set to disabled.",
            "Total number of apps = 1 \n0 : /example/python3.11 \n (Allow incoming connections)",
            "allowed",
        ),
        (
            "Firewall is enabled. (State = 1)",
            "Firewall has block all state set to disabled.",
            "Total number of apps = 1\n0 : org.python.python\n (Allow incoming connections)",
            "allowed",
        ),
        (
            "Firewall is enabled. (State = 1)",
            "Firewall has block all state set to disabled.",
            "Total number of apps = 1\n0 : /example/python3.11\n (Block incoming connections)",
            "blocked",
        ),
        (
            "Firewall is enabled. (State = 1)",
            "Firewall has block all state set to disabled.",
            "Total number of apps = 0",
            "unregistered",
        ),
        (
            "Firewall is enabled. (State = 1)",
            "Firewall has block all state set to disabled.",
            "Total number of apps = 1\n0 : /other/application\n (Allow incoming connections)",
            "unregistered",
        ),
        ("unrecognized global result", "", "", "unknown"),
        ("Firewall is enabled. (State = 1)", "unrecognized block result", "", "unknown"),
        (
            "Firewall is enabled. (State = 1)",
            "Firewall has block all state set to disabled.",
            "",
            "unknown",
        ),
        (
            "Firewall is enabled. (State = 1)",
            "Firewall has block all state set to disabled.",
            "Total number of apps = 1",
            "unknown",
        ),
        (
            "Firewall is enabled. (State = 1)",
            "Firewall has block all state set to disabled.",
            "Total number of apps = 1\n0 : /example/python3.11",
            "unknown",
        ),
        (
            "Firewall is enabled. (State = 1)",
            "Firewall has block all state set to disabled.",
            "Total number of apps = 2\n0 : /example/python3.11\n (Allow incoming connections)\n"
            "1 : /example/python3.11\n (Block incoming connections)",
            "unknown",
        ),
    ],
)
def test_macos_incoming_preflight_distinguishes_permission_states(
    monkeypatch, global_state, block_all, apps, expected
):
    monkeypatch.setattr(remote.sys, "platform", "darwin")
    monkeypatch.setattr(remote, "_kernel_executable", lambda: "/example/python3.11")
    monkeypatch.setattr(remote, "_application_identifier", lambda: "org.python.python")
    output = {"--getglobalstate": global_state, "--getblockall": block_all, "--listapps": apps}
    calls = []

    def query(option, deadline):
        calls.append(option)
        assert deadline > time.monotonic()
        return output[option]

    monkeypatch.setattr(remote, "_firewall_text", query)
    observed = remote.incoming_permission()
    assert observed["state"] == expected
    assert observed["reachability"] == "unverified"
    assert observed["executable"] == "/example/python3.11"
    assert set(calls) <= {"--getglobalstate", "--getblockall", "--listapps"}


def test_incoming_preflight_errors_and_nonmacos_are_not_allow_claims(monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError("synthetic private error")

    monkeypatch.setattr(remote.sys, "platform", "darwin")
    monkeypatch.setattr(remote, "_kernel_executable", unavailable)
    monkeypatch.setattr(remote, "_application_identifier", lambda: None)
    monkeypatch.setattr(remote, "_firewall_text", unavailable)
    assert remote.incoming_permission()["state"] == "unknown"
    monkeypatch.setattr(remote, "_kernel_executable", lambda: "/example/python3.11")
    monkeypatch.setattr(remote, "_firewall_text", unavailable)
    observed = remote.incoming_permission()
    assert observed["state"] == "unknown" and "private" not in json.dumps(observed)
    monkeypatch.setattr(remote.sys, "platform", "linux")
    assert remote.incoming_permission()["state"] == "not-applicable"
    assert remote.incoming_permission()["reachability"] == "unverified"


@pytest.mark.parametrize("failed", ["_kernel_executable", "_application_identifier"])
def test_global_block_survives_identity_failure(monkeypatch, failed):
    monkeypatch.setattr(remote.sys, "platform", "darwin")
    monkeypatch.setattr(remote, "_kernel_executable", lambda: "/example/python3.11")
    monkeypatch.setattr(remote, "_application_identifier", lambda: None)

    def unavailable():
        raise OSError

    monkeypatch.setattr(remote, failed, unavailable)
    output = {
        "--getglobalstate": "Firewall is enabled. (State = 1)",
        "--getblockall": "Firewall has block all state set to enabled.",
    }
    monkeypatch.setattr(remote, "_firewall_text", lambda option, deadline: output[option])
    assert remote.incoming_permission()["reason"] == "block-all"


def test_exact_path_registration_survives_bundle_failure(monkeypatch):
    monkeypatch.setattr(remote.sys, "platform", "darwin")
    monkeypatch.setattr(remote, "_kernel_executable", lambda: "/example/python3.11")

    def unavailable():
        raise OSError

    monkeypatch.setattr(remote, "_application_identifier", unavailable)
    output = {
        "--getglobalstate": "Firewall is enabled. (State = 1)",
        "--getblockall": "Firewall has block all state set to disabled.",
        "--listapps": "Total number of apps = 1\n0 : /example/python3.11\n"
        " (Allow incoming connections)",
    }
    monkeypatch.setattr(remote, "_firewall_text", lambda option, deadline: output[option])
    observed = remote.incoming_permission()
    assert observed["state"] == "allowed" and observed["application_identifier"] is None


def test_firewall_queries_are_readonly_bounded_and_refuse_errors(monkeypatch):
    from types import SimpleNamespace

    def run_query(arguments, **options):
        assert arguments[0] == remote.FIREWALL_TOOL
        assert arguments[1] in {"--getglobalstate", "--getblockall", "--listapps"}
        assert 0 < options["timeout"] <= 1
        return SimpleNamespace(returncode=0, stdout=b"test result\n")

    monkeypatch.setattr(remote.subprocess, "run", run_query)
    with pytest.raises(ValueError):
        remote._firewall_text("--setglobalstate", time.monotonic() + 2)
    assert remote._firewall_text("--getglobalstate", time.monotonic() + 2) == "test result"
    with pytest.raises(OSError):
        remote._firewall_text("--getglobalstate", time.monotonic() - 1)
    monkeypatch.setattr(
        remote.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stdout=b"")
    )
    with pytest.raises(OSError):
        remote._firewall_text("--getglobalstate", time.monotonic() + 2)


@pytest.mark.parametrize(
    "state", ["allowed", "blocked", "unregistered", "unknown", "not-applicable"]
)
def test_remote_check_is_data_only_and_has_meaningful_exit(monkeypatch, capsys, state):
    result = {"state": state, "executable": "/example/python3.11", "reachability": "unverified"}
    remote._save(
        {"enabled": True, "transport": "http", "host": "127.0.0.1", "grace": 0, "announce": []}
    )
    monkeypatch.setattr(remote, "incoming_permission", lambda: result)
    assert main(["remote", "check"]) == (0 if state in {"allowed", "not-applicable"} else 4)
    assert json.loads(capsys.readouterr().out) == result


@pytest.fixture
def trusted_http(monkeypatch):
    """Exercise direct HTTP with real sockets restricted to loopback in tests."""
    original = remote._Server
    binds = []

    def listener(address, handler):
        binds.append(address)
        assert address == ("0.0.0.0", 0)
        return original(("127.0.0.1", 0), handler)

    def unexpected(*args, **kwargs):
        pytest.fail("direct HTTP must not run Tailscale or another subprocess")

    monkeypatch.setattr(remote, "_Server", listener)
    monkeypatch.setattr(remote.subprocess, "Popen", unexpected)
    monkeypatch.setattr(remote, "incoming_permission", lambda **kwargs: {"state": "allowed"})
    monkeypatch.setattr(remote, "TERMINAL_SECONDS", 0)
    config = {"enabled": True, "transport": "http", "host": "127.0.0.1", "grace": 0, "announce": []}
    return config, binds


@pytest.mark.parametrize("state", ["blocked", "unregistered", "unknown"])
def test_direct_http_distinguishes_block_from_unverified_readiness(
    trusted_http, monkeypatch, state
):
    config, binds = trusted_http
    monkeypatch.setattr(remote, "incoming_permission", lambda **kwargs: {"state": state})
    instance = remote.Remote(
        build_page(validate_spec(CONFIRM)), Session(60, lambda v: v, lambda v: "ok"), config=config
    )
    instance.start()
    try:
        wait_for(lambda: instance.status is not None)
        assert "fenric remote check" in instance.status["reason"]
        if state == "blocked":
            assert instance.status["status"] == "unavailable" and instance.status["url"] is None
            assert binds == []
        else:
            assert instance.status["status"] == "available" and instance.status["url"]
            assert instance.status["readiness"] == {
                "scope": "local-listener",
                "incoming_permission": state,
                "peer_reachability": "unverified",
            }
            assert binds == [("0.0.0.0", 0)]
    finally:
        instance.close()


def direct_request(transport, **options):
    method = options.get("method", "GET")
    headers = [("Host", transport.authority)]
    if method == "POST":
        options.setdefault("path", transport.path + "/action")
        headers += [
            ("Origin", transport.origin),
            ("Content-Type", "application/json"),
            ("Fenric-Request", str(uuid.uuid4())),
            ("Content-Length", str(len(json.dumps(options["action"]).encode()))),
        ]
    return request(transport, headers=options.pop("headers", headers), **options)


def test_direct_http_overlap_and_independent_settlement(trusted_http):
    config, binds = trusted_http
    opened = []
    try:
        for name in ("First", "Second", "Third", "Fourth"):
            session = Session(60, lambda value: value, lambda value: "ok")
            instance = remote.Remote(
                build_page(validate_spec(dict(CONFIRM, title=name)), remote=True),
                session,
                config=config,
            )
            opened.append(instance)
            instance.start()
        wait_for(lambda: all(instance.status is not None for instance in opened))
        assert all(instance.status["status"] == "available" for instance in opened)
        endpoints = [instance.transport for instance in opened]
        assert len({endpoint.server.server_port for endpoint in endpoints}) == 4
        assert binds == [("0.0.0.0", 0)] * 4
        for name, endpoint in zip(("First", "Second", "Third", "Fourth"), endpoints):
            assert name.encode() in direct_request(endpoint)[1]
        selected = opened[-1]
        assert (
            direct_request(selected.transport, method="POST", action={"kind": "cancel"})[0] == 200
        )
        assert selected.session.done.is_set()
        selected.close()
        opened.pop()
        assert all(direct_request(instance.transport)[0] == 200 for instance in opened)
    finally:
        for instance in opened:
            instance.close()


def test_direct_http_capability_host_origin_and_proxy_headers(trusted_http):
    config, _ = trusted_http
    answers = []

    def finish(value):
        answers.append(value)
        return "ok"

    session = Session(60, lambda value: value, finish)
    instance = remote.Remote(
        build_page(validate_spec(CONFIRM), remote=True), session, config=config
    )
    instance.start()
    try:
        wait_for(lambda: instance.status is not None)
        endpoint = instance.transport
        assert direct_request(endpoint)[0] == 200
        assert direct_request(endpoint, path="/wrong-capability")[0] == 403
        assert direct_request(endpoint, headers=[("Host", "other.example:1234")])[0] == 403
        assert (
            direct_request(
                endpoint, headers=[("Host", endpoint.authority), ("Tailscale-User-Login", LOGIN)]
            )[0]
            == 403
        )
        assert request(endpoint)[0] == 403  # Legacy proxy headers are not direct authentication.
        bad = [
            ("Host", endpoint.authority),
            ("Origin", "http://other.example"),
            ("Content-Type", "application/json"),
            ("Fenric-Request", str(uuid.uuid4())),
            ("Content-Length", "18"),
        ]
        assert (
            direct_request(endpoint, method="POST", action={"kind": "cancel"}, headers=bad)[0]
            == 403
        )
        assert not session.done.is_set()
        submitted = {"kind": "submit", "payload": {"answer": SENTINEL}}
        assert direct_request(endpoint, method="POST", action=submitted)[0] == 200
        status, body, _ = direct_request(endpoint, method="POST", action=submitted)
        assert status == 200 and SENTINEL.encode() not in body
        assert answers == [{"answer": SENTINEL}]
        assert session.done.is_set()
    finally:
        instance.close()


def test_direct_http_setup_has_no_tailscale_dependency_or_port_range(trusted_http):
    config, _ = trusted_http
    assert main(["remote", "setup", "--host", "127.0.0.1", "--grace", "0"]) == 0
    assert remote.read_config() == config
    before = remote.config_path().read_bytes()
    for flags in (
        ["--port-start", "8443"],
        ["--port-end", "8450"],
        ["--port-start", "8443", "--port-end", "8450"],
    ):
        assert main(["remote", "setup", "--host", "127.0.0.1", *flags]) == 3
        assert remote.config_path().read_bytes() == before

    for host in (
        "0.0.0.0",
        "0",
        "00.0.0.0",
        "2130706433",
        "host.123",
        "999.999.999.999",
        "https://example.com",
        "a:42",
        "bad\nhost",
        "",
    ):
        with pytest.raises(remote.RemoteError, match="configuration error"):
            remote.setup(host=host)
        assert remote.config_path().read_bytes() == before


def test_standalone_http_setup_preserves_native_config(tailnet, trusted_http):
    _, native_config = tailnet
    original = remote.config_path(native=True).read_bytes()
    remote.off()
    assert remote.read_config() == {"enabled": False}
    assert remote.read_config(native=True) == native_config
    assert remote.config_path(native=True).read_bytes() == original
    assert main(["remote", "setup", "--host", "127.0.0.1", "--grace", "0"]) == 0
    assert remote.config_path().name == "standalone-remote.json"
    assert remote.read_config()["transport"] == "http"
    assert remote.read_config(native=True) == native_config
    assert remote.config_path(native=True).read_bytes() == original
    remote.off()
    assert remote.read_config() == {"enabled": False}
    assert remote.read_config(native=True) == native_config
    assert remote.config_path(native=True).read_bytes() == original


@pytest.mark.parametrize("restriction", [{"private": True}, {"https_only": True}])
def test_direct_http_cannot_supply_integrated_principal(trusted_http, restriction):
    config, binds = trusted_http
    session = Session(60, lambda value: value, lambda value: "ok")
    instance = remote.Remote(
        build_page(validate_spec(CONFIRM)), session, config=config, **restriction
    )
    instance.start()
    try:
        wait_for(lambda: instance.status is not None)
        assert instance.status == {
            "status": "unavailable",
            "url": None,
            "reason": "surface not admitted",
        }
        assert binds == []
    finally:
        instance.close()


def test_direct_http_modeled_hosts_keep_distinct_authorities(trusted_http):
    first = remote.Transport(
        build_page(validate_spec(dict(CONFIRM, title="First host")), remote=True),
        Session(60, lambda value: value, lambda value: "ok"),
        "first.example",
        None,
        direct=True,
    )
    second = remote.Transport(
        build_page(validate_spec(dict(CONFIRM, title="Second host")), remote=True),
        Session(60, lambda value: value, lambda value: "ok"),
        "second.example",
        None,
        direct=True,
    )
    try:
        # Separate kernels may allocate the same numeric port. Model their
        # advertised authorities while routing to two real loopback sockets.
        first.authority, first.origin = "first.example:55000", "http://first.example:55000"
        second.authority, second.origin = "second.example:55000", "http://second.example:55000"
        assert b"First host" in direct_request(first)[1]
        assert b"Second host" in direct_request(second)[1]
        assert direct_request(first, headers=[("Host", second.authority)])[0] == 403
        assert direct_request(first, path=second.path)[0] == 403
        first.close()
        assert direct_request(second)[0] == 200
    finally:
        if first.thread.is_alive():
            first.close()
        second.close()


def test_direct_http_does_not_publish_after_startup_deadline(trusted_http, monkeypatch):
    config, _ = trusted_http

    def slow_probe(*args, **kwargs):
        time.sleep(0.08)
        return True

    monkeypatch.setattr(remote, "_ready_http", slow_probe)
    instance = remote.Remote(
        build_page(validate_spec(CONFIRM)),
        Session(60, lambda value: value, lambda value: "ok"),
        config=config,
        budget=0.05,
    )
    instance.start()
    try:
        wait_for(lambda: instance.status is not None)
        assert instance.status == {"status": "unavailable", "url": None, "reason": "setup failed"}
    finally:
        instance.close()
    assert instance.transport is None


def test_direct_http_readiness_never_contacts_advertised_host(trusted_http, monkeypatch):
    config, _ = trusted_http
    config["host"] = "phone-only.invalid"
    original = remote.http.client.HTTPConnection
    connections = []

    def connection(host, port, **options):
        assert host == "127.0.0.1"
        connections.append((host, port))
        return original(host, port, **options)

    monkeypatch.setattr(remote.http.client, "HTTPConnection", connection)
    instance = remote.Remote(
        build_page(validate_spec(CONFIRM)), Session(60, lambda v: v, lambda v: "ok"), config=config
    )
    instance.start()
    try:
        wait_for(lambda: instance.status is not None)
        assert instance.status["status"] == "available"
        assert connections == [("127.0.0.1", instance.transport.server.server_port)]
        assert instance.status["url"].startswith("http://phone-only.invalid:")
    finally:
        instance.close()


def test_direct_http_process_death_releases_only_its_socket(tmp_path):
    script = tmp_path / "direct-child.py"
    script.write_text(
        "import time\nfrom fenric import remote\nfrom fenric.chrome import build_page\n"
        "from fenric.spec import validate_spec\nfrom fenric.session import Session\n"
        "original=remote._Server\n"
        "remote._Server=lambda address,handler: original(('127.0.0.1',0),handler)\n"
        "transport=remote.Transport(build_page(validate_spec({'verb':'notify','message':'child'})),"
        "Session(60,lambda v:v,lambda v:'ok'),'127.0.0.1',None,direct=True)\n"
        "print(transport.server.server_port,flush=True)\nwhile True: time.sleep(.1)\n"
    )
    child = subprocess.Popen(
        [sys.executable, str(script)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": str(PROJECT)},
    )
    survivor = remote.Transport(
        build_page(validate_spec(CONFIRM)),
        Session(60, lambda v: v, lambda v: "ok"),
        "",
        "",
        local=True,
    )
    try:
        assert child.stdout is not None
        ready, _, _ = select.select([child.stdout], [], [], 3)
        assert ready, "child did not report its listener within three seconds"
        port = int(child.stdout.readline())
        child.terminate()
        assert child.wait(timeout=3) != 0
        with pytest.raises(OSError):
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                f"http://127.0.0.1:{port}", timeout=0.2
            )
        assert (
            request(survivor, path="/not-an-asset", headers=[("Host", survivor.authority)])[0]
            == 403
        )
    finally:
        survivor.close()
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=3)
        child.stdout.close()
        child.stderr.close()


def wait_for(predicate, seconds: float = 3) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate(), "observable condition did not occur within the bound"


class WaitingBackend:
    def __init__(self) -> None:
        self.page = None
        self.session = None
        self.ready = threading.Event()

    def show(self, page, session):
        self.page, self.session = page, session
        self.ready.set()
        assert session.done.wait(4), "dialog did not settle"
        return session.outcome


def save_native_fixture(config):
    """Seed the retained native schema directly; no public setup API exists for it."""
    destination = remote.config_path(native=True)
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as output:
        json.dump(config, output)


@pytest.fixture
def tailnet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Native-only legacy fixture; never configure an ordinary transport."""
    directory = tmp_path / "tailnet"
    directory.mkdir()
    info = {
        "BackendState": "Running",
        "Self": {"DNSName": HOST + ".", "UserID": 7},
        "User": {"7": {"LoginName": LOGIN}},
        "CertDomains": [HOST],
    }
    (directory / "info.json").write_text(json.dumps(info))
    worker = directory / "fake-worker.py"
    worker.write_text(
        f"#!{sys.executable}\n"
        + """
import json, os, pathlib, signal, sys, time
here = pathlib.Path(__file__).parent
with (here / "calls").open("a") as out: out.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:] == ["status", "--json"]:
    if (here / "hang").exists(): time.sleep(20)
    print((here / "info.json").read_text()); sys.exit(0)
if sys.argv[1] == "serve":
    port = sys.argv[2].split("=")[1]
    mapping = here / (port + ".json")
    try:
        with mapping.open("x") as out: json.dump({"pid":os.getpid(),"target":sys.argv[-1]}, out)
    except FileExistsError: sys.exit(1)
    live = True
    def stop(*args):
        global live
        live = False
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while live: time.sleep(.01)
    finally: mapping.unlink(missing_ok=True)
    sys.exit(0)
sys.exit(1)
"""
    )
    program = directory / "fake-tailnet"
    program.write_text(
        "#!/bin/sh\n" + shlex.quote(sys.executable) + " " + shlex.quote(str(worker)) + ' "$@"\n'
    )
    program.chmod(0o700)
    config = {
        "enabled": True,
        "tailscale": str(program),
        "ports": [8443, 8445],
        "grace": 0.05,
        "announce": [],
    }
    save_native_fixture(config)
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    class Proxy:
        def open(self, url, timeout):
            parsed = urlsplit(url)
            try:
                mapping = json.loads((directory / f"{parsed.port}.json").read_text())
            except (OSError, ValueError):
                raise OSError("not ready") from None
            request = urllib.request.Request(
                mapping["target"] + parsed.path,
                headers={
                    "Host": parsed.netloc,
                    "X-Forwarded-Host": parsed.netloc,
                    "X-Forwarded-Proto": "https",
                    "Tailscale-User-Login": LOGIN,
                },
            )
            return direct.open(request, timeout=timeout)

    monkeypatch.setattr(remote.urllib.request, "build_opener", lambda *args: Proxy())
    # Spawned stand-ins need room on a loaded machine; dialog() still waits 3 s for the status.
    monkeypatch.setattr(remote, "SETUP_SECONDS", 2.0)
    monkeypatch.setattr(remote, "PROBE_SECONDS", 1)
    monkeypatch.setattr(remote, "TERMINAL_SECONDS", 0.1)
    # The constructor default is production's 4s; hang proof uses its real budget.
    yield directory, config
    assert list(directory.glob("8*.json")) == [], "an owned Serve mapping was left behind"


def request(
    transport, *, path=None, method="GET", action=None, headers=None, raw=None, marker=None
):
    expected = [
        ("Host", transport.authority),
        ("X-Forwarded-Host", transport.authority),
        ("X-Forwarded-Proto", "https"),
        ("Tailscale-User-Login", LOGIN),
    ]
    if marker is not None or method == "POST":
        expected.append(("Fenric-Request", marker or str(uuid.uuid4())))
    if method == "POST":
        expected += [("Origin", transport.origin), ("Content-Type", "application/json")]
    body = raw if raw is not None else json.dumps(action).encode() if action is not None else b""
    expected += [("Content-Length", str(len(body)))] if method == "POST" else []
    if headers is not None:
        expected = headers
    connection = http.client.HTTPConnection("127.0.0.1", transport.server.server_port, timeout=3)
    try:
        connection.putrequest(method, path or transport.path, skip_host=True)
        for key, value in expected:
            connection.putheader(key, value)
        connection.endheaders(body)
        response = connection.getresponse()
        return response.status, response.read(), dict(response.getheaders())
    finally:
        connection.close()


def dialog(tailnet, spec=CONFIRM, **options):
    statuses = []
    renderer = WaitingBackend()
    answers = []
    ready = threading.Event()

    def status(value):
        statuses.append(value)
        ready.set()

    thread = threading.Thread(
        target=lambda: answers.append(
            run(spec, backend=renderer, remote_status=status, _https_only=True, **options)
        )
    )
    thread.start()
    assert ready.wait(3) and renderer.ready.wait(3)
    assert statuses[0]["status"] == "available", statuses
    directory, _ = tailnet
    url = urlsplit(statuses[0]["url"])
    mapping = json.loads((directory / f"{url.port}.json").read_text())
    # Locate the actual listener from the proxy's public mapping, not a fixture-created receipt.
    transport = type(
        "Endpoint",
        (),
        {
            "authority": url.netloc,
            "origin": f"https://{url.netloc}",
            "path": url.path,
            "server": type("Listener", (), {"server_port": urlsplit(mapping["target"]).port}),
        },
    )
    return renderer, transport, thread, answers, statuses


def end(renderer, thread):
    renderer.session.settle(backend.Outcome(backend.CANCELLED))
    thread.join(6)
    assert not thread.is_alive()


def test_http_refuses_foreign_and_malformed_requests(capfd, monkeypatch, tmp_path):
    monkeypatch.setattr(remote, "REQUEST_SECONDS", 0.05)
    writes = []
    session = Session(None, lambda payload: payload, lambda value: writes.append(value) or "ok")
    transport = remote.Transport(
        build_page(validate_spec(CONFIRM), remote=True), session, HOST + ":8443", LOGIN
    )
    try:
        assert request(transport)[0] == 200
        good = [
            ("Host", transport.authority),
            ("X-Forwarded-Host", transport.authority),
            ("X-Forwarded-Proto", "https"),
            ("Tailscale-User-Login", LOGIN),
        ]
        cases = [
            ([], "GET", transport.path, None),
            (good, "GET", "/" + SENTINEL, None),
            (good, "TRACE", transport.path, None),
        ]
        for key in ("Host", "X-Forwarded-Host", "X-Forwarded-Proto", "Tailscale-User-Login"):
            cases += [
                ([(k, SENTINEL if k == key else v) for k, v in good], "GET", transport.path, None),
                (good + [(key, dict(good)[key])], "GET", transport.path, None),
            ]
        for key in ("Host", "X-Forwarded-Host", "X-Forwarded-Proto", "Tailscale-User-Login"):
            cases.append(([(k, v) for k, v in good if k != key], "GET", transport.path, None))
        post = good + [
            ("Origin", transport.origin),
            ("Content-Type", "application/json"),
            ("Fenric-Request", str(uuid.uuid4())),
        ]
        cases += [
            (post + [("Content-Length", "999999")], "POST", transport.path + "/action", b""),
            (post + [("Content-Length", "8")], "POST", transport.path + "/action", b"not-json"),
            (
                [(k, SENTINEL if k == "Origin" else v) for k, v in post],
                "POST",
                transport.path + "/action",
                b"",
            ),
            (good + [("Tailscale-Funnel-Request", "?1")], "GET", transport.path, None),
        ]
        duplicate = b'{"kind":"touch","kind":"cancel"}'
        cases += [
            (
                post + [("Content-Length", str(len(duplicate)))],
                "POST",
                transport.path + "/action",
                duplicate,
            ),
            (post + [("Content-Length", "64")], "POST", transport.path + "/action", b""),
            (
                [(k, "text/plain" if k == "Content-Type" else v) for k, v in post]
                + [("Content-Length", "16")],
                "POST",
                transport.path + "/action",
                b'{"kind":"touch"}',
            ),
            (good + [("Transfer-Encoding", "chunked")], "GET", transport.path, None),
        ]
        for headers, method, path, body in cases:
            code, data, response_headers = request(
                transport, path=path, method=method, headers=headers, raw=body
            )
            assert code in (400, 403) and data == b'{"error":"refused"}'
            assert response_headers["Cache-Control"] == "no-store"
            assert SENTINEL.encode() not in data
        assert writes == [] and session.state()["status"] is None
    finally:
        transport.close()
    output = capfd.readouterr()
    assert output.out == output.err == ""
    from fenric.html_bundle import load_bundle

    (tmp_path / "index.html").write_bytes(b"<h1>Original</h1>")
    (tmp_path / "image.png").write_bytes(b"x" * 200000)
    (tmp_path / "unselected.html").write_text("SENTINEL")
    bundle = load_bundle(str(tmp_path), "index.html", ["index.html", "image.png"])
    (tmp_path / "index.html").write_text("CHANGED")
    session = Session(None, lambda p: p, lambda v: "ok")
    page = build_page(
        validate_spec(
            {
                "verb": "html",
                "root": str(tmp_path),
                "entry": "index.html",
                "files": ["index.html", "image.png"],
            }
        ),
        bundle=bundle,
        file_token="selected-capability",
        remote=True,
        frame_url="/selected-capability/files/index.html",
    )
    transport = remote.Transport(page, session, HOST + ":8443", LOGIN)
    try:
        prefix = "/selected-capability/files/"
        code, body, headers = request(transport, path=prefix + "index.html?cache=1")
        assert (code, body) == (200, b"<h1>Original</h1>")
        assert headers["Content-Type"] == "text/html; charset=utf-8"
        assert headers["Access-Control-Allow-Origin"] == "null"
        assert transport.origin + prefix in headers["Content-Security-Policy"]
        assert "unsafe-eval" not in headers["Content-Security-Policy"]
        assert request(transport, path=prefix + "image.png")[1] == b"x" * 200000
        for path in [
            prefix + "unselected.html",
            prefix + "%2e%2e/index.html",
            prefix + "dir//index.html",
            "/other/files/index.html",
        ]:
            assert request(transport, path=path)[0] == 403
        assert request(transport, path=prefix + "index.html", headers=[])[0] == 403
        session.settle(backend.Outcome(backend.CANCELLED))
        assert request(transport, path=prefix + "index.html")[0] == 403
    finally:
        transport.close()

    # An assets-only desktop listener cannot answer, expose outer state, or serve
    # another invocation's selection. Its capability closes with its session.
    session = Session(None, lambda p: p, lambda v: "ok")
    local = remote.Transport(page, session, "", "", local=True)
    try:
        headers = [("Host", local.authority)]
        assert (
            request(local, path=prefix + "index.html", headers=headers)[1] == b"<h1>Original</h1>"
        )
        for endpoint in (local.path, local.path + "/state", "/other/files/index.html"):
            assert request(local, path=endpoint, headers=headers)[0] == 403
        assert request(local, path=prefix + "index.html", headers=[("Host", "wrong")])[0] == 403
        assert (
            request(
                local,
                path=local.path + "/action",
                method="POST",
                headers=headers,
                raw=b'{"kind":"cancel"}',
            )[0]
            == 403
        )
        assert not session.done.is_set()
    finally:
        local.close()
        session.close()

    other_bundle = load_bundle(str(tmp_path), "index.html", ["index.html"])
    other_page = build_page(
        validate_spec(
            {"verb": "html", "root": str(tmp_path), "entry": "index.html", "files": ["index.html"]}
        ),
        bundle=other_bundle,
        file_token="second-capability",
    )
    first_session = Session(None, lambda p: p, lambda v: "ok")
    second_session = Session(None, lambda p: p, lambda v: "ok")
    first = remote.Transport(page, first_session, "", "", local=True)
    second = remote.Transport(other_page, second_session, "", "", local=True)
    first_closed = False
    try:
        first_headers = [("Host", first.authority)]
        second_headers = [("Host", second.authority)]
        assert (
            request(first, path=first.files_path + "index.html", headers=first_headers)[1]
            == b"<h1>Original</h1>"
        )
        assert (
            request(second, path=second.files_path + "index.html", headers=second_headers)[1]
            == b"CHANGED"
        )
        assert (
            request(first, path=second.files_path + "index.html", headers=first_headers)[0] == 403
        )
        assert (
            request(second, path=first.files_path + "index.html", headers=second_headers)[0] == 403
        )
        first_session.settle(backend.Outcome(backend.CANCELLED))
        first.close()
        first_closed = True
        assert (
            request(second, path=second.files_path + "index.html", headers=second_headers)[1]
            == b"CHANGED"
        )
        assert not second_session.done.is_set()
    finally:
        if not first_closed:
            first.close()
        second.close()
        first_session.close()
        second_session.close()

    # Force backpressure while permitting each bounded write: the total transfer
    # exceeds a write timeout, but no individual chunk stalls for that duration.
    import socket

    original_get_request = remote._Server.get_request

    def small_send_buffer(server):
        connection, address = original_get_request(server)
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
        return connection, address

    monkeypatch.setattr(remote._Server, "get_request", small_send_buffer)
    monkeypatch.setattr(remote, "REQUEST_SECONDS", 0.5)
    data = b"z" * (8 * 1024 * 1024)
    (tmp_path / "large.png").write_bytes(data)
    large = load_bundle(str(tmp_path), "index.html", ["index.html", "large.png"])
    spec = validate_spec(
        {
            "verb": "html",
            "root": str(tmp_path),
            "entry": "index.html",
            "files": ["index.html", "large.png"],
        }
    )
    session = Session(None, lambda p: p, lambda v: "ok")
    page = build_page(spec, bundle=large, file_token="slow-capability")
    local = remote.Transport(page, session, "", "", local=True)
    connection = http.client.HTTPConnection("127.0.0.1", local.server.server_port, timeout=4)
    try:
        connection.request("GET", local.files_path + "large.png", headers={"Host": local.authority})
        response = connection.getresponse()
        received = bytearray()
        started = time.monotonic()
        while chunk := response.read(65536):
            received.extend(chunk)
            time.sleep(0.01)
        assert response.status == 200 and received == data
        assert time.monotonic() - started > remote.REQUEST_SECONDS
    finally:
        connection.close()
        local.close()
        session.close()


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize(
    "extension,kind", [("wav", "audio/wav"), ("mp4", "video/mp4"), ("webm", "video/webm")]
)
def test_selected_media_ranges_are_exact_private_and_invocation_scoped(
    tmp_path, local, extension, kind
):
    from fenric.html_bundle import load_bundle

    from .support import score_audio_document, wav_sample

    wav = (
        wav_sample()
        if extension == "wav"
        else (PROJECT / "docs/examples/video-demo" / f"sample.{extension}").read_bytes()
    )
    name = f"draft.{extension}"
    score = "\\version \"2.24.4\"\n{ c'4 d' e' }\n</pre><script>bad()</script>"
    original = score_audio_document(score)
    (tmp_path / "index.html").write_text(original)
    (tmp_path / name).write_bytes(wav)
    (tmp_path / "other.wav").write_bytes(b"unselected")
    bundle = load_bundle(str(tmp_path), "index.html", ["index.html", name])
    (tmp_path / name).write_bytes(b"changed after snapshot")
    spec = validate_spec(
        {
            "verb": "html",
            "root": str(tmp_path),
            "entry": "index.html",
            "files": ["index.html", name],
        }
    )
    page = build_page(spec, bundle=bundle, file_token="audio-capability")
    session = Session(60, lambda p: p, lambda v: "ok")
    transport = remote.Transport(page, session, HOST + ":8443", LOGIN, local=local)
    base = [("Host", transport.authority)]
    if not local:
        base += [
            ("X-Forwarded-Host", transport.authority),
            ("X-Forwarded-Proto", "https"),
            ("Tailscale-User-Login", LOGIN),
        ]
    path = transport.files_path + name
    try:
        status, data, headers = request(transport, path=path, headers=base)
        assert (status, data) == (200, wav)
        assert headers["Content-Type"] == kind
        assert headers["Content-Length"] == str(len(wav))
        assert headers["Accept-Ranges"] == "bytes"
        assert (
            headers["Cache-Control"] == "no-store"
            and headers["X-Content-Type-Options"] == "nosniff"
        )
        assert "media-src " + transport.origin + path + ";" in headers["Content-Security-Policy"]
        assert (
            "blob:" not in headers["Content-Security-Policy"].split("media-src ")[1].split(";")[0]
        )
        for value, start, end in [
            ("bytes=0-1", 0, 1),
            ("Bytes=0-1", 0, 1),
            ("bytes=44-99", 44, 99),
            ("bytes=44-", 44, len(wav) - 1),
            ("bytes=-16", len(wav) - 16, len(wav) - 1),
            ("bytes=0-99999999", 0, len(wav) - 1),
        ]:
            code, part, fields = request(transport, path=path, headers=base + [("Range", value)])
            assert code == 206 and part == wav[start : end + 1]
            assert fields["Content-Range"] == f"bytes {start}-{end}/{len(wav)}"
            assert int(fields["Content-Length"]) == len(part)
        for value in [
            "bytes",
            "bytes=99999999-",
            "bytes=7-2",
            "bytes=-0",
            "bytes=",
            "bytes=+1-2",
            "bytes=²-³",
            "bytes=" + "1" * 129 + "-",
        ]:
            code, part, fields = request(transport, path=path, headers=base + [("Range", value)])
            assert code == 416 and part == b""
            assert fields["Content-Range"] == f"bytes */{len(wav)}"
        assert (
            request(
                transport,
                path=path,
                headers=base + [("Range", "bytes=0-1"), ("Range", "bytes=2-3")],
            )[0]
            == 416
        )
        assert request(
            transport, path=path, headers=base + [("Range", "bytes=0-1"), ("If-Range", '"stale"')]
        )[:2] == (200, wav)
        code, part, fields = request(
            transport, path=path, method="HEAD", headers=base + [("Range", "bytes=0-1")]
        )
        assert code == 200 and part == b"" and fields["Content-Length"] == str(len(wav))
        for ignored in ("items=0-1", "bytes=0-1,3-4"):
            assert request(transport, path=path, headers=base + [("Range", ignored)])[:2] == (
                200,
                wav,
            )
        assert request(transport, path=transport.files_path + "other.wav", headers=base)[0] == 403
        assert (
            request(transport, path=transport.files_path + "%2e%2e/draft.wav", headers=base)[0]
            == 403
        )
        assert request(transport, path="/other-capability/files/draft.wav", headers=base)[0] == 403
        assert request(transport, path=path, headers=[("Host", "wrong")])[0] == 403
        if not local:
            wrong = [
                (k, "foreign@example.com" if k == "Tailscale-User-Login" else v) for k, v in base
            ]
            assert request(transport, path=path, headers=wrong)[0] == 403
        session._authority_deadline = time.monotonic() - 1
        assert request(transport, path=path, headers=base + [("Range", "bytes=0-1")])[0] == 403
        session._authority_deadline = None
        assert not session.state()["touched"]
        session.settle(backend.Outcome(backend.CANCELLED))
        assert request(transport, path=path, headers=base + [("Range", "bytes=0-1")])[0] == 403
    finally:
        transport.close()
        session.close()


def test_wav_selection_keeps_other_media_and_custom_policy_unchanged(tmp_path, monkeypatch):
    from fenric import html_bundle
    from fenric.sanitize import sanitize_html

    from .support import wav_sample

    with pytest.raises(ValueError):
        html_bundle.byte_range("bytes=١-٢", 100)

    (tmp_path / "index.html").write_text("<h1>Selected</h1>")
    (tmp_path / "draft.wav").write_bytes(wav_sample())
    bundle = html_bundle.load_bundle(str(tmp_path), "index.html", ["index.html", "draft.wav"])
    assert bundle.resources["draft.wav"].content_type == "audio/wav"
    assert "media-src 'none'" in html_bundle.document_policy("http://127.0.0.1/token/files/")
    assert sanitize_html('<audio controls src="x.wav"></audio><p>Safe</p>') == "<p>Safe</p>"
    for name in ("other.mp3", "other.flac", "../draft.wav", "link.wav"):
        if name == "link.wav":
            (tmp_path / name).symlink_to(tmp_path / "draft.wav")
        with pytest.raises(html_bundle.HtmlError):
            html_bundle.load_bundle(str(tmp_path), "index.html", ["index.html", name])
    hostile = "a b;connect-src *.wav"
    (tmp_path / hostile).write_bytes(b"wav")
    bundle = html_bundle.load_bundle(
        str(tmp_path), "index.html", ["index.html", "draft.wav", hostile]
    )
    policy = html_bundle.document_policy("http://127.0.0.1/token/files/", bundle)
    assert "a%20b%3Bconnect-src%20%2A.wav" in policy
    media = policy.split("media-src ")[1].split(";")[0]
    assert "draft.wav" in media and ";" not in media and "*" not in media
    for index in range(9):
        (tmp_path / f"{index}.wav").write_bytes(b"wav")
    with pytest.raises(html_bundle.HtmlError, match="media policy"):
        html_bundle.load_bundle(
            str(tmp_path), "index.html", ["index.html"] + [f"{i}.wav" for i in range(9)]
        )
    monkeypatch.setattr(html_bundle, "MAX_MEDIA_NAME_BYTES", 5)
    with pytest.raises(html_bundle.HtmlError, match="media policy"):
        html_bundle.load_bundle(str(tmp_path), "index.html", ["index.html", "draft.wav"])
    monkeypatch.setattr(html_bundle, "MAX_MEDIA_NAME_BYTES", 1024)
    monkeypatch.setattr(html_bundle, "MAX_FILE_BYTES", 16)
    with pytest.raises(html_bundle.HtmlError):
        html_bundle.load_bundle(str(tmp_path), "index.html", ["index.html", "draft.wav"])


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("extension", ["mp4", "webm"])
def test_film_sized_video_snapshot_ranges_and_type_specific_bounds(
    tmp_path, monkeypatch, local, extension
):
    from fenric import html_bundle

    assert html_bundle.MAX_FILE_BYTES == 16 * 1024 * 1024
    assert html_bundle.MAX_VIDEO_BYTES == 64 * 1024 * 1024
    assert html_bundle.MAX_TOTAL_BYTES == 128 * 1024 * 1024
    size = 23_957_405  # Synthetic bytes matching a short-film review use case.
    name = f"selected.{extension}"
    video = tmp_path / name
    with video.open("wb") as stream:
        stream.write(b"synthetic-start")
        stream.truncate(size)
        stream.seek(size - 13)
        stream.write(b"synthetic-end")
    (tmp_path / "index.html").write_text(f'<video controls src="{name}"></video>')
    bundle = html_bundle.load_bundle(str(tmp_path), "index.html", ["index.html", name])
    assert len(bundle.resources[name].data) == size
    video.write_bytes(b"changed after snapshot")
    spec = validate_spec(
        {
            "verb": "html",
            "root": str(tmp_path),
            "entry": "index.html",
            "files": ["index.html", name],
        }
    )
    page = build_page(spec, bundle=bundle, file_token="video-capability")
    session = Session(60, lambda p: p, lambda v: "ok")
    transport = remote.Transport(page, session, HOST + ":8443", LOGIN, local=local)
    headers = [("Host", transport.authority)]
    if not local:
        headers += [
            ("X-Forwarded-Host", transport.authority),
            ("X-Forwarded-Proto", "https"),
            ("Tailscale-User-Login", LOGIN),
        ]
    try:
        for byte_request in ["bytes=0-13", "bytes=16777216-16777231", "bytes=-13"]:
            start, end = html_bundle.byte_range(byte_request, size)
            code, body, fields = request(
                transport,
                path=transport.files_path + name,
                headers=headers + [("Range", byte_request)],
            )
            assert code == 206 and body == bundle.resources[name].data[start : end + 1]
            assert fields["Content-Range"] == f"bytes {start}-{end}/{size}"
            assert fields["Cache-Control"] == "no-store"
            assert fields["X-Content-Type-Options"] == "nosniff"
    finally:
        transport.close()
        session.close()
    for suffix, bound in [
        (extension, html_bundle.MAX_VIDEO_BYTES),
        ("wav", html_bundle.MAX_FILE_BYTES),
    ]:
        filename = f"oversized.{suffix}"
        with (tmp_path / filename).open("wb") as stream:
            stream.truncate(bound + 1)
        with pytest.raises(html_bundle.HtmlError):
            html_bundle.load_bundle(str(tmp_path), "index.html", ["index.html", filename])
    # Exercise the inclusive video boundary without allocating another 64 MiB.
    monkeypatch.setattr(html_bundle, "MAX_VIDEO_BYTES", 32)
    video.write_bytes(b"x" * 32)
    assert (
        len(
            html_bundle.load_bundle(str(tmp_path), "index.html", ["index.html", name])
            .resources[name]
            .data
        )
        == 32
    )
    monkeypatch.setattr(
        html_bundle, "MAX_TOTAL_BYTES", (tmp_path / "index.html").stat().st_size + 31
    )
    with pytest.raises(html_bundle.HtmlError, match="size limit"):
        html_bundle.load_bundle(str(tmp_path), "index.html", ["index.html", name])


def test_mixed_video_audio_policy_is_combined_exact_and_bounded(tmp_path):
    from fenric import html_bundle

    (tmp_path / "index.html").write_text("<p>Selected media</p>")
    names = [f"{i}.{['wav', 'mp4', 'webm'][i % 3]}" for i in range(9)]
    for name in names:
        (tmp_path / name).write_bytes(b"media")
    bundle = html_bundle.load_bundle(str(tmp_path), "index.html", ["index.html"] + names[:8])
    prefix = "https://fixture.invalid/private/files/"
    media = html_bundle.document_policy(prefix, bundle).split("media-src ")[1].split(";")[0]
    assert media.split() == [prefix + name for name in names[:8]]
    with pytest.raises(html_bundle.HtmlError, match="media policy"):
        html_bundle.load_bundle(str(tmp_path), "index.html", ["index.html"] + names)


def test_remote_desktop_race_stores_once_and_replays(tailnet, tmp_path, capfd):
    sink = tmp_path / "sink"
    command = tmp_path / "store.py"
    command.write_text(
        "import pathlib,sys\np=pathlib.Path(sys.argv[1])\n"
        "p.open('a').write(sys.stdin.read()+'\\n')\n"
    )
    spec = {
        "verb": "secret",
        "fields": ["KEY"],
        "store": shlex.join([sys.executable, str(command), str(sink)]),
    }
    renderer, transport, thread, answers, statuses = dialog(tailnet, spec)
    markers = [str(uuid.uuid4()) for _ in range(5)]
    barrier = threading.Barrier(5)

    def submit(index):
        payload = {"action": "ok", "values": {"f0": f"{SENTINEL}-{index}"}}
        barrier.wait()
        if index == 0:
            renderer.session.submit(payload, native=True)
            return
        return request(
            transport,
            method="POST",
            path=transport.path + "/action",
            action={"kind": "submit", "payload": payload},
            marker=markers[index],
        )

    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(submit, range(5)))
        assert all(
            result is None or json.loads(result[1])["status"] in (None, "ok") for result in results
        )
        assert renderer.session.done.wait(1)
        stored = sink.read_text().splitlines()
        assert len(stored) == 1 and stored[0] in [f"{SENTINEL}-{i}" for i in range(5)]
        winner = int(stored[0].rsplit("-", 1)[1])
        for index in range(1, 5):
            replay = request(
                transport,
                method="POST",
                path=transport.path + "/action",
                action={
                    "kind": "submit",
                    "payload": {"action": "ok", "values": {"f0": f"{SENTINEL}-{index}"}},
                },
                marker=markers[index],
            )
            state = json.loads(replay[1])
            assert state["status"] == "ok" and state["settled_elsewhere"] is (index != winner)
        assert sink.read_text().splitlines() == stored
    finally:
        end(renderer, thread)
    assert answers[0].status == "ok" and answers[0].value is None
    assert renderer.session.outcome.payload is None and len(statuses) == 1
    captured = capfd.readouterr()
    assert SENTINEL not in captured.out + captured.err + json.dumps(statuses)


def test_visits_touch_timeout_and_caller_cancel_share_clock(tailnet, monkeypatch):
    # The dialog clock must outlast remote setup on a loaded machine; every bound below keeps
    # its original proportion to the dialog timeout.
    monkeypatch.setattr(backend, "HARD_LIMIT_SECONDS", 6.0)
    monkeypatch.setattr(backend, "SAFETY_NET_SECONDS", 0.02)
    monkeypatch.setattr(backend, "POLL_SECONDS", 0.01)
    cancel = threading.Event()
    renderer, transport, thread, answers, _ = dialog(
        tailnet, {**CONFIRM, "timeout": 2.4}, cancel=cancel
    )
    try:
        before = renderer.session.state()["remaining"]
        for _ in range(2):
            assert request(transport)[0] == 200
        shared = json.loads(request(transport, path=transport.path + "/state")[1])
        assert shared["touched"] is False and 0 < shared["remaining"] <= before
        assert (
            request(
                transport, method="POST", path=transport.path + "/action", action={"kind": "touch"}
            )[0]
            == 200
        )
        time.sleep(max(0, renderer.session.started + 2.43 - time.monotonic()))
        assert not renderer.session.done.is_set()
        assert renderer.session.state()["touched"] is True
        assert (
            request(
                transport, method="POST", path=transport.path + "/action", action={"kind": "expire"}
            )[0]
            == 200
        )
        assert not renderer.session.done.is_set()
        cancel.set()
        assert renderer.session.done.wait(0.2)
    finally:
        end(renderer, thread)
    assert answers[0].status == "cancelled"
    renderer, _, thread, answers, _ = dialog(tailnet, {**CONFIRM, "timeout": 2.4})
    assert renderer.session.done.wait(3.2)
    end(renderer, thread)
    assert answers[0].detail == "timed out"


def test_signal_wakeup_cancels_while_main_thread_is_in_native_call(tmp_path):
    with CallerSignals() as untouched:
        assert not untouched.cancel.is_set()
    assert not untouched.cancel.is_set()
    assert not untouched._thread.is_alive()
    marker = tmp_path / "cancelled"
    program = """
import ctypes, os, pathlib, signal, threading, time
from fenric.session import CallerSignals, Session
with CallerSignals() as signals:
    session=Session(None,lambda value:value,lambda value:'ok',signals.cancel)
    session.start()
    def observe():
        session.done.wait(3)
        pathlib.Path(MARKER).write_text(session.state()['status'])
    threading.Thread(target=observe,daemon=True).start()
    print('ready',flush=True)
    signal.siginterrupt(signal.SIGTERM, False)
    reader,writer=os.pipe()
    def release():
        time.sleep(.8)
        os.write(writer,b'x')
    threading.Thread(target=release,daemon=True).start()
    ctypes.CDLL(None).read(reader,ctypes.create_string_buffer(1),1)
    session.close()
""".replace("MARKER", repr(str(marker)))
    child = subprocess.Popen(
        [sys.executable, "-c", program],
        cwd=PROJECT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        time.sleep(0.05)
        assert child.poll() is None and not marker.exists()
        os.kill(child.pid, signal.SIGTERM)
        wait_for(marker.exists, 0.4)
        assert marker.read_text() == "cancelled" and child.poll() is None
        assert child.wait(timeout=3) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=3)


def test_parent_death_stops_owned_foreground_serve(tailnet, tmp_path):
    directory, config = tailnet
    guard = PROJECT / "fenric/serve_guard.py"
    program = """
import pathlib,subprocess,sys,time
child=subprocess.Popen(ARGS,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
pathlib.Path(PID).write_text(str(child.pid))
while True: time.sleep(1)
""".replace(
        "ARGS",
        repr(
            [
                sys.executable,
                str(guard),
                config["tailscale"],
                "serve",
                "--https=8443",
                "--yes",
                "http://127.0.0.1:12345",
            ]
        ),
    ).replace("PID", repr(str(tmp_path / "guard-pid")))
    parent = subprocess.Popen([sys.executable, "-c", program])
    try:
        wait_for(lambda: (directory / "8443.json").exists())
        child_pid = json.loads((directory / "8443.json").read_text())["pid"]
        os.kill(child_pid, 0)
        parent.kill()
        parent.wait(timeout=2)
        wait_for(lambda: not (directory / "8443.json").exists())

        def gone():
            try:
                os.kill(child_pid, 0)
                return False
            except ProcessLookupError:
                return True

        wait_for(gone)
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=2)
        pid_file = tmp_path / "guard-pid"
        if pid_file.exists():
            mapping_file = directory / "8443.json"
            own_pids = [int(pid_file.read_text())]
            if mapping_file.exists():
                own_pids.insert(0, json.loads(mapping_file.read_text())["pid"])
            for own_pid in own_pids:
                try:
                    os.kill(own_pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            wait_for(lambda: not mapping_file.exists())


def test_ordinary_config_never_reads_native_or_starts_legacy(tailnet, monkeypatch, capfd):
    import socket

    directory, config = tailnet
    original = remote.config_path(native=True).read_bytes()
    process_calls, socket_calls = [], []
    original_popen, original_socket = remote.subprocess.Popen, socket.socket

    def observed_popen(*args, **kwargs):
        process_calls.append(args[0])
        return original_popen(*args, **kwargs)

    def observed_socket(*args, **kwargs):
        socket_calls.append(args)
        return original_socket(*args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(remote.subprocess, "Popen", observed_popen)
        scoped.setattr(socket, "socket", observed_socket)
        remote.off()
        statuses = []
        assert run(CONFIRM, backend=submits("yes"), remote_status=statuses.append).value is True
        assert statuses[0]["reason"] == "disabled"
        remote.config_path().unlink()
        statuses.clear()
        assert run(CONFIRM, backend=submits("yes"), remote_status=statuses.append).value is True
        assert statuses[0]["reason"] == "not configured"
        assert process_calls == [] and socket_calls == []
        assert not (directory / "calls").exists()
    # The ordinary file is absent: even valid native configuration is not a fallback.
    assert remote.read_config() is None
    assert remote.read_config(native=True) == config
    statuses = []
    assert run(CONFIRM, backend=submits("yes"), remote_status=statuses.append).value is True
    assert statuses[0]["reason"] == "not configured"
    assert not (directory / "calls").exists()
    remote._save(config)
    with pytest.raises(remote.RemoteError, match="legacy standalone configuration unsupported"):
        remote.read_config()
    assert main(["remote", "status"]) == 3
    assert remote.config_path(native=True).read_bytes() == original
    for restriction in ({}, {"config": config}):
        instance = remote.Remote(
            build_page(validate_spec(CONFIRM)),
            Session(60, lambda value: value, lambda value: "ok"),
            **restriction,
        )
        instance.start()
        try:
            wait_for(lambda: instance.status is not None)
            assert instance.status["status"] == "unavailable" and instance.status["url"] is None
            assert instance.status["reason"].startswith(
                "legacy standalone configuration unsupported"
            )
        finally:
            instance.close()
    assert not (directory / "calls").exists()
    remote.off()
    assert remote.read_config() == {"enabled": False}
    assert remote.config_path(native=True).read_bytes() == original
    remote.config_path().write_text('{"enabled":true,"enabled":false}')
    with pytest.raises(remote.RemoteError, match="configuration error"):
        remote.read_config()


@pytest.mark.parametrize(
    "mutation,expected",
    [
        ({"BackendState": "Stopped"}, "tailnet unavailable"),
        ({"Self": {"Tags": ["tag:test"]}}, "owner unavailable"),
        ({"CertDomains": []}, "HTTPS unavailable"),
    ],
)
def test_native_legacy_identity_validation_unchanged(tailnet, mutation, expected):
    directory, config = tailnet
    info = json.loads((directory / "info.json").read_text())
    info.update(mutation)
    (directory / "info.json").write_text(json.dumps(info))
    statuses = []

    class AwaitStatus:
        def show(self, page, session):
            wait_for(lambda: bool(statuses))
            return backend.Outcome(backend.SUBMITTED, {"action": "yes", "values": {}})

    assert (
        run(CONFIRM, backend=AwaitStatus(), remote_status=statuses.append, _https_only=True).value
        is True
    )
    assert statuses == [{"status": "unavailable", "url": None, "reason": expected}]


def test_native_legacy_status_failure_does_not_block_desktop(tailnet, monkeypatch):
    directory, config = tailnet
    # Preserve the short hung-query bound independently of the loaded-machine setup budget.
    monkeypatch.setattr(remote, "SETUP_SECONDS", 0.8)
    statuses = []

    class AwaitStatus:
        def show(self, page, session):
            wait_for(lambda: bool(statuses))
            return backend.Outcome(backend.SUBMITTED, {"action": "yes", "values": {}})

    (directory / "hang").touch()
    try:
        started = time.monotonic()
        assert (
            run(
                CONFIRM,
                backend=AwaitStatus(),
                remote_status=statuses.append,
                _https_only=True,
            ).value
            is True
        )
        assert len(statuses) == 1 and statuses[0]["reason"] == "tailscale unavailable"
        assert time.monotonic() - started < 2
    finally:
        (directory / "hang").unlink()
    save_native_fixture(dict(config, tailscale=str(directory / "missing")))
    statuses.clear()
    assert (
        run(CONFIRM, backend=AwaitStatus(), remote_status=statuses.append, _https_only=True).value
        is True
    )
    assert len(statuses) == 1 and statuses[0]["reason"] == "tailscale unavailable"


def test_announcement_and_concurrent_ports_preserve_owned_lifecycle(tailnet, tmp_path, monkeypatch):
    directory, config = tailnet
    announce = tmp_path / "announce.py"
    delivered = tmp_path / "announced"
    announce.write_text(
        "import pathlib,sys\npathlib.Path(sys.argv[1]).write_text(sys.stdin.read())\n"
    )
    config["announce"] = [sys.executable, str(announce), str(delivered)]
    config["grace"] = 0.15
    save_native_fixture(config)
    first, first_url, first_thread, _, _ = dialog(tailnet)
    try:
        first.session.touch()
        second, second_url, second_thread, _, _ = dialog(tailnet)
        try:
            assert first_url.authority != second_url.authority
            wait_for(delivered.exists)
            assert delivered.read_text() == second_url.origin + second_url.path
            assert len(list(directory.glob("8*.json"))) == 2
        finally:
            end(second, second_thread)
        assert len(list(directory.glob("8*.json"))) == 1
    finally:
        end(first, first_thread)

    # A natural announcement exit can win after close checks liveness.
    # Inject its refusal at the signal boundary after the real child finishes.
    pid_file, release = tmp_path / "announce-pid", tmp_path / "announce-exit"
    finished = tmp_path / "announce-finished"
    announce.write_text(
        "import os,pathlib,sys,time\n"
        "sys.stdin.read()\npathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\n"
        "while not pathlib.Path(sys.argv[2]).exists(): time.sleep(.01)\n"
        "pathlib.Path(sys.argv[3]).touch()\n"
    )
    config["announce"] = [sys.executable, str(announce), str(pid_file), str(release), str(finished)]
    config["grace"] = 0
    save_native_fixture(config)
    original_signal = os.killpg
    crossed = threading.Event()

    def raced_signal(group, number):
        if pid_file.exists() and group == int(pid_file.read_text()) and number == signal.SIGINT:
            if not crossed.is_set():
                crossed.set()
                release.touch()

                # The child writes this immediately before exiting. Emulate
                # the OS's exited-group refusal at the signal boundary, rather
                # than probing a departed process group under the test sandbox.
                wait_for(finished.exists)
                raise ProcessLookupError
        return original_signal(group, number)

    monkeypatch.setattr(os, "killpg", raced_signal)
    sink = tmp_path / "announcement-race.env"
    renderer, _, thread, answers, _ = dialog(
        tailnet, {"verb": "secret", "fields": ["KEY"], "into": str(sink)}
    )
    try:
        wait_for(lambda: pid_file.exists() and pid_file.read_text().isdigit())
        renderer.session.submit({"action": "ok", "values": {"f0": "made-up-value"}}, native=True)
        thread.join(6)
        assert not thread.is_alive() and crossed.is_set()
        assert len(answers) == 1 and answers[0].status == "ok"
        assert sink.read_text() == "KEY=made-up-value\n"
    finally:
        release.touch()
        end(renderer, thread)


def test_destination_display_and_retarget_refusal(tmp_path):
    first, other, link = tmp_path / "one.env", tmp_path / "two.env", tmp_path / "linked.env"
    first.write_text("KEY=old\n")
    other.write_text("KEY=other\n")
    link.symlink_to(first)

    class Retarget:
        def show(self, page, session):
            assert str(first.resolve()) in page.html and "FILE</span>" in page.html
            assert "Existing file" in page.html and "dotenv" in page.html
            link.unlink()
            link.symlink_to(other)
            return backend.Outcome(backend.SUBMITTED, {"action": "ok", "values": {"f0": SENTINEL}})

    result = run({"verb": "secret", "fields": ["KEY"], "into": str(link)}, backend=Retarget())
    assert result.exit_code == 3 and "resolution changed" in result.detail
    assert first.read_text() == "KEY=old\n" and other.read_text() == "KEY=other\n"
    renderer = submits(f0="")
    spec = {
        "verb": "secret",
        "fields": ["KEY"],
        "store": shlex.join([sys.executable, "-c", "pass"]),
        "store_label": "<img src=x>Vault",
    }
    assert run(spec, backend=renderer).status == "ok"
    markup = renderer.pages[0].html
    assert "COMMAND</span>" in markup and 'class="generated-description"' in markup
    assert "“&lt;img src=x&gt;Vault”" in markup and str(Path(sys.executable).absolute()) in markup
    assert validate_spec(spec).fields["store_label"] == "<img src=x>Vault"


def test_secret_failures_and_malformed_posts_never_echo_or_repeat(tailnet, tmp_path, capfd):
    invoked = tmp_path / "invoked"
    script = tmp_path / "refuse.py"
    script.write_text(
        "import pathlib,sys\np=pathlib.Path(sys.argv[1])\np.open('a').write('called\\n')\n"
        "print(sys.stdin.read())\nsys.exit(1)\n"
    )
    spec = {
        "verb": "secret",
        "fields": ["KEY"],
        "store": shlex.join([sys.executable, str(script), str(invoked)]),
    }
    status_file = tmp_path / "status.json"
    renderer, transport, thread, answers, _ = dialog(tailnet, spec, status_file=status_file)
    try:
        malformed = {"kind": "submit", "payload": {"action": SENTINEL, "values": {}}}
        assert (
            request(transport, method="POST", path=transport.path + "/action", action=malformed)[0]
            == 403
        )
        assert not renderer.session.done.is_set() and not invoked.exists()
        action = {"kind": "submit", "payload": {"action": "ok", "values": {"f0": SENTINEL}}}
        code, data, _ = request(
            transport, method="POST", path=transport.path + "/action", action=action
        )
        assert code == 200 and json.loads(data)["status"] == "error"
        assert SENTINEL.encode() not in data and invoked.read_text() == "called\n"
        code, replay, _ = request(
            transport, method="POST", path=transport.path + "/action", action=action
        )
        assert code == 200 and json.loads(replay)["status"] == "error"
        assert invoked.read_text() == "called\n"
    finally:
        end(renderer, thread)
    assert answers[0].exit_code == 3 and answers[0].value is None
    output = capfd.readouterr()
    assert SENTINEL not in output.out + output.err + status_file.read_text() + repr(answers)
