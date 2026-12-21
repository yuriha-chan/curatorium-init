"""Fetch only a human-registered HTTPS source through the granted HTTP proxy."""
import base64
import os
import subprocess
import tempfile
from pathlib import Path
from sdk import rpc, result, serve


def handle(source, request):
    if request.get("op") != "fetch" or not isinstance(request.get("name"), str):
        return {"error": "invalid_request"}
    try:
        remote = next(r for r in result(rpc("remotes")) if r["name"] == request["name"])
        with tempfile.TemporaryDirectory(dir="/data") as directory:
            repo = str(Path(directory) / "repo")
            bundle = str(Path(directory) / "source.bundle")
            env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                   "GIT_TERMINAL_PROMPT": "0"}
            def git(*args):
                return subprocess.check_output(["git", "-c", "core.hooksPath=/dev/null",
                    "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
                    "-c", "http.followRedirects=false", *args], env=env, stderr=subprocess.DEVNULL)
            git("init", "--bare", repo)
            git("--git-dir=" + repo, "fetch", "--no-tags", "--", remote["url"],
                remote["ref"] + ":refs/heads/fetched")
            commit = git("--git-dir=" + repo, "rev-parse", "refs/heads/fetched").decode().strip()
            git("--git-dir=" + repo, "bundle", "create", bundle, "refs/heads/fetched")
            return rpc("remote_import", name=remote["name"], registration=remote["registration"],
                       commit=commit, bundle=base64.b64encode(Path(bundle).read_bytes()).decode())
    except (StopIteration, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return {"error": "remote_fetch_failed"}


if __name__ == "__main__":
    serve(handle)
