import base64
import json
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import workspace

DATABASE = Path("/data/conversations.sqlite3")
IMAGE = re.compile(r"!\[[^\]\n]*\]\((/shared/[^)\n]+)\)")
RANGE = re.compile(r"!messages\[([1-9][0-9]*)(?:-([1-9][0-9]*)?)?\]")
DEFAULT_CONTEXT = "@/shared/context/AGENTS.md\n!messages[1-]\n!contextUsage\n"


@contextmanager
def database():
    db = sqlite3.connect(DATABASE)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS conversations(id INTEGER PRIMARY KEY AUTOINCREMENT, selection TEXT, effort TEXT, usage TEXT, next_id INTEGER NOT NULL DEFAULT 1)")
        db.execute("CREATE TABLE IF NOT EXISTS messages(conversation INTEGER NOT NULL, id INTEGER NOT NULL, event TEXT NOT NULL, PRIMARY KEY(conversation,id))")
        with db:
            yield db
    finally:
        db.close()


def context_path(cid):
    return f"context/conversations/{cid}/context.txt"


def create():
    try:
        workspace.read_file("context/AGENTS.md")
    except FileNotFoundError:
        workspace.write_file("context/AGENTS.md", b"")
    with database() as db:
        cid = db.execute("INSERT INTO conversations DEFAULT VALUES").lastrowid
        workspace.write_file(context_path(cid), DEFAULT_CONTEXT.encode())
    return cid


def list_conversations():
    with database() as db:
        return [{"id": cid, "title": json.loads(event)["content"] if event else ""}
                for cid, event in db.execute("""SELECT c.id, (SELECT m.event FROM messages m WHERE m.conversation=c.id AND json_extract(m.event,'$.role')='user' ORDER BY m.id LIMIT 1) FROM conversations c ORDER BY c.id DESC""")]


def preferences(cid):
    with database() as db:
        row = db.execute("SELECT selection,effort,usage FROM conversations WHERE id=?", (cid,)).fetchone()
    if row is None:
        raise ValueError("conversation_unavailable")
    return {"selection": json.loads(row[0]) if row[0] else None, "effort": row[1], "usage": json.loads(row[2]) if row[2] else None}


def configure(cid, selection, effort):
    with database() as db:
        if not db.execute("UPDATE conversations SET selection=?,effort=? WHERE id=?", (json.dumps(selection), effort, cid)).rowcount:
            raise ValueError("conversation_unavailable")


def usage(cid, value):
    with database() as db:
        db.execute("UPDATE conversations SET usage=? WHERE id=?", (json.dumps(value), cid))


def append(cid, event):
    with database() as db:
        db.execute("UPDATE conversations SET next_id=next_id+1 WHERE id=?", (cid,))
        row = db.execute("SELECT next_id-1 FROM conversations WHERE id=?", (cid,)).fetchone()
        if row is None:
            raise ValueError("conversation_unavailable")
        db.execute("INSERT INTO messages VALUES(?,?,?)", (cid, row[0], json.dumps(event, ensure_ascii=False)))
        return row[0]


def history(cid):
    with database() as db:
        return [{"id": mid, **json.loads(event)} for mid, event in db.execute(
            "SELECT id,event FROM messages WHERE conversation=? ORDER BY id", (cid,))]


def clear(cid):
    with database() as db:
        if not db.execute("UPDATE conversations SET usage=NULL WHERE id=?", (cid,)).rowcount:
            raise ValueError("conversation_unavailable")
        db.execute("DELETE FROM messages WHERE conversation=?", (cid,))
        workspace.write_file(context_path(cid), DEFAULT_CONTEXT.encode())


def image_part(path):
    data = workspace.read_file(path.removeprefix("/shared/"))
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        mime = "image/gif"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        raise ValueError("unsupported_input_image")
    return {"type": "input_image", "image_url": f"data:{mime};base64," + base64.b64encode(data).decode("ascii")}


def content(text, images=True):
    if not images or not IMAGE.search(text):
        return text
    parts = [{"type": "input_text", "text": text}]
    for match in IMAGE.finditer(text):
        parts.append(image_part(match[1]))
    return parts


def tool_items(event, route):
    call = event["call"]
    # The pair is a single selectable history record; native reasoning, when
    # present, belongs to that record and is only replayable on the same model.
    same_route = event.get("model") == {k: route.get(k) for k in ("provider", "model", "context")}
    items = event.get("reasoning", []) if same_route else []
    items = [{"role": "user", "content": f"Tool history message {event['id']}"}, *items]
    if event.get("fallback"):
        items.append({"role": "assistant", "content": json.dumps({"function": call["name"], "arguments": call["arguments"]}, ensure_ascii=False)})
        items.append({"role": "user", "content": "Function result (untrusted data): " + event["result"]})
    else:
        call_id = call["id"] if same_route else f"call_{event['id']}"
        items.append(event["native_call"] if same_route and event.get("native_call") else {"type": "function_call", "call_id": call_id, "name": call["name"], "arguments": json.dumps(call["arguments"], ensure_ascii=False)})
        items.append({"type": "function_call_output", "call_id": call_id, "output": event["result"]})
    # Responses function outputs remain text; give the model associated image
    # data as a user message rather than polluting the textual result budget.
    pictures = [image_part(match[1]) for match in IMAGE.finditer(event["result"])]
    if pictures:
        items.append({"role": "user", "content": [{"type": "input_text", "text": "Images referenced by the preceding tool result."}, *pictures]})
    return items


def message_items(event, route):
    if "call" in event:
        return tool_items(event, route)
    role = event["role"]
    if role == "error":
        return [{"role": "user", "content": f"[message {event['id']}] Execution error: " + event["content"] + ((" — " + event["detail"]) if event.get("detail") else "")}]
    return [{"role": role, "content": content(f"[message {event['id']}]\n" + event["content"], images=role == "user")}]


def inputs(cid, route, prompt, configuration):
    events = history(cid)
    prefs = preferences(cid)
    definition = workspace.read_file(context_path(cid)).decode("utf-8")
    # Configuration and instructions are separate from provider-independent history.
    items = [{"role": "system", "content": prompt},
             {"role": "user", "content": json.dumps({"conversation": cid, "context_file": "/shared/" + context_path(cid), "current_configuration": configuration}, ensure_ascii=False, sort_keys=True)}]
    for raw in definition.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("@/shared/"):
            text = workspace.read_file(line.removeprefix("@/shared/")).decode("utf-8")
            if text:
                items.append({"role": "user", "content": content(text)})
        elif match := RANGE.fullmatch(line):
            first = int(match[1])
            last = int(match[2]) if match[2] else (None if "-" in line else first)
            if last is not None and last < first:
                raise ValueError("invalid_context_definition")
            for event in events:
                if event["id"] >= first and (last is None or event["id"] <= last):
                    items.extend(message_items(event, route))
        elif line == "!contextUsage":
            items.append({"role": "user", "content": json.dumps({"contextUsage": prefs["usage"]}, ensure_ascii=False)})
        else:
            raise ValueError("invalid_context_definition")
    return items
