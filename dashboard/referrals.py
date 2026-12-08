# Telegram /refs (2026-11-27, the operator's request): every account's own Omni referral code as a
# share link, from the profile sync (account_state.referral_json, see dashboard/omni.referral_view).
# Omni unlocks an account's code at $1M of its own volume; the link format is the web app's own
# Rewards → Referrals «Share» (`${origin}/?ref=${code}`).
# Two people share the links (Twitter etc.), so /take m54 (or the code) marks a code as «in work»
# by the sender: /refs strikes it through with who and since when, so the other one takes another.
# /drop m54 gives it back; the mark also goes once Omni shows every invite of the code used
# (setting `referral_claims`: {code: {"by", "at"}}).
import html
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from .notify import MESSAGE_BREAK

LINK = "https://omni.variational.io/?ref={code}"
CLAIMS_SETTING = "referral_claims"
PER_MESSAGE = 25  # lines per Telegram message (4096 chars max)
TZ = ZoneInfo("Europe/Berlin")

Claims = dict[str, dict[str, Any]]


def _free(r: dict[str, Any]) -> int:
    return max((r.get("max") or 0) - (r.get("used") or 0), 0)


def _vol(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _when(at: float) -> str:
    return datetime.fromtimestamp(at, TZ).strftime("%d.%m %H:%M")


def prune(accounts: list[dict[str, Any]], claims: Claims) -> Claims:
    """Only the marks of codes that still have a free invite."""
    out: Claims = {}
    for a in accounts:
        r = a.get("referral") or {}
        code = r.get("code") or ""
        if isinstance(claims.get(code), dict) and _free(r) > 0:
            out[code] = claims[code]
    return out


def _find(accounts: list[dict[str, Any]], token: str) -> dict[str, Any] | None:
    t = token.strip().lower()
    for a in accounts:
        r = a.get("referral") or {}
        if a["name"].lower() == t or (r.get("code") or "").lower() == t:
            return a
    return None


def take(
    accounts: list[dict[str, Any]], claims: Claims, args: list[str], who: str, now: float
) -> tuple[Claims, str]:
    """/take m54 | /take OMNI…: the code is in work (being shared) by `who`."""
    claims = prune(accounts, claims)
    if not args:
        return (
            claims,
            "Напиши, яку рефку береш: <code>/take m54</code> або <code>/take OMNI…</code>",
        )
    a = _find(accounts, args[0])
    r = (a or {}).get("referral") or {}
    if not a or not r.get("code"):
        return claims, f"Не знайшов рефку «{html.escape(args[0])}». /refs — список."
    if _free(r) <= 0:
        return claims, f"У {html.escape(a['name'])} усі запрошення вже використані."
    mark = claims.get(r["code"])
    if mark and mark["by"] != who:
        return claims, (
            f"{html.escape(a['name'])} уже в роботі у {html.escape(mark['by'] or '?')} "
            f"з {_when(mark['at'])}. Візьми іншу: /refs"
        )
    claims[r["code"]] = {"by": who, "at": now}
    link = LINK.format(code=html.escape(r["code"]))
    return claims, (
        f"✅ <b>{html.escape(a['name'])}</b> в роботі у {html.escape(who or '?')} "
        f"({_free(r)} з {r.get('max') or '?'} вільних)\n{link}"
    )


def drop(accounts: list[dict[str, Any]], claims: Claims, args: list[str]) -> tuple[Claims, str]:
    """/drop m54: the code is free to take again."""
    claims = prune(accounts, claims)
    a = _find(accounts, args[0]) if args else None
    code = ((a or {}).get("referral") or {}).get("code")
    if not a or not code or code not in claims:
        return claims, "Ця рефка не в роботі. Приклад: <code>/drop m54</code>"
    del claims[code]
    return claims, f"↩️ <b>{html.escape(a['name'])}</b> знову вільна."


def refs_message(accounts: list[dict[str, Any]], claims: Claims | None = None) -> str:
    """The /refs reply: free codes first (a link per line), the ones in work struck through with
    who and since when, then the used-up codes, then how many are still locked."""
    claims = prune(accounts, claims or {})
    with_code = [a for a in accounts if (a.get("referral") or {}).get("code")]
    if not any(a.get("referral") for a in accounts):
        return "🎟 Реф-коди ще не підтягнулись (оновлюються з профілем акаунта раз на ~30 хв)."

    free = sorted(
        (a for a in with_code if _free(a["referral"]) > 0),
        key=lambda a: (
            a["referral"]["code"] in claims,
            -_free(a["referral"]),
            a["name"],
        ),
    )
    full = sorted((a for a in with_code if _free(a["referral"]) == 0), key=lambda a: a["name"])
    locked = [a for a in accounts if a.get("referral") and not a["referral"].get("code")]
    open_ = [a for a in free if a["referral"]["code"] not in claims]

    lines = [
        f"🎟 <b>Рефки</b>: вільних {len(open_)}"
        + (f", в роботі {len(claims)}" if claims else "")
        + " · /take m54 — взяти в роботу"
    ]
    for a in free:
        r = a["referral"]
        line = (
            f"<b>{html.escape(a['name'])}</b> · {_free(r)} з {r.get('max') or '?'} · "
            + LINK.format(code=html.escape(r["code"]))
        )
        if mark := claims.get(r["code"]):
            line = f"<s>{line}</s> — у {html.escape(mark['by'] or '?')} з {_when(mark['at'])}"
        lines.append(line)
    if full:
        lines.append(
            "Усі запрошення використані: "
            + ", ".join(
                f"{html.escape(a['name'])} <code>{html.escape(a['referral']['code'])}</code>"
                for a in full
            )
        )
    if locked:
        near = sorted(locked, key=lambda a: -_vol(a["referral"].get("own_volume")))[:5]
        lines.append(
            f"Ще закриті (код відкривається на $1M обсягу): {len(locked)}. Найближчі: "
            + ", ".join(
                f"{html.escape(a['name'])} ${_vol(a['referral'].get('own_volume')) / 1e6:.2f}M"
                for a in near
            )
        )
    chunks = [lines[i : i + PER_MESSAGE] for i in range(0, len(lines), PER_MESSAGE)]
    return MESSAGE_BREAK.join("\n".join(c) for c in chunks)
