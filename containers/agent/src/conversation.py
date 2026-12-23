import base64
import json
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from markdown_it import MarkdownIt

import workspace

DATABASE = Path("/data/conversations.sqlite3")
IMAGE_CANDIDATE = re.compile(r"!\[")
RANGE = re.compile(r"!messages\[([1-9][0-9]*)(?:-([1-9][0-9]*)?)?\]")
DEFAULT_CONTEXT = "@/shared/context/common/AGENTS.md\n!messages[1-]\n!runningSubagents\n!contextUsage\n"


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
    return f"conversation/{cid}/context/context.txt"


def create(cid=None, *, initial=None, events=()):
    with database() as db:
        if cid is None:
            cid = db.execute("INSERT INTO conversations DEFAULT VALUES").lastrowid
        elif not db.execute("INSERT OR IGNORE INTO conversations(id) VALUES(?)", (cid,)).rowcount:
            return cid
        for event in events:
            mid = event["id"]
            record = {k: v for k, v in event.items() if k not in ("id", "reasoning", "native_call", "model")}
            db.execute("INSERT INTO messages VALUES(?,?,?)", (cid, mid, json.dumps(record, ensure_ascii=False)))
        if events:
            db.execute("UPDATE conversations SET next_id=? WHERE id=?", (max(e["id"] for e in events)+1, cid))
    if initial is not None:
        workspace.write_file(context_path(cid), initial.encode())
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


class WorkspaceMarkdown(MarkdownIt):
    def normalizeLink(self, url):
        # Destinations denote literal shared filesystem paths, not network URLs.
        # In particular, uploads may deliberately have percent-encoded names.
        return url


MARKDOWN = WorkspaceMarkdown("commonmark")


def image_references(text):
    # The regexp is only a cheap prefilter; the Markdown parser decides whether
    # a candidate is an image, including reference-style links and escaped text.
    if not IMAGE_CANDIDATE.search(text):
        return
    for token in MARKDOWN.parse(text):
        for child in token.children or ():
            if child.type == "image":
                path = child.attrGet("src")
                if isinstance(path, str) and path.startswith("/shared/"):
                    yield path


def tool_image_references(payload):
    if not IMAGE_CANDIDATE.search(payload):
        return
    # Tool results are serialized JSON. Decode complete values before parsing
    # Markdown, so escaped newlines do not turn fenced code into plain text.
    # A truncated JSON preview cannot reliably establish a Markdown embedding.
    try:
        value = json.loads(payload)
    except json.JSONDecodeError:
        return

    def texts(node):
        if isinstance(node, str):
            yield node
        elif isinstance(node, dict):
            for child in node.values():
                yield from texts(child)
        elif isinstance(node, list):
            for child in node:
                yield from texts(child)

    for text in texts(value):
        yield from image_references(text)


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


def read_images(references):
    pictures, errors = [], []
    for path in references:
        try:
            pictures.append(image_part(path))
            continue
        except FileNotFoundError:
            reason = "file not found"
        except OSError:
            reason = "cannot read file"
        except ValueError as exc:
            reason = "unsupported image format" if str(exc) == "unsupported_input_image" else "invalid image path or file"
        errors.append(f"[Image read failed: {json.dumps(path, ensure_ascii=False)} ({reason})]")
    return pictures, errors


def content(text, images=True, prefix=""):
    if not images:
        return prefix + text
    pictures, errors = read_images(image_references(text))
    text = prefix + text
    if errors:
        text += "\n" + "\n".join(errors)
    return [{"type": "input_text", "text": text}, *pictures] if pictures else text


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
    pictures, errors = read_images(tool_image_references(event["result"]))
    if pictures or errors:
        text = "Image references in the preceding tool result."
        if errors:
            text += "\n" + "\n".join(errors)
        items.append({"role": "user", "content": [{"type": "input_text", "text": text}, *pictures]})
    return items


def message_items(event, route):
    if "call" in event:
        return tool_items(event, route)
    role = event["role"]
    if role == "error":
        return [{"role": "user", "content": f"[message {event['id']}] Execution error: " + event["content"] + ((" — " + event["detail"]) if event.get("detail") else "")}]
    # A mailbox message from another agent is text, not a request to read
    # files using the recipient's allocation. Only attested user messages
    # can expand images; old deliveries without sender metadata remain text.
    user_message = role == "user" and (
        "delivery_id" not in event or ("sender" in event and event["sender"] is None)
    )
    return [{"role": role, "content": content(event["content"], images=user_message, prefix=f"[message {event['id']}]\n")}]


def inputs(cid, route, prompt, configuration, running_subagents=None):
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
        if line.startswith(("@/shared/", "@./")):
            path = line.removeprefix("@/shared/") if line.startswith("@/shared/") else f"conversation/{cid}/context/" + line[3:]
            text = workspace.read_file(path).decode("utf-8")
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
        elif line == "!runningSubagents":
            value = running_subagents() if running_subagents else ""
            if value:
                items.append({"role": "user", "content": value})
        elif line == "!contextUsage":
            items.append({"role": "user", "content": json.dumps({"contextUsage": prefs["usage"]}, ensure_ascii=False)})
        else:
            raise ValueError("invalid_context_definition")
    return items
