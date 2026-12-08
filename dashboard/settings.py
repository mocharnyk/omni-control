# Omni dashboard — control layer around delta-farmer. Runtime settings from environment.
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parent.parent


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw) if raw and raw.strip() else default


def _env_bool(name: str, default: bool) -> bool:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _env_path(name: str, default: Path) -> Path:
    raw = os.getenv(name)
    return Path(raw).resolve() if raw else default


@dataclass
class Settings:
    engine_root: Path = ENGINE_ROOT
    data_dir: Path = field(default_factory=lambda: _env_path("DASH_DATA_DIR", ENGINE_ROOT / "data"))
    runtime_dir: Path = field(
        default_factory=lambda: _env_path("DASH_RUNTIME_DIR", ENGINE_ROOT / "runtime")
    )
    static_dir: Path = field(
        default_factory=lambda: _env_path(
            "DASH_STATIC_DIR", ENGINE_ROOT / "dashboard" / "web" / "dist"
        )
    )

    # Auth
    cookie_secure: bool = field(default_factory=lambda: _env_bool("DASH_COOKIE_SECURE", True))
    session_ttl_sec: int = field(default_factory=lambda: _env_int("DASH_SESSION_TTL", 12 * 3600))
    login_max_attempts: int = field(default_factory=lambda: _env_int("DASH_LOGIN_MAX_ATTEMPTS", 5))
    login_window_sec: int = field(default_factory=lambda: _env_int("DASH_LOGIN_WINDOW", 15 * 60))

    # Workers
    worker_command: list[str] = field(default_factory=list)  # empty = engine default
    stop_timeout_sec: int = field(default_factory=lambda: _env_int("DASH_STOP_TIMEOUT", 300))
    # workers keep trading through a dashboard restart and are adopted by the next run (Linux)
    keep_workers: bool = field(
        default_factory=lambda: _env_bool("DASH_KEEP_WORKERS", sys.platform != "win32")
    )
    max_restarts: int = field(default_factory=lambda: _env_int("DASH_MAX_RESTARTS", 3))
    restart_backoff_sec: int = field(default_factory=lambda: _env_int("DASH_RESTART_BACKOFF", 60))
    restart_window_sec: int = field(default_factory=lambda: _env_int("DASH_RESTART_WINDOW", 3600))
    log_level: str = field(default_factory=lambda: os.getenv("LOGURU_LEVEL") or "DEBUG")

    # Monitoring (per account). Keep low to avoid Cloudflare challenges and Omni load.
    monitor_enabled: bool = field(default_factory=lambda: _env_bool("DASH_MONITOR", True))
    monitor_interval_sec: int = field(default_factory=lambda: _env_int("DASH_MONITOR_INTERVAL", 60))
    profile_interval_sec: int = field(
        default_factory=lambda: _env_int("DASH_PROFILE_INTERVAL", 30 * 60)
    )
    events_retention_days: int = field(default_factory=lambda: _env_int("DASH_EVENTS_DAYS", 30))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "dashboard.db"

    @property
    def workers_dir(self) -> Path:
        return self.runtime_dir / "workers"

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.runtime_dir, self.workers_dir):
            path.mkdir(parents=True, exist_ok=True)
            try:
                path.chmod(0o700)
            except OSError:
                pass
