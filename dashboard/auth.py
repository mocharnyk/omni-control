# Dashboard authentication: argon2id password hashes, server-side sessions (HttpOnly cookie),
# CSRF token for every mutating request, login rate limiting.
import hashlib
import secrets
import time
from collections import defaultdict, deque

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from .db import Database

SESSION_COOKIE = "omni_session"
CSRF_HEADER = "x-csrf-token"
MIN_PASSWORD_LEN = 12

_hasher = PasswordHasher()
_DUMMY_HASH = _hasher.hash("timing-equalizer-" + secrets.token_hex(8))


class AuthError(Exception):
    def __init__(self, message: str, status: int = 401):
        super().__init__(message)
        self.status = status


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LEN:
        raise AuthError(f"Пароль має містити щонайменше {MIN_PASSWORD_LEN} символів", status=400)
    return _hasher.hash(password)


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class RateLimiter:
    def __init__(self, max_attempts: int, window_sec: int):
        self.max_attempts = max_attempts
        self.window = window_sec
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, key: str, now: float) -> deque[float]:
        q = self._hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        return q

    def blocked(self, key: str) -> bool:
        return len(self._prune(key, time.time())) >= self.max_attempts

    def hit(self, key: str) -> None:
        now = time.time()
        self._prune(key, now).append(now)

    def reset(self, key: str) -> None:
        self._hits.pop(key, None)


class Auth:
    def __init__(self, db: Database, *, session_ttl: int, max_attempts: int, window_sec: int):
        self.db = db
        self.session_ttl = session_ttl
        self.limiter = RateLimiter(max_attempts, window_sec)

    def has_users(self) -> bool:
        return self.db.one("SELECT 1 FROM users LIMIT 1") is not None

    def create_user(self, username: str, password: str) -> None:
        username = username.strip()
        if not username or len(username) > 64:
            raise AuthError("Невалідний username", status=400)
        pw_hash = hash_password(password)
        self.db.run(
            "INSERT INTO users(username, password_hash, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT(username) DO UPDATE SET password_hash = excluded.password_hash",
            (username, pw_hash, time.time()),
        )
        self.db.run(
            "DELETE FROM sessions WHERE user_id = (SELECT id FROM users WHERE username = ?)",
            (username,),
        )

    def ensure_user_from_hash(self, username: str, password_hash: str) -> None:
        """Bootstrap from env (DASH_ADMIN_USER / DASH_ADMIN_PASSWORD_HASH) when no users exist."""
        if self.has_users() or not username or not password_hash.startswith("$argon2"):
            return
        self.db.run(
            "INSERT INTO users(username, password_hash, created_at) VALUES (?, ?, ?)",
            (username, password_hash, time.time()),
        )

    def login(self, username: str, password: str, client_ip: str) -> tuple[str, str, str]:
        """Return (session_token, csrf_token, username)."""
        keys = (f"ip:{client_ip}", f"user:{username.lower()}")
        if any(self.limiter.blocked(k) for k in keys):
            raise AuthError("Забагато спроб входу. Спробуйте пізніше.", status=429)
        row = self.db.one("SELECT * FROM users WHERE username = ?", (username,))
        try:
            _hasher.verify(row["password_hash"] if row else _DUMMY_HASH, password)
            if row is None:
                raise VerifyMismatchError
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            for k in keys:
                self.limiter.hit(k)
            raise AuthError("Невірний логін або пароль") from None
        for k in keys:
            self.limiter.reset(k)
        if _hasher.check_needs_rehash(row["password_hash"]):
            self.db.run(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (_hasher.hash(password), row["id"]),
            )
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = time.time()
        self.db.run("DELETE FROM sessions WHERE expires_at < ?", (now,))
        self.db.run(
            "INSERT INTO sessions(token_hash, user_id, csrf_token, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            (_sha(token), row["id"], csrf, now, now + self.session_ttl),
        )
        self.db.run("UPDATE users SET last_login_at = ? WHERE id = ?", (now, row["id"]))
        return token, csrf, row["username"]

    def session(self, token: str | None) -> dict | None:
        if not token:
            return None
        row = self.db.one(
            "SELECT s.csrf_token, s.expires_at, s.user_id, u.username FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?",
            (_sha(token),),
        )
        if not row or row["expires_at"] < time.time():
            return None
        return row

    def logout(self, token: str | None) -> None:
        if token:
            self.db.run("DELETE FROM sessions WHERE token_hash = ?", (_sha(token),))

    def change_password(self, user_id: int, current: str, new: str) -> None:
        row = self.db.one("SELECT * FROM users WHERE id = ?", (user_id,))
        if not row:
            raise AuthError("Користувача не знайдено", status=404)
        try:
            _hasher.verify(row["password_hash"], current)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            raise AuthError("Поточний пароль невірний", status=400) from None
        self.db.run(
            "UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new), user_id)
        )
        self.db.run("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def csrf_ok(session: dict, header_value: str | None) -> bool:
    return bool(header_value) and secrets.compare_digest(session["csrf_token"], header_value or "")
