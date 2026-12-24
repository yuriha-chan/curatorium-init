"""Read-only model catalog service.

Reports the provider/model pairs that the LLM service currently exposes as
resolvable inference routes, so that dialogue callers can see which model IDs
are usable (for example when choosing a child agent's `selection`).

The service keeps no state, performs no network access of its own and returns
only non-secret metadata.
"""

from sdk import serve, service

CALLER_TYPES = frozenset(("agent", "dialogue"))
MAX_PROVIDER_LENGTH = 64
MAX_MODELS = 500


def clean_models(rows):
    models, seen = [], set()
    for row in rows:
        if len(models) >= MAX_MODELS:
            break
        if not isinstance(row, dict):
            continue
        provider, model = row.get("provider"), row.get("model")
        if not isinstance(provider, str) or not isinstance(model, str):
            continue
        if not provider or not model or len(provider) > MAX_PROVIDER_LENGTH or len(model) > 200:
            continue
        if (provider, model) in seen:
            continue
        seen.add((provider, model))
        name = row.get("name")
        models.append({"provider": provider, "model": model,
                       "name": name if isinstance(name, str) and len(name) <= 200 else model})
    return models


def clean_errors(errors):
    if not isinstance(errors, dict):
        return {}
    cleaned = {}
    for provider, details in list(errors.items())[:8]:
        if not isinstance(provider, str) or not isinstance(details, dict):
            continue
        entry = {}
        if isinstance(details.get("error"), str):
            entry["error"] = details["error"][:80]
        if isinstance(details.get("status"), int) and not isinstance(details.get("status"), bool):
            entry["status"] = details["status"]
        if isinstance(details.get("provider_error"), str):
            entry["provider_error"] = details["provider_error"][:80]
        if entry:
            cleaned[provider] = entry
    return cleaned


def clean_default(value):
    if not isinstance(value, dict):
        return None
    provider, model = value.get("provider"), value.get("model")
    if not isinstance(provider, str) or not isinstance(model, str) or not provider or not model:
        return None
    return {"provider": provider, "model": model}


def handle(source, request):
    if not isinstance(request, dict):
        return {"error": "invalid_request"}
    if source.get("type") not in CALLER_TYPES or "basic" not in source.get("scope", []):
        return {"error": "denied"}
    op = request.get("op")
    if op != "models":
        return {"error": "unsupported_op"}
    if set(request) - {"op", "provider"}:
        return {"error": "invalid_request"}
    provider = request.get("provider")
    if provider is not None and (not isinstance(provider, str) or not provider or len(provider) > MAX_PROVIDER_LENGTH):
        return {"error": "invalid_request"}
    reply = service("llm", {"op": "available_models"})
    if not isinstance(reply, dict) or "error" in reply:
        return {"error": "llm_unavailable"}
    catalog = reply.get("ok")
    if not isinstance(catalog, dict):
        return {"error": "llm_unavailable"}
    models = clean_models(catalog.get("models") or [])
    if provider is not None:
        models = [row for row in models if row["provider"] == provider]
    return {"ok": {"models": models, "default": clean_default(catalog.get("default")),
                   "errors": clean_errors(catalog.get("errors"))}}


if __name__ == "__main__":
    serve(handle)
