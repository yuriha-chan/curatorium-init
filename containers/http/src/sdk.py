import json
import os
import socket
import select
import time
import threading
from contextlib import contextmanager

SOCKET = os.environ.get("CURATORIUM_SOCKET", "/curatorium/ipc/s")


def write(sock, value):
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
    sock.sendall(payload)


def read(reader):
    line = reader.readline()
    if not line or not line.endswith(b"\n"):
        raise ValueError("invalid message frame")
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value


@contextmanager
def socket_to(path=SOCKET, timeout=None):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(path)
        with sock.makefile("rb") as reader:
            yield sock, reader
    finally:
        sock.close()


def rpc(op, **fields):
    with socket_to() as (sock, reader):
        write(sock, {"op": op, **fields})
        return read(reader)


def result(response):
    if "error" in response:
        raise RuntimeError(response["error"])
    return response["ok"]


class Cancelled(RuntimeError):
    pass


class Cancellation:
    def __init__(self):
        self.lock = threading.Lock()
        self.cancelled = False
        self.sockets = set()

    def check(self):
        with self.lock:
            if self.cancelled:
                raise Cancelled("generation_cancelled")

    def cancel(self):
        with self.lock:
            self.cancelled = True
            for sock in self.sockets:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    @contextmanager
    def watch(self, sock):
        with self.lock:
            if self.cancelled:
                raise Cancelled("generation_cancelled")
            self.sockets.add(sock)
        try:
            yield
        finally:
            with self.lock:
                self.sockets.discard(sock)


def cancel_on_disconnect(client, cancellation):
    try:
        select.select([client], [], [])
        cancellation.cancel()
    except (OSError, ValueError):
        cancellation.cancel()


def service(target, request, parent=None, *, on_frame=None, cancellation=None):
    with socket_to() as (sock, reader):
        from contextlib import nullcontext
        with cancellation.watch(sock) if cancellation else nullcontext():
            write(sock, {"op": "connect", "to": target, "parent": parent})
            reply = read(reader)
            if "error" in reply:
                return reply
            result(reply)
            write(sock, request)
            while True:
                response = read(reader)
                if "event" not in response or on_frame is None:
                    return response
                on_frame(response)


def serve(handler, *, pass_socket=False, concurrent=False):
    def process(sock, reader, hello):
        with sock, reader:
            try:
                request = read(reader)
                try:
                    reply = handler(hello["source"], request, sock) if pass_socket else handler(hello["source"], request)
                except Exception:
                    reply = {"error": "operation_failed"}
                write(sock, reply)
            except (OSError, ValueError, RuntimeError):
                pass

    while True:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        reader = None
        try:
            sock.connect(SOCKET)
            reader = sock.makefile("rb")
            write(sock, {"op": "accept"})
            hello = read(reader)
            result(hello)
            if concurrent:
                threading.Thread(target=process, args=(sock, reader, hello), daemon=True).start()
            else:
                process(sock, reader, hello)
        except (OSError, ValueError, RuntimeError):
            if reader is not None:
                reader.close()
            sock.close()
            time.sleep(0.5)


def authenticate(request, sudo=False):
    identity = result(service("auth", {"op": "verify", "session": request.get("session"), "sudo": request.get("sudo")}))
    if not identity.get("authenticated") or (sudo and not identity.get("sudo")):
        raise RuntimeError("sudo_required" if sudo else "session_required")
    return identity


def endpoint(name, handler, *, pass_socket=False):
    path = "/curatorium/endpoint/" + name
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    def process(client):
        with client:
            try:
                with client.makefile("rb") as reader:
                    request = read(reader)
                    write(client, handler(request, client) if pass_socket else handler(request))
            except Exception:
                try:
                    write(client, {"error": "request_failed"})
                except OSError:
                    pass

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(path)
        os.chmod(path, 0o600)
        listener.listen(socket.SOMAXCONN)
        while True:
            client, _ = listener.accept()
            threading.Thread(target=process, args=(client,), daemon=True).start()
