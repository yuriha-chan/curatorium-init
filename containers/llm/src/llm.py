import http.client
import json
import os
import re
import secrets
import threading
from pathlib import Path
from urllib.parse import urlsplit

from sdk import serve, write, Cancellation, Cancelled, cancel_on_disconnect
import providers
from model_capabilities import capabilities

CREDENTIAL = Path("/data/credential.json")
MODEL_ROUTES = {}
ADMIN_OPERATIONS = frozenset((
    "provider_status", "provider_models", "provider_select", "auxiliary_select", "provider_disconnect",
    "go_connect", "go_oauth_begin", "go_oauth_poll", "go_oauth_cancel",
    "oauth_begin", "oauth_finish", "credential_set", "credential_delete", "credential_status", "credential_check",
))
CATALOG_OPERATIONS = frozenset(("available_models",))


def read_credential():
    try:
        return json.loads(CREDENTIAL.read_text())
    except FileNotFoundError:
        return None


def model_authority(source):
    return source in ("root", "dialogue") or source.startswith("agent/")


def authorized(source, op, scopes):
    if op in ADMIN_OPERATIONS:
        return "admin" in scopes
    if op in CATALOG_OPERATIONS:
        return "catalog" in scopes or ("basic" in scopes and model_authority(source))
    return "basic" in scopes


def handle(source, request, client=None, *, scopes=("basic",)):
    if not authorized(source, request.get("op"), scopes):
        return {"error": "denied"}
    try:
        if client is not None and request.get("op") == "responses" and request.get("stream") is True:
            cancellation = Cancellation()
            threading.Thread(target=cancel_on_disconnect, args=(client, cancellation), daemon=True).start()
            return inference_operation(source, request, on_text=lambda delta: write(client, {"event": "delta", "text": delta}),
                                       cancellation=cancellation)
        if request.get("op") in ("responses", "chat_completions"):
            return operation(source, request)
        with providers.CREDENTIAL_LOCK:
            return operation(source, request)
    except providers.ChatGPTAuthError as error:
        reply = {"error": str(error)}
        if error.status is not None:
            reply["status"] = error.status
        if error.provider_error is not None:
            reply["provider_error"] = error.provider_error
        return reply
    except providers.InferenceError as error:
        reply = {"error": str(error)}
        if error.status is not None:
            reply["status"] = error.status
        return reply
    except providers.GoAuthError as error:
        return {"error": str(error)}
    except OSError:
        if request.get("op") in ("oauth_begin", "oauth_finish"):
            return {"error": "chatgpt_storage_failed"}
        return {"error": "provider_unreachable"}
    except Cancelled:
        return {"error": "generation_cancelled"}
    except (ValueError, TypeError, KeyError, AttributeError, http.client.HTTPException):
        return {"error": "invalid_provider_response"}


def valid_messages(messages):
    return (isinstance(messages, list) and bool(messages) and
            all(isinstance(m, dict) and set(m) == {"role", "content"} and
                m["role"] in ("system", "user", "assistant") and isinstance(m["content"], str)
                for m in messages))


def valid_tools(tools):
    if not isinstance(tools, list) or not tools:
        return False
    names = set()
    for tool in tools:
        if not isinstance(tool, dict) or set(tool) != {"name", "description", "parameters"}:
            return False
        name, description, parameters = tool["name"], tool["description"], tool["parameters"]
        if (not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", name) or name in names or
            not isinstance(description, str) or
            not isinstance(parameters, dict) or parameters.get("type") != "object"):
            return False
        names.add(name)
    return True


def selected_route():
    active = providers.read_file("active-provider.json")
    if active:
        return {"provider": active["provider"], "model": active["model"]}
    credential = read_credential()
    if credential:
        return {"provider": "compatible", "model": credential["model"], "credential": credential}
    return None


def request_inference(source, route, messages, tools=None, allow_tools=True, protocol=None, conversation=None, **options):
    return providers.infer(route["provider"], route["model"], source, messages, tools,
                           allow_tools, credential=route.get("credential"), protocol=protocol, conversation=conversation, **options)


def configured_route(provider, model):
    if not isinstance(model, str) or not model:
        raise providers.InferenceError("invalid_model")
    route = {"provider": provider, "model": model}
    if provider == "compatible":
        credential = read_credential()
        if not credential or credential["model"] != model:
            raise providers.InferenceError("model_not_available")
        route["credential"] = credential
    elif provider in ("chatgpt", "opencode-go"):
        if not providers.status()[provider]["connected"]:
            raise providers.InferenceError("credential_not_configured")
    else:
        raise providers.InferenceError("unknown_provider")
    return route


def route_reference(route, api="responses"):
    provider, model = route["provider"], route["model"]
    token = MODEL_ROUTES.setdefault((provider, model, api), secrets.token_urlsafe(24))
    return {"provider": provider, "model": model, "context": token,
            "api": api, "capabilities": capabilities(provider, api, model)}


def invalidate_routes(provider):
    for key in list(MODEL_ROUTES):
        if key[0] == provider:
            del MODEL_ROUTES[key]


def available_models():
    rows, errors = [], {}
    for provider in ("chatgpt", "opencode-go"):
        if not providers.status()[provider]["connected"]:
            continue
        try:
            for model in providers.models(provider):
                route_reference({"provider": provider, "model": model["id"]})
                rows.append({"provider": provider, "model": model["id"], "name": model["name"]})
        except (providers.ChatGPTAuthError, providers.InferenceError, providers.GoAuthError) as error:
            details = {"error": str(error)}
            if getattr(error, "status", None) is not None:
                details["status"] = error.status
            if getattr(error, "provider_error", None) is not None:
                details["provider_error"] = error.provider_error
            errors[provider] = details
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
            errors[provider] = {"error": "catalog_unavailable"}
    credential = read_credential()
    if credential:
        route = configured_route("compatible", credential["model"])
        try:
            providers.endpoint_for(credential["endpoint"], "responses")
        except providers.InferenceError:
            pass
        else:
            route_reference(route)
            rows.append({"provider": "compatible", "model": credential["model"], "name": credential["model"]})
    active = selected_route()
    return {"models": rows, "errors": errors, "default": (
        {"provider": active["provider"], "model": active["model"]} if active else None)}


def auxiliary_route(source):
    if not model_authority(source):
        raise providers.InferenceError("denied")
    selected = providers.read_file("auxiliary-provider.json")
    return resolve_model(source, selected)


def resolve_model(source, selection, api="responses"):
    if api not in ("responses", "chat_completions"):
        raise providers.InferenceError("protocol_not_supported")
    if selection is None:
        route = selected_route()
        if not route:
            raise providers.InferenceError("credential_not_configured")
        route = configured_route(route["provider"], route["model"])
    else:
        if not model_authority(source):
            raise providers.InferenceError("denied")
        if not isinstance(selection, dict) or set(selection) != {"provider", "model"}:
            raise providers.InferenceError("invalid_model")
        route = configured_route(selection["provider"], selection["model"])
        key = (route["provider"], route["model"])
        if route["provider"] != "compatible" and not any(k[:2] == key for k in MODEL_ROUTES):
            if route["model"] not in {m["id"] for m in providers.models(route["provider"])}:
                raise providers.InferenceError("model_not_available")
    if route["provider"] == "chatgpt" and api != "responses":
        raise providers.InferenceError("protocol_not_supported")
    if route["provider"] == "compatible":
        providers.endpoint_for(route["credential"]["endpoint"], api)
    return route_reference(route, api)


def pinned_route(reference, api="responses"):
    if (not isinstance(reference, dict) or not {"provider", "model", "context"} <= set(reference) <= {"provider", "model", "context", "api", "capabilities"} or
        not all(isinstance(reference[k], str) for k in ("provider", "model", "context")) or
        reference.get("api", "responses") != api or
        MODEL_ROUTES.get((reference["provider"], reference["model"], api)) != reference["context"]):
        raise providers.InferenceError("model_route_changed")
    return configured_route(reference["provider"], reference["model"])


def valid_responses_input(items):
    if not isinstance(items, list) or not items:
        return False
    for item in items:
        if not isinstance(item, dict):
            return False
        kind = item.get("type", "message")
        if kind == "message":
            if item.get("role") not in ("system", "developer", "user", "assistant") or not isinstance(item.get("content"), (str, list)):
                return False
        elif kind == "function_call":
            if not all(isinstance(item.get(k), str) for k in ("call_id", "name", "arguments")):
                return False
        elif kind == "function_call_output":
            if not isinstance(item.get("call_id"), str) or not isinstance(item.get("output"), str):
                return False
        elif kind != "reasoning":
            return False
    return True


def valid_chat_input(items):
    return (isinstance(items, list) and bool(items) and all(
        isinstance(item, dict) and item.get("role") in ("system", "developer", "user", "assistant", "tool") and
        (isinstance(item.get("content"), (str, list)) or
         (item.get("role") == "assistant" and isinstance(item.get("tool_calls"), list)))
        for item in items))


def inference_operation(source, request, *, on_text=None, cancellation=None):
    protocol = request["op"]
    field = "input" if protocol == "responses" else "messages"
    valid = valid_responses_input if protocol == "responses" else valid_chat_input
    if (not {"op", field} <= set(request) <= {"op", field, "tools", "allow_tools", "route", "conversation", "effort", "stream", "instructions"} or
        not valid(request[field]) or type(request.get("allow_tools", True)) is not bool):
        return {"error": "invalid_messages"}
    effort = request.get("effort")
    if effort is not None and effort not in ("none", "minimal", "low", "medium", "high", "xhigh"):
        return {"error": "invalid_effort"}
    if "stream" in request and type(request["stream"]) is not bool:
        return {"error": "invalid_messages"}
    conversation = request.get("conversation")
    if conversation is not None and (not isinstance(conversation, str) or not conversation):
        return {"error": "invalid_messages"}
    tools = request.get("tools")
    if tools is not None and not valid_tools(tools):
        return {"error": "invalid_tools"}
    with providers.CREDENTIAL_LOCK:
        if "route" in request:
            if not model_authority(source):
                return {"error": "denied"}
            route = pinned_route(request["route"], protocol)
        else:
            route = selected_route()
            if not route:
                return {"error": "credential_not_configured"}
    options = {}
    if "instructions" in request:
        if protocol != "responses" or not isinstance(request["instructions"], str) or not capabilities(route["provider"], protocol, route["model"])["systemInstructionsAfterContext"]:
            return {"error": "instructions_not_supported"}
        options["instructions"] = request["instructions"]
    if effort is not None:
        options["effort"] = effort
    if on_text is not None:
        options.update(on_text=on_text, cancellation=cancellation)
    outcome = request_inference(source, route, request[field], tools, request.get("allow_tools", True), protocol, conversation, **options)
    return {"ok": outcome}


def operation(source, request):
    op = request.get("op")
    if op in ("responses", "chat_completions"):
        return inference_operation(source, request)
    if op == "resolve_model":
        if not model_authority(source):
            return {"error": "denied"}
        return {"ok": resolve_model(source, request.get("selection"), request.get("api", "responses"))}
    if op == "resolve_auxiliary_model":
        return {"ok": auxiliary_route(source)}
    if op == "model_capabilities":
        if not model_authority(source) or not isinstance(request.get("api"), str) or request["api"] not in ("responses", "chat_completions", "messages", "generate_content"):
            return {"error": "denied"}
        api = request["api"]
        route = resolve_model(source, request.get("selection"), api if api in ("responses", "chat_completions") else "responses")
        return {"ok": capabilities(route["provider"], api, route["model"])}
    if op == "available_models":
        return {"ok": available_models()}
    if op in ("provider_status", "provider_models", "provider_select", "auxiliary_select", "provider_disconnect", "go_connect", "go_oauth_begin", "go_oauth_poll", "go_oauth_cancel", "oauth_begin", "oauth_finish"):
        if op == "provider_status":
            return {"ok": {**providers.status(), "auxiliary": providers.read_file("auxiliary-provider.json")}}
        if op == "provider_models":
            return {"ok": providers.models(request.get("provider"))}
        if op == "provider_select":
            providers.select(request.get("provider"), request.get("model"))
            return {"ok": True}
        if op == "auxiliary_select":
            selection = {"provider": request.get("provider"), "model": request.get("model")}
            resolve_model("root", selection)
            providers.save_file("auxiliary-provider.json", selection)
            return {"ok": True}
        if op == "oauth_begin":
            return {"ok": providers.start_chatgpt(request.get("owner"))}
        if op == "oauth_finish":
            invalidate_routes("chatgpt")
            return {"ok": providers.finish_chatgpt(request.get("owner"), request.get("callback"))}
        if op == "go_oauth_begin":
            return {"ok": providers.go_begin(request.get("owner"))}
        if op == "go_oauth_poll":
            value = providers.go_poll(request.get("owner"), request.get("id"))
            if value["state"] == "connected":
                invalidate_routes("opencode-go")
            return {"ok": value}
        if op == "go_oauth_cancel":
            return {"ok": providers.go_cancel(request.get("owner"), request.get("id"))}
        if op == "go_connect":
            invalidate_routes("opencode-go")
            return {"ok": providers.go_connect(request.get("key"))}
        provider = request.get("provider")
        if provider == "chatgpt":
            value = providers.disconnect_chatgpt()
        elif provider == "opencode-go":
            value = providers.disconnect_go()
        else:
            return {"error": "unknown_provider"}
        invalidate_routes(provider)
        active = providers.read_file("active-provider.json")
        if active and active["provider"] == provider:
            (Path("/data") / "active-provider.json").unlink(missing_ok=True)
        auxiliary = providers.read_file("auxiliary-provider.json")
        if auxiliary and auxiliary["provider"] == provider:
            (Path("/data") / "auxiliary-provider.json").unlink(missing_ok=True)
        return {"ok": value}
    if op in ("credential_set", "credential_delete", "credential_status", "credential_check"):
        if op == "credential_check":
            response = handle(source, {"op": "complete", "messages": [{"role": "user", "content": "Reply OK."}]})
            return {"ok": {"connected": True}} if "ok" in response else response
        if op == "credential_delete":
            invalidate_routes("compatible")
            CREDENTIAL.unlink(missing_ok=True)
            auxiliary = providers.read_file("auxiliary-provider.json")
            if auxiliary and auxiliary["provider"] == "compatible":
                (Path("/data") / "auxiliary-provider.json").unlink(missing_ok=True)
            return {"ok": True}
        if op == "credential_status":
            current = read_credential()
            return {"ok": {"configured": current is not None,
                           "model": current["model"] if current else None,
                           "endpoint": current["endpoint"] if current else None}}
        token, endpoint, model = (request.get(k) for k in ("token", "endpoint", "model"))
        if not all(isinstance(v, str) and v and "\r" not in v and "\n" not in v for v in (token, endpoint, model)):
            return {"error": "invalid_credential"}
        parts = urlsplit(endpoint)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            return {"error": "invalid_endpoint"}
        temp = CREDENTIAL.with_suffix(".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump({"token": token, "endpoint": endpoint, "model": model}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, CREDENTIAL)
        invalidate_routes("compatible")
        (providers.DATA / "active-provider.json").unlink(missing_ok=True)
        auxiliary = providers.read_file("auxiliary-provider.json")
        if auxiliary and auxiliary["provider"] == "compatible":
            (Path("/data") / "auxiliary-provider.json").unlink(missing_ok=True)
        return {"ok": True}
    if op != "complete":
        return {"error": "unknown_operation"}
    if set(request) != {"op", "messages"} or not valid_messages(request["messages"]):
        return {"error": "invalid_messages"}
    route = selected_route()
    if not route:
        return {"error": "credential_not_configured"}
    outcome = request_inference(source, route, request["messages"])
    return {"ok": outcome["text"]}


if __name__ == "__main__":
    os.umask(0o077)
    def serve_instance(identity, request, client):
        source = identity["type"]
        if source == "agent":
            source = "/".join((source, identity["instance"]))
        elif not model_authority(source):
            source = "/".join((source, identity["instance"], identity["id"]))
        return handle(source, request, client, scopes=identity.get("scope", []))
    serve(serve_instance, pass_socket=True, concurrent=True)
