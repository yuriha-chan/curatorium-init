import base64
import hashlib
import http.client
import json
import math
import re
import os
import secrets
import time
import threading
import uuid
from pathlib import Path
from urllib.parse import urlencode, urlsplit, parse_qs, urljoin

import jwt
from network import public_http
from model_capabilities import capabilities

DATA = Path("/data")
AUTHORIZE = "https://auth.openai.com/api/accounts/authorize"
TOKEN = "https://auth.openai.com/api/accounts/oauth/token"
JWKS = "https://auth.openai.com/.well-known/jwks.json"
DISCOVERY = "https://auth.openai.com/.well-known/openid-configuration"
RESOURCE = "https://api.openai.com/v1"
CALLBACK = "http://127.0.0.1:1455/auth/callback"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
GO = "https://opencode.ai/inference/go"
GO_CONSOLE = "https://opencode.ai/console"
GO_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
pending = None
go_pending = None
CREDENTIAL_LOCK = threading.RLock()


def read_file(name):
    try:
        return json.loads((DATA / name).read_text())
    except FileNotFoundError:
        return None


def save_file(name, value):
    path = DATA / name
    temp = path.with_suffix(".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def request_json(method, url, data=None, headers=None):
    status, _, raw = public_http(method, url, data, headers)
    if not 200 <= status < 300:
        raise ValueError("provider_request_failed")
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("invalid_provider_response")
    return result


class ChatGPTAuthError(ValueError):
    def __init__(self, code, status=None, provider_error=None):
        super().__init__(code)
        self.status = status
        self.provider_error = provider_error


def form(url, fields):
    try:
        status, _, raw = public_http("POST", url, urlencode(fields).encode(),
                                     {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    except (OSError, ValueError, http.client.HTTPException):
        raise ChatGPTAuthError("chatgpt_token_unreachable") from None
    try:
        response = json.loads(raw)
    except (ValueError, UnicodeError):
        response = None
    if not 200 <= status < 300 or (isinstance(response, dict) and response.get("error")):
        code = response.get("error") if isinstance(response, dict) else None
        # Only known OAuth machine codes, never provider body, tokens or callback values.
        if code not in ("invalid_grant", "invalid_client", "invalid_request", "unauthorized_client",
                        "unsupported_grant_type", "invalid_scope", "access_denied", "temporarily_unavailable",
                        "server_error", "invalid_refresh_token", "refresh_token_expired", "refresh_token_invalidated",
                        "refresh_token_reused", "token_expired"):
            code = None
        raise ChatGPTAuthError("chatgpt_token_exchange_failed", status, code)
    if not isinstance(response, dict):
        raise ChatGPTAuthError("chatgpt_invalid_token_response", status)
    return response


def bearer(access):
    return {"Authorization": "Bearer " + access}


def host_id():
    host = read_file("chatgpt-host.json")
    if not host:
        host = {"id": "urn:uuid:" + str(uuid.uuid4())}
        save_file("chatgpt-host.json", host)
    return host["id"]


def start_chatgpt(owner):
    global pending
    if not isinstance(owner, str) or not owner:
        raise ChatGPTAuthError("chatgpt_invalid_owner")
    saved = read_file("chatgpt.json")
    registration = read_file("chatgpt-registration.json")
    client = saved["client_id"] if saved else registration["client_id"] if registration else "dynamic_agent_client"
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    args = {"client_id": client, "ext_agent_host_id": host_id(), "response_type": "code", "redirect_uri": CALLBACK,
            "scope": SCOPES, "resource": RESOURCE, "state": state, "nonce": nonce,
            "code_challenge_method": "S256", "code_challenge": challenge}
    if client == "dynamic_agent_client":
        args["agent_name_hint"] = "Curatorium"
    elif saved:
        args["id_token_hint"] = saved["id_token"]
        if not saved.get("sharing", True):
            args["prompt"] = "consent"
    pending = {"owner": owner, "state": state, "nonce": nonce, "verifier": verifier, "client": client,
               "subject": saved["subject"] if saved else None, "redirect_uri": CALLBACK, "expiry": time.monotonic() + 600}
    return {"url": AUTHORIZE + "?" + urlencode(args), "redirect_uri": CALLBACK, "expires_in": 600}


def callback_fields(callback, attempt):
    if not isinstance(callback, str):
        raise ChatGPTAuthError("chatgpt_invalid_callback")
    try:
        uri = urlsplit(callback.strip())
        wanted = urlsplit(attempt["redirect_uri"])
        fields = parse_qs(uri.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise ChatGPTAuthError("chatgpt_invalid_callback") from None
    if (uri.scheme, uri.netloc, uri.path) != (wanted.scheme, wanted.netloc, wanted.path) or uri.fragment:
        raise ChatGPTAuthError("chatgpt_invalid_callback")
    if any(len(v) != 1 for v in fields.values()) or fields.get("state", [None])[0] != attempt["state"]:
        raise ChatGPTAuthError("chatgpt_invalid_state")
    if "error" in fields:
        raise ChatGPTAuthError("chatgpt_authorization_denied")
    code = fields.get("code", [""])[0]
    client = fields.get("client_id", [attempt["client"]])[0]
    if not code:
        raise ChatGPTAuthError("chatgpt_missing_code")
    if not client.startswith("oaiapp_") or len(client) <= len("oaiapp_") or not all(33 <= ord(c) <= 126 for c in client):
        raise ChatGPTAuthError("chatgpt_missing_client")
    if attempt["client"] != "dynamic_agent_client" and client != attempt["client"]:
        raise ChatGPTAuthError("chatgpt_client_mismatch")
    return code, client


def verify_id_token(raw, client, nonce, keys):
    if not isinstance(raw, str):
        raise ValueError("invalid_identity_token")
    header = jwt.get_unverified_header(raw)
    if header.get("alg") != "RS256" or not header.get("kid"):
        raise ValueError("invalid_signing_header")
    if not isinstance(keys, list) or not all(isinstance(k, dict) for k in keys):
        raise ValueError("invalid_signing_keys")
    matches = [k for k in keys if k.get("kid") == header["kid"] and k.get("kty") == "RSA"
               and k.get("alg", "RS256") == "RS256" and k.get("use", "sig") == "sig"
               and "verify" in k.get("key_ops", ["verify"])]
    if len(matches) != 1:
        raise ValueError("invalid_signing_key")
    key = jwt.PyJWK.from_dict(matches[0]).key
    if key.key_size < 2048:
        raise ValueError("invalid_signing_key")
    claims = jwt.decode(raw, key, algorithms=["RS256"], issuer="https://auth.openai.com",
                        audience=client, leeway=5, options={"require": ["iss", "aud", "exp", "iat", "sub", "nonce"]})
    if claims["nonce"] != nonce or not isinstance(claims["sub"], str) or not claims["sub"]:
        raise ValueError("invalid_identity")
    return claims


def token_record(response, base, refresh=False):
    scopes = response.get("scope", base.get("scope", "") if refresh else "")
    if not isinstance(scopes, str) or not {"chatgpt.tokens.use.direct", "resource.invoke"}.issubset(set(scopes.split())):
        raise ChatGPTAuthError("plan_permission_required")
    access, renewable = response.get("access_token"), response.get("refresh_token")
    if refresh and not renewable:
        renewable = base.get("refresh_token")
    if not all(isinstance(v, str) and v and "\r" not in v and "\n" not in v for v in [access, renewable]):
        raise ChatGPTAuthError("invalid_tokens")
    if not isinstance(response.get("token_type"), str) or response["token_type"].lower() != "bearer":
        raise ChatGPTAuthError("invalid_token_type")
    lifetime = response.get("expires_in")
    if type(lifetime) is not int or lifetime <= 0:
        raise ChatGPTAuthError("invalid_expiry")
    return {**base, "access_token": access, "refresh_token": renewable, "scope": scopes,
            "expires_at": int(time.time()) + lifetime}


def finish_chatgpt(owner, callback):
    global pending
    attempt = pending
    if not attempt or attempt["owner"] != owner or attempt["expiry"] < time.monotonic():
        raise ChatGPTAuthError("chatgpt_authorization_expired")
    try:
        code, client = callback_fields(callback, attempt)
    except ChatGPTAuthError as error:
        if str(error) == "chatgpt_authorization_denied":
            pending = None
        raise
    # The validated callback establishes the issued registration, not a signed-in identity.
    # Retain it if the one-time code cannot be redeemed; never replace an active credential here.
    if attempt["client"] == "dynamic_agent_client":
        save_file("chatgpt-registration.json", {"client_id": client})
    pending = None
    response = form(TOKEN, {"grant_type": "authorization_code", "client_id": client, "code": code,
                            "code_verifier": attempt["verifier"], "redirect_uri": attempt["redirect_uri"], "resource": RESOURCE})
    try:
        keys = request_json("GET", JWKS)["keys"]
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        raise ChatGPTAuthError("chatgpt_signing_keys_failed") from None
    try:
        claims = verify_id_token(response.get("id_token"), client, attempt["nonce"], keys)
    except (ValueError, KeyError, TypeError, jwt.PyJWTError):
        raise ChatGPTAuthError("chatgpt_identity_verification_failed") from None
    if attempt["subject"] is not None and claims["sub"] != attempt["subject"]:
        raise ChatGPTAuthError("chatgpt_account_mismatch")
    base = {"client_id": client, "subject": claims["sub"], "email": claims.get("email"),
            "id_token": response["id_token"]}
    # Identity sign-in without plan consent is retained, but is not usable for inference.
    scopes = response.get("scope", "")
    if isinstance(scopes, str) and not {"chatgpt.tokens.use.direct", "resource.invoke"}.issubset(set(scopes.split())):
        save_file("chatgpt.json", {**base, "scope": scopes, "sharing": False})
        raise ChatGPTAuthError("plan_permission_required")
    record = token_record(response, {**base, "sharing": True})
    save_file("chatgpt.json", record)
    return {"connected": True, "email": record["email"]}


def chatgpt_access():
    record = read_file("chatgpt.json")
    if not record:
        raise ChatGPTAuthError("chatgpt_not_connected")
    if not record.get("sharing", True):
        raise ChatGPTAuthError("plan_permission_required")
    if record["expires_at"] <= int(time.time()) + 60:
        response = form(TOKEN, {"grant_type": "refresh_token", "client_id": record["client_id"],
                                "refresh_token": record["refresh_token"], "resource": RESOURCE})
        record = token_record(response, record, refresh=True)
        save_file("chatgpt.json", record)
    return record["access_token"]


def disconnect_chatgpt():
    global pending
    pending = None
    record = read_file("chatgpt.json")
    confirmed = False
    if record and record.get("refresh_token"):
        try:
            uri = request_json("GET", DISCOVERY)["revocation_endpoint"]
            parsed = urlsplit(uri)
            if parsed.scheme == "https" and parsed.netloc == "auth.openai.com" and not parsed.fragment:
                status, _, _ = public_http("POST", uri, urlencode({"token": record["refresh_token"],
                    "token_type_hint": "refresh_token", "client_id": record["client_id"]}).encode(),
                    {"Content-Type": "application/x-www-form-urlencoded"})
                confirmed = status == 200
        except Exception:
            pass
    (DATA / "chatgpt.json").unlink(missing_ok=True)
    (DATA / "chatgpt-registration.json").unlink(missing_ok=True)
    return {"remote_revoked": confirmed}


class GoAuthError(ValueError):
    pass


def go_text(value):
    return isinstance(value, str) and bool(value) and all(33 <= ord(c) <= 126 for c in value)


def go_client():
    saved = read_file("opencode-go-client.json")
    if saved:
        if not go_text(saved.get("client_id")):
            raise GoAuthError("go_client_registration_failed")
        return saved["client_id"]
    # Console registration accepts code/refresh metadata; the issued public client also uses the device grant.
    payload = {"client_name": "Curatorium", "redirect_uris": ["http://127.0.0.1:1455/opencode/callback"],
               "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
               "token_endpoint_auth_method": "none"}
    try:
        result = request_json("POST", GO_CONSOLE + "/auth/oauth/register", json.dumps(payload).encode(),
                              {"Content-Type": "application/json", "User-Agent": "Curatorium"})
        client = result.get("client_id")
        if not go_text(client) or result.get("token_endpoint_auth_method", "none") != "none" or result.get("client_secret"):
            raise ValueError("invalid public client")
    except (OSError, ValueError):
        raise GoAuthError("go_client_registration_failed") from None
    save_file("opencode-go-client.json", {"client_id": client})
    return client


def go_device_attempt(response, owner, client):
    code, user_code, raw_uri = (response.get(k) for k in ("device_code", "user_code", "verification_uri_complete"))
    lifetime, interval = response.get("expires_in"), response.get("interval", 5)
    if (not go_text(code) or not go_text(user_code) or not isinstance(raw_uri, str)
        or not raw_uri or type(lifetime) is not int or lifetime <= 0
        or type(interval) is not int or interval < 0):
        raise GoAuthError("go_invalid_authorization")
    uri = urljoin(GO_CONSOLE + "/", raw_uri)
    parts = urlsplit(uri)
    if (parts.scheme, parts.netloc, parts.path.rstrip("/")) != ("https", "opencode.ai", "/console/device") or parts.fragment:
        raise GoAuthError("go_invalid_authorization")
    stamp = time.monotonic()
    return {"owner": owner, "id": secrets.token_urlsafe(24), "client_id": client,
            "device_code": code, "user_code": user_code, "url": uri, "interval": interval,
            "expires": stamp + lifetime, "next": stamp + interval}


def go_attempt_view(attempt):
    stamp = time.monotonic()
    return {"id": attempt["id"], "url": attempt["url"], "user_code": attempt["user_code"],
            "expires_in": max(0, math.ceil(attempt["expires"] - stamp)),
            "retry_after": max(1, math.ceil(attempt["next"] - stamp))}


def go_begin(owner):
    global go_pending
    if not isinstance(owner, str) or not owner:
        raise GoAuthError("go_invalid_authorization")
    if go_pending and go_pending["expires"] > time.monotonic():
        if go_pending["owner"] != owner:
            raise GoAuthError("go_authorization_in_progress")
        return go_attempt_view(go_pending)
    go_pending = None
    client = go_client()
    try:
        response = request_json("POST", GO_CONSOLE + "/auth/device/code",
                                json.dumps({"client_id": client, "supports_org_scope": True}).encode(),
                                {"Content-Type": "application/json", "User-Agent": "Curatorium"})
        go_pending = go_device_attempt(response, owner, client)
    except (OSError, ValueError):
        raise GoAuthError("go_auth_start_failed") from None
    return go_attempt_view(go_pending)


def go_token_response(fields):
    return public_http("POST", GO_CONSOLE + "/auth/device/token", json.dumps(fields).encode(),
                       {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "Curatorium"})


def go_token_record(response, client, previous=None):
    access, refresh = response.get("access_token"), response.get("refresh_token")
    lifetime = response.get("expires_in")
    org = response.get("org_id")
    if previous is not None and org is None:
        org = previous["org_id"]
    if not isinstance(org, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", org):
        raise GoAuthError("go_workspace_required")
    if previous is not None and org != previous["org_id"]:
        raise GoAuthError("go_workspace_changed")
    if (not go_text(access) or not go_text(refresh) or
        type(lifetime) is not int or lifetime <= 0 or str(response.get("token_type", "Bearer")).lower() != "bearer"):
        raise GoAuthError("go_invalid_token")
    return {"method": "oauth", "client_id": client, "access_token": access,
            "refresh_token": refresh, "expires_at": int(time.time()) + lifetime, "org_id": org,
            "sessions": previous["sessions"] if previous else {}}


def go_headers(record):
    if record.get("method") == "oauth":
        return {**bearer(record["access_token"]), "x-org-id": record["org_id"]}
    return bearer(record["key"])


def go_catalog(record):
    if record.get("method") == "oauth":
        # The account-scoped catalog contains opencode-go only for a Go workspace.
        document = request_json("GET", GO_CONSOLE + "/api/v1/models", headers={**go_headers(record), "User-Agent": "Curatorium"})
        provider = document.get("opencode-go")
        if not isinstance(provider, dict) or not isinstance(provider.get("models"), dict):
            raise GoAuthError("go_subscription_required")
        entries = list(provider["models"].values())
    else:
        document = request_json("GET", GO + "/v1/models", headers=go_headers(record))
        entries = document.get("data", [])
    if not isinstance(entries, list):
        raise GoAuthError("go_invalid_catalog")
    return [{"id": m["id"], "name": m.get("name", m["id"])}
            for m in entries if isinstance(m, dict) and m.get("type") == "chat" and isinstance(m.get("id"), str)]


def go_poll(owner, attempt_id):
    global go_pending
    attempt = go_pending
    if not attempt or attempt["owner"] != owner or attempt["id"] != attempt_id:
        raise GoAuthError("go_authorization_expired")
    stamp = time.monotonic()
    if attempt["expires"] <= stamp:
        go_pending = None
        raise GoAuthError("go_authorization_expired")
    if attempt["next"] > stamp:
        return {"state": "pending", "retry_after": math.ceil(attempt["next"] - stamp)}
    attempt["next"] = stamp + attempt["interval"]
    try:
        status, _, raw = go_token_response({"grant_type": GO_DEVICE_GRANT, "device_code": attempt["device_code"],
                                            "client_id": attempt["client_id"]})
    except OSError:
        attempt["interval"] += 5
        attempt["next"] = time.monotonic() + attempt["interval"]
        return {"state": "pending", "retry_after": attempt["interval"]}
    if status == 429 or status >= 500:
        attempt["interval"] += 5
        attempt["next"] = time.monotonic() + attempt["interval"]
        return {"state": "pending", "retry_after": attempt["interval"]}
    try:
        response = json.loads(raw)
        if not isinstance(response, dict):
            raise ValueError("invalid response")
    except ValueError:
        go_pending = None
        raise GoAuthError("go_invalid_authorization") from None
    if response.get("error") in ("authorization_pending", "slow_down"):
        if response["error"] == "slow_down":
            attempt["interval"] += 5
        attempt["next"] = time.monotonic() + attempt["interval"]
        return {"state": "pending", "retry_after": attempt["interval"]}
    go_pending = None
    if response.get("error") == "access_denied":
        raise GoAuthError("go_authorization_denied")
    if response.get("error") == "expired_token":
        raise GoAuthError("go_authorization_expired")
    if not 200 <= status < 300 or response.get("error"):
        raise GoAuthError("go_authorization_failed")
    credential = go_token_record(response, attempt["client_id"])
    try:
        if not go_catalog(credential):
            raise GoAuthError("go_subscription_required")
    except GoAuthError:
        raise
    except (OSError, ValueError):
        raise GoAuthError("go_catalog_failed") from None
    save_file("opencode-go.json", credential)
    return {"state": "connected", "workspace": credential["org_id"]}


def go_cancel(owner, attempt_id):
    global go_pending
    if go_pending and go_pending["owner"] == owner and go_pending["id"] == attempt_id:
        go_pending = None
        return {"cancelled": True}
    return {"cancelled": False}


def go_access():
    record = read_file("opencode-go.json")
    if not record:
        raise GoAuthError("go_not_connected")
    if record.get("method") != "oauth":
        return record
    if record.get("reauth_required"):
        raise GoAuthError("go_reauthentication_required")
    if record["expires_at"] <= int(time.time()) + 60:
        status, _, raw = go_token_response({"grant_type": "refresh_token", "client_id": record["client_id"],
                                            "refresh_token": record["refresh_token"]})
        response = json.loads(raw)
        if not isinstance(response, dict):
            raise GoAuthError("go_invalid_token")
        if response.get("error") in ("invalid_grant", "invalid_token", "access_denied"):
            record["reauth_required"] = True
            save_file("opencode-go.json", record)
            raise GoAuthError("go_reauthentication_required")
        if not 200 <= status < 300 or response.get("error"):
            raise GoAuthError("go_refresh_failed")
        try:
            record = go_token_record(response, record["client_id"], record)
        except GoAuthError:
            record["reauth_required"] = True
            save_file("opencode-go.json", record)
            raise
        save_file("opencode-go.json", record)
    return record


def go_connect(key):
    global go_pending
    if not go_text(key):
        raise GoAuthError("go_invalid_key")
    request_json("GET", GO + "/v1/usage", headers=bearer(key))
    go_pending = None
    save_file("opencode-go.json", {"method": "key", "key": key, "sessions": {}})
    return {"connected": True}


def disconnect_go():
    global go_pending
    go_pending = None
    record = read_file("opencode-go.json")
    (DATA / "opencode-go.json").unlink(missing_ok=True)
    return {"disconnected": True, "remote_revoked": False, "method": record.get("method", "key") if record else None}


def chatgpt_catalog():
    headers = {**bearer(chatgpt_access()), "Accept": "application/json"}
    try:
        # The account catalog includes provider metadata that is not sent over IPC.
        status, _, raw = public_http("GET", RESOURCE + "/models", headers=headers)
    except (OSError, ValueError, http.client.HTTPException):
        raise InferenceError("provider_unreachable") from None
    if not 200 <= status < 300:
        # Expose only recognized machine codes, never provider diagnostic text.
        try:
            error = json.loads(raw).get("error")
            code = error.get("code") if isinstance(error, dict) else None
        except (ValueError, AttributeError):
            code = None
        if code not in ("subscription_sharing_user_not_eligible", "subscription_sharing_usage_limit_exceeded",
                        "subscription_sharing_usage_unavailable", "subscription_sharing_unsupported_capability",
                        "subscription_sharing_route_not_supported", "subscription_sharing_invalid_user",
                        "chatpass_v2_scope_not_authorized", "chatpass_v2_invalid_authorization_context",
                        "subscription_sharing_user_unavailable", "invalid_api_key", "insufficient_permissions"):
            code = None
        raise ChatGPTAuthError("provider_request_failed", status, code)
    try:
        document = json.loads(raw)
        entries = document["models"]
        if not isinstance(entries, list) or not all(isinstance(m, dict) for m in entries):
            raise ValueError("invalid catalog")
        rows = []
        for m in entries:
            if m.get("visibility") != "list":
                continue
            slug = m.get("slug")
            if not isinstance(slug, str) or not slug:
                raise ValueError("invalid model slug")
            name = m.get("display_name")
            rows.append({"id": slug, "name": name if isinstance(name, str) and name else slug})
    except (ValueError, KeyError, TypeError):
        raise InferenceError("invalid_provider_response") from None
    if not rows:
        raise InferenceError("chatgpt_no_models")
    return rows


def models(provider):
    if provider == "chatgpt":
        return chatgpt_catalog()
    if provider == "opencode-go":
        return go_catalog(go_access())
    raise ValueError("unknown_provider")


def select(provider, model):
    if not isinstance(model, str) or not model:
        raise ValueError("invalid_model")
    if model not in {m["id"] for m in models(provider)}:
        raise ValueError("model_not_available")
    save_file("active-provider.json", {"provider": provider, "model": model})


class InferenceError(ValueError):
    def __init__(self, code, status=None):
        super().__init__(code)
        self.status = status


class ToolCallError(InferenceError):
    pass


DSML = r"｜DSML｜\s*"
BLOCK = re.compile(r"<" + DSML + r"(function_calls|tool_calls|calls)>\s*(.*?)\s*</" + DSML + r"\1>", re.DOTALL)
INVOKE = re.compile(r"<" + DSML + r'invoke name="([a-zA-Z_][a-zA-Z0-9_-]*)">\s*(.*?)\s*</' + DSML + r"invoke>", re.DOTALL)
PARAMETER = re.compile(r"<" + DSML + r'parameter name="([a-zA-Z_][a-zA-Z0-9_]*)" string="(true|false)">(.*?)</' + DSML + r"parameter>\s*", re.DOTALL)


def dsml_calls(text):
    if "｜DSML｜" not in text:
        return []
    body = text.strip()
    fenced = re.fullmatch(r"```(?:xml|dsml)?[ \t]*\n(.*?)\n```", body, re.DOTALL | re.IGNORECASE)
    if fenced:
        body = fenced[1].strip()
    block = BLOCK.fullmatch(body)
    if not block or not block[2]:
        raise ToolCallError("invalid_tool_call")
    calls, remaining = [], block[2]
    while remaining:
        invoke = INVOKE.match(remaining)
        if not invoke or re.search(r"</?" + DSML + r"invoke\b", invoke[2]):
            raise ToolCallError("invalid_tool_call")
        args, rest = {}, invoke[2]
        while rest:
            parameter = PARAMETER.match(rest)
            if not parameter or parameter[1] in args:
                raise ToolCallError("invalid_tool_call")
            name, string, value = parameter.groups()
            try:
                args[name] = value if string == "true" else json.loads(value)
            except ValueError:
                raise ToolCallError("invalid_tool_call") from None
            rest = rest[parameter.end():]
        calls.append({"id": "dsml_" + secrets.token_urlsafe(18), "name": invoke[1], "arguments": args})
        remaining = remaining[invoke.end():].lstrip()
    return calls


def native_call(call_id, name, raw_arguments):
    if (not isinstance(call_id, str) or not call_id or
        not all(33 <= ord(c) <= 126 for c in call_id) or
        not isinstance(name, str) or not isinstance(raw_arguments, str)):
        raise ToolCallError("invalid_tool_call")
    try:
        arguments = json.loads(raw_arguments)
    except ValueError:
        raise ToolCallError("invalid_tool_call") from None
    if not isinstance(arguments, dict):
        raise ToolCallError("invalid_tool_call")
    return {"id": call_id, "name": name, "arguments": arguments}


def completion_result(text, calls, history, tools, allow_tools):
    if not isinstance(text, str):
        raise InferenceError("invalid_completion")
    fallback = False
    if tools is None:
        if calls:
            raise ToolCallError("unexpected_tool_call")
        if not text.strip():
            raise InferenceError("invalid_completion")
        # The plain completion contract does not interpret text as executable calls.
        return {"text": text, "calls": [], "history": history, "fallback": False}
    if not calls:
        calls = dsml_calls(text)
        fallback = bool(calls)
    if calls:
        if not allow_tools:
            raise ToolCallError("unexpected_tool_call")
        names = {tool["name"] for tool in tools}
        try:
            json.dumps(calls, ensure_ascii=False, allow_nan=False).encode()
        except (ValueError, UnicodeError):
            raise ToolCallError("invalid_tool_call") from None
        if (len({c["id"] for c in calls}) != len(calls) or
            any(c["name"] not in names for c in calls)):
            raise ToolCallError("invalid_tool_call")
        return {"text": "", "calls": calls, "history": history, "fallback": fallback}
    if not text.strip():
        raise InferenceError("invalid_completion")
    return {"text": text, "calls": [], "history": history, "fallback": False}


def map_roles(messages, system_role):
    return [{**m, "role": system_role} if m.get("role") == "system" else m for m in messages]


def chat_payload(model, messages, tools=None, allow_tools=True, *, provider="compatible"):
    body = {"model": model, "messages": map_roles(messages, capabilities(provider, "chat_completions", model)["systemRole"])}
    if tools is not None:
        body["tools"] = [{"type": "function", "function": tool} for tool in tools]
        body["tool_choice"] = "auto" if allow_tools else "none"
    return body


def responses_payload(model, messages, tools=None, allow_tools=True, *, provider="compatible", instructions=None):
    caps = capabilities(provider, "responses", model)
    inputs = map_roles(messages, caps["systemRole"])
    body = {"model": model, "input": inputs, "store": False, "stream": True,
            "include": ["reasoning.encrypted_content"]}
    if instructions is not None:
        if not caps["systemInstructionsAfterContext"] or not isinstance(instructions, str):
            raise InferenceError("instructions_not_supported")
        body["instructions"] = instructions
    if tools is not None:
        body["tools"] = [{"type": "function", **tool, "strict": False} for tool in tools]
        body["tool_choice"] = "auto" if allow_tools else "none"
    return body


def chat_completion(raw, tools=None, allow_tools=True):
    try:
        choice = json.loads(raw)["choices"][0]
        message = choice["message"]
        if choice.get("finish_reason") not in (None, "stop", "tool_calls"):
            raise InferenceError("incomplete_completion")
        if not isinstance(message, dict) or message.get("role", "assistant") != "assistant":
            raise InferenceError("invalid_provider_response")
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise InferenceError("invalid_provider_response")
        assistant = {"role": "assistant", "content": content}
        # Replay only assistant-message fields, including provider reasoning and tool IDs.
        for key in ("reasoning_content", "reasoning_details"):
            if key in message and message[key] is not None:
                assistant[key] = message[key]
        raw_calls = message.get("tool_calls")
        calls = []
        if raw_calls is not None:
            if not isinstance(raw_calls, list):
                raise ToolCallError("invalid_tool_call")
            if raw_calls:
                assistant["tool_calls"] = []
            for item in raw_calls:
                if not isinstance(item, dict) or item.get("type") != "function":
                    raise ToolCallError("invalid_tool_call")
                function = item.get("function")
                if not isinstance(function, dict):
                    raise ToolCallError("invalid_tool_call")
                call = native_call(item.get("id"), function.get("name"), function.get("arguments"))
                calls.append(call)
                assistant["tool_calls"].append({"id": call["id"], "type": "function",
                                                "function": {"name": call["name"], "arguments": function["arguments"]}})
        if choice.get("finish_reason") == "tool_calls" and not calls and (tools is None or "｜DSML｜" not in (content or "")):
            raise ToolCallError("invalid_tool_call")
        return completion_result(content or "", calls, [assistant], tools, allow_tools)
    except InferenceError:
        raise
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise InferenceError("invalid_provider_response") from None


def responses_completion(raw, tools=None, allow_tools=True):
    try:
        completed = json.loads(raw) if raw.lstrip().startswith(b"{") else None
        for line in raw.splitlines() if completed is None else ():
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                continue
            event = json.loads(data)
            kind = event["type"]
            if kind in ("response.failed", "response.incomplete", "error"):
                raise InferenceError("incomplete_completion")
            if kind == "response.completed":
                completed = event["response"]
        if completed is None:
            if not any(line.startswith(b"data:") for line in raw.splitlines()):
                raise InferenceError("invalid_provider_response")
            raise InferenceError("incomplete_completion")
        if not isinstance(completed, dict):
            raise InferenceError("invalid_provider_response")
        if completed.get("status", "completed") != "completed":
            raise InferenceError("incomplete_completion")
        # Completed output items preserve their original order and encrypted reasoning.
        items = completed["output"]
        if not isinstance(items, list):
            raise InferenceError("invalid_provider_response")
        text, calls = [], []
        for item in items:
            kind = item["type"]
            if kind == "function_call":
                if item.get("status", "completed") != "completed":
                    raise ToolCallError("invalid_tool_call")
                calls.append(native_call(item.get("call_id"), item.get("name"), item.get("arguments")))
            elif kind == "message":
                if item.get("status", "completed") != "completed" or item.get("role") != "assistant":
                    raise InferenceError("invalid_provider_response")
                for part in item["content"]:
                    if part["type"] == "output_text":
                        text.append(part["text"])
                    elif part["type"] == "refusal":
                        text.append(part["refusal"])
                    else:
                        raise InferenceError("invalid_provider_response")
            elif kind != "reasoning":
                raise InferenceError("invalid_provider_response")
        outcome = completion_result("".join(text), calls, items, tools, allow_tools)
        usage = completed.get("usage")
        if isinstance(usage, dict) and type(usage.get("input_tokens")) is int:
            details = usage.get("input_tokens_details")
            cached = details.get("cached_tokens") if isinstance(details, dict) else None
            outcome["usage"] = {"input_tokens": usage["input_tokens"], "cached_tokens": cached if type(cached) is int else None}
        return outcome
    except InferenceError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError):
        raise InferenceError("invalid_provider_response") from None


def endpoint_for(endpoint, protocol):
    path = "/responses" if protocol == "responses" else "/chat/completions"
    for suffix in ("/chat/completions", "/responses"):
        if endpoint.endswith(suffix):
            return endpoint[:-len(suffix)] + path
    if protocol == "chat_completions":
        return endpoint
    raise InferenceError("protocol_not_supported")


def infer(provider, model, source, messages, tools=None, allow_tools=True, credential=None, protocol=None, conversation=None, effort=None, on_text=None, cancellation=None, instructions=None):
    if protocol is None:
        protocol = "responses" if provider == "chatgpt" or (
            provider == "compatible" and credential and credential["endpoint"].endswith("/responses")) else "chat_completions"
    if protocol not in ("responses", "chat_completions"):
        raise InferenceError("protocol_not_supported")
    if protocol == "responses":
        payload = responses_payload(model, messages, tools, allow_tools, provider=provider, instructions=instructions)
    else:
        if instructions is not None:
            raise InferenceError("instructions_not_supported")
        payload = chat_payload(model, messages, tools, allow_tools, provider=provider)
    if effort is not None:
        if protocol == "responses":
            payload["reasoning"] = {"effort": effort}
        else:
            payload["reasoning_effort"] = effort
    with CREDENTIAL_LOCK:
        if provider == "chatgpt":
            if protocol != "responses":
                raise InferenceError("protocol_not_supported")
            url = RESOURCE + "/responses"
            headers = {**bearer(chatgpt_access()), "Content-Type": "application/json"}
        elif provider == "opencode-go":
            record = go_access()
            if conversation is not None:
                session = "ses_" + hashlib.sha256((source + ":" + conversation).encode()).hexdigest()[:32]
            else:
                if source not in record["sessions"]:
                    record["sessions"][source] = "ses_" + uuid.uuid4().hex
                    save_file("opencode-go.json", record)
                session = record["sessions"][source]
            headers = {**go_headers(record), "Content-Type": "application/json", "User-Agent": "Curatorium", "x-opencode-session": session}
            url = endpoint_for(GO + "/openai/v1/chat/completions", protocol)
        elif provider == "compatible" and credential:
            headers = {**bearer(credential["token"]), "Content-Type": "application/json"}
            url = endpoint_for(credential["endpoint"], protocol)
        else:
            raise InferenceError("unknown_provider")
    try:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, UnicodeError):
        raise InferenceError("invalid_messages") from None
    def on_line(line):
        if not line.startswith(b"data:"):
            return
        data = line[5:].strip()
        if data == b"[DONE]":
            return
        try:
            event = json.loads(data)
            if event.get("type") == "response.output_text.delta" and isinstance(event.get("delta"), str):
                on_text(event["delta"])
        except (ValueError, AttributeError):
            raise InferenceError("invalid_provider_response") from None

    try:
        options = {}
        if cancellation:
            cancellation.check()
            options["cancellation"] = cancellation
        if on_text is not None and protocol == "responses":
            options["on_line"] = on_line
        status, _, raw = public_http("POST", url, body, headers, **options)
    except InferenceError:
        raise
    except (OSError, ValueError, http.client.HTTPException):
        raise InferenceError("provider_unreachable") from None
    if provider == "opencode-go" and status == 401 and record.get("method") == "oauth":
        with CREDENTIAL_LOCK:
            current = read_file("opencode-go.json")
            if current and current.get("access_token") == record.get("access_token"):
                current["reauth_required"] = True
                save_file("opencode-go.json", current)
        raise GoAuthError("go_reauthentication_required")
    if not 200 <= status < 300:
        raise InferenceError("provider_request_failed", status)
    return (responses_completion if protocol == "responses" else chat_completion)(raw, tools, allow_tools)


def status():
    chatgpt, go, active = read_file("chatgpt.json"), read_file("opencode-go.json"), read_file("active-provider.json")
    return {"chatgpt": {"connected": bool(chatgpt) and chatgpt.get("sharing", True),
                        "sharing_disabled": bool(chatgpt) and not chatgpt.get("sharing", True),
                        "email": chatgpt.get("email") if chatgpt else None},
            "opencode-go": {"connected": bool(go) and not go.get("reauth_required"),
                            "method": go.get("method", "key") if go else None,
                            "workspace": go.get("org_id") if go else None,
                            "reauth_required": bool(go and go.get("reauth_required"))}, "active": active}
