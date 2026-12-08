# Turn delta-farmer's operator log lines (lib/logger.formatter) into structured activity events.
# Format: "YYYY-MM-DD HH:MM:SS | <icon> | [group/][account [progress]] › message [k=v ...]"
import re
from dataclasses import dataclass

_LINE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \| (?P<icon>\S) \| "
    r"(?:(?P<ctx>[^›]{1,80}?) › )?(?P<msg>.*)$"
)
_ANSI = re.compile(r"\x1b\[[0-9;]*m")

_LEVELS = {
    ".": "debug",
    "·": "debug",
    "i": "info",
    "!": "warning",
    "x": "error",
    "+": "success",
    "#": "error",
}

# (regex, event, promote level) — first match wins
_RULES: list[tuple[re.Pattern[str], str, str | None]] = [
    (re.compile(r"^Market (bid|ask) \S+ \S+ filled"), "position_opened", "info"),
    (re.compile(r"^Limit (bid|ask) \S+ \S+ filled"), "trade", "info"),
    (re.compile(r"^Closed \S+ \S+ with market order"), "position_closed", "info"),
    (re.compile(r"^Closed \d+ orders and \d+ positions"), "position_closed", None),
    (re.compile(r"^Trade \S+: "), "trade", None),
    (re.compile(r"^Δ .*Total P/L"), "pnl", None),
    (re.compile(r"Cloudflare", re.I), "cloudflare", None),
    (re.compile(r"^Login (ready|failed|skipped|keeps failing)"), "login", None),
    (
        re.compile(r"network errors persist|failed after \d+ attempts|Curl|timed out", re.I),
        "network_error",
        None,
    ),
    (re.compile(r"^Cycle failed|API error|ApiError", re.I), "api_error", None),
    (re.compile(r"Too many consecutive failures"), "worker_crashed", "error"),
    (
        re.compile(r"^Stop requested|^Shutdown cleanup complete|SIGTERM received"),
        "worker_stopped",
        None,
    ),
    (re.compile(r"^Starting group|^Running trading with"), "worker_started", None),
]

_SUCCESS_EVENTS = {"position_opened", "position_closed", "pnl", "trade"}


@dataclass
class ParsedLine:
    level: str
    event: str
    message: str
    account: str | None
    group: str | None
    structured: bool
    success: bool = False


def parse_line(raw: str, accounts: set[str]) -> ParsedLine:
    line = _ANSI.sub("", raw).rstrip("\r\n")
    m = _LINE.match(line)
    if not m:
        return ParsedLine("debug", "log", line, None, None, structured=False)

    level = _LEVELS.get(m["icon"], "info")
    msg = m["msg"]
    account = group = None
    if ctx := (m["ctx"] or "").strip():
        ctx = re.sub(r"\s*\[[^\]]*\]$", "", ctx)  # drop "[progress]"
        parts = ctx.split("/", 1)
        if len(parts) == 2:
            group, account = parts
        elif ctx in accounts:
            account = ctx
        else:
            group = ctx

    event = "log"
    for pattern, name, promote in _RULES:
        if pattern.search(msg):
            event = name
            if promote and level in ("debug", "info"):
                level = promote
            break

    if event == "login":
        event = "login_success" if msg.startswith("Login ready") else "login_failure"
    return ParsedLine(
        level, event, msg, account, group, structured=True, success=event in _SUCCESS_EVENTS
    )


def should_persist(p: ParsedLine) -> bool:
    """Keep the activity log useful: info+ lines and classified debug lines."""
    if not p.structured:
        return False
    return p.level != "debug" or p.event != "log"
