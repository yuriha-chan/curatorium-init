import base64
import http.client
import ipaddress
import socket
import ssl
from contextlib import ExitStack
from urllib.parse import urlsplit

def public_address(host, port):
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips = [ipaddress.ip_address(a[4][0]) for a in addresses]
    if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved for ip in ips):
        raise ValueError("nonpublic destination")
    return str(ips[0])


def public_http(method, url, body=None, headers=None, *, on_line=None, cancellation=None):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password or parts.fragment:
        raise ValueError("invalid URL")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    if port != (443 if parts.scheme == "https" else 80):
        raise ValueError("unsupported port")
    if cancellation:
        cancellation.check()
    address = public_address(parts.hostname, port)
    if cancellation:
        cancellation.check()
    host = parts.hostname
    conn = http.client.HTTPSConnection(host, port, timeout=None) if parts.scheme == "https" else http.client.HTTPConnection(host, port, timeout=None)
    # Pin the approved DNS result while retaining TLS hostname verification.
    watches = ExitStack()
    def connect():
        raw = socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM)
        try:
            if cancellation:
                watches.enter_context(cancellation.watch(raw))
            raw.connect((address, port))
            if cancellation:
                cancellation.check()
            if parts.scheme == "https":
                raw = ssl.create_default_context().wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False)
                if cancellation:
                    watches.enter_context(cancellation.watch(raw))
                raw.do_handshake()
            conn.sock = raw
        except BaseException:
            raw.close()
            raise
    conn.connect = connect
    try:
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        content_type = response.getheader("Content-Type", "")
        if on_line is not None and 200 <= response.status < 300 and "text/event-stream" in content_type.lower():
            chunks = []
            for line in response:
                if cancellation:
                    cancellation.check()
                chunks.append(line)
                on_line(line)
            data = b"".join(chunks)
        else:
            data = response.read()
        return response.status, content_type, data
    finally:
        watches.close()
        conn.close()


def encode_body(raw):
    return base64.b64encode(raw).decode("ascii")
