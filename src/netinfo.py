# netinfo.py
#
# Copyright 2026 ZingyTomato
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: GPL-3.0-or-later

import ipaddress
import random
import socket
import struct
import time


def _encode_dns_name(name):
    out = b""
    for label in name.split("."):
        out += bytes([len(label)]) + label.encode()
    return out + b"\x00"


def _decode_dns_name(data, offset):
    labels = []
    jumped = False
    resume_at = offset
    steps = 0
    while steps < 128:
        steps += 1
        length = data[offset]
        if length == 0:
            offset += 1
            break
        if (length & 0xC0) == 0xC0:
            pointer = ((length & 0x3F) << 8) | data[offset + 1]
            if not jumped:
                resume_at = offset + 2
            offset = pointer
            jumped = True
            continue
        offset += 1
        labels.append(data[offset:offset + length].decode(errors="replace"))
        offset += length
    return ".".join(labels), (resume_at if jumped else offset)


def _build_dns_query(qname_encoded, qtype, qclass):
    txid = random.randint(0, 0xFFFF)
    header = struct.pack(">HHHHHH", txid, 0x0000, 1, 0, 0, 0)
    return header + qname_encoded + struct.pack(">HH", qtype, qclass)


def _udp_exchange(packet, addr, timeout=0.4, expect_from=None):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout)
    try:
        sock.sendto(packet, addr)
        while True:
            try:
                data, from_addr = sock.recvfrom(4096)
            except socket.timeout:
                return
            if expect_from and from_addr[0] != expect_from:
                continue
            yield data
    finally:
        sock.close()


def resolve_mdns_hostname(ip, timeout=0.4):
    """Query mDNS for the reverse (PTR) name of an IP. Returns hostname or None."""
    reversed_name = ".".join(reversed(ip.split("."))) + ".in-addr.arpa"
    packet = _build_dns_query(_encode_dns_name(reversed_name), 12, 0x8001)

    try:
        replies = _udp_exchange(packet, ("224.0.0.251", 5353), timeout, expect_from=ip)
        try:
            for data in replies:
                ancount = struct.unpack_from(">H", data, 6)[0]
                if ancount < 1:
                    continue

                offset = 12
                _, offset = _decode_dns_name(data, offset)
                offset += 4

                for _ in range(ancount):
                    _, offset = _decode_dns_name(data, offset)
                    rtype, _, _, rdlength = struct.unpack_from(">HHIH", data, offset)
                    offset += 10
                    if rtype == 12:
                        name, _ = _decode_dns_name(data, offset)
                        return name.rstrip(".") or None
                    offset += rdlength
        finally:
            replies.close()
    except Exception:
        return None
    return None


def _encode_netbios_query_name():
    raw = b"*" + b"\x00" * 15
    encoded = "".join(chr((b >> 4) + 0x41) + chr((b & 0xF) + 0x41) for b in raw)
    return bytes([32]) + encoded.encode() + b"\x00"


def resolve_netbios_name(ip, timeout=0.4):
    """Query NBNS (NetBIOS Node Status) for the host's name. Returns name or None."""
    packet = _build_dns_query(_encode_netbios_query_name(), 0x21, 0x01)

    try:
        replies = _udp_exchange(packet, (ip, 137), timeout)
        try:
            for data in replies:
                qdcount, ancount = struct.unpack_from(">HH", data, 4)
                offset = 12
                for _ in range(qdcount):
                    _, offset = _decode_dns_name(data, offset)
                    offset += 4  # QTYPE and QCLASS
                for _ in range(ancount):
                    _, offset = _decode_dns_name(data, offset)
                    if offset + 10 > len(data):
                        return None
                    rtype, _, _, rdlength = struct.unpack_from(">HHIH", data, offset)
                    offset += 10
                    rdata_end = offset + rdlength
                    if rdata_end > len(data):
                        return None
                    if rtype != 0x21 or offset >= rdata_end:
                        offset = rdata_end
                        continue

                    num_names = data[offset]
                    offset += 1
                    fallback = None
                    for _ in range(num_names):
                        if offset + 18 > rdata_end:
                            break
                        raw_name = data[offset:offset + 15]
                        suffix = data[offset + 15]
                        flags = struct.unpack_from(">H", data, offset + 16)[0]
                        offset += 18

                        name = raw_name.decode("ascii", errors="replace").strip("\x00 ")
                        if not name or name == "*":
                            continue
                        is_group = bool(flags & 0x8000)
                        if suffix == 0x00 and not is_group:
                            return name
                        if fallback is None:
                            fallback = name
                    if fallback:
                        return fallback
                    offset = rdata_end
        finally:
            replies.close()
    except Exception:
        return None
    return None


def resolve_hostname(ip):
    """Try reverse DNS, then mDNS, then NetBIOS."""
    try:
        return socket.gethostbyaddr(ip)[0]
    except Exception:
        pass

    name = resolve_mdns_hostname(ip)
    if name:
        return name

    return resolve_netbios_name(ip)


def local_ip_via_udp_probe():
    """Find the local address used for outbound traffic."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(1)
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]


def default_route_from_proc_route():
    """Read (interface, default gateway) from the kernel route table."""
    with open('/proc/net/route') as f:
        lines = f.readlines()[1:]
    for line in lines:
        parts = line.split()
        if len(parts) < 3:
            continue
        iface, destination, gateway = parts[0], parts[1], parts[2]
        if destination == '00000000' and gateway != '00000000':
            packed = struct.pack('<L', int(gateway, 16))
            return iface, socket.inet_ntoa(packed)
    return None, None


def default_gateway_from_proc_route():
    """Read the default gateway from the kernel route table."""
    return default_route_from_proc_route()[1]


def _gateway_mac_from_proc_arp(gateway_ip):
    """Return a complete ARP entry for the gateway, or None."""
    try:
        with open('/proc/net/arp') as f:
            lines = f.readlines()[1:]
    except OSError:
        return None
    for line in lines:
        parts = line.split()
        if len(parts) < 4 or parts[0] != gateway_ip:
            continue
        try:
            flags = int(parts[2], 16)
        except ValueError:
            continue
        mac = parts[3].lower()
        if flags & 0x2 and mac != "00:00:00:00:00:00":
            return mac
    return None


def resolve_gateway_mac(gateway_ip, timeout=0.4):
    """Resolve the gateway MAC, prompting the kernel to populate its ARP entry."""
    if not gateway_ip:
        return None
    mac = _gateway_mac_from_proc_arp(gateway_ip)
    if mac:
        return mac
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(b"\x00", (gateway_ip, 9))
    except OSError:
        pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        mac = _gateway_mac_from_proc_arp(gateway_ip)
        if mac:
            return mac
        time.sleep(0.05)
    return None


def _local_subnet():
    """Return (local_ip, gateway_ip, interface, local_subnet) for the outbound interface."""
    local_ip = None
    try:
        local_ip = local_ip_via_udp_probe()
    except OSError:
        pass
    interface = None
    gateway_ip = None
    try:
        interface, gateway_ip = default_route_from_proc_route()
    except (OSError, ValueError):
        pass
    subnet = None
    if local_ip:
        subnet = ipaddress.IPv4Network(f"{local_ip}/24", strict=False)
    elif gateway_ip:
        subnet = ipaddress.IPv4Network(f"{gateway_ip}/24", strict=False)
    return local_ip, gateway_ip, interface, subnet


def _context(network_id, kind, subnet="", gateway_ip="", gateway_mac="",
             interface=""):
    return {
        "id": network_id,
        "kind": kind,
        "subnet": subnet,
        "gateway_ip": gateway_ip or "",
        "gateway_mac": gateway_mac or "",
        "interface": interface or "",
    }


def _local_network_context(gateway_ip, iface, subnet):
    subnet_text = str(subnet)
    mac = resolve_gateway_mac(gateway_ip) if gateway_ip else None
    if mac:
        return _context(f"gwmac:{mac}|subnet:{subnet_text}",
                        "gateway", subnet_text, gateway_ip, mac, iface)
    return _context(f"subnet:{subnet_text}", "subnet",
                    subnet_text, gateway_ip, "", iface)


def get_local_ip_range():
    """Detect the local /24 range from the outbound interface."""
    _local_ip, _gateway_ip, _interface, subnet = _local_subnet()
    if subnet is not None:
        return str(subnet)
    return "192.168.0.0/24"


def build_local_network_context():
    """Identify the currently connected local network, if one can be detected."""
    _local_ip, gateway_ip, iface, subnet = _local_subnet()
    if subnet is None:
        return None
    return _local_network_context(gateway_ip, iface, subnet)


def canonical_host_span(ip_range, hosts=None):
    """Canonical first-last host span used as a fallback range identity."""
    if hosts:
        first = str(hosts[0])
        last = str(hosts[-1])
        return first if first == last else f"{first}-{last}"

    range_text = (ip_range or "").strip()
    try:
        if '/' in range_text:
            net = ipaddress.ip_network(range_text, strict=False)
            if not isinstance(net, ipaddress.IPv4Network):
                raise ValueError
            first = net.network_address
            last = net.broadcast_address
            if net.prefixlen < 31:
                first += 1
                last -= 1
        elif '-' in range_text:
            base_ip, range_part = range_text.rsplit('-', 1)
            base_parts = base_ip.split('.')
            if len(base_parts) == 4:
                base_network = '.'.join(base_parts[:3])
                start_ip = int(base_parts[3])
                end_ip = int(range_part)
            elif len(base_parts) == 3:
                base_network = base_ip
                start_ip = 1
                end_ip = int(range_part)
            else:
                raise ValueError
            first = ipaddress.IPv4Address(f"{base_network}.{start_ip}")
            last = ipaddress.IPv4Address(f"{base_network}.{end_ip}")
        else:
            first = last = ipaddress.IPv4Address(range_text)
    except ValueError:
        return range_text

    first_text = str(first)
    last_text = str(last)
    return first_text if first_text == last_text else f"{first_text}-{last_text}"


def build_network_context(ip_range, hosts=None):
    """Build a stable identity and display metadata for a scan target."""
    _local_ip, gateway_ip, iface, local_subnet = _local_subnet()
    if local_subnet is not None and hosts:
        if any(ipaddress.IPv4Address(str(host)) in local_subnet for host in hosts):
            return _local_network_context(gateway_ip, iface, local_subnet)

    span = canonical_host_span(ip_range, hosts)
    return _context(f"range:{span}", "range")
