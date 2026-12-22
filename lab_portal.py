"""Campus portal HTTP transport for the configured UESTC WLAN adapter."""
import http.client
import json
import socket
import sys
from urllib.parse import urlsplit

from lab_probe import wifi_socket
from lab_wlan import Radio


HOST = "2.2.2.3"
PAGE = "/ac_portal/20210120210326/pc.html"
LOGIN = "/ac_portal/login.php"
MAX_REPLY = 512 * 1024


def check_link(radio, address):
    current = radio.current()
    if not current or current.ssid != "UESTC" or not address or radio.address() != address:
        raise OSError("The UESTC link or its IPv4 address changed")


def request(radio, address, uri, body=None):
    target = urlsplit(uri)
    if (target.scheme != "http" or target.netloc != HOST or target.fragment
            or target.path != (PAGE if body is None else LOGIN)):
        raise ValueError("Unexpected portal endpoint")
    check_link(radio, address)
    with wifi_socket(socket.SOCK_STREAM, address, radio.index, 8) as sock:
        sock.connect((HOST, 80))
        if sock.getsockname()[0] != address:
            raise OSError("Unexpected local endpoint")
        check_link(radio, address)  # Recheck after connecting and before sending a form.
        client = http.client.HTTPConnection(HOST, timeout=8)
        client.auto_open = False
        client.sock = sock
        headers = {"Connection": "close", "Cache-Control": "no-cache", "User-Agent": "CampusNetAutoLogin/4.1"}
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        try:
            path = target.path + ("?" + target.query if target.query else "")
            client.request("GET" if body is None else "POST", path, body=body, headers=headers)
            with client.getresponse() as reply:
                data = reply.read(MAX_REPLY + 1)
                if len(data) > MAX_REPLY:
                    raise ValueError("Portal response too large")
                check_link(radio, address)
                return {"Code": reply.status, "Text": data.decode("utf-8", "replace"),
                        "interfaceIndex": radio.index}
        finally:
            client.close()


def main():
    interface, address, method, uri = sys.argv[1:]
    if not interface or method not in ("GET", "POST"):
        raise ValueError("Missing interface or invalid method")
    body = sys.stdin.buffer.read(65537).rstrip(b"\r\n") if method == "POST" else None
    if body is not None and (not body or len(body) > 65534):
        raise ValueError("Invalid portal form")
    radio = Radio(interface)
    try:
        print(json.dumps(request(radio, address, uri, body), ensure_ascii=True))
    finally:
        radio.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, http.client.HTTPException) as error:
        print("Campus WLAN request failed: " + type(error).__name__, file=sys.stderr)
        sys.exit(1)
