# Read-only monitoring and explicit close actions, implemented strictly on top of the existing
# delta-farmer OmniClient and strategy.execution.close_all. No new trading logic lives here.
import asyncio
import hashlib
import time
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any, Protocol


@dataclass
class AccountSecrets:
    """Decrypted credentials, held in backend memory only. Never serialized."""

    id: int
    name: str
    privkey: str = field(repr=False)
    proxy: str | None = field(default=None, repr=False)

    def fingerprint(self) -> str:
        raw = f"{self.name}|{self.privkey}|{self.proxy or ''}".encode()
        return hashlib.sha256(raw).hexdigest()


@dataclass
class ProxyResult:
    status: str  # ok | failed | missing
    ip: str | None = None
    latency_ms: int | None = None
    error: str | None = None


@dataclass
class AccountCheck:
    registered: bool
    balance: Decimal | None = None


@dataclass
class PositionView:
    symbol: str
    side: str  # long | short
    size: Decimal
    entry_price: Decimal
    mark_price: Decimal | None = None
    leverage: int | None = None
    pnl: Decimal | None = None
    liquidation_price: Decimal | None = None  # not exposed by the engine's Omni client

    def as_json(self) -> dict[str, Any]:
        return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in asdict(self).items()}


@dataclass
class Snapshot:
    balance: Decimal
    positions: list[PositionView]

    @property
    def unrealized_pnl(self) -> Decimal | None:
        pnls = [p.pnl for p in self.positions]
        if any(p is None for p in pnls):
            return None
        return sum((p for p in pnls if p is not None), Decimal(0))


@dataclass
class Profile:
    realized_pnl: Decimal
    volume: Decimal
    points: Decimal
    referral: dict[str, Any] | None = None  # own referral code and invites (referral_view)


def referral_view(raw: Any) -> dict[str, Any] | None:
    """The account's own referral code and invites from Omni's /referrals/summary (what the web
    app's Rewards → Referrals shows): code, status, invites used / max, the account's own and its
    referrals' volume, and the code the account itself joined with."""
    if not isinstance(raw, dict):
        return None
    inv = raw.get("associations") if isinstance(raw.get("associations"), dict) else {}
    by = raw.get("referred_by") if isinstance(raw.get("referred_by"), dict) else {}

    def total(v: Any) -> str | None:
        v = v.get("total") if isinstance(v, dict) else v
        return None if v is None else str(v)

    def count(v: Any) -> int | None:
        return v if isinstance(v, int) else None

    return {
        "code": raw.get("code") or None,
        "status": raw.get("status"),
        "used": count(inv.get("used")),
        "max": count(inv.get("max")),
        "own_volume": total(raw.get("own_volume")),
        "referred_volume": total(raw.get("referred_volume")),
        "referred_by": by.get("code") or None,
    }


@dataclass
class OpenState:
    positions: int
    pending_orders: int

    @property
    def flat(self) -> bool:
        return self.positions == 0 and self.pending_orders == 0


class OmniGateway(Protocol):
    async def test_proxy(self, proxy: str | None) -> ProxyResult: ...
    async def check_account(self, acc: AccountSecrets) -> AccountCheck: ...
    async def snapshot(self, acc: AccountSecrets) -> Snapshot: ...
    async def profile(self, acc: AccountSecrets) -> Profile: ...
    async def close_all(self, acc: AccountSecrets) -> None: ...
    async def open_state(self, acc: AccountSecrets) -> OpenState: ...
    async def competition_status(self, acc: AccountSecrets) -> dict[str, Any]: ...
    async def competition_join(self, acc: AccountSecrets) -> None: ...
    async def history(self, acc: AccountSecrets, *, ttl: int) -> dict[str, Any]: ...
    async def deposit_balances(self, acc: AccountSecrets) -> Any: ...
    async def deposit(self, acc: AccountSecrets, amount: Decimal) -> str: ...
    async def withdrawal_info(self, acc: AccountSecrets) -> Any: ...
    async def withdraw(self, acc: AccountSecrets, amount: Decimal) -> str: ...
    async def wallet_send_usdc(self, acc: AccountSecrets, to: str, amount: Decimal) -> None: ...
    def forget(self, account_id: int) -> None: ...
    async def aclose(self) -> None: ...


class EngineOmniGateway:
    """Real implementation: one cached OmniClient per account (own proxy, own cookie jar)."""

    PRICE_TTL = 20.0
    LEVERAGE_TTL = 600.0

    def __init__(self) -> None:
        self._clients: dict[int, tuple[str, Any]] = {}
        self._prices: dict[str, tuple[float, Decimal]] = {}
        self._leverage: dict[tuple[int, str], tuple[float, int]] = {}

    def _client(self, acc: AccountSecrets):
        from clients.omni import OmniClient

        fp = acc.fingerprint()
        cached = self._clients.get(acc.id)
        if cached and cached[0] == fp:
            return cached[1]
        if cached:
            asyncio.ensure_future(cached[1].http.close())
        client = OmniClient(name=acc.name, privkey=acc.privkey, proxy=acc.proxy)
        self._clients[acc.id] = (fp, client)
        return client

    def forget(self, account_id: int) -> None:
        cached = self._clients.pop(account_id, None)
        if cached:
            asyncio.ensure_future(cached[1].http.close())
        self._leverage = {k: v for k, v in self._leverage.items() if k[0] != account_id}

    async def aclose(self) -> None:
        clients = [c for _, c in self._clients.values()]
        self._clients.clear()
        await asyncio.gather(*(c.http.close() for c in clients), return_exceptions=True)

    async def test_proxy(self, proxy: str | None) -> ProxyResult:
        """Same check as the engine's `proxy` command (ipify through the proxy), single attempt."""
        from lib.http import AsyncHttp, parse_proxy

        if not parse_proxy(proxy):
            return ProxyResult("missing")
        http = AsyncHttp(
            baseurl="https://api.ipify.org", headers={"accept": "application/json"}, proxy=proxy
        )
        started = time.perf_counter()
        try:
            rep = await asyncio.wait_for(
                http.request("GET", "/?format=json", retry=False), timeout=20
            )
            ip = str(rep.json().get("ip") or "") or None
            return ProxyResult("ok", ip, int((time.perf_counter() - started) * 1000))
        except Exception as e:
            ms = int((time.perf_counter() - started) * 1000)
            return ProxyResult("failed", None, ms, f"{type(e).__name__}: {e}"[:300])
        finally:
            await http.close()

    async def check_account(self, acc: AccountSecrets) -> AccountCheck:
        client = self._client(acc)
        if not await client.registered():
            return AccountCheck(registered=False)
        await client.login()
        return AccountCheck(registered=True, balance=await client.balance())

    async def price(self, acc: AccountSecrets, symbol: str) -> Decimal | None:
        """Mark price of a symbol (read-only quote through this account), cached PRICE_TTL."""
        return await self._price(self._client(acc), symbol)

    async def _price(self, client, symbol: str) -> Decimal | None:
        now = time.monotonic()
        cached = self._prices.get(symbol)
        if cached and now - cached[0] < self.PRICE_TTL:
            return cached[1]
        try:
            price = await client.get_price(symbol)
        except Exception:
            return cached[1] if cached else None
        self._prices[symbol] = (now, price)
        return price

    async def _lev(self, acc: AccountSecrets, client, symbol: str) -> int | None:
        now = time.monotonic()
        key = (acc.id, symbol)
        cached = self._leverage.get(key)
        if cached and now - cached[0] < self.LEVERAGE_TTL:
            return cached[1]
        try:
            lev = await client.get_leverage(symbol)
        except Exception:
            return cached[1] if cached else None
        self._leverage[key] = (now, lev)
        return lev

    async def snapshot(self, acc: AccountSecrets) -> Snapshot:
        client = self._client(acc)
        balance = await client.balance()
        views: list[PositionView] = []
        for pos in await client.positions():
            mark = await self._price(client, pos.symbol)
            sign = Decimal(1) if pos.side == "bid" else Decimal(-1)
            pnl = (mark - pos.entry_price) * pos.size * sign if mark is not None else None
            views.append(
                PositionView(
                    symbol=pos.symbol,
                    side="long" if pos.side == "bid" else "short",
                    size=pos.size,
                    entry_price=pos.entry_price,
                    mark_price=mark,
                    leverage=await self._lev(acc, client, pos.symbol),
                    pnl=pnl,
                    liquidation_price=pos.liquidation_price,
                )
            )
        return Snapshot(balance=balance, positions=views)

    async def profile(self, acc: AccountSecrets) -> Profile:
        from clients.omni import _volume_field_total

        # the engine's profile() without its balance call, keeping the raw referral summary;
        # one call after another (Cloudflare), like the engine
        client = self._client(acc)
        pts = await client.points_total()
        lb = await client.leaderboard_self()
        raw = await client._call("GET", "/referrals/summary")
        res = raw if isinstance(raw, dict) else {}
        volume = _volume_field_total(res.get("own_volume") or res.get("trade_volume"))
        referral = referral_view(raw)
        if referral is not None and referral["own_volume"] is None:
            referral["own_volume"] = str(volume)  # a locked code comes without the volume block
        return Profile(
            realized_pnl=lb.pnl,
            volume=volume,
            points=pts.total_points,
            referral=referral,
        )

    async def close_all(self, acc: AccountSecrets) -> None:
        from strategy.execution import close_all

        await close_all([self._client(acc)])

    async def open_state(self, acc: AccountSecrets) -> OpenState:
        client = self._client(acc)
        positions, orders = await asyncio.gather(
            client.positions(), client.orders(status="pending")
        )
        return OpenState(positions=len(positions), pending_orders=len(orders))

    async def competition_status(self, acc: AccountSecrets) -> dict[str, Any]:
        status = await self._client(acc).competition_status()
        return status.model_dump(mode="json")

    async def competition_join(self, acc: AccountSecrets) -> None:
        await self._client(acc).competition_opt_in()

    async def history(self, acc: AccountSecrets, *, ttl: int) -> dict[str, Any]:
        """Trades, transfers and weekly points, synced incrementally into the engine's own cache
        files (same paths as `apps/omni.py stats`, so the CLI and the dashboard share them)."""
        from clients.omni import OmniPoint
        from lib.store import DataStore
        from lib.utils import short_addr

        client = self._client(acc)
        addr = short_addr(client.address)
        out: dict[str, Any] = {}
        synced: list[float] = []
        for endpoint in ("/trades", "/transfers"):
            name = endpoint.strip("/").replace("/", "_")
            store = DataStore(f".cache/omni_{addr}_{name}.pkl", id_key="id")
            await store.sync(lambda since, e=endpoint: client.fetch_history(e, since=since), ttl)
            out[name] = list(store.get_all())
            last = store.get_last_sync()
            synced.append(last.timestamp() if last else 0.0)
        out["synced_at"] = min(synced)  # trades and transfers are complete up to this moment
        points = DataStore(f".cache/omni_{addr}_points.pkl", id_key="start_window", model=OmniPoint)
        await points.sync(lambda _: client.points(), ttl_sec=ttl)
        out["points"] = [
            {"start_window": p.start_window, "total_points": p.total_points}
            for p in points.get_all()
        ]
        return out

    async def deposit_balances(self, acc: AccountSecrets) -> Any:
        """Engine DepositBalances: exchange balance, wallet USDC and ETH on Arbitrum."""
        return await self._client(acc).deposit_balances()

    async def deposit(self, acc: AccountSecrets, amount: Decimal) -> str:
        """Engine OmniClient.deposit: validated USDC permit + transfer, waits for confirmation."""
        return await self._client(acc).deposit(amount)

    async def withdrawal_info(self, acc: AccountSecrets) -> Any:
        """Engine WithdrawalInfo: Omni balance, max withdrawable, fee, blocker (open positions)."""
        return await self._client(acc).withdrawal_info()

    async def withdraw(self, acc: AccountSecrets, amount: Decimal) -> str:
        """Engine OmniClient.withdraw to the account's own wallet (Arbitrum); refuses with open
        positions or orders and waits for the on-chain confirmation."""
        return await self._client(acc).withdraw(amount)

    async def wallet_send_usdc(self, acc: AccountSecrets, to: str, amount: Decimal) -> None:
        """USDC on Arbitrum from the account's wallet to `to` (its exchange deposit address)."""
        from lib.evm import transfer_evm_asset

        client = self._client(acc)
        await transfer_evm_asset(client.account, "arb:usdc", to, str(amount), proxy=acc.proxy)
