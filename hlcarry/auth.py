"""Dashboard sign-in, behind one small interface so SSO with MFA can slot in later.

  [auth] provider = "local"   # today: sign in only from this Mac (127.0.0.1)
  [auth] provider = "oidc"    # planned: single sign-on with MFA; not implemented

Sessions are random tokens in an HttpOnly, SameSite=Strict cookie, kept in
server memory. Restarting the dashboard signs everyone out, which is fine for a
local tool and the right default for a trading console.
"""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Protocol

COOKIE = "hlc_session"
SESSION_TTL_S = 7 * 86400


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

    def public(self, current_token: str | None = None) -> dict:
        d = {k: v for k, v in asdict(self).items() if k != "token"}
        d["id"] = self.token[:8]          # short handle for display, never the secret itself
        d["current"] = self.token == current_token
        return d


class AuthError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class AuthProvider(Protocol):
    name: str
    requires_mfa: bool

    def current(self, cookie_header: str | None, ip: str) -> Session | None: ...
    def login(self, ip: str, user_agent: str, form: dict) -> tuple[Session, str]: ...
    def logout(self, cookie_header: str | None) -> str: ...
    def sessions(self) -> list[Session]: ...


def is_trusted(ip: str, networks) -> bool:
    import ipaddress
    try:
        addr = ipaddress.ip_address((ip or "").split("%")[0])
    except ValueError:
        return False
    if getattr(addr, "ipv4_mapped", None):
        addr = addr.ipv4_mapped
    for n in networks:
        try:
            if addr in ipaddress.ip_network(n, strict=False):
                return True
        except ValueError:
            continue
    return False


def _token_from(cookie_header: str | None) -> str | None:
    if not cookie_header:
        return None
    for part in cookie_header.split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE and v:
            return v
    return None


def _set_cookie(token: str, max_age: int) -> str:
    return f"{COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"


@dataclass
class LocalProvider:
    """One user, sign-in allowed only from the machine the dashboard runs on."""
    user_name: str = "Dom"
    trusted: tuple = ("127.0.0.1/32", "::1/128")
    name: str = "local"
    requires_mfa: bool = False
    clock: object = time.time
    _sessions: dict[str, Session] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def current(self, cookie_header, ip):
        tok = _token_from(cookie_header)
        if not tok:
            return None
        with self._lock:
            s = self._sessions.get(tok)
            now = self.clock()
            if not s or now - s.started_s > SESSION_TTL_S:
                self._sessions.pop(tok, None)
                return None
            s.last_seen_s = now
            return s

    def login(self, ip, user_agent, form):
        if not is_trusted(ip, self.trusted):
            raise AuthError(403, "local sign-in only works from a trusted address (this machine or your tailnet)")
        tok = secrets.token_urlsafe(32)
        now = self.clock()
        s = Session(tok, "local", self.user_name, self.name, now, now, ip, user_agent[:200])
        with self._lock:
            self._sessions[tok] = s
        return s, _set_cookie(tok, SESSION_TTL_S)

    def logout(self, cookie_header):
        tok = _token_from(cookie_header)
        if tok:
            with self._lock:
                self._sessions.pop(tok, None)
        return _set_cookie("", 0)

    def sessions(self):
        with self._lock:
            return sorted(self._sessions.values(), key=lambda s: s.started_s, reverse=True)


def make_provider(cfg: dict) -> AuthProvider:
    kind = cfg.get("auth", {}).get("provider", "local")
    if kind == "local":
        nets = tuple(cfg.get("auth", {}).get("trusted_networks", ["127.0.0.1/32", "::1/128"]))
        return LocalProvider(user_name=cfg.get("account", {}).get("name", "Dom"), trusted=nets)
    if kind == "oidc":
        raise NotImplementedError(
            "auth.provider = 'oidc' (SSO with MFA) is planned but not implemented yet. "
            "Set [auth] provider = \"local\" in config/local.toml."
        )
    raise ValueError(f"unknown auth.provider {kind!r}; use 'local'")
