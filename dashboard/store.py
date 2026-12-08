# Accounts, groups, strategy versions and worker-config rendering.
import hashlib
import hmac
import json
import os
import re
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from lib.http import parse_proxy
from lib.utils import parse_eth_key

from . import strategy as st
from .db import Database
from .omni import AccountSecrets
from .vault import decrypt, encrypt, master_password, proxy_display

NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
ACTIVE_WORKER_STATES = ("starting", "running", "stopping", "backoff")


GROUP_SECTIONS = ("main", "test")


class StoreError(ValueError):
    """Validation / conflict error, safe to show to the operator (never contains secrets)."""

    def __init__(self, message: str, *, field: str | None = None, status: int = 400):
        super().__init__(message)
        self.field = field
        self.status = status


def validate_name(value: str, what: str) -> str:
    value = (value or "").strip()
    if not NAME_RE.match(value):
        raise StoreError(f"{what}: 1–32 символи: латиниця, цифри, '-', '_'", field="name")
    return value


def normalize_privkey(value: str) -> tuple[str, str]:
    """Return (key, address). Error messages never echo the key."""
    raw = (value or "").strip()
    if not raw:
        raise StoreError("Private key обов'язковий", field="privkey")
    try:
        account = parse_eth_key(raw)
    except Exception:
        raise StoreError("Невалідний EVM private key", field="privkey") from None
    return raw, account.address


def normalize_proxy(value: str | None) -> str:
    """Formats supported by the engine (lib.http.parse_proxy): URL or host:port:user:pass."""
    raw = (value or "").strip()
    if not raw:
        raise StoreError("Proxy обов'язковий (1 account = 1 proxy)", field="proxy")
    url = parse_proxy(raw)
    try:
        parts = urlsplit(url or "")
        ok = parts.scheme in ("http", "https") and bool(parts.hostname) and bool(parts.port)
    except ValueError:
        ok = False
    if not ok:
        raise StoreError(
            "Невалідний proxy. Формати: http://user:pass@host:port або host:port:user:pass",
            field="proxy",
        )
    return raw


def _proxy_fp(proxy: str) -> str:
    key = hashlib.sha256(("proxy-fp|" + master_password()).encode()).digest()
    return hmac.new(key, (parse_proxy(proxy) or proxy).encode(), hashlib.sha256).hexdigest()


BASELINE_COLS = {
    "realized_pnl": "base_realized_pnl",
    "volume": "base_volume",
    "points": "base_points",
}


def since_baseline(value: Any, base: Any) -> str | None:
    """Omni lifetime figure minus its value when the account joined the dashboard."""
    if value is None:
        return None
    try:
        return str(Decimal(str(value)) - Decimal(str(base or 0)))
    except (InvalidOperation, ValueError):
        return str(value)


class Store:
    def __init__(self, db: Database, workers_dir: Path):
        self.db = db
        self.workers_dir = workers_dir
        self._migrate()

    def _migrate(self) -> None:
        cols = {r["name"] for r in self.db.all("PRAGMA table_info(accounts)")}
        if "proxy_fp" not in cols:
            self.db.run("ALTER TABLE accounts ADD COLUMN proxy_fp TEXT")
        # rebalance: the account's own exchange deposit address (USDC on Arbitrum)
        for col in ("cex_name", "cex_addr"):
            if col not in cols:
                self.db.run(f"ALTER TABLE accounts ADD COLUMN {col} TEXT")
        # Omni lifetime pnl/volume/points at the moment the account joined the dashboard: the
        # UI shows only what was made here (imported accounts carry a previous owner's numbers).
        state_cols = {r["name"] for r in self.db.all("PRAGMA table_info(account_state)")}
        for col in BASELINE_COLS.values():
            if col not in state_cols:
                self.db.run(f"ALTER TABLE account_state ADD COLUMN {col} TEXT")
                # accounts already synced before this column existed were farmed from scratch
                self.db.run(
                    f"UPDATE account_state SET {col} = '0' WHERE profile_synced_at IS NOT NULL"
                )
        self._migrate_profiles()

    # MARK: Accounts

    def _account_row(self, account_id: int) -> dict[str, Any]:
        row = self.db.one("SELECT * FROM accounts WHERE id = ?", (account_id,))
        if not row:
            raise StoreError("Account не знайдено", status=404)
        return row

    def group_is_active(self, group_id: int | None) -> bool:
        if group_id is None:
            return False
        row = self.db.one("SELECT status FROM workers WHERE group_id = ?", (group_id,))
        return bool(row and row["status"] in ACTIVE_WORKER_STATES)

    def _require_group_stopped(self, group_id: int | None, action: str) -> None:
        if self.group_is_active(group_id):
            raise StoreError(f"Спочатку зупиніть worker групи, щоб {action}", status=409)

    def list_accounts(self) -> list[dict[str, Any]]:
        rows = self.db.all(
            "SELECT a.id, a.name, a.address, a.enabled, a.group_id, a.position, a.proxy_display, "
            "a.created_at, a.updated_at, g.name AS group_name, s.registered, s.balance, "
            "s.positions_json, s.unrealized_pnl, s.realized_pnl, s.volume, s.points, "
            "s.base_realized_pnl, s.base_volume, s.base_points, s.last_sync, "
            "s.last_error, s.last_error_at, s.proxy_status, s.proxy_ip, s.proxy_latency_ms, "
            "s.proxy_error, s.proxy_checked_at, s.referral_json, w.status AS worker_status "
            "FROM accounts a LEFT JOIN groups g ON g.id = a.group_id "
            "LEFT JOIN account_state s ON s.account_id = a.id "
            "LEFT JOIN workers w ON w.group_id = a.group_id "
            "ORDER BY a.name COLLATE NOCASE"
        )
        for r in rows:
            for field, col in BASELINE_COLS.items():
                r[field] = since_baseline(r[field], r.pop(col))
            r["enabled"] = bool(r["enabled"])
            r["registered"] = None if r["registered"] is None else bool(r["registered"])
            r["positions"] = json.loads(r.pop("positions_json") or "[]")
            r["referral"] = json.loads(r.pop("referral_json") or "null")
            r["worker_status"] = r["worker_status"] or ("stopped" if r["group_id"] else None)
        by_ip: dict[str, list[str]] = {}
        for r in rows:
            if r["proxy_ip"] and r["proxy_status"] == "ok":
                by_ip.setdefault(r["proxy_ip"], []).append(r["name"])
        for r in rows:
            peers = by_ip.get(r["proxy_ip"] or "", [])
            r["proxy_ip_shared_with"] = [n for n in peers if n != r["name"]]
        return rows

    def get_account(self, account_id: int) -> dict[str, Any]:
        for acc in self.list_accounts():
            if acc["id"] == account_id:
                return acc
        raise StoreError("Account не знайдено", status=404)

    def create_account(
        self,
        *,
        name: str,
        privkey: str,
        proxy: str,
        enabled: bool = True,
        group_id: int | None = None,
    ) -> int:
        name = validate_name(name, "Name")
        key, address = normalize_privkey(privkey)
        proxy = normalize_proxy(proxy)
        fp = _proxy_fp(proxy)
        if group_id is not None:
            self._group_row(group_id)
            self._require_group_stopped(group_id, "додати account")
        self._check_unique(name=name, address=address, proxy_fp=fp)
        now = time.time()
        with self.db.tx():
            pos = self._next_position(group_id)
            cur = self.db.run(
                "INSERT INTO accounts(name, address, enabled, group_id, position, privkey_enc, "
                "proxy_enc, proxy_display, proxy_fp, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    name,
                    address,
                    int(enabled),
                    group_id,
                    pos,
                    encrypt(key),
                    encrypt(proxy),
                    proxy_display(proxy),
                    fp,
                    now,
                    now,
                ),
            )
            account_id = int(cur.lastrowid or 0)
            self.db.run("INSERT INTO account_state(account_id) VALUES (?)", (account_id,))
        return account_id

    def _next_position(self, group_id: int | None) -> int:
        if group_id is None:
            return 0
        row = self.db.one(
            "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM accounts WHERE group_id = ?",
            (group_id,),
        )
        return int(row["p"]) if row else 0

    def _check_unique(
        self,
        *,
        name: str | None = None,
        address: str | None = None,
        proxy_fp: str | None = None,
        exclude_id: int | None = None,
    ) -> None:
        ex = exclude_id or -1
        if name and self.db.one(
            "SELECT 1 FROM accounts WHERE name = ? COLLATE NOCASE AND id != ?", (name, ex)
        ):
            raise StoreError("Account з таким name вже існує", field="name", status=409)
        if address and self.db.one(
            "SELECT 1 FROM accounts WHERE address = ? AND id != ?", (address, ex)
        ):
            raise StoreError(
                "Цей private key вже додано в іншому account", field="privkey", status=409
            )
        if proxy_fp and self.db.one(
            "SELECT 1 FROM accounts WHERE proxy_fp = ? AND id != ?", (proxy_fp, ex)
        ):
            raise StoreError(
                "Цей proxy вже використовується іншим account (1 account = 1 proxy)",
                field="proxy",
                status=409,
            )

    def update_account(
        self,
        account_id: int,
        *,
        name: str | None = None,
        privkey: str | None = None,
        proxy: str | None = None,
        enabled: bool | None = None,
    ) -> None:
        row = self._account_row(account_id)
        self._require_group_stopped(row["group_id"], "змінити account")
        sets: dict[str, Any] = {}
        if name is not None:
            sets["name"] = validate_name(name, "Name")
            self._check_unique(name=sets["name"], exclude_id=account_id)
        if privkey:
            key, address = normalize_privkey(privkey)
            self._check_unique(address=address, exclude_id=account_id)
            sets["privkey_enc"], sets["address"] = encrypt(key), address
        if proxy:
            proxy = normalize_proxy(proxy)
            fp = _proxy_fp(proxy)
            self._check_unique(proxy_fp=fp, exclude_id=account_id)
            sets.update(proxy_enc=encrypt(proxy), proxy_display=proxy_display(proxy), proxy_fp=fp)
            self.db.run(
                "UPDATE account_state SET proxy_status = NULL, proxy_ip = NULL, proxy_error = NULL, "
                "proxy_checked_at = NULL WHERE account_id = ?",
                (account_id,),
            )
        if enabled is not None:
            sets["enabled"] = int(enabled)
        if not sets:
            return
        sets["updated_at"] = time.time()
        cols = ", ".join(f"{k} = :{k}" for k in sets)
        self.db.run(f"UPDATE accounts SET {cols} WHERE id = :id", {**sets, "id": account_id})

    def delete_account(self, account_id: int) -> str:
        row = self._account_row(account_id)
        self._require_group_stopped(row["group_id"], "видалити account")
        self.db.run("DELETE FROM accounts WHERE id = ?", (account_id,))
        return row["name"]

    def account_secrets(self, account_id: int) -> AccountSecrets:
        row = self._account_row(account_id)
        proxy = decrypt(row["proxy_enc"]) if row["proxy_enc"] else None
        return AccountSecrets(row["id"], row["name"], decrypt(row["privkey_enc"]), proxy)

    # MARK: Groups (one group = one worker process = one engine strategy)

    def _group_row(self, group_id: int) -> dict[str, Any]:
        row = self.db.one("SELECT * FROM groups WHERE id = ?", (group_id,))
        if not row:
            raise StoreError("Групу не знайдено", status=404)
        return row

    def list_groups(self) -> list[dict[str, Any]]:
        groups = self.db.all(
            "SELECT g.*, w.status, w.desired, w.pid, w.started_at, w.stopped_at, w.exit_code, "
            "w.last_error, w.last_error_at, w.last_success, w.last_success_at, w.restart_count, "
            "w.config_hash FROM groups g LEFT JOIN workers w ON w.group_id = g.id "
            "ORDER BY g.name COLLATE NOCASE"
        )
        members = self.db.all(
            "SELECT id, name, enabled, group_id, position FROM accounts "
            "WHERE group_id IS NOT NULL ORDER BY position, id"
        )
        for g in groups:
            g["enabled"] = bool(g["enabled"])
            g["section"] = g.get("section") or "main"
            g.pop("overrides_json", None)
            g["status"] = g["status"] or "stopped"
            g["accounts"] = [
                {"id": m["id"], "name": m["name"], "enabled": bool(m["enabled"])}
                for m in members
                if m["group_id"] == g["id"]
            ]
        if groups:
            version = self.current_version()
            for g in groups:
                if g["profile"] not in version["profiles"]:
                    g["profile"] = version["default"]
                n = sum(1 for a in g["accounts"] if a["enabled"])
                active = g["status"] in ACTIVE_WORKER_STATES
                current = self.strategy_hash(version["profiles"][g["profile"]], n)
                g["restart_required"] = bool(
                    active and g["config_hash"] and g["config_hash"] != current
                )
        return groups

    def get_group(self, group_id: int) -> dict[str, Any]:
        for g in self.list_groups():
            if g["id"] == group_id:
                return g
        raise StoreError("Групу не знайдено", status=404)

    def create_group(self, name: str) -> int:
        name = validate_name(name, "Назва групи")
        if self.db.one("SELECT 1 FROM groups WHERE name = ? COLLATE NOCASE", (name,)):
            raise StoreError("Група з такою назвою вже існує", field="name", status=409)
        now = time.time()
        cur = self.db.run(
            "INSERT INTO groups(name, created_at, updated_at) VALUES (?, ?, ?)", (name, now, now)
        )
        group_id = int(cur.lastrowid or 0)
        self.db.run("INSERT INTO workers(group_id) VALUES (?)", (group_id,))
        return group_id

    def set_group_section(self, group_ids: list[int], section: str) -> list[str]:
        """Main groups or strategy tests: only where the group is listed and whether a regroup of
        all groups touches it. Running groups may move (nothing about the worker changes)."""
        if section not in GROUP_SECTIONS:
            raise StoreError("Розділ: main або test")
        names, now = [], time.time()
        for gid in group_ids:
            row = self._group_row(gid)
            names.append(row["name"])
            if (row.get("section") or "main") == section:
                continue  # already there: keep its test start
            # a test starts now (earlier history stays in the main figures); back to main: all main
            self.db.run(
                "UPDATE groups SET section = ?, test_since = ?, updated_at = ? WHERE id = ?",
                (section, now if section == "test" else None, now, gid),
            )
        return names

    def reset_test(self, group_ids: list[int]) -> list[str]:
        """Start the strategy test again: what the group did so far moves to the main figures."""
        names, now = [], time.time()
        for gid in group_ids:
            row = self._group_row(gid)
            if (row.get("section") or "main") != "test":
                raise StoreError(f"{row['name']} не в тестуванні")
            names.append(row["name"])
            self.db.run(
                "UPDATE groups SET test_since = ?, updated_at = ? WHERE id = ?", (now, now, gid)
            )
        return names

    def test_since_by_account(self) -> dict[str, float]:
        """account name -> start of its group's strategy test (accounts in test groups only)."""
        return {
            r["name"]: float(r["test_since"])
            for r in self.db.all(
                "SELECT a.name, g.test_since FROM accounts a JOIN groups g ON g.id = a.group_id "
                "WHERE g.section = 'test' AND g.test_since IS NOT NULL"
            )
        }

    def update_group(
        self, group_id: int, *, name: str | None = None, enabled: bool | None = None
    ) -> None:
        row = self._group_row(group_id)
        self._require_group_stopped(group_id, "змінити групу")
        if name is not None:
            name = validate_name(name, "Назва групи")
            if self.db.one(
                "SELECT 1 FROM groups WHERE name = ? COLLATE NOCASE AND id != ?", (name, group_id)
            ):
                raise StoreError("Група з такою назвою вже існує", field="name", status=409)
            self._remove_worker_file(row["name"])
        self.db.run(
            "UPDATE groups SET name = COALESCE(?, name), enabled = COALESCE(?, enabled), updated_at = ? WHERE id = ?",
            (name, None if enabled is None else int(enabled), time.time(), group_id),
        )

    def delete_group(self, group_id: int) -> str:
        row = self._group_row(group_id)
        self._require_group_stopped(group_id, "видалити групу")
        with self.db.tx():
            self.db.run(
                "UPDATE accounts SET group_id = NULL, position = 0 WHERE group_id = ?", (group_id,)
            )
            self.db.run("DELETE FROM groups WHERE id = ?", (group_id,))
        self._remove_worker_file(row["name"])
        return row["name"]

    def set_members(self, group_id: int, account_ids: list[int]) -> None:
        """Ordered membership. Order matters for first_as_prime (first = prime)."""
        self._group_row(group_id)
        if len(set(account_ids)) != len(account_ids):
            raise StoreError("Account повторюється в списку")
        self._require_group_stopped(group_id, "змінити склад групи")
        for acc_id in account_ids:
            other = self._account_row(acc_id)["group_id"]
            if other not in (None, group_id):
                self._require_group_stopped(other, "перенести account з іншої групи")
        with self.db.tx():
            self.db.run(
                "UPDATE accounts SET group_id = NULL, position = 0 WHERE group_id = ?", (group_id,)
            )
            for pos, acc_id in enumerate(account_ids):
                self.db.run(
                    "UPDATE accounts SET group_id = ?, position = ?, updated_at = ? WHERE id = ?",
                    (group_id, pos, time.time(), acc_id),
                )

    # MARK: Strategy versions (profiles)

    def _seed_version(self) -> None:
        self.db.run(
            "INSERT INTO config_versions(created_at, author, note, strategy_json, groups_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                time.time(),
                "system",
                "Стартові значення (перевірений конфіг)",
                json.dumps(
                    {
                        "profiles": {st.DEFAULT_PROFILE: st.STARTING_STRATEGY},
                        "default": st.DEFAULT_PROFILE,
                    }
                ),
                "{}",
            ),
        )

    def _migrate_profiles(self) -> None:
        """One-time move from 'global + group overrides' to named profiles (same engine values)."""
        cols = {r["name"] for r in self.db.all("PRAGMA table_info(groups)")}
        if "profile" not in cols:
            self.db.run("ALTER TABLE groups ADD COLUMN profile TEXT")
        if "section" not in cols:  # "main" or "test" (strategy tests, left out of regrouping)
            self.db.run("ALTER TABLE groups ADD COLUMN section TEXT NOT NULL DEFAULT 'main'")
        if "test_since" not in cols:  # start of the current strategy test (stats split there)
            self.db.run("ALTER TABLE groups ADD COLUMN test_since REAL")
            # groups already in the tests: the test started when they were moved there
            self.db.run("UPDATE groups SET test_since = updated_at WHERE section = 'test'")
        row = self.db.one("SELECT * FROM config_versions ORDER BY id DESC LIMIT 1")
        if row is None:
            return
        strategy = json.loads(row["strategy_json"])
        if "profiles" in strategy:
            return
        profiles, default, mapping = st.normalize_config(strategy, json.loads(row["groups_json"]))
        with self.db.tx():
            self.db.run(
                "INSERT INTO config_versions(created_at, author, note, strategy_json, groups_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    time.time(),
                    "system",
                    f"Перехід на профілі (з v{row['id']}, значення не змінились)",
                    json.dumps({"profiles": profiles, "default": default}),
                    json.dumps(mapping),
                ),
            )
            for group, profile in mapping.items():
                self.db.run("UPDATE groups SET profile = ? WHERE name = ?", (profile, group))

    def current_version(self) -> dict[str, Any]:
        row = self.db.one("SELECT * FROM config_versions ORDER BY id DESC LIMIT 1")
        if row is None:
            self._seed_version()
            row = self.db.one("SELECT * FROM config_versions ORDER BY id DESC LIMIT 1")
        assert row is not None
        return self._version_json(row)

    @staticmethod
    def _version_json(row: dict[str, Any]) -> dict[str, Any]:
        profiles, default, groups = st.normalize_config(
            json.loads(row["strategy_json"]), json.loads(row["groups_json"])
        )
        return {
            "id": row["id"],
            "created_at": row["created_at"],
            "author": row["author"],
            "note": row["note"],
            "profiles": profiles,
            "default": default,
            "groups": groups,
        }

    def list_versions(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.db.all("SELECT * FROM config_versions ORDER BY id DESC LIMIT ?", (limit,))
        return [self._version_json(r) for r in rows]

    def get_version(self, version_id: int) -> dict[str, Any]:
        row = self.db.one("SELECT * FROM config_versions WHERE id = ?", (version_id,))
        if not row:
            raise StoreError("Версію не знайдено", status=404)
        return self._version_json(row)

    def group_profiles(self) -> dict[str, str]:
        """Live group → profile assignment (groups without one use the default profile)."""
        version = self.current_version()
        out = {}
        for row in self.db.all("SELECT name, profile FROM groups"):
            profile = row["profile"]
            out[row["name"]] = profile if profile in version["profiles"] else version["default"]
        return out

    def validate_all(
        self, profiles: dict[str, dict[str, Any]], default: str, mapping: dict[str, str]
    ) -> list[st.Issue]:
        issues: list[st.Issue] = []
        if not profiles:
            return [st.Issue("profiles", "потрібен щонайменше один профіль")]
        for name, values in profiles.items():
            if problem := st.profile_name_issue(name):
                issues.append(st.Issue(f"profiles.{name}", problem))
                continue
            for i in st.validate_global(values):
                rest = i.field.removeprefix("strategy").lstrip(".")
                issues.append(
                    st.Issue(f"profiles.{name}" + (f".{rest}" if rest else ""), i.message)
                )
        if default not in profiles:
            issues.append(st.Issue("default", "основний профіль не знайдено"))
        groups = {g["name"]: g for g in self.list_groups()}
        for group, profile in mapping.items():
            if group not in groups:
                issues.append(st.Issue(f"groups.{group}", "групу не знайдено"))
            elif profile not in profiles:
                issues.append(st.Issue(f"groups.{group}", f"профіль «{profile}» не існує"))
        if issues:
            return issues
        for name, g in groups.items():
            n = sum(1 for a in g["accounts"] if a["enabled"])
            if not g["enabled"] or n < 2:
                continue  # incomplete groups are validated when started
            profile = mapping.get(name, default)
            for i in st.validate_group(profiles[profile], {}, n, f"groups.{name}"):
                issues.append(st.Issue(i.field, f"профіль «{profile}», {n} accounts: {i.message}"))
        return issues

    def preview(
        self, profiles: dict[str, dict[str, Any]], default: str, mapping: dict[str, str]
    ) -> dict[str, Any]:
        issues = self.validate_all(profiles, default, mapping)
        current = self.current_version()
        live = self.group_profiles()
        old_text = st.config_doc(current["profiles"], current["default"], live)
        new_map = {g: mapping.get(g, default) for g in live}
        new_text = st.config_doc(profiles, default, new_map)
        restart = []
        if not issues:
            for g in self.list_groups():
                if g["status"] not in ACTIVE_WORKER_STATES:
                    continue
                n = sum(1 for a in g["accounts"] if a["enabled"])
                new_hash = self.strategy_hash(profiles[new_map[g["name"]]], n)
                if new_hash != g["config_hash"]:  # what the running worker was started with
                    restart.append({"id": g["id"], "name": g["name"]})
        return {
            "valid": not issues,
            "issues": [i.as_dict() for i in issues],
            "diff": st.diff_text(old_text, new_text, f"v{current['id']}", "new"),
            "changed": old_text != new_text,
            "restart_required": restart,
            "base_version": current["id"],
        }

    @staticmethod
    def strategy_hash(values: dict[str, Any], n: int) -> str:
        return hashlib.sha256((st.render_strategy(values) + f"#{n}").encode()).hexdigest()

    def effective_values(self, group: dict[str, Any]) -> dict[str, Any]:
        version = self.current_version()
        return dict(version["profiles"][group["profile"]])

    def group_strategy_hash(self, group: dict[str, Any]) -> str:
        n = sum(1 for a in group["accounts"] if a["enabled"])
        return self.strategy_hash(self.effective_values(group), n)

    def apply(
        self,
        profiles: dict[str, dict[str, Any]],
        default: str,
        mapping: dict[str, str],
        *,
        base_version: int,
        author: str,
        note: str | None,
    ) -> dict[str, Any]:
        current = self.current_version()
        if base_version != current["id"]:
            raise StoreError("Конфіг змінився з іншої сесії — оновіть сторінку", status=409)
        issues = self.validate_all(profiles, default, mapping)
        if issues:
            raise StoreError(
                "Validation failed: " + "; ".join(f"{i.field}: {i.message}" for i in issues)
            )
        groups = {g["name"]: g["id"] for g in self.list_groups()}
        full_map = {g: mapping.get(g, default) for g in groups}
        with self.db.tx():
            cur = self.db.run(
                "INSERT INTO config_versions(created_at, author, note, strategy_json, groups_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    time.time(),
                    author,
                    (note or "")[:200],
                    json.dumps({"profiles": profiles, "default": default}),
                    json.dumps(full_map),
                ),
            )
            for name, gid in groups.items():
                self.db.run(
                    "UPDATE groups SET profile = ?, updated_at = ? WHERE id = ?",
                    (full_map[name], time.time(), gid),
                )
        return self.get_version(int(cur.lastrowid or 0))

    # MARK: Worker config rendering

    def worker_path(self, group_name: str) -> Path:
        return self.workers_dir / f"{group_name}.toml"

    def _remove_worker_file(self, group_name: str) -> None:
        try:
            self.worker_path(group_name).unlink()
        except FileNotFoundError:
            pass

    def group_plan(self, group_id: int) -> dict[str, Any]:
        """Everything needed to start a group, validated exactly like the engine."""
        g = self.get_group(group_id)
        version = self.current_version()
        effective = self.effective_values(g)
        members = [a for a in g["accounts"] if a["enabled"]]
        issues: list[st.Issue] = []
        if not g["enabled"]:
            issues.append(st.Issue("group", "група вимкнена"))
        if len(members) < 2:
            issues.append(
                st.Issue("group", "потрібно щонайменше 2 enabled accounts (engine торгує групою)")
            )
        else:
            issues += st.validate_group(effective, {}, len(members), "group")
        return {
            "group": g,
            "effective": effective,
            "members": members,
            "issues": issues,
            "version": version["id"],
            "profile": g["profile"],
        }

    def render_worker(self, group_id: int) -> tuple[Path, str]:
        plan = self.group_plan(group_id)
        if plan["issues"]:
            raise StoreError("; ".join(i.message for i in plan["issues"]))
        g = plan["group"]
        lines = [
            "# Generated by the Omni dashboard. Do not edit: changes are overwritten.\n",
            f"# group={g['name']} profile={plan['profile']} strategy_version={plan['version']}\n\n",
            st.render_strategy(plan["effective"]),
        ]
        rows = {
            r["id"]: r
            for r in self.db.all(
                "SELECT id, name, privkey_enc, proxy_enc FROM accounts WHERE group_id = ?",
                (group_id,),
            )
        }
        for m in plan["members"]:
            r = rows[m["id"]]
            lines.append("\n[[accounts]]\n")
            lines.append(f"name = {st.toml_value(r['name'])}\n")
            lines.append(f"privkey = {st.toml_value(r['privkey_enc'])}\n")
            if r["proxy_enc"]:
                lines.append(f"proxy = {st.toml_value(r['proxy_enc'])}\n")
        text = "".join(lines)
        path = self.worker_path(g["name"])
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(text)
        os.replace(tmp, path)
        return path, hashlib.sha256(text.encode()).hexdigest()

    # MARK: Settings

    def captcha_key(self) -> str | None:
        enc = self.db.get_setting("captcha_key_enc")
        return decrypt(enc) if enc else None

    def set_captcha_key(self, value: str | None) -> None:
        value = (value or "").strip()
        if not value:
            self.db.delete_setting("captcha_key_enc")
            return
        if len(value) > 256 or any(c.isspace() for c in value):
            raise StoreError("Невалідний captcha_key", field="captcha_key")
        self.db.set_setting("captcha_key_enc", encrypt(value))
