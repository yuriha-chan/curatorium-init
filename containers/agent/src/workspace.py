import base64
import json
import os
import secrets
import stat
from contextlib import contextmanager

ROOT = "/shared"


def parts(path):
    if not isinstance(path, str) or "\x00" in path or path.startswith("/"):
        raise ValueError("invalid_workspace_path")
    result = path.split("/") if path else []
    if any(part in ("", ".", "..") for part in result):
        raise ValueError("invalid_workspace_path")
    return result


@contextmanager
def directory(path="", create=False):
    fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts(path):
            if create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        yield fd
    finally:
        os.close(fd)


def file_path(path):
    path_parts = parts(path)
    if not path_parts:
        raise ValueError("invalid_workspace_path")
    return "/".join(path_parts[:-1]), path_parts[-1]


def read_file(path):
    parent, name = file_path(path)
    with directory(parent) as fd:
        file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(file, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("invalid_workspace_file")
            return stream.read()


def write_file(path, contents):
    parent, name = file_path(path)
    with directory(parent, create=True) as fd:
        temp = ".upload-" + secrets.token_hex(16)
        file = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        try:
            with os.fdopen(file, "wb") as stream:
                stream.write(contents)
            os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
        finally:
            try:
                os.unlink(temp, dir_fd=fd)
            except FileNotFoundError:
                pass

def initialize_file(path, contents):
    parent, name = file_path(path)
    with directory(parent, create=True) as fd:
        try:
            file = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        except FileExistsError:
            # Do not replace content created by another agent.
            read_file(path)
            return
        with os.fdopen(file, "wb") as stream:
            stream.write(contents)


def list_files(path):
    with directory(path) as fd:
        entries = []
        for name in sorted(os.listdir(fd)):
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                entries.append({"name": name, "directory": True})
            elif stat.S_ISREG(info.st_mode):
                entries.append({"name": name, "directory": False, "size": info.st_size})
        return entries


def export_definition(definition, target):
    if not parts(target):
        raise ValueError("invalid_workspace_path")
    manifest = definition["manifest"]
    write_file(target + "/manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode())
    for name, contents in manifest["files"].items():
        write_file(target + "/files/" + name, contents.encode())
    write_file(target + "/security.md", manifest["security"].encode())
    if "effective_security_models" in definition:
        write_file(target + "/effective_security_models.json", json.dumps(definition["effective_security_models"], ensure_ascii=False, indent=2).encode())
    if "build" in manifest:
        write_file(target + "/Containerfile", manifest["build"]["containerfile"].encode())
        for name, contents in manifest["build"]["context"].items():
            write_file(target + "/context/" + name, contents.encode())
    return {"path": target, "files": list(manifest["files"])}


def materialize_changes(changes):
    for change in changes:
        if "manifest_file" in change:
            if change.get("action") != "define" or "manifest" in change:
                raise ValueError("invalid_manifest_file")
            change["manifest"] = json.loads(read_file(change.pop("manifest_file")))
        if "file_sources" in change:
            sources = change.pop("file_sources")
            if change.get("action") != "define" or not isinstance(sources, dict):
                raise ValueError("invalid_file_sources")
            manifest = change["manifest"]
            for name, path in sources.items():
                manifest["files"][name] = read_file(path).decode("utf-8")
        if "containerfile_source" in change:
            if change.get("action") != "define":
                raise ValueError("invalid_build_source")
            change["manifest"]["build"]["containerfile"] = read_file(change.pop("containerfile_source")).decode("utf-8")
        if "context_sources" in change:
            sources = change.pop("context_sources")
            if change.get("action") != "define" or not isinstance(sources, dict):
                raise ValueError("invalid_build_context")
            for name,path in sources.items():
                change["manifest"]["build"]["context"][name] = read_file(path).decode("utf-8")


def operation(request):
    path = request.get("path", "")
    try:
        if request["op"] == "workspace_list":
            return {"ok": list_files(path)}
        if request["op"] == "workspace_get":
            return {"ok": {"name": file_path(path)[1], "data": base64.b64encode(read_file(path)).decode("ascii")}}
        if request["op"] == "workspace_put":
            write_file(path, base64.b64decode(request["data"], validate=True))
            return {"ok": True}
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return {"error": "workspace_operation_failed", "detail": str(exc)}
    return {"error": "unknown_operation"}
