import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path

import jwt
from webauthn import generate_registration_options, generate_authentication_options
from webauthn import options_to_json, verify_registration_response, verify_authentication_response, base64url_to_bytes
from webauthn.helpers.structs import AuthenticatorSelectionCriteria, ResidentKeyRequirement, UserVerificationRequirement, PublicKeyCredentialDescriptor

from sdk import endpoint, serve

DATA = Path("/data")
CONFIG = Path(__file__).with_name("auth_config.json")
USER = b"curatorium-administrator"
SESSION_SECONDS = 12 * 3600
SUDO_SECONDS = 600
CHALLENGE_SECONDS = 180


def digest(value):
    if not isinstance(value, str):
        return None
    return hashlib.sha256(value.encode()).hexdigest()


class Auth:
    def __init__(self, data, config):
        self.data = data
        self.origin = config["origin"]
        self.rp_id = config["rp_id"]
        self.session_seconds = config.get("session_seconds", SESSION_SECONDS)
        self.sudo_seconds = config.get("sudo_seconds", SUDO_SECONDS)
        self.challenge_seconds = config.get("challenge_seconds", CHALLENGE_SECONDS)
        if not all(type(v) is int and v > 0 for v in
                   (self.session_seconds, self.sudo_seconds, self.challenge_seconds)):
            raise ValueError("invalid authentication lifetime")
        self.lock = threading.RLock()
        self.pending = {}
        self.db = sqlite3.connect(data / "auth.sqlite3", check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS passkeys (id BLOB PRIMARY KEY, public_key BLOB NOT NULL, sign_count INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions (sid TEXT PRIMARY KEY, expiry INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS initialization (id INTEGER PRIMARY KEY CHECK(id=1), password TEXT NOT NULL);
        """)
        path = data / "sudo.key"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(secrets.token_bytes(32)); f.flush(); os.fsync(f.fileno())
        except FileExistsError:
            pass
        self.key = path.read_bytes()
        if len(self.key) != 32:
            raise ValueError("invalid sudo key")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.count():
                self.db.execute("DELETE FROM initialization")
            elif not self.initial_password:
                self.db.execute("INSERT INTO initialization VALUES(1,?)", (secrets.token_urlsafe(24),))

    @property
    def initial_password(self):
        row = self.db.execute("SELECT password FROM initialization WHERE id=1").fetchone()
        return row[0] if row and self.count() == 0 else None

    def count(self):
        return self.db.execute("SELECT count(*) FROM passkeys").fetchone()[0]

    def session(self, token):
        sid = digest(token)
        if sid is None:
            return None
        record = self.db.execute("SELECT expiry FROM sessions WHERE sid=?", (sid,)).fetchone()
        return sid if record and record[0] > int(time.time()) else None

    def sudo(self, sid, token):
        if not sid or not isinstance(token, str):
            return False
        try:
            claims = jwt.decode(token, self.key, algorithms=["HS256"], issuer="curatorium-auth",
                                audience="curatorium-admin", options={"require": ["exp", "iat", "sub", "sid", "jti"]})
            return claims["sub"] == "administrator" and claims["sid"] == sid
        except jwt.PyJWTError:
            return False

    def identify(self, request):
        sid = self.session(request.get("session"))
        return {"authenticated": bool(sid), "sudo": self.sudo(sid, request.get("sudo")), "session_id": sid}

    def issue_session(self):
        token = secrets.token_urlsafe(32)
        with self.db:
            self.db.execute("DELETE FROM sessions WHERE expiry<=?", (int(time.time()),))
            self.db.execute("INSERT INTO sessions VALUES(?,?)", (digest(token), int(time.time()) + self.session_seconds))
        return token

    def issue_sudo(self, sid):
        stamp = int(time.time())
        return jwt.encode({"iss": "curatorium-auth", "aud": "curatorium-admin", "sub": "administrator",
                           "sid": sid, "jti": secrets.token_urlsafe(16), "iat": stamp,
                           "exp": stamp + self.sudo_seconds}, self.key, algorithm="HS256")

    def challenge(self, purpose, options, sid=None, initial=False):
        cutoff = time.monotonic()
        self.pending = {k: v for k, v in self.pending.items() if v["expiry"] > cutoff}
        key = secrets.token_urlsafe(24)
        self.pending[key] = {"purpose": purpose, "value": options.challenge, "sid": sid,
                             "initial": initial, "expiry": cutoff + self.challenge_seconds}
        return {"ok": {"id": key, "options": json.loads(options_to_json(options))}}

    def consume(self, request, purpose):
        key = request.get("id")
        pending = self.pending.pop(key, None) if isinstance(key, str) else None
        if not pending or pending["purpose"] != purpose or pending["expiry"] <= time.monotonic():
            raise ValueError("challenge expired")
        return pending

    def descriptors(self):
        return [PublicKeyCredentialDescriptor(id=row[0]) for row in self.db.execute("SELECT id FROM passkeys")]

    def host(self, request):
        with self.lock:
            try:
                return self.handle_host(request)
            except Exception:
                self.db.rollback()
                return {"error": "authentication_failed"}

    def handle_host(self, request):
        op = request.get("op")
        who = self.identify(request)
        if op == "bootstrap":
            return {"ok": {"password": self.initial_password, "initialized": self.count() > 0}}
        if op == "status":
            return {"ok": {"initialized": self.count() > 0, "authenticated": who["authenticated"],
                           "sudo": who["sudo"], "passkeys": self.count() if who["authenticated"] else None}}
        if op == "logout":
            if who["session_id"]:
                with self.db:
                    self.db.execute("DELETE FROM sessions WHERE sid=?", (who["session_id"],))
            return {"ok": True}
        if op == "register_begin":
            initial = self.count() == 0
            if initial:
                password = request.get("password")
                expected = self.initial_password
                if not isinstance(password, str) or not password.isascii() or not expected or not hmac.compare_digest(password, expected):
                    return {"error": "initialization_denied"}
            elif not who["sudo"]:
                return {"error": "sudo_required"}
            options = generate_registration_options(rp_id=self.rp_id, rp_name="Curatorium",
                user_name="administrator", user_id=USER, user_display_name="Curatorium administrator",
                timeout=self.challenge_seconds * 1000,
                exclude_credentials=self.descriptors(), authenticator_selection=AuthenticatorSelectionCriteria(
                    resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED))
            return self.challenge("register", options, who["session_id"], initial)
        if op == "register_finish":
            pending = self.consume(request, "register")
            if not pending["initial"] and (not who["sudo"] or who["session_id"] != pending["sid"]):
                return {"error": "sudo_required"}
            verified = verify_registration_response(credential=request["credential"],
                expected_challenge=pending["value"], expected_rp_id=self.rp_id,
                expected_origin=self.origin, require_user_verification=True)
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                if pending["initial"] and (self.count() != 0 or self.initial_password is None):
                    return {"error": "already_initialized"}
                self.db.execute("INSERT INTO passkeys VALUES(?,?,?)",
                    (verified.credential_id, verified.credential_public_key, verified.sign_count))
                if pending["initial"]:
                    self.db.execute("DELETE FROM initialization")
            if pending["initial"]:
                return {"ok": {"session": self.issue_session(), "expires_in": self.session_seconds}}
            return {"ok": {"registered": True}}
        if op in ("login_begin", "sudo_begin"):
            if not self.count():
                return {"error": "setup_required"}
            if op == "sudo_begin" and not who["authenticated"]:
                return {"error": "session_required"}
            purpose = "sudo" if op == "sudo_begin" else "login"
            options = generate_authentication_options(rp_id=self.rp_id, allow_credentials=self.descriptors(),
                timeout=self.challenge_seconds * 1000,
                user_verification=UserVerificationRequirement.REQUIRED)
            return self.challenge(purpose, options, who["session_id"] if purpose == "sudo" else None)
        if op in ("login_finish", "sudo_finish"):
            purpose = "sudo" if op == "sudo_finish" else "login"
            pending = self.consume(request, purpose)
            if purpose == "sudo" and (not who["authenticated"] or who["session_id"] != pending["sid"]):
                return {"error": "session_required"}
            credential = request["credential"]
            key_id = base64url_to_bytes(credential["id"])
            row = self.db.execute("SELECT public_key,sign_count FROM passkeys WHERE id=?", (key_id,)).fetchone()
            if not row:
                return {"error": "unknown_passkey"}
            verified = verify_authentication_response(credential=credential,
                expected_challenge=pending["value"], expected_rp_id=self.rp_id, expected_origin=self.origin,
                credential_public_key=row[0], credential_current_sign_count=row[1], require_user_verification=True)
            if verified.credential_id != key_id:
                return {"error": "invalid_credential"}
            with self.db:
                self.db.execute("UPDATE passkeys SET sign_count=? WHERE id=?", (verified.new_sign_count, key_id))
            if purpose == "login":
                return {"ok": {"session": self.issue_session(), "expires_in": self.session_seconds}}
            return {"ok": {"sudo_token": self.issue_sudo(who["session_id"]), "expires_in": self.sudo_seconds}}
        return {"error": "unknown_operation"}

    def verify(self, source, request):
        if source not in ("root", "dialogue") or request.get("op") != "verify":
            return {"error": "denied"}
        with self.lock:
            return {"ok": self.identify(request)}


if __name__ == "__main__":
    os.umask(0o077)
    auth = Auth(DATA, json.loads(CONFIG.read_text()))
    threading.Thread(target=serve, args=(lambda identity, request: auth.verify(identity["type"], request),), daemon=True).start()
    endpoint("auth.sock", auth.host)
