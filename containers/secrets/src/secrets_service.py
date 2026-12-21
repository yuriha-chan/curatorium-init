"""Secret namespace, values and consumer ACLs live only in this service."""
import os
import re
import sqlite3
from sdk import serve
os.umask(0o077)
DATABASE = "/data/secrets.sqlite3"


def valid_name(name):
    return isinstance(name, str) and bool(re.fullmatch(r"[A-Za-z0-9_.-]+", name))


def valid_consumers(consumers):
    return isinstance(consumers, list) and all(
        isinstance(c, dict) and set(c) in ({"type"}, {"type", "instance"})
        and all(isinstance(v, str) and re.fullmatch(r"[a-z][a-z0-9-]*", v) for v in c.values())
        for c in consumers)


def handle(source, request):
    import json
    op, name = request.get("op"), request.get("name")
    admin = source.get("type") == "root" and source.get("instance") == "default"
    try:
        with sqlite3.connect(DATABASE) as db:
            db.execute("CREATE TABLE IF NOT EXISTS secrets(name TEXT PRIMARY KEY, value TEXT NOT NULL, consumers TEXT NOT NULL)")
            if op == "list" and admin:
                return {"ok": [{"name": n, "consumers": json.loads(c)} for n,c in db.execute("SELECT name,consumers FROM secrets ORDER BY name")]}
            if not valid_name(name):
                return {"error": "invalid_secret_name"}
            if op == "set" and admin and isinstance(request.get("value"), str) and valid_consumers(request.get("consumers")):
                db.execute("INSERT INTO secrets VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value,consumers=excluded.consumers",
                           (name, request["value"], json.dumps(request["consumers"])))
                return {"ok": True}
            if op == "consumers" and admin and valid_consumers(request.get("consumers")):
                changed = db.execute("UPDATE secrets SET consumers=? WHERE name=?", (json.dumps(request["consumers"]),name)).rowcount
                return {"ok": True} if changed else {"error":"secret_not_found"}
            if op == "delete" and admin:
                db.execute("DELETE FROM secrets WHERE name=?", (name,))
                return {"ok": True}
            if op == "get" and not admin:
                entry = db.execute("SELECT value,consumers FROM secrets WHERE name=?", (name,)).fetchone()
                if entry and any(c["type"] == source["type"] and ("instance" not in c or c["instance"] == source["instance"]) for c in json.loads(entry[1])):
                    return {"ok": entry[0]}
                return {"error": "secret_denied"}
            return {"error": "secret_denied"}
    except (sqlite3.Error, ValueError, KeyError):
        return {"error": "secret_operation_failed"}


if __name__ == "__main__":
    serve(handle)
