"""Cut a sandbox off from the host, the local network and other containers; the internet stays reachable.

Docker gives a container a route to everything the host can reach. On Docker Desktop that includes services
listening on the host's own 127.0.0.1 (host.docker.internal): NightShift's web app, its Postgres. This adds
"unreachable" routes for every private range, leaving only the DNS servers the container was given.

Runs once per sandbox, before any repo code, in a helper container that shares the sandbox's network and has
the one capability it needs (NET_ADMIN); the sandbox has none, so nothing in it can undo this. Routes are set
with plain ioctls because the base image has no `ip` or `iptables`. Standard library only.
"""

from __future__ import annotations

import errno
import fcntl
import ipaddress
import socket
import struct

SIOCADDRT = 0x890B
RTF_UP, RTF_GATEWAY, RTF_HOST, RTF_REJECT = 0x1, 0x2, 0x4, 0x200
# Private, carrier-grade NAT (also Tailscale), link-local (also cloud metadata), benchmarking and multicast
BLOCKED = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16", "198.18.0.0/15",
           "224.0.0.0/4")  # fmt: skip


def connected_and_gateway(table: str) -> tuple[list[ipaddress.IPv4Network], str | None]:
    """The networks the container is directly on, and its default gateway, from /proc/net/route."""
    networks, gateway = [], None
    for line in table.splitlines()[1:]:
        _, dest, via, flags, _, _, _, mask, *_ = line.split()
        dest, via, mask = (socket.inet_ntoa(struct.pack("=I", int(x, 16))) for x in (dest, via, mask))
        if int(flags, 16) & RTF_GATEWAY:
            if mask == "0.0.0.0":
                gateway = via
        elif not int(flags, 16) & RTF_REJECT:
            networks.append(ipaddress.IPv4Network(f"{dest}/{mask}"))
    return networks, gateway


def dns_servers(resolv: str) -> list[str]:
    """The IPv4 DNS servers in resolv.conf that are not inside the container itself."""
    found = [line.split()[1] for line in resolv.splitlines() if line.startswith("nameserver ") and ":" not in line]
    return [a for a in found if not ipaddress.IPv4Address(a).is_loopback]


def blocked_networks(connected: list[ipaddress.IPv4Network]) -> list[ipaddress.IPv4Network]:
    """What to make unreachable. The container's own network (the gateway is the host; the rest is other
    containers) already has a route, so each half of it gets a more specific one, which wins. The gateway still
    works as the next hop to the internet."""
    return [ipaddress.IPv4Network(b) for b in BLOCKED] + [half for n in connected for half in n.subnets()]


def _address(ip: str) -> bytes:
    return struct.pack("=HH4s8x", socket.AF_INET, 0, socket.inet_aton(ip))


def add_route(sock: socket.socket, network: ipaddress.IPv4Network, flags: int, gateway: str = "0.0.0.0") -> None:
    """One route, as the kernel's `struct rtentry` (64-bit)."""
    entry = struct.pack(
        "@L16s16s16sHhLPhPLLH", 0, _address(str(network.network_address)), _address(gateway),
        _address(str(network.netmask)), RTF_UP | flags, 0, 0, 0, 0, 0, 0, 0, 0,
    )  # fmt: skip
    try:
        fcntl.ioctl(sock, SIOCADDRT, entry)
    except OSError as e:
        if e.errno != errno.EEXIST:
            raise


def block_ipv6() -> None:
    """All of IPv6 but the container's own ::1, when it has any other address."""
    try:
        with open("/proc/net/if_inet6") as f:
            if all(line.split()[-1] == "lo" for line in f):
                return
    except FileNotFoundError:  # no IPv6 here
        return
    with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock:
        for net in ("::/1", "8000::/1", "fe80::/65", "fe80::8000:0:0:0/65"):
            n = ipaddress.IPv6Network(net)
            entry = struct.pack("@16s16s16sIHHILIi", n.network_address.packed, bytes(16), bytes(16), 0, n.prefixlen, 0,
                                1, 0, RTF_UP | RTF_REJECT, socket.if_nametoindex("lo"))  # fmt: skip
            try:
                fcntl.ioctl(sock, SIOCADDRT, entry)
            except OSError as e:
                if e.errno != errno.EEXIST:
                    raise


def main() -> None:
    with open("/proc/net/route") as f:
        connected, gateway = connected_and_gateway(f.read())
    with open("/etc/resolv.conf") as f:
        servers = dns_servers(f.read())
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        for server in servers if gateway else []:
            add_route(sock, ipaddress.IPv4Network(f"{server}/32"), RTF_GATEWAY | RTF_HOST, gateway or "")
        for network in blocked_networks(connected):
            add_route(sock, network, RTF_REJECT)
    block_ipv6()


if __name__ == "__main__":
    main()
