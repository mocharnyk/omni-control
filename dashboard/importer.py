# Bulk account import: one account per line, validated exactly like a single Add Account,
# all-or-nothing, optional auto-grouping, then sequential proxy + Omni tests in the background.
import asyncio
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from .events import EventBus
from .monitor import Monitor
from .store import (
    Store,
    StoreError,
    _proxy_fp,
    normalize_privkey,
    normalize_proxy,
    validate_name,
)
from .vault import encrypt, proxy_display

MAX_LINES = 200
MAX_TEXT = 200_000
TEST_SPACING_SEC = 2.0
_SPLIT = re.compile(r"[,;\t ]+")
_KEY = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")


@dataclass
class ImportRow:
    line: int
    name: str | None = None
    address: str | None = None
    proxy_display: str | None = None
    error: str | None = None
    # private, never serialized
    key: str = field(default="", repr=False)
    proxy: str = field(default="", repr=False)
    proxy_fp: str = field(default="", repr=False)

    def public(self) -> dict[str, Any]:
        short = f"{self.address[:6]}…{self.address[-4:]}" if self.address else None
        return {
            "line": self.line,
            "name": self.name,
            "address": short,
            "proxy_display": self.proxy_display,
            "ok": self.error is None,
            "error": self.error,
        }


def _next_numbers(existing: set[str], prefix: str, count: int) -> list[str]:
    pattern = re.compile(rf"^{re.escape(prefix.lower())}(\d+)$")
    used = [int(m.group(1)) for n in existing if (m := pattern.match(n))]
    start = max(used, default=0) + 1
    width = max(2, len(str(start + count)))
    return [f"{prefix}{str(start + i).zfill(width)}" for i in range(count)]


def parse(store: Store, text: str, prefix: str) -> list[ImportRow]:
    if len(text) > MAX_TEXT:
        raise StoreError("Забагато тексту для одного імпорту")
    prefix = validate_name(prefix or "omni", "Префікс імен")
    lines = [
        (i + 1, ln.strip())
        for i, ln in enumerate(text.splitlines())
        if ln.strip() and not ln.strip().startswith("#")
    ]
    if not lines:
        raise StoreError("Порожній список")
    if len(lines) > MAX_LINES:
        raise StoreError(f"Максимум {MAX_LINES} accounts за один імпорт")

    accounts = store.list_accounts()
    taken_names = {a["name"].lower() for a in accounts}
    taken_addr = {a["address"] for a in accounts}
    taken_fp = {
        r["proxy_fp"]
        for r in store.db.all("SELECT proxy_fp FROM accounts WHERE proxy_fp IS NOT NULL")
    }

    rows: list[ImportRow] = []
    need_names = 0
    for line_no, raw in lines:
        parts = [p for p in _SPLIT.split(raw) if p]
        row = ImportRow(line_no)
        if len(parts) == 3:
            row.name, row.key, row.proxy = parts
        elif len(parts) == 2:
            row.key, row.proxy = parts
            need_names += 1
        else:
            row.error = "очікується: name, privkey, proxy або privkey, proxy"
        if row.error is None and not _KEY.match(row.key):
            row.error = "другим (або першим без name) має бути private key: 64 hex-символи"
        rows.append(row)

    auto = iter(_next_numbers(taken_names, prefix, need_names))
    batch_names: set[str] = set()
    batch_addr: set[str] = set()
    batch_fp: set[str] = set()
    for row in rows:
        if row.error:
            continue
        try:
            if row.name is None:
                row.name = next(auto)
            row.name = validate_name(row.name, "Name")
            row.key, row.address = normalize_privkey(row.key)
            row.proxy = normalize_proxy(row.proxy)
            row.proxy_fp = _proxy_fp(row.proxy)
            row.proxy_display = proxy_display(row.proxy)
        except StoreError as e:
            row.error = str(e)
            continue
        lname = row.name.lower()
        if lname in taken_names or lname in batch_names:
            row.error = "name вже зайняте"
        elif row.address in taken_addr or row.address in batch_addr:
            row.error = "цей private key вже є (в dashboard або вище в списку)"
        elif row.proxy_fp in taken_fp or row.proxy_fp in batch_fp:
            row.error = "цей proxy вже використовується (1 account = 1 proxy)"
        else:
            batch_names.add(lname)
            batch_addr.add(row.address or "")
            batch_fp.add(row.proxy_fp)
    return rows


@dataclass
class ImportItem:
    account_id: int
    name: str
    state: str = "pending"  # pending | testing | ok | failed
    detail: str | None = None


@dataclass
class ImportJob:
    id: str
    kind: str = "import"
    status: str = "running"
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    groups: list[str] = field(default_factory=list)
    items: list[ImportItem] = field(default_factory=list)

    def as_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["ok"] = sum(1 for i in self.items if i.state == "ok")
        data["failed"] = sum(1 for i in self.items if i.state == "failed")
        return data


STEP_LABEL = {
    "proxy": "proxy",
    "omni_login": "вхід в Omni",
    "omni_registered": "реєстрація Omni",
    "balance": "баланс",
}


class Importer:
    def __init__(self, store: Store, monitor: Monitor, bus: EventBus):
        self.store = store
        self.monitor = monitor
        self.bus = bus
        self.jobs: dict[str, ImportJob] = {}
        self._lock = asyncio.Lock()

    def check(self, text: str, prefix: str) -> dict[str, Any]:
        rows = parse(self.store, text, prefix)
        return {
            "rows": [r.public() for r in rows],
            "count": len(rows),
            "valid": all(r.error is None for r in rows),
        }

    async def run(
        self,
        text: str,
        prefix: str,
        *,
        enabled: bool,
        group_size: int | None,
        group_prefix: str,
        author: str,
    ) -> ImportJob:
        if self._lock.locked():
            raise StoreError("Інший імпорт ще виконується", status=409)
        async with self._lock:
            rows = parse(self.store, text, prefix)
            bad = [r for r in rows if r.error]
            if bad:
                raise StoreError(
                    "Імпорт не виконано, виправте рядки: "
                    + "; ".join(f"рядок {r.line}: {r.error}" for r in bad[:10])
                )
            if group_size is not None and not 2 <= group_size <= 5:
                raise StoreError("Розмір групи: від 2 до 5")
            if group_size:
                group_prefix = validate_name(group_prefix or "g", "Префікс груп")

            # PBKDF2 (480k iterations) per value is slow: encrypt off the event loop.
            def encrypt_all() -> list[tuple[str, str]]:
                return [(encrypt(r.key), encrypt(r.proxy)) for r in rows]

            encrypted = await asyncio.to_thread(encrypt_all)
            now = time.time()
            ids: list[int] = []
            with self.store.db.tx():
                for r, (key_enc, proxy_enc) in zip(rows, encrypted, strict=True):
                    cur = self.store.db.run(
                        "INSERT INTO accounts(name, address, enabled, group_id, position, privkey_enc, "
                        "proxy_enc, proxy_display, proxy_fp, created_at, updated_at) "
                        "VALUES (?, ?, ?, NULL, 0, ?, ?, ?, ?, ?, ?)",
                        (
                            r.name,
                            r.address,
                            int(enabled),
                            key_enc,
                            proxy_enc,
                            r.proxy_display,
                            r.proxy_fp,
                            now,
                            now,
                        ),
                    )
                    account_id = int(cur.lastrowid or 0)
                    self.store.db.run(
                        "INSERT INTO account_state(account_id) VALUES (?)", (account_id,)
                    )
                    ids.append(account_id)
            for r in rows:
                r.key = r.proxy = ""  # drop plaintext as early as possible

            group_names: list[str] = []
            if group_size:
                existing = {g["name"].lower() for g in self.store.list_groups()}
                chunks = [ids[i : i + group_size] for i in range(0, len(ids), group_size)]
                for name, chunk in zip(
                    _next_numbers(existing, group_prefix, len(chunks)), chunks, strict=True
                ):
                    gid = self.store.create_group(name)
                    self.store.set_members(gid, chunk)
                    group_names.append(name)

            job = ImportJob(
                id=uuid.uuid4().hex[:12],
                groups=group_names,
                items=[ImportItem(i, r.name or "") for i, r in zip(ids, rows, strict=True)],
            )
            self.jobs[job.id] = job
            self.bus.emit(
                "account_changed",
                f"Imported {len(ids)} account(s) by {author}"
                + (f", groups: {', '.join(group_names)}" if group_names else ""),
            )
            self.bus.notify("accounts")
            self.bus.notify("groups")
        asyncio.create_task(self._test_all(job), name=f"import-test-{job.id}")
        return job

    async def _test_all(self, job: ImportJob) -> None:
        try:
            for index, item in enumerate(job.items):
                if index:
                    await asyncio.sleep(TEST_SPACING_SEC)
                item.state = "testing"
                self._progress(job)
                try:
                    result = await self.monitor.test_account(item.account_id)
                except Exception as e:
                    item.state, item.detail = "failed", self.bus.clean(str(e))[:200]
                else:
                    failed = [s for s in result["steps"] if not s["ok"]]
                    if result["ok"]:
                        item.state, item.detail = "ok", "proxy ✓ · Omni ✓ · registered ✓"
                    else:
                        step = failed[0] if failed else {"step": "?", "detail": None}
                        item.state = "failed"
                        item.detail = f"{STEP_LABEL.get(step['step'], step['step'])}: {step.get('detail') or 'помилка'}"
                self._progress(job)
            job.status = "done" if all(i.state == "ok" for i in job.items) else "failed"
        finally:
            job.finished_at = time.time()
            self._progress(job)

    def _progress(self, job: ImportJob) -> None:
        self.bus.broadcast("job", job.as_json())
