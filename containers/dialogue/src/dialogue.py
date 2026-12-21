import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path

from sdk import endpoint, rpc, result, authenticate, service, write, Cancellation, Cancelled, cancel_on_disconnect
from dialogue_tools import PROMPT, dialogue_turn
import workspace
import conversation


ACTIVE_LOCK = threading.Lock()
ACTIVE = {}


def valid_selection(selection, effort):
    return (selection is None or (isinstance(selection, dict) and set(selection) == {"provider", "model"} and
                                  all(isinstance(v, str) and v for v in selection.values()))) and (
        effort is None or effort in ("none", "minimal", "low", "medium", "high", "xhigh"))


def messages():
    while True:
        try:
            message = result(rpc("receive"))
            if message and message["from"]["type"] == "$scheduler":
                Path("/data/activity.txt").write_text(str(message["body"]))
                rpc("activity", title="定期活動の通知を処理した", state="done", parent=message.get("event_id"))
        except (OSError, ValueError, RuntimeError):
            pass
        time.sleep(1)


def handle(request, client=None):
    try:
        authenticate(request)
    except (RuntimeError, OSError, ValueError):
        return {"error": "session_required"}
    op = request.get("op")
    if op == "events_read":
        return rpc("events_read", before=request.get("before"), limit=request.get("limit"))
    if op == "events_stream":
        return rpc("events_stream", after=request.get("after"), limit=request.get("limit"))
    if op == "models":
        return service("llm", {"op": "available_models"})
    if op in ("workspace_list", "workspace_get", "workspace_put"):
        return workspace.operation(request)
    try:
        if op == "conversations":
            with ACTIVE_LOCK:
                rows = conversation.list_conversations()
                if not rows:
                    conversation.create()
                    rows = conversation.list_conversations()
            return {"ok": rows}
        if op == "conversation_create":
            with ACTIVE_LOCK:
                return {"ok": conversation.create()}
        cid = request.get("conversation")
        if type(cid) is not int or cid < 1:
            return {"error": "conversation_unavailable"}
        prefs = conversation.preferences(cid)
        if op == "history":
            with ACTIVE_LOCK:
                active = ACTIVE.get(cid)
            return {"ok": {"messages": [e for e in conversation.history(cid) if e.get("role") in ("user", "assistant", "error")],
                           "active": active[0] if active else None, "activity": active[2] if active else None, **prefs}}
        if op == "conversation_settings":
            if not valid_selection(request.get("selection"), request.get("effort")):
                return {"error": "invalid_model"}
            conversation.configure(cid, request.get("selection"), request.get("effort"))
            return {"ok": True}
        if op == "cancel":
            with ACTIVE_LOCK:
                active = ACTIVE.get(cid)
                if active and active[0] == request.get("request_id"):
                    active[1].cancel()
                    return {"ok": True}
            return {"error": "generation_not_active"}
        if op == "clear_history":
            with ACTIVE_LOCK:
                if cid in ACTIVE:
                    return {"error": "conversation_busy"}
                conversation.clear(cid)
            return {"ok": True}
        if op == "chat":
            return chat(request, client, cid)
        return {"error": "unknown_operation"}
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        return {"error": "history_storage_failed", "detail": str(error)}


def chat(request, client, cid):
    stored = conversation.preferences(cid)
    text, selection, effort = request.get("text"), request.get("selection", stored["selection"]), request.get("effort", stored["effort"])
    if not isinstance(text, str) or not text.strip():
        return {"error": "invalid_text"}
    if not valid_selection(selection, effort):
        return {"error": "invalid_model"}
    request_id = request.get("request_id") or secrets.token_urlsafe(24)
    if not isinstance(request_id, str):
        return {"error": "invalid_request"}
    cancellation = Cancellation()
    with ACTIVE_LOCK:
        if cid in ACTIVE:
            return {"error": "conversation_busy"}
        ACTIVE[cid] = [request_id, cancellation, "思考中"]
    if client is not None:
        threading.Thread(target=cancel_on_disconnect, args=(client, cancellation), daemon=True).start()
    streaming = client is not None and request.get("stream") is True
    started = None
    partial = ""
    detail = None
    committed_user = False

    def emit(frame):
        nonlocal partial
        cancellation.check()
        if frame.get("event") == "activity":
            with ACTIVE_LOCK:
                ACTIVE[cid][2] = frame["title"]
        elif frame.get("event") == "text":
            partial = frame["text"]
        elif frame.get("event") == "delta":
            partial += frame["text"]
        if streaming:
            write(client, frame)

    def record(event):
        conversation.append(cid, event)

    def activity(title, status, parent=None):
        try:
            return rpc("activity", title=title, state=status, parent=parent).get("ok")
        except (OSError, ValueError, RuntimeError):
            return None

    try:
        try:
            conversation.configure(cid, selection, effort)
            record({"role": "user", "content": text})
            committed_user = True
            started = activity("対話への応答を作成", "start")
            emit({"event": "activity", "title": "思考中"})
            configuration = rpc("design_context").get("ok", {})
            resolved = service("llm", {"op": "resolve_model", "selection": selection}, parent=started, cancellation=cancellation)
            cancellation.check()
            if "error" in resolved:
                answer = resolved
            else:
                route = result(resolved)
                answer = dialogue_turn(lambda: conversation.inputs(cid, route, PROMPT, configuration), route, configuration, started, str(cid),
                                       effort=effort, emit=emit, cancellation=cancellation, on_event=record,
                                       on_usage=lambda value: conversation.usage(cid, value))
                if "ok" in answer:
                    outcome = answer["ok"]
                    activity("応答を返した", "done", started)
                    return {"ok": {"text": outcome["text"], "conversation": cid,
                                   "model": {"provider": route["provider"], "model": route["model"]},
                                   "usage": conversation.preferences(cid)["usage"], "proposal_ids": outcome.get("proposal_ids", [])}}
            error = answer.get("error", "completion_failed")
        except Cancelled:
            error = "generation_cancelled"
        except (OSError, ValueError) as exc:
            error = "generation_cancelled" if cancellation.cancelled else "context_or_file_failed"
            detail = str(exc)
        except (RuntimeError, KeyError, TypeError, AttributeError):
            error = "generation_cancelled" if cancellation.cancelled else "completion_failed"
        except Exception:
            error = "completion_failed"
        try:
            if not committed_user:
                record({"role": "user", "content": text})
            if partial:
                record({"role": "assistant", "content": partial})
            record({"role": "error", "content": error, "detail": detail})
            activity("応答を中断した" if error == "generation_cancelled" else "応答を取得できなかった", "error", started)
            return {"error": error, **({"detail": detail} if detail else {})}
        except (OSError, ValueError, sqlite3.Error):
            return {"error": "history_storage_failed"}
    finally:
        with ACTIVE_LOCK:
            ACTIVE.pop(cid, None)


if __name__ == "__main__":
    os.umask(0o077)
    threading.Thread(target=messages, daemon=True).start()
    endpoint("user.sock", handle, pass_socket=True)
