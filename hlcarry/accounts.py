"""Username + password accounts with optional authenticator-app 2FA, roles, invites and sessions.

  [auth] provider = "accounts"   # default
  [auth] provider = "local"      # tests only: passwordless sign-in from trusted addresses

Storage: data/auth/users.json (file mode 0600). Passwords are hashed with argon2id; 2FA secrets
are stored for TOTP (RFC 6238, 6 digits, 30 s). Plaintext passwords are never stored or logged.

Rules:
  * First run: while no user exists, a request from this machine (127.0.0.1 / ::1) may create the
    first account, which is an admin. After that, setup is closed.
  * Lockout: 5 failed sign-ins for a username lock it for 15 minutes (and 20 failures from one
    address lock the address).
  * Sessions: random token in an HttpOnly, SameSite=Strict cookie. They expire after 12 h idle
    (7 days at most), live in memory (a restart signs everyone out), and admins can revoke them.
    Each session has a CSRF token that every POST must echo in X-CSRF-Token.
  * Roles: admin (everything), trader (strategies, kill switch, settings), viewer (read-only, plus Ask).
  * Invites: one-time links valid 48 h; the invitee sets their own password.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .auth import COOKIE, AuthError, _set_cookie, _token_from

ROLES = ("admin", "trader", "viewer")
ROLE_RANK = {"viewer": 0, "trader": 1, "admin": 2}
IDLE_TTL_S = 12 * 3600
MAX_TTL_S = 7 * 86400
INVITE_TTL_S = 48 * 3600
LOCK_AFTER = 5
LOCK_S = 15 * 60
IP_LOCK_AFTER = 20
USERNAME_RE = re.compile(r"[a-z][a-z0-9._-]{1,31}")
LOCALHOST = ("127.0.0.1/32", "::1/128")


class NeedCode(AuthError):
    """Password was right; a 2FA code is needed next."""

    def __init__(self):
        super().__init__(401, "enter the 6-digit code from your authenticator app")


# ---------------- passwords ----------------
def _hasher():
    from argon2 import PasswordHasher
    return PasswordHasher()        # argon2id, 64 MiB, t=3, p=4


def hash_password(pw: str) -> str:
    return _hasher().hash(pw)


def verify_password(stored: str | None, pw: str) -> bool:
    if not stored:
        return False
    from argon2.exceptions import Argon2Error
    try:
        return _hasher().verify(stored, pw)
    except (Argon2Error, ValueError):
        return False


def password_problem(pw: str, username: str = "") -> str | None:
    """None if the password is acceptable, else a short reason."""
    if len(pw) < 10:
        return "use at least 10 characters"
    if username and username.lower() in pw.lower():
        return "don't include your username"
    classes = sum(bool(re.search(p, pw)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^A-Za-z0-9]"))
    if len(pw) < 16 and classes < 3:
        return "mix at least three of: lowercase, uppercase, digits, symbols (or use 16+ characters)"
    if len(set(pw)) < 5:
        return "too repetitive"
    return None


# ---------------- TOTP (RFC 6238) ----------------
def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def totp(secret: str, t: float, step: int = 30, digits: int = 6) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    counter = int(t // step)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def totp_check(secret: str, code: str, t: float, last_counter: int | None = None) -> int | None:
    """Return the matching time-step counter (for replay protection) or None. Accepts +/- 1 step."""
    code = re.sub(r"\D", "", code or "")
    if len(code) != 6:
        return None
    for d in (-1, 0, 1):
        c = int(t // 30) + d
        if last_counter is not None and c <= last_counter:
            continue
        if hmac.compare_digest(totp(secret, c * 30), code):
            return c
    return None


def otpauth_uri(secret: str, username: str, issuer: str = "Paper desk") -> str:
    from urllib.parse import quote
    return (f"otpauth://totp/{quote(issuer)}:{quote(username)}?secret={secret}&issuer={quote(issuer)}"
            "&algorithm=SHA1&digits=6&period=30")


def qr_svg(text: str) -> str:
    """QR code as inline SVG, generated locally (segno); no external service sees the secret."""
    import io
    import segno
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=1, border=4, dark="#000000", light="#ffffff", xmldecl=False,
                                     svgns=True, nl=False, omitsize=True)     # viewBox only: scales without cropping
    return buf.getvalue().decode()


# ---------------- store ----------------
class UserStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.lock = threading.RLock()

    def load(self) -> dict:
        with self.lock:
            try:
                d = json.loads(self.path.read_text())
            except (OSError, ValueError):
                d = {}
            d.setdefault("users", [])
            d.setdefault("invites", [])
            d.setdefault("settings", {"require_2fa": False})
            return d

    def save(self, d: dict) -> None:
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.path.parent, 0o700)
            except OSError:
                pass
            tmp = self.path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(d, f, indent=1)
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)

    def user(self, d: dict, *, uid: str | None = None, username: str | None = None) -> dict | None:
        for u in d["users"]:
            if (uid and u["id"] == uid) or (username and u["username"] == username.lower()):
                return u
        return None


def public_user(u: dict) -> dict:
    return {k: u.get(k) for k in ("id", "username", "name", "role", "disabled", "created", "last_login", "pending")} | \
        {"totp": bool(u.get("totp_secret")), "locked": (u.get("locked_until") or 0) > time.time()}


# ---------------- sessions ----------------
@dataclass
class Session:
    token: str
    user_id: str
    name: str
    provider: str
    started_s: float
    last_seen_s: float
    ip: str
    user_agent: str = ""
    mfa: bool = False
    role: str = "viewer"
    username: str = ""
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    must_setup_2fa: bool = False

    def public(self, current_token: str | None = None) -> dict:
        d = {k: v for k, v in asdict(self).items() if k not in ("token", "csrf")}
        d["id"] = hashlib.sha256(self.token.encode()).hexdigest()[:10]     # handle for display/revoke, not the secret
        d["current"] = self.token == current_token
        return d


class AccountsProvider:
    name = "accounts"

    def __init__(self, store: UserStore, clock=time.time, on_event=None):
        self.store = store
        self.clock = clock
        self.on_event = on_event or (lambda kind, **kw: None)
        self._sessions: dict[str, Session] = {}
        self._ip_fail: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    @property
    def requires_mfa(self) -> bool:
        return bool(self.store.load()["settings"].get("require_2fa"))

    # ----- status / first run -----
    def has_users(self) -> bool:
        return any(not u.get("pending") or u.get("pw") for u in self.store.load()["users"])

    def first_run_allowed(self, ip: str) -> bool:
        from .auth import is_trusted
        return not self.store.load()["users"] and is_trusted(ip, LOCALHOST)

    def setup_admin(self, ip: str, user_agent: str, form: dict) -> tuple[Session, str]:
        from .auth import is_trusted
        if not is_trusted(ip, LOCALHOST):
            raise AuthError(403, "the first admin account can only be created on this machine")
        with self.store.lock:
            d = self.store.load()
            if d["users"]:
                raise AuthError(409, "an admin account already exists")
            username = str(form.get("username", "")).strip().lower()
            if not USERNAME_RE.fullmatch(username):
                raise AuthError(400, "username: 2-32 characters, lowercase letters, digits, dot, dash or underscore, starting with a letter")
            pw, pw2 = str(form.get("password", "")), str(form.get("password2", ""))
            if pw != pw2:
                raise AuthError(400, "the two passwords don't match")
            if (p := password_problem(pw, username)):
                raise AuthError(400, f"password: {p}")
            u = {"id": secrets.token_hex(8), "username": username, "name": str(form.get("name") or username)[:60],
                 "role": "admin", "pw": hash_password(pw), "created": self.clock(), "last_login": None, "disabled": False}
            d["users"].append(u)
            self.store.save(d)
        self.on_event("auth", summary=f"first admin account created: {username}", user=username, ip=ip)
        return self._start(u, ip, user_agent, mfa=False)

    # ----- sign in -----
    def _ip_locked(self, ip: str) -> bool:
        now = self.clock()
        fails = [t for t in self._ip_fail.get(ip, []) if now - t < LOCK_S]
        self._ip_fail[ip] = fails
        return len(fails) >= IP_LOCK_AFTER

    def login(self, ip: str, user_agent: str, form: dict) -> tuple[Session, str]:
        username = str(form.get("username", "")).strip().lower()
        pw = str(form.get("password", ""))
        now = self.clock()
        if self._ip_locked(ip):
            raise AuthError(429, "too many failed sign-ins from this address; try again in 15 minutes")
        with self.store.lock:
            d = self.store.load()
            u = self.store.user(d, username=username)
            if u and (u.get("locked_until") or 0) > now:
                mins = int(((u["locked_until"] - now) + 59) // 60)
                raise AuthError(429, f"too many failed sign-ins; this account is locked for {mins} more minute{'s' if mins != 1 else ''}")
            ok = bool(u) and not u.get("disabled") and verify_password(u.get("pw"), pw)
            if not ok:
                self._ip_fail.setdefault(ip, []).append(now)
                if u:
                    u["failed"] = int(u.get("failed", 0)) + 1
                    if u["failed"] >= LOCK_AFTER:
                        u["locked_until"], u["failed"] = now + LOCK_S, 0
                        self.on_event("auth", summary=f"account {username} locked for 15 minutes after {LOCK_AFTER} failed sign-ins", user=username, ip=ip)
                    self.store.save(d)
                self.on_event("auth", summary=f"failed sign-in for {username or '(blank)'}", user=username, ip=ip)
                raise AuthError(401, "wrong username or password")
            if u.get("totp_secret"):
                code = str(form.get("code", "") or "")
                if not code:
                    raise NeedCode()
                c = totp_check(u["totp_secret"], code, now, u.get("totp_last"))
                if c is None:
                    u["failed"] = int(u.get("failed", 0)) + 1
                    if u["failed"] >= LOCK_AFTER:
                        u["locked_until"], u["failed"] = now + LOCK_S, 0
                    self.store.save(d)
                    self.on_event("auth", summary=f"wrong 2FA code for {username}", user=username, ip=ip)
                    raise AuthError(401, "that code didn't match; codes change every 30 seconds")
                u["totp_last"] = c
            u["failed"], u["locked_until"], u["last_login"] = 0, None, now
            self.store.save(d)
        self.on_event("auth", summary=f"{username} signed in", user=username, ip=ip)
        return self._start(u, ip, user_agent, mfa=bool(u.get("totp_secret")))

    def _start(self, u: dict, ip: str, user_agent: str, mfa: bool) -> tuple[Session, str]:
        tok = secrets.token_urlsafe(32)
        now = self.clock()
        s = Session(tok, u["id"], u.get("name") or u["username"], self.name, now, now, ip, user_agent[:200], mfa,
                    u["role"], u["username"], must_setup_2fa=self.requires_mfa and not u.get("totp_secret"))
        with self._lock:
            self._sessions[tok] = s
        return s, _set_cookie(tok, MAX_TTL_S)

    def current(self, cookie_header: str | None, ip: str) -> Session | None:
        tok = _token_from(cookie_header)
        if not tok:
            return None
        now = self.clock()
        with self._lock:
            s = self._sessions.get(tok)
            if not s:
                return None
            if now - s.last_seen_s > IDLE_TTL_S or now - s.started_s > MAX_TTL_S:
                self._sessions.pop(tok, None)
                return None
        u = self.store.user(self.store.load(), uid=s.user_id)
        if not u or u.get("disabled"):                       # disabled or deleted: out at once
            with self._lock:
                self._sessions.pop(tok, None)
            return None
        s.role, s.name, s.last_seen_s = u["role"], u.get("name") or u["username"], now   # role changes apply immediately
        s.must_setup_2fa = self.requires_mfa and not u.get("totp_secret")
        return s

    def logout(self, cookie_header: str | None) -> str:
        tok = _token_from(cookie_header)
        if tok:
            with self._lock:
                self._sessions.pop(tok, None)
        return _set_cookie("", 0)

    def sessions(self, user_id: str | None = None) -> list[Session]:
        with self._lock:
            out = [s for s in self._sessions.values() if user_id is None or s.user_id == user_id]
        return sorted(out, key=lambda s: s.started_s, reverse=True)

    def revoke(self, *, user_id: str | None = None, handle: str | None = None, keep: str | None = None) -> int:
        n = 0
        with self._lock:
            for tok, s in list(self._sessions.items()):
                h = hashlib.sha256(tok.encode()).hexdigest()[:10]
                if (user_id and s.user_id == user_id and tok != keep) or (handle and h == handle):
                    del self._sessions[tok]
                    n += 1
        return n

    # ----- invites -----
    def _new_invite(self, d: dict, uid: str) -> str:
        token = secrets.token_urlsafe(32)
        d["invites"] = [i for i in d["invites"] if i["user_id"] != uid and i["expires"] > self.clock()]
        d["invites"].append({"user_id": uid, "hash": hashlib.sha256(token.encode()).hexdigest(), "expires": self.clock() + INVITE_TTL_S})
        return token

    def accept_invite(self, ip: str, user_agent: str, form: dict) -> tuple[Session, str]:
        token = str(form.get("token", ""))
        h = hashlib.sha256(token.encode()).hexdigest()
        with self.store.lock:
            d = self.store.load()
            inv = next((i for i in d["invites"] if hmac.compare_digest(i["hash"], h)), None)
            if not inv or inv["expires"] < self.clock():
                raise AuthError(400, "this invite link is invalid or has expired; ask an admin for a new one")
            u = self.store.user(d, uid=inv["user_id"])
            if not u or u.get("disabled"):
                raise AuthError(400, "this invite link is no longer valid")
            pw, pw2 = str(form.get("password", "")), str(form.get("password2", ""))
            if pw != pw2:
                raise AuthError(400, "the two passwords don't match")
            if (p := password_problem(pw, u["username"])):
                raise AuthError(400, f"password: {p}")
            u["pw"], u["pending"], u["last_login"] = hash_password(pw), False, self.clock()
            d["invites"] = [i for i in d["invites"] if i is not inv]
            self.store.save(d)
        self.on_event("auth", summary=f"{u['username']} set their password from an invite", user=u["username"], ip=ip)
        return self._start(u, ip, user_agent, mfa=False)

    # ----- admin: people -----
    def people(self) -> dict:
        d = self.store.load()
        now = self.clock()
        out = []
        for u in d["users"]:
            pu = public_user(u)
            pu["sessions"] = len(self.sessions(u["id"]))
            pu["invite_pending"] = any(i["user_id"] == u["id"] and i["expires"] > now for i in d["invites"])
            out.append(pu)
        return {"users": out, "settings": d["settings"], "roles": list(ROLES)}

    def admin_action(self, actor: Session, body: dict) -> dict:
        action = body.get("action")
        with self.store.lock:
            d = self.store.load()
            if action == "require_2fa":
                old = bool(d["settings"].get("require_2fa"))
                d["settings"]["require_2fa"] = bool(body.get("on"))
                self.store.save(d)
                self.on_event("settings_change", summary=f"require 2FA for everyone: {old} → {d['settings']['require_2fa']} by {actor.username}")
                return {"ok": True}
            if action == "invite":
                username = str(body.get("username", "")).strip().lower()
                if not USERNAME_RE.fullmatch(username):
                    raise ValueError("username: 2-32 characters, lowercase letters, digits, dot, dash or underscore")
                if self.store.user(d, username=username):
                    raise ValueError("that username is taken")
                role = body.get("role", "viewer")
                if role not in ROLES:
                    raise ValueError("role must be admin, trader or viewer")
                u = {"id": secrets.token_hex(8), "username": username, "name": str(body.get("name") or username)[:60], "role": role,
                     "pw": None, "pending": True, "created": self.clock(), "last_login": None, "disabled": False}
                d["users"].append(u)
                token = self._new_invite(d, u["id"])
                self.store.save(d)
                self.on_event("settings_change", summary=f"{actor.username} invited {username} as {role}")
                return {"ok": True, "invite_token": token, "expires_h": INVITE_TTL_S // 3600}
            u = self.store.user(d, uid=str(body.get("user_id", "")))
            if not u:
                raise ValueError("no such user")
            admins = [x for x in d["users"] if x["role"] == "admin" and not x.get("disabled")]
            last_admin = u["role"] == "admin" and len(admins) <= 1
            if action == "role":
                role = body.get("role")
                if role not in ROLES:
                    raise ValueError("role must be admin, trader or viewer")
                if last_admin and role != "admin":
                    raise ValueError("you can't demote the last admin")
                old, u["role"] = u["role"], role
                self.store.save(d)
                self.on_event("settings_change", summary=f"{actor.username} changed {u['username']}'s role: {old} → {role}")
                return {"ok": True}
            if action in ("disable", "enable"):
                if action == "disable" and (u["id"] == actor.user_id or last_admin):
                    raise ValueError("you can't disable yourself or the last admin")
                u["disabled"] = action == "disable"
                self.store.save(d)
                if u["disabled"]:
                    self.revoke(user_id=u["id"])
                self.on_event("settings_change", summary=f"{actor.username} {action}d {u['username']}")
                return {"ok": True}
            if action == "reset":
                if u["id"] == actor.user_id:
                    raise ValueError("change your own password under Account & security")
                u["pw"], u["pending"], u["totp_secret"], u["totp_last"] = None, True, None, None
                token = self._new_invite(d, u["id"])
                self.store.save(d)
                self.revoke(user_id=u["id"])
                self.on_event("settings_change", summary=f"{actor.username} reset {u['username']}'s password and 2FA (new invite link)")
                return {"ok": True, "invite_token": token, "expires_h": INVITE_TTL_S // 3600}
            if action == "revoke":
                n = self.revoke(user_id=u["id"], keep=actor.token if u["id"] == actor.user_id else None)
                self.on_event("auth", summary=f"{actor.username} signed {u['username']} out of {n} session(s)")
                return {"ok": True, "revoked": n}
            if action == "delete":
                if body.get("confirm") != u["username"]:
                    raise ValueError("type the username to confirm")
                if u["id"] == actor.user_id or last_admin:
                    raise ValueError("you can't delete yourself or the last admin")
                d["users"] = [x for x in d["users"] if x is not u]
                d["invites"] = [i for i in d["invites"] if i["user_id"] != u["id"]]
                self.store.save(d)
                self.revoke(user_id=u["id"])
                self.on_event("settings_change", summary=f"{actor.username} deleted user {u['username']}")
                return {"ok": True}
        raise ValueError("unknown action")

    # ----- self service -----
    def account(self, s: Session) -> dict:
        d = self.store.load()
        u = self.store.user(d, uid=s.user_id) or {}
        return {"user": public_user(u) if u else None, "sessions": [x.public(s.token) for x in self.sessions(s.user_id)],
                "require_2fa": bool(d["settings"].get("require_2fa"))}

    def account_action(self, s: Session, body: dict) -> dict:
        action = body.get("action")
        with self.store.lock:
            d = self.store.load()
            u = self.store.user(d, uid=s.user_id)
            if not u:
                raise ValueError("no such user")
            if action == "password":
                if not verify_password(u.get("pw"), str(body.get("current", ""))):
                    raise ValueError("your current password is wrong")
                pw, pw2 = str(body.get("password", "")), str(body.get("password2", ""))
                if pw != pw2:
                    raise ValueError("the two new passwords don't match")
                if (p := password_problem(pw, u["username"])):
                    raise ValueError(f"password: {p}")
                u["pw"] = hash_password(pw)
                self.store.save(d)
                n = self.revoke(user_id=u["id"], keep=s.token)
                self.on_event("auth", summary=f"{u['username']} changed their password (signed out {n} other session(s))")
                return {"ok": True}
            if action == "totp_begin":
                # One pending secret until it's confirmed: reopening the panel or a page refresh shows the same
                # key, so the code in the app keeps matching. "new": true (Show a new QR) replaces it.
                secret = u.get("totp_pending")
                if not secret or body.get("new") or self.clock() - float(u.get("totp_pending_s") or 0) > 3600:
                    secret = new_totp_secret()
                    u["totp_pending"], u["totp_pending_s"] = secret, self.clock()
                    self.store.save(d)
                uri = otpauth_uri(secret, u["username"])
                return {"ok": True, "secret": secret, "qr_svg": qr_svg(uri), "uri": uri}
            if action == "totp_confirm":
                secret = u.get("totp_pending")
                c = totp_check(secret, str(body.get("code", "")), self.clock()) if secret else None
                if c is None:
                    raise ValueError("Code didn't match. Check your phone's time is set automatically, then try the newest code. "
                                     "If you added this account to your app more than once, use the newest entry, or press Show a new QR.")
                u["totp_secret"], u["totp_last"], u["totp_pending"], u["totp_pending_s"] = secret, c, None, None
                self.store.save(d)
                self.on_event("auth", summary=f"{u['username']} turned on 2FA")
                return {"ok": True}
            if action == "totp_disable":
                if not verify_password(u.get("pw"), str(body.get("password", ""))):
                    raise ValueError("your password is wrong")
                if d["settings"].get("require_2fa"):
                    raise ValueError("an admin requires 2FA for everyone")
                u["totp_secret"], u["totp_last"] = None, None
                self.store.save(d)
                self.on_event("auth", summary=f"{u['username']} turned off 2FA")
                return {"ok": True}
            if action == "revoke":
                n = self.revoke(handle=str(body.get("session", "")))
                return {"ok": True, "revoked": n}
        raise ValueError("unknown action")


# Required role per POST endpoint (GETs: any signed-in user unless listed in ADMIN_GETS).
POST_ROLE = {
    "/api/kill": "trader", "/api/backtest": "trader", "/api/connections/test": "trader", "/api/lab/run": "trader",
    "/api/strategy/validate": "trader", "/api/strategy/backtest": "trader", "/api/strategy/save": "trader",
    "/api/strategy/action": "trader", "/api/settings": "trader",
    "/api/people": "admin", "/api/capital": "admin",
    "/api/chat": "viewer", "/api/chat/reset": "viewer", "/api/account": "viewer",
}
ADMIN_GETS = {"/api/people", "/api/capital"}


def allowed(role: str, need: str) -> bool:
    return ROLE_RANK.get(role, -1) >= ROLE_RANK.get(need, 99)
