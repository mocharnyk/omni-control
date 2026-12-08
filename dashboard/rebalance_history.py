# History of the rebalance runs (collect / distribute / withdraw all / transfer / gas), read back
# from the event log: every run writes "REBALANCE <KIND> started by <user>: ...", one
# "Rebalance ..." line per account and "REBALANCE <KIND> finished: ok/total". Runs never overlap
# (one lock), so the account lines between a start and its finish belong to that run.
import re
from typing import Any

from .db import Database

_START = re.compile(
    r"REBALANCE (?P<kind>[A-Z ]+?) started by (?P<author>.+?): (?P<n>\d+) account\(s\), (?P<total>.+)$"
)
_FINISH = re.compile(r"REBALANCE (?P<kind>[A-Z ]+?) finished: (?P<ok>\d+)/(?P<n>\d+)")
_OMNI_ID = re.compile(r"\s*\((?:Omni transfer|Omni) [^)]*\)")


def history(db: Database, since: float, limit: int = 100) -> list[dict[str, Any]]:
    """Runs started at or after `since`, newest first."""
    runs: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for r in db.all(
        "SELECT ts, account, level, message FROM events WHERE ts >= ? AND "
        "(message LIKE 'REBALANCE %' OR message LIKE 'Rebalance %') ORDER BY id",
        (since,),
    ):
        msg = r["message"]
        m = _START.match(msg)
        if m:
            cur = {
                "kind": m["kind"].lower().replace(" ", "_"),
                "author": m["author"],
                "started_at": r["ts"],
                "finished_at": None,
                "total": m["total"],
                "accounts": int(m["n"]),
                "ok": 0,
                "failed": 0,
                "status": "running",
                "items": [],
            }
            runs.append(cur)
            continue
        if cur is None:
            continue
        m = _FINISH.match(msg)
        if m:
            cur["finished_at"] = r["ts"]
            cur["status"] = "done" if r["level"] == "success" else "failed"
            cur = None
            continue
        if msg.startswith("REBALANCE aborted"):
            cur["items"].append({"ts": r["ts"], "account": None, "ok": False, "detail": msg})
            continue
        if msg.startswith("Rebalance FAILED: "):
            cur["failed"] += 1
            detail, ok = msg[len("Rebalance FAILED: ") :], False
        elif msg.startswith("Rebalance ") and r["account"]:
            cur["ok"] += 1
            detail, ok = _OMNI_ID.sub("", msg[len("Rebalance ") :]), True
        else:
            continue
        cur["items"].append({"ts": r["ts"], "account": r["account"], "ok": ok, "detail": detail})
    return runs[::-1][:limit]
