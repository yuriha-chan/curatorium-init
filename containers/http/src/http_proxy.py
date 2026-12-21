import http.server
import re
import socket
import threading
import time
from urllib.parse import urlsplit

from sdk import SOCKET, read, write, result
from network import public_http, public_address, encode_body


def handle(source, request):
    if request.get("op") != "request":
        return {"error": "unknown_operation"}
    method = request.get("method", "GET")
    url = request.get("url")
    body = request.get("body")
    if method not in ("GET", "HEAD", "POST") or not isinstance(url, str):
        return {"error": "invalid_request"}
    if body is not None and (method != "POST" or not isinstance(body, str)):
        return {"error": "invalid_body"}
    status, content_type, raw = public_http(method, url, None if body is None else body.encode(),
                                           {"Content-Type": "text/plain; charset=utf-8"})
    return {"ok": {"status": status, "content_type": content_type, "body_base64": encode_body(raw)}}


def connect_public(host, port):
    address = public_address(host, port)
    upstream = socket.create_connection((address, port), timeout=None)
    upstream.settimeout(None)
    return upstream


def forward_stream(client, upstream):
    """Copy arbitrary-length messages without buffering the complete response."""
    def copy(source, target):
        try:
            while True:
                data = source.recv(32768)
                if not data:
                    break
                target.sendall(data)
        except OSError:
            pass
        finally:
            for sock in (source, target):
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    worker = threading.Thread(target=copy, args=(client, upstream))
    worker.start()
    copy(upstream, client)
    worker.join()


TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")


class ProxyRequest(http.server.BaseHTTPRequestHandler):
    # No buffered read-ahead: after the header parser, the request body and TLS
    # bytes are copied directly from the socket, including chunked uploads.
    rbufsize = 0
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass  # URLs, headers, and content must not enter diagnostic logs.

    def __getattr__(self, name):
        if name.startswith("do_"):
            return self.forward_http
        raise AttributeError(name)

    def handle_expect_100(self):
        # The upstream server decides whether to accept the body.
        return True

    def destination(self, tunnel):
        target = self.path
        if not target or any(not 33 <= ord(c) <= 126 for c in target):
            raise ValueError("invalid request target")
        parts = urlsplit("//" + target if tunnel else target)
        if (not parts.hostname or parts.username is not None or parts.password is not None or parts.fragment or
                (tunnel and (parts.netloc != target or parts.path or parts.query or parts.port != 443)) or
                (not tunnel and (parts.scheme != "http" or parts.port not in (None, 80)))):
            raise ValueError("invalid proxy destination")
        return parts

    def do_CONNECT(self):
        self.close_connection = True
        try:
            parts = self.destination(True)
            upstream = connect_public(parts.hostname, 443)
        except ValueError:
            self.send_error(403, "Destination not permitted")
            return
        except OSError:
            self.send_error(502, "Destination unavailable")
            return
        with upstream:
            self.send_response_only(200, "Connection Established")
            self.end_headers()
            forward_stream(self.connection, upstream)

    def upstream_request(self, parts):
        # Absolute-form request target determines the destination, never Host.
        # Preserve end-to-end headers and framing; remove proxy/hop headers.
        if not TOKEN.fullmatch(self.command) or self.request_version not in ("HTTP/1.0", "HTTP/1.1"):
            raise ValueError("invalid HTTP request")
        headers = list(self.headers.raw_items())
        if any(not TOKEN.fullmatch(k) or any(c in v for c in ("\r", "\n", "\x00")) for k, v in headers):
            raise ValueError("invalid HTTP headers")
        connection_tokens = {token.strip().lower() for value in self.headers.get_all("Connection", [])
                             for token in value.split(",")}
        lengths = self.headers.get_all("Content-Length", [])
        encodings = self.headers.get_all("Transfer-Encoding", [])
        if (len(lengths) > 1 or any(not re.fullmatch(r"[0-9]+", v.strip()) for v in lengths) or
                (lengths and encodings) or
                (encodings and (self.request_version != "HTTP/1.1" or
                                encodings[-1].split(",")[-1].strip().lower() != "chunked")) or
                connection_tokens.intersection({"content-length", "transfer-encoding"})):
            raise ValueError("invalid request framing")
        excluded = connection_tokens | {"host", "connection", "proxy-connection", "proxy-authorization",
                                        "proxy-authenticate", "keep-alive", "upgrade", "te"}
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        lines = [f"{self.command} {path} {self.request_version}", f"Host: {parts.netloc}", "Connection: close"]
        lines.extend(f"{key}: {value}" for key, value in headers if key.lower() not in excluded)
        return ("\r\n".join(lines) + "\r\n\r\n").encode("iso-8859-1")

    def forward_http(self):
        self.close_connection = True
        try:
            parts = self.destination(False)
            header = self.upstream_request(parts)
        except ValueError:
            self.send_error(400, "Invalid proxy request")
            return
        try:
            upstream = connect_public(parts.hostname, 80)
        except ValueError:
            self.send_error(403, "Destination not permitted")
            return
        except OSError:
            self.send_error(502, "Destination unavailable")
            return
        with upstream:
            try:
                upstream.sendall(header)
            except OSError:
                self.send_error(502, "Destination unavailable")
                return
            forward_stream(self.connection, upstream)


def serve_connection(source, sock, reader):
    with sock, reader:
        try:
            request = read(reader)
            if request == {"op": "proxy"}:
                # The caller waits for this acknowledgment before sending raw HTTP.
                write(sock, {"ok": True})
                sock.settimeout(None)
                ProxyRequest(sock, ("curatorium", 0), None)
            else:
                try:
                    reply = handle(source, request)
                except Exception:
                    reply = {"error": "operation_failed"}
                write(sock, reply)
        except (OSError, ValueError, RuntimeError):
            pass


def serve_http():
    # Keep accepting broker streams while earlier CONNECT tunnels are in use.
    while True:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(SOCKET)
            reader = sock.makefile("rb")
            try:
                write(sock, {"op": "accept"})
                hello = read(reader)
                result(hello)
                threading.Thread(target=serve_connection, args=(hello["source"], sock, reader),
                                 daemon=True).start()
            except BaseException:
                reader.close()
                raise
        except (OSError, ValueError, RuntimeError):
            sock.close()
            time.sleep(0.5)


if __name__ == "__main__":
    serve_http()
