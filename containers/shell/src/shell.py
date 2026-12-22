import math
import os
import selectors
import signal
import subprocess
import time

from sdk import serve, rpc

DEFAULT_TIMEOUT_SECONDS = 60


def execute(command, cwd, client=None, *, timeout_seconds=DEFAULT_TIMEOUT_SECONDS):
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(cwd), "LANG": "C.UTF-8", "TMPDIR": "/tmp"}
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        if key in os.environ:
            env[key] = os.environ[key]
    deadline = time.monotonic() + timeout_seconds
    process = subprocess.Popen(
        ["/bin/sh", "-c", command], cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
    )
    output = {"stdout": bytearray(), "stderr": bytearray()}
    reason = None
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            selector.register(process.stderr, selectors.EVENT_READ, "stderr")
            if client is not None:
                selector.register(client, selectors.EVENT_READ, "client")
            while process.poll() is None or any(key.data != "client" for key in selector.get_map().values()):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    reason = "timeout"
                    break
                for key, _ in selector.select(min(0.1, remaining)):
                    if key.data == "client":
                        reason = "disconnected"
                        break
                    chunk = os.read(key.fd, 4096)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    output[key.data].extend(chunk)
                if reason:
                    break
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        process.stdout.close()
        process.stderr.close()
    return {"exit_code": process.returncode, "stopped": reason,
            **{key: value.decode("utf-8", errors="replace") for key, value in output.items()}}


def handle(source, request, client=None):
    if source != "agent-manager":
        return {"error": "denied"}
    command = request.get("command")
    if not set(request) <= {"op", "command", "timeout_seconds", "title"} or request["op"] != "run" or not isinstance(command, str) or not command or "\x00" in command:
        return {"error": "invalid_command"}
    timeout = request.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    try:
        valid_timeout = type(timeout) in (int, float) and math.isfinite(timeout) and timeout > 0
    except OverflowError:
        valid_timeout = False
    if not valid_timeout:
        return {"error": "invalid_timeout"}
    title = request.get("title", "シェルを実行")
    if not isinstance(title, str) or not title.strip():
        return {"error": "invalid_title"}
    event = rpc("activity", title=title, state="start").get("ok")
    try:
        outcome = execute(command, "/data", client, timeout_seconds=timeout)
        rpc("activity", title=title, state="error" if outcome["stopped"] or outcome["exit_code"] else "done", parent=event)
        return {"ok": outcome}
    except Exception:
        rpc("activity", title=title, state="error", parent=event)
        raise


if __name__ == "__main__":
    os.umask(0o077)
    serve(lambda identity, request, client: handle(identity["type"], request, client), pass_socket=True)
