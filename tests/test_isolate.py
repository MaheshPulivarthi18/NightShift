"""A sandbox reaches the internet but not the machine it runs on."""

from __future__ import annotations

import http.server
import ipaddress
import subprocess
import sys
import threading

import pytest
from test_sandbox import pytestmark as needs_docker

from nightshift.sandbox import docker
from nightshift.sandbox.docker import Sandbox, SandboxError, _docker
from nightshift.sandbox.inside import isolate

ROUTES = """Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
eth0\t00000000\t010011AC\t0003\t0\t0\t0\t00000000\t0\t0\t0
eth0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0
"""
FETCH = "import sys,urllib.request as u; print(u.urlopen(sys.argv[1], timeout=5).read().decode()[:20])"


def test_what_is_blocked() -> None:
    connected, gateway = isolate.connected_and_gateway(ROUTES)
    assert (connected, gateway) == ([ipaddress.IPv4Network("172.17.0.0/16")], "172.17.0.1")
    blocked = isolate.blocked_networks(connected)
    for ip in ("192.168.65.254", "172.17.0.1", "172.17.200.9", "10.1.2.3", "169.254.169.254", "100.100.1.1"):
        assert any(ipaddress.IPv4Address(ip) in n for n in blocked), ip
    assert not any(ipaddress.IPv4Address("140.82.112.3") in n for n in blocked)  # GitHub
    # the container's own network has a route already: only a more specific one beats it
    assert ipaddress.IPv4Network("172.17.0.0/17") in blocked


def test_dns_servers_outside_the_container() -> None:
    assert isolate.dns_servers("nameserver 192.168.65.7\nnameserver ::1\nnameserver 127.0.0.11\n") == ["192.168.65.7"]


@needs_docker
async def test_the_host_is_out_of_reach_and_the_internet_is_not() -> None:
    # Docker Desktop hands a container the host's loopback; on Linux the host is the bridge's gateway
    inspect = ["docker", "network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}"]
    gateway = subprocess.run(inspect, capture_output=True, text=True).stdout.strip()
    bind, name = ("127.0.0.1", "host.docker.internal") if sys.platform == "darwin" else (gateway, gateway)

    class Hello(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"the host")

        def log_message(self, *_: object) -> None:
            return None

    with http.server.ThreadingHTTPServer((bind, 0), Hello) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://{name}:{server.server_port}/"
        try:
            plain = await _docker("run", "--rm", docker.get_settings().sandbox_image, "python", "-c", FETCH, url)
            assert "the host" in plain.stdout, plain.tail()  # without isolation it is reachable: the test is real
            async with await Sandbox.start() as box:
                res = await box.exec(f"python -c '{FETCH}' {url}", workdir="/work")
                assert not res.ok and "the host" not in res.stdout
                assert "unreachable" in res.stderr or "No route to host" in res.stderr, res.tail()
                out = await box.exec("git ls-remote https://github.com/octocat/Hello-World HEAD", workdir="/work")
                assert out.ok, out.tail()
                local = "python -m http.server 8123 --bind 127.0.0.1 >/dev/null 2>&1 & sleep 1; "
                assert (await box.exec(f"{local} python -c '{FETCH}' http://127.0.0.1:8123/", workdir="/tmp")).ok
        finally:
            server.shutdown()


@needs_docker
async def test_a_sandbox_that_cannot_be_isolated_does_not_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker, "TOOLS_PYTHON", "/bin/false")
    names: list[str] = []
    real = Sandbox.remove

    async def remove(self: Sandbox) -> None:
        names.append(self.name)
        await real(self)

    monkeypatch.setattr(Sandbox, "remove", remove)
    with pytest.raises(SandboxError, match="Could not cut the sandbox off"):
        await Sandbox.start()
    left = await _docker("ps", "-aq", "--filter", f"name={names[0]}")
    assert left.ok and not left.stdout.strip()
