"""Small public HTTP probes sent through the selected Wi-Fi interface."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import ipaddress
import math
import secrets
import socket
import ssl
import statistics
import struct
import time

SITES = (
    ("Microsoft", "www.msftconnecttest.com", 80, "/connecttest.txt", 200, b"Microsoft Connect Test"),
    ("Huawei", "connectivitycheck.platform.hicloud.com", 443, "/generate_204", 204, b""),
    ("Xiaomi", "connect.rom.miui.com", 443, "/generate_204", 204, b""),
)
TLS = ssl.create_default_context()


def wifi_socket(kind, local_ip, index, timeout):
    sock = socket.socket(socket.AF_INET, kind)
    try:
        sock.settimeout(timeout)
        # IP_UNICAST_IF on Windows expects the index in network byte order.
        sock.setsockopt(socket.IPPROTO_IP, 31, struct.pack("!I", index))
        sock.bind((local_ip, 0))
        return sock
    except BaseException:
        sock.close()
        raise


def skip_dns_name(data, pos):
    while pos < len(data):
        n = data[pos]
        if n == 0:
            return pos + 1
        if n & 0xC0 == 0xC0 and pos + 1 < len(data):
            return pos + 2
        if n > 63:
            break
        pos += 1 + n
    raise ValueError("Malformed DNS name")


def public_answers(data, query_id, question):
    ident, flags, questions, answers, _, _ = struct.unpack_from("!6H", data)
    if ident != query_id or flags & 0x820F != 0x8000 or questions != 1:
        return []
    if data[12:12 + len(question)].lower() != question.lower():
        return []
    pos = 12 + len(question)
    result = []
    for _ in range(answers):
        pos = skip_dns_name(data, pos)
        kind, dns_class, _, size = struct.unpack_from("!HHIH", data, pos)
        pos += 10
        if pos + size > len(data):
            raise ValueError("Truncated DNS answer")
        if kind == 1 and dns_class == 1 and size == 4:
            addr = ipaddress.IPv4Address(data[pos:pos + 4])
            if addr.is_global:
                result.append(str(addr))
        pos += size
    return result


def receive_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        part = sock.recv(size - len(data))
        if not part:
            raise OSError("Incomplete DNS response")
        data.extend(part)
    return bytes(data)


def resolve(host, local_ip, index, servers):
    question = b"".join(bytes([len(part)]) + part.encode("ascii") for part in host.split(".")) + b"\0\0\1\0\1"
    ident = secrets.randbits(16)
    query = struct.pack("!6H", ident, 0x0100, 1, 0, 0, 0) + question
    for server in servers or ("223.5.5.5", "119.29.29.29"):
        try:
            with wifi_socket(socket.SOCK_DGRAM, local_ip, index, 1.2) as sock:
                sock.connect((server, 53))
                sock.send(query)
                data = sock.recv(4096)
            if len(data) >= 4 and data[2] & 2:
                with wifi_socket(socket.SOCK_STREAM, local_ip, index, 1.2) as sock:
                    sock.connect((server, 53))
                    sock.sendall(struct.pack("!H", len(query)) + query)
                    data = receive_exact(sock, struct.unpack("!H", receive_exact(sock, 2))[0])
            addresses = public_answers(data, ident, question)
            if addresses:
                return addresses
        except (OSError, ValueError, struct.error):
            continue
    raise OSError("Wi-Fi DNS could not resolve probe")


def check_site(site, local_ip, index, servers):
    label, host, port, path, expected, marker = site
    try:
        addresses = resolve(host, local_ip, index, servers)
    except OSError:
        return label, None
    for address in addresses[:2]:
        start = time.monotonic()
        try:
            with wifi_socket(socket.SOCK_STREAM, local_ip, index, 2.3) as plain:
                plain.connect((address, port))
                transport = TLS.wrap_socket(plain, server_hostname=host) if port == 443 else plain
                with transport:
                    transport.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\nCache-Control: no-cache\r\n\r\n".encode("ascii"))
                    with http.client.HTTPResponse(transport) as reply:
                        reply.begin()
                        if reply.status == expected and reply.read(64).strip() == marker:
                            return label, round((time.monotonic() - start) * 1000)
        except (OSError, http.client.HTTPException):
            continue
    return label, None


def sample(radio, ssid):
    before = radio.current()
    local_ip = radio.address()
    results = {site[0]: None for site in SITES}
    if before and before.ssid == ssid and local_ip:
        servers = radio.dns_servers()
        with ThreadPoolExecutor(max_workers=len(SITES)) as pool:
            pending = [pool.submit(check_site, site, local_ip, radio.index, servers) for site in SITES]
            results = dict(future.result() for future in pending)
    after = radio.current()
    if not after or after.ssid != ssid or radio.address() != local_ip:
        results = dict.fromkeys(results)  # Do not credit a different connection after a switch.
    times = [value for value in results.values() if value is not None]
    return {"at": int(time.time()), "ok": len(times), "total": len(results),
            "ms": round(statistics.median(times)) if times else None,
            "signal": after.signal if after and after.ssid == ssid else 0, "sites": results}


def summarize(samples):
    if not samples:
        return {"ok": 0, "total": 0, "ms": None, "jitter": None, "score": 0.0}
    successful = sum(item["ok"] for item in samples)
    total = sum(item["total"] for item in samples)
    latencies = [item["ms"] for item in samples if item["ms"] is not None]
    median = round(statistics.median(latencies)) if latencies else None
    jitter = round(statistics.median(abs(value - median) for value in latencies)) if latencies else None
    # Success rate dominates. Response time and variation break close ties.
    delay_cost = min(25, 7 * math.log2(1 + (median or 0) / 55))
    variation_cost = min(10, (jitter or 0) / 20)
    score = max(0.0, 100 * successful / total - delay_cost - variation_cost) if successful and total else 0.0
    return {"ok": successful, "total": total, "ms": median, "jitter": jitter, "score": round(score, 1)}
