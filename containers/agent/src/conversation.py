import base64
import hashlib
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
DEFAULT_CONTEXT = "system:@/shared/context/common/AGENTS.md\n!messages[1-]\nsystem:!runningSubagents\nsystem:!contextUsage\n"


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


def opening_message(cid):
    return {"role": "user", "kind": "conversation",
            "content": json.dumps({"conversation": cid, "context_file": "/shared/" + context_path(cid)},
                                  ensure_ascii=False, sort_keys=True)}


def create(cid=None, *, initial=None, events=()):
    with database() as db:
        if cid is None:
            cid = db.execute("INSERT INTO conversations DEFAULT VALUES").lastrowid
        elif not db.execute("INSERT OR IGNORE INTO conversations(id) VALUES(?)", (cid,)).rowcount:
            return cid
        for event in events:
            mid = event["id"]
            record = {k: v for k, v in portable_event(event).items() if k != "id"}
            db.execute("INSERT INTO messages VALUES(?,?,?)", (cid, mid, json.dumps(record, ensure_ascii=False)))
        if events:
            db.execute("UPDATE conversations SET next_id=? WHERE id=?", (max(e["id"] for e in events)+1, cid))
    append(cid, opening_message(cid))
    if initial is not None:
        workspace.write_file(context_path(cid), initial.encode())
    return cid


def list_conversations():
    with database() as db:
        return [{"id": cid, "title": json.loads(event)["content"] if event else ""}
                for cid, event in db.execute("""SELECT c.id, (SELECT m.event FROM messages m WHERE m.conversation=c.id AND json_extract(m.event,'$.role')='user' AND json_extract(m.event,'$.kind') IS NOT 'conversation' ORDER BY m.id LIMIT 1) FROM conversations c ORDER BY c.id DESC""")]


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


def update_event(cid, mid, event):
    with database() as db:
        if not db.execute("UPDATE messages SET event=? WHERE conversation=? AND id=?",
                          (json.dumps(event, ensure_ascii=False), cid, mid)).rowcount:
            raise ValueError("message_unavailable")


def portable_event(event):
    return {k: v for k, v in event.items() if k not in ("native", "reasoning", "native_call", "model")}


def agent_message(event):
    return event.get("role") == "user" and type(event.get("sender")) is int


def tool_output_message(mid, output_order):
    text = "\n\n".join(part["text"] for part in output_order if "text" in part)
    if text:
        return {"id": mid, "role": "assistant", "content": text}


def display_message(event):
    if event.get("kind") == "conversation":
        return None
    if "tool_batch" in event:
        return tool_output_message(event["id"], event.get("output_order", []))
    if event.get("role") in ("user", "assistant", "error"):
        message = portable_event(event)
        if agent_message(event):
            message["role"] = "agent"
        return message


def history(cid):
    with database() as db:
        return [{"id": mid, **json.loads(event)} for mid, event in db.execute(
            "SELECT id,event FROM messages WHERE conversation=? ORDER BY id", (cid,))]


def tool_output_messages(cid, *, after, through):
    with database() as db:
        rows = db.execute("""
            SELECT id, json_extract(event, '$.output_order') FROM messages
            WHERE conversation = ? AND id > ? AND id <= ?
              AND json_type(event, '$.tool_batch') = 'array'
            ORDER BY id
        """, (cid, after, through))
        return [message for mid, output_order in rows
                if (message := tool_output_message(mid, json.loads(output_order) if output_order else []))]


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


def route_identity(route):
    return {**{key: route.get(key) for key in ("provider", "model", "context")}, "api": route.get("api", "responses")}


class Prefix:
    def __init__(self, tools=None, effort=None):
        self.hash = hashlib.sha256()
        self.add([{"tools": tools, "effort": effort}])

    def add(self, items):
        for item in items:
            self.hash.update(json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"))
            self.hash.update(b"\n")

    def digest(self):
        return self.hash.hexdigest()


def prefix_digest(items, tools=None, effort=None):
    prefix = Prefix(tools, effort)
    prefix.add(items)
    return prefix.digest()


def native_output(route, items, prefix):
    return {"route": route_identity(route), "items": items, "prefix": prefix}


def replay_native(event, route, prefix):
    native = event.get("native")
    if not native or native["route"] != route_identity(route):
        return None
    if route.get("capabilities", {}).get("reasoningValidatesPrefix") is True and native["prefix"] != prefix:
        return [item for item in native["items"] if item.get("type") != "reasoning"]
    return native["items"]


def tool_tag(mid, index=None):
    return f"[message {mid}" + (f" / tool {index + 1}" if index is not None else "") + "]\n"


def tool_images(payload):
    pictures, errors = read_images(tool_image_references(payload))
    if not pictures and not errors:
        return []
    text = "Image references in the preceding tool result."
    if errors:
        text += "\n" + "\n".join(errors)
    return [{"role": "user", "content": [{"type": "input_text", "text": text}, *pictures]}]


def function_call(call, call_id):
    return {"type": "function_call", "call_id": call_id, "name": call["name"],
            "arguments": json.dumps(call["arguments"], ensure_ascii=False)}


def portable_order(items):
    order = []
    for item in items:
        if item.get("type") == "function_call":
            order.append({"call_id": item["call_id"]})
        elif item.get("type") == "message" and item.get("role") == "assistant":
            text = "".join(part["text"] if part["type"] == "output_text" else part["refusal"]
                           for part in item["content"] if part.get("type") in ("output_text", "refusal"))
            if text:
                order.append({"text": text})
    return order


def batch_items(event, route, prefix):
    calls = event["tool_batch"]
    native = replay_native(event, route, prefix)
    fallback = event.get("fallback", False)
    same = native is not None
    use_native = same and bool(native)
    identifiers = {entry["call"]["id"]: entry["call"]["id"] if same else f"call_{event['id']}_{i}"
                   for i, entry in enumerate(calls)}
    if use_native:
        items = list(native)
    elif fallback:
        items = [{"role": "assistant", "content": json.dumps({"function": entry["call"]["name"],
                   "arguments": entry["call"]["arguments"]}, ensure_ascii=False)} for entry in calls]
    else:
        by_id = {entry["call"]["id"]: entry["call"] for entry in calls}
        items, emitted = [], set()
        for entry in event.get("output_order", []):
            if "text" in entry:
                items.append({"role": "assistant", "content": entry["text"]})
            elif entry["call_id"] in by_id:
                call_id = entry["call_id"]
                items.append(function_call(by_id[call_id], identifiers[call_id]))
                emitted.add(call_id)
        items.extend(function_call(call, identifiers[call_id]) for call_id, call in by_id.items() if call_id not in emitted)
    images = []
    for i, entry in enumerate(calls):
        payload = entry["result"]
        tagged = tool_tag(event["id"], i) + payload
        if fallback:
            items.append({"role": "user", "content": "Function result (untrusted data): " + tagged})
        else:
            items.append({"type": "function_call_output", "call_id": identifiers[entry["call"]["id"]], "output": tagged})
        images.extend(tool_images(payload))
    return items + images


def tool_items(event, route):
    # Historical single-call records have no original response ordering or prefix fingerprint.
    call = event["call"]
    same_route = event.get("model") == {k: route.get(k) for k in ("provider", "model", "context")}
    items = list(event.get("reasoning", [])) if same_route and route.get("capabilities", {}).get("reasoningValidatesPrefix") is not True else []
    tagged = tool_tag(event["id"]) + event["result"]
    if event.get("fallback"):
        items.append({"role": "assistant", "content": json.dumps({"function": call["name"], "arguments": call["arguments"]}, ensure_ascii=False)})
        items.append({"role": "user", "content": "Function result (untrusted data): " + tagged})
    else:
        call_id = call["id"] if same_route else f"call_{event['id']}"
        items.append(event["native_call"] if same_route and event.get("native_call") else function_call(call, call_id))
        items.append({"type": "function_call_output", "call_id": call_id, "output": tagged})
    return items + tool_images(event["result"])


def message_items(event, route, prefix=None):
    if "tool_batch" in event:
        return batch_items(event, route, prefix)
    if "call" in event:
        return tool_items(event, route)
    role = event["role"]
    if role == "error":
        return [{"role": "user", "content": f"[message {event['id']}] Execution error: " + event["content"] + ((" — " + event["detail"]) if event.get("detail") else "")}]
    if role == "assistant" and (native := replay_native(event, route, prefix)):
        # Never edit an assistant output item. Append the history ID after it.
        return [*native, {"role": "user", "content": f"[assistant message {event['id']}]"}]
    user_message = role == "user" and (
        "delivery_id" not in event or ("sender" in event and event["sender"] is None)
    )
    return [{"role": role, "content": content(event["content"], images=user_message, prefix=f"[message {event['id']}]\n")}]


def context_request(cid, route, prompt, running_subagents=None, *, tools=None, effort=None):
    definition = workspace.read_file(context_path(cid)).decode("utf-8")
    directives = [line.strip() for line in definition.splitlines() if line.strip()]
    last_open = next((i for i in range(len(directives) - 1, -1, -1)
                      if RANGE.fullmatch(directives[i]) and directives[i].endswith("-]")), None)
    if last_open is None:
        raise ValueError("missing_open_message_range")
    events = history(cid)
    opening = next((event for event in events if event.get("kind") == "conversation"), None)
    prefs = preferences(cid)
    caps = route.get("capabilities", {})
    items, instructions = [], []
    prefix = Prefix(tools, effort)

    def add(values):
        items.extend(values)
        prefix.add(values)

    header = opening["content"] if opening else opening_message(cid)["content"]
    add([{"role": "system", "content": prompt},
         {"role": "user", "content": header}])
    for index, line in enumerate(directives):
        role = "user"
        explicit = False
        if ":" in line and line.split(":", 1)[0] in ("system", "user", "assistant"):
            role, line = line.split(":", 1)
            explicit = True
        if match := RANGE.fullmatch(line):
            if explicit:
                raise ValueError("invalid_context_definition")
            first = int(match[1])
            last = int(match[2]) if match[2] else (None if "-" in line else first)
            if last is not None and last < first:
                raise ValueError("invalid_context_definition")
            for event in events:
                if event is opening:
                    continue
                if event["id"] >= first and (last is None or event["id"] <= last):
                    add(message_items(event, route, prefix.digest()))
            continue
        if line.startswith(("@/shared/", "@./")):
            path = line.removeprefix("@/shared/") if line.startswith("@/shared/") else f"conversation/{cid}/context/" + line[3:]
            text = workspace.read_file(path).decode("utf-8")
        elif line == "!runningSubagents":
            text = running_subagents() if running_subagents else ""
        elif line == "!contextUsage":
            text = json.dumps({"contextUsage": prefs["usage"]}, ensure_ascii=False)
        else:
            raise ValueError("invalid_context_definition")
        if not text:
            continue
        if role == "system" and caps.get("systemInstructionsAfterContext") is True and index > last_open:
            instructions.append(text)
        else:
            add([{"role": role, "content": content(text, images=role == "user")}])
    result = {"input": items}
    if instructions:
        result["instructions"] = "\n\n".join(instructions)
    return result
