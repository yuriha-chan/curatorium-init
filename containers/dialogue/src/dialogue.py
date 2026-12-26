import os
import threading
import time

from sdk import endpoint, rpc, result, authenticate, service, write, Cancellation, cancel_on_disconnect


def messages():
    while True:
        try:
            message = result(rpc("receive"))
            if message and message["from"]["type"] == "$scheduler":
                rpc("activity", title="定期活動の通知を受け取った", state="done", parent=message.get("event_id"))
        except (OSError, ValueError, RuntimeError):
            pass
        time.sleep(1)


def watch(request, client):
    token = Cancellation()
    threading.Thread(target=cancel_on_disconnect,args=(client,token),daemon=True).start()
    return service("agent-manager",request,cancellation=token,on_frame=lambda frame:write(client,frame))


def handle(request, client=None):
    authorization = authenticate(request)
    if "error" in authorization:
        return authorization
    op = request.get("op")
    if op == "events_read":
        return rpc("events_read", before=request.get("before"), limit=request.get("limit"))
    if op == "events_stream":
        return rpc("events_stream", after=request.get("after"), limit=request.get("limit"))
    if op == "models":
        return service("llm", {"op":"available_models"})
    # Neither session nor sudo credentials are forwarded to the execution service.
    payload = {k:v for k,v in request.items() if k not in ("session","sudo")}
    if op == "chat":
        reply = service("agent-manager",{**payload,"op":"submit"})
        if "error" in reply:
            return reply
        if client is not None and request.get("stream") is True:
            return watch({"op":"watch","conversation":request.get("conversation"),"request_id":reply["ok"],"after_message":request.get("after_message")},client)
        return reply
    if op == "watch" and client is not None:
        return watch(payload,client)
    if op in ("projects","project_create","conversations","conversation_create","distribution_merge_create","conversation_rename","history","conversation_settings",
              "cancel","workspace_list","workspace_get","workspace_put","fork","steer","answer","retry_create","conversation_delete"):
        return service("agent-manager",payload)
    return {"error":"unknown_operation"}


if __name__ == "__main__":
    os.umask(0o077)
    threading.Thread(target=messages, daemon=True).start()
    endpoint("user.sock",handle,pass_socket=True)
