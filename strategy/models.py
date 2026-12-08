# delta-farmer | https://github.com/vladkens/delta-farmer
# Copyright (c) vladkens | MIT License | Warning: May cause enlightenment
import sys
import tomllib
import warnings
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field, StringConstraints, ValidationError, model_validator

from lib.models import AccountConfig, DurationSec, SizeRange, TgConfig, TimeRange
from lib.utils import round_to_tick_size

# MARK: Trading types

Side = Literal["bid", "ask"]


class OrderStatus(StrEnum):
    OPEN = "open"  # active on book (new / pending / partial)
    FILLED = "filled"  # fully filled
    CANCELED = "canceled"  # canceled, expired, or rejected


class Position(BaseModel):
    """Unified position model across all exchanges."""

    id: str
    symbol: str
    side: Side
    size: Decimal  # always positive, in base asset
    entry_price: Decimal
    unrealized_pnl: Decimal = Decimal(0)
    liquidation_price: Decimal | None = None  # exchange estimate, when the API provides one


class Order(BaseModel):
    """Unified order model across all exchanges."""

    id: str
    symbol: str
    side: Side
    size: Decimal  # total size
    filled: Decimal  # filled size
    price: Decimal | None  # None for market orders
    status: OrderStatus
    reduce_only: bool = False


class ProfileInfo(BaseModel):
    """Account profile summary for reporting (info command)."""

    addr: str  # pre-formatted display address
    balance: Decimal
    volume: Decimal
    pnl: Decimal  # net realized PnL as trading pnl - fees - funding
    points: Decimal
    ref_code: str | None = None
    rank: int | None = None
    mode: str | None = None


class OrderBookLevel(BaseModel):
    price: Decimal
    size: Decimal

    @classmethod
    def build(cls, level: Iterable[object]) -> "OrderBookLevel":
        price, size = level
        return cls(price=Decimal(str(price)), size=Decimal(str(size)))


class OrderBook(BaseModel):
    bids: list[OrderBookLevel]
    asks: list[OrderBookLevel]

    @classmethod
    def build(
        cls, *, bids: Iterable[Iterable[object]], asks: Iterable[Iterable[object]]
    ) -> "OrderBook":
        return cls(
            bids=[OrderBookLevel.build(level) for level in bids],
            asks=[OrderBookLevel.build(level) for level in asks],
        )


# MARK: Protocol


@runtime_checkable
class TradingClient(Protocol):
    """Protocol for all trading clients."""

    exchange: str

    @property
    def name(self) -> str: ...

    # Lifecycle
    async def login(self, *, force: bool = False) -> str | None: ...

    # Account
    async def balance(self) -> Decimal: ...

    # Price & conversion
    async def get_bbo(self, symbol: str) -> tuple[Decimal, Decimal]: ...  # (best_bid, best_ask)
    async def get_order_book(self, symbol: str) -> OrderBook: ...
    async def get_price(self, symbol: str) -> Decimal: ...

    async def get_lot_size(self, symbol: str) -> Decimal:
        """Minimum quantity increment (e.g. 0.0001 BTC)."""
        ...

    async def get_tick_size(self, symbol: str) -> Decimal:
        """Minimum price increment (e.g. $1 for BTC, $0.01 for smaller assets)."""
        ...

    async def get_min_trade_usd(self, symbol: str) -> Decimal:
        """Minimum notional trade value in USD. Hardcoded per exchange; TODO: derive from API."""
        ...

    # Positions
    async def positions(self) -> list[Position]: ...
    async def close_position(self, position: Position) -> bool: ...

    # Orders - always work with qty (base asset quantity)
    async def market_order(
        self, symbol: str, side: Side, qty: Decimal, reduce_only=False
    ) -> Order: ...

    async def limit_order(
        self, symbol: str, side: Side, qty: Decimal, price: Decimal, reduce_only=False
    ) -> Order: ...

    async def cancel_order(self, order: Order) -> bool: ...
    async def get_order(self, order_id: str) -> Order | None: ...

    # Cleanup
    async def cancel_all_orders(self) -> int: ...
    async def close_all_positions(self) -> int: ...

    # Account checks
    async def registered(self) -> bool: ...

    # Market discovery
    async def get_symbols(self) -> list[str]:
        """All tradable symbols, sorted by liquidity/relevance (best candidates first)."""
        ...

    async def is_symbol_tradeable(self, symbol: str, at: datetime, reduce_only=False) -> bool: ...

    # Leverage
    async def get_leverage(self, symbol: str) -> int | None: ...
    async def set_leverage(self, symbol: str, leverage: int) -> None: ...


# MARK: Utilities


def usd_to_qty(usd: Decimal, price: Decimal, lot_size: Decimal) -> Decimal:
    """Convert USD amount to quantity, rounded to lot size."""
    qty = usd / price
    return round_to_tick_size(qty, lot_size)


def opposite_side(side: Side) -> Side:
    """Return the opposite side."""
    return "ask" if side == "bid" else "bid"


def trading_client_trace(exc: BaseException) -> str | None:
    path: list[str] = []
    tb = exc.__traceback__

    while tb:
        frame = tb.tb_frame
        obj = frame.f_locals.get("self")
        if isinstance(obj, TradingClient):
            attr = frame.f_locals.get("_attr")  # decorators keep the original method here
            fn = getattr(attr, "__name__", frame.f_code.co_name)
            label = f"{type(obj).__name__}.{fn}({obj.name})"
            if not path or path[-1] != label:
                path.append(label)
        tb = tb.tb_next

    return " → ".join(path) if path else None


# MARK: Strategy config


class SkewUnit(StrEnum):
    USD = "usd"  # trend skew values are $ per trade
    PCT = "pct"  # trend skew values are % of one side of the trade (scales with the group)


MAX_SKEW_PCT = 20


class MarketHoursMode(StrEnum):
    AUTO = "auto"
    STRICT = "strict"
    OFF = "off"


SkewSymbol = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9_-]+$")]
SkewUsd = Annotated[float, Field(ge=0, le=500)]


class TradeConfig(BaseModel):
    """Parameters for one independent trading strategy."""

    symbols: list[str] = Field(..., min_length=1)
    symbols_per_trade: int = Field(1, gt=0, le=4)
    leverage: int = Field(10, gt=0, lt=50)
    trade_size_usd: SizeRange | None = None
    trade_size_pct: float | None = Field(None, ge=0.01, le=1.0)
    trade_duration: TimeRange
    trade_cooldown: TimeRange
    trade_heartbeat: DurationSec = DurationSec("15s")
    position_roi_limit: float = Field(0.8, gt=0, lt=1)
    combined_roi_limit: float = Field(0.1, gt=0, lt=1)
    # Close the trade when any leg's price has covered this share of the way from entry to the
    # exchange-reported liquidation price (0.9 = 90%). None = disabled.
    liquidation_close_pct: float | None = Field(None, gt=0, lt=1)
    max_failures: int = Field(0, ge=0)  # 0 = infinite retries
    market_hours: MarketHoursMode = MarketHoursMode.AUTO
    use_limit: bool = False
    limit_wait: DurationSec = DurationSec("90s")
    limit_wait_retries: int = Field(99, ge=0)
    limit_market_fallback: bool = True
    max_entry_spread_pct: Decimal | None = Field(Decimal("0.25"), gt=0)
    entry_gate_wait: DurationSec = DurationSec("5m")
    entry_gate_poll: DurationSec = Field(DurationSec("3s"), ge=1, le=10)
    first_as_prime: bool = False
    # 2 = each cycle randomly 1 or 2 prime accounts (2 only when the group has 4+ accounts)
    max_primes: int = Field(1, ge=1, le=2)
    # Smart symbol choice: quote every tradeable symbol for the planned size, skip those whose
    # spread is worse than smart_spread_ratio × the best one, pick randomly among the rest.
    # max_groups_per_symbol caps how many workers (sharing DF_SYMBOL_CLAIMS_DIR) hold one symbol.
    smart_symbols: bool = True
    smart_spread_ratio: float = Field(1.5, ge=1.0, le=10.0)
    max_groups_per_symbol: int | None = Field(4, ge=1, le=50)
    # Exit search: during the last N minutes of a trade close as soon as the closing spread is
    # not worse than the entry spread / the symbol's usual spread. 0 = close exactly on time.
    exit_search_min: int = Field(5, ge=0, le=60)
    # Exit extension: when the trade is due but the closing spread is a spike (> ratio x the
    # symbol's usual spread), keep the trade open up to N more minutes and close as soon as the
    # spike is over. Never across a market close. 0 = off (needs exit_search_min).
    exit_extend_min: int = Field(0, ge=0, le=60)
    exit_extend_ratio: float = Field(2.0, ge=1.0, le=10.0)
    # Entry gate relative to the symbol's usual spread (median of recent quotes): wait while the
    # spread is above ratio x usual. 0 = off (only max_entry_spread_pct applies).
    entry_spread_ratio: float = Field(1.5, ge=0, le=10)
    # Strict market hours: hold through the short daily break (close a few minutes after the
    # reopen) and shorten trades so they end 5-15 min before a long close (weekend, holiday).
    fit_market_close: bool = True
    min_trade_before_close_min: int = Field(30, ge=5, le=240)
    # Pick the prime account at random weighted by balance^2 (the prime caps the trade size).
    prime_by_balance: bool = True
    # Trend skew (strategy/trend.py): cut the side against the trend by this many $ so the
    # group leans with it; trend = average of the last fast min vs the last slow min of the
    # dashboard's price samples, at least min_pct apart. 0 = off (exactly hedged, as before).
    trend_skew_usd: float = Field(0, ge=0, le=500)
    # Per-symbol skew (2026-11-24): {symbol: $} overrides trend_skew_usd for these symbols, so a
    # symbol with a proven edge (gold) can lean harder while the rest keep a small skew for data.
    trend_skew_by_symbol: dict[SkewSymbol, SkewUsd] = Field(default_factory=dict)
    # Unit of trend_skew_usd / trend_skew_by_symbol: $ (default) or % of one side of the trade,
    # so a small group is not cut as hard as a big one (2026-11-24).
    trend_skew_unit: SkewUnit = SkewUnit.USD
    trend_fast_min: int = Field(30, ge=5, le=240)
    trend_slow_min: int = Field(180, ge=15, le=1440)
    trend_min_pct: float = Field(0.02, ge=0, le=5)
    # 24h filter (2026-12-03, backtest variant D on a year of gold): lean only when the day agrees
    # with the signal: the slow-window average vs the 24h average AND the price vs 24h ago point the
    # same way; otherwise the trade stays exactly hedged. Off = the plain fast/slow signal.
    trend_filter_24h: bool = False
    group_size: int | None = Field(None, ge=2, le=5)
    regroup_interval: DurationSec | None = None

    @model_validator(mode="before")
    @classmethod
    def _before(cls, values):
        if isinstance(values, dict):
            if "symbols" in values and "markets" in values:
                raise ValueError("Use `symbols` only; replace legacy `markets` with `symbols`")
            if "markets" in values:
                warnings.warn("`markets` is deprecated, use `symbols` instead")
                values["symbols"] = values.pop("markets")
            if "first_as_main" in values:
                # warnings.warn("`first_as_main` is deprecated, use `first_as_prime` instead`)
                values["first_as_prime"] = values.pop("first_as_main")
        return values

    @model_validator(mode="after")
    def _ratios(self):
        if 0 < self.entry_spread_ratio < 1:
            raise ValueError("entry_spread_ratio must be 0 (off) or at least 1")
        if self.trend_fast_min >= self.trend_slow_min:
            raise ValueError("trend_fast_min must be shorter than trend_slow_min")
        if self.trend_skew_unit == SkewUnit.PCT:
            values = [self.trend_skew_usd, *self.trend_skew_by_symbol.values()]
            if max(values) > MAX_SKEW_PCT:
                raise ValueError(f"перекіс у % — максимум {MAX_SKEW_PCT} (схоже на суму в $)")
        return self

    def skew_value(self, symbol: str) -> float:
        """Trend skew for this symbol (per-symbol value, else trend_skew_usd) in trend_skew_unit."""
        return self.trend_skew_by_symbol.get(symbol, self.trend_skew_usd)

    def skew_usd(self, symbol: str, side_usd: Decimal) -> Decimal:
        """Trend skew in $ for a trade whose each side is `side_usd`."""
        value = Decimal(str(self.skew_value(symbol)))
        return side_usd * value / 100 if self.trend_skew_unit == SkewUnit.PCT else value

    @property
    def trend_skew_on(self) -> bool:
        return self.trend_skew_usd > 0 or any(v > 0 for v in self.trend_skew_by_symbol.values())

    @property
    def limit_wait_budget(self) -> int:
        """Worst-case wait for one limit order before fallback."""
        return int(self.limit_wait) * (1 + self.limit_wait_retries)


class StrategyPoolConfig(TradeConfig):
    """One named strategy's account membership and trading parameters."""

    accounts: list[str] = Field(..., min_length=2)

    @model_validator(mode="after")
    def _unique_accounts(self):
        duplicates = {name for name in self.accounts if self.accounts.count(name) > 1}
        if duplicates:
            raise ValueError(f"duplicate pool accounts: {', '.join(sorted(duplicates))}")
        return self


class StrategyConfig(TradeConfig):
    """Legacy single-strategy config kept as a public runtime model."""

    accounts: list[AccountConfig]
    balance_transfer_delay: TimeRange = TimeRange(min=DurationSec("2m"), max=DurationSec("4m"))
    telegram: TgConfig = Field(default_factory=lambda: TgConfig())

    @model_validator(mode="after")
    def _unique_account_names(self):
        names = [account.name for account in self.accounts]
        duplicates = {name for name in names if names.count(name) > 1}
        if duplicates:
            raise ValueError(f"duplicate account names: {', '.join(sorted(duplicates))}")
        return self

    @classmethod
    def load(cls, filepath: str) -> "StrategyConfig":
        return load_config(cls, filepath)


class AppConfig(BaseModel):
    """Exchange config supporting either one legacy strategy or named pools."""

    accounts: list[AccountConfig]
    pools: dict[str, StrategyPoolConfig] = Field(default_factory=dict)
    strategy: TradeConfig | None = Field(None, exclude=True, repr=False)
    balance_transfer_delay: TimeRange = TimeRange(min=DurationSec("2m"), max=DurationSec("4m"))
    telegram: TgConfig = Field(default_factory=lambda: TgConfig())

    @model_validator(mode="before")
    @classmethod
    def _extract_legacy_strategy(cls, values):
        if not isinstance(values, dict):
            return values

        values = values.copy()
        legacy_fields = set(TradeConfig.model_fields) | {"markets", "first_as_main"}
        configured_fields = legacy_fields.intersection(values)
        if "pools" in values:
            if not values["pools"]:
                raise ValueError("pools must contain at least one named pool")
            if configured_fields:
                fields = ", ".join(sorted(configured_fields))
                raise ValueError(f"top-level trading settings cannot be used with pools: {fields}")
        else:
            values["strategy"] = {field: values.pop(field) for field in configured_fields}

        return values

    @model_validator(mode="after")
    def _validate_accounts_and_pools(self):
        names = [account.name for account in self.accounts]
        duplicates = {name for name in names if names.count(name) > 1}
        if duplicates:
            raise ValueError(f"duplicate account names: {', '.join(sorted(duplicates))}")

        if not self.pools:
            if self.strategy is None:
                raise ValueError("legacy config is missing trading settings")
            return self

        blank_names = [name for name in self.pools if not name.strip()]
        if blank_names:
            raise ValueError("pool names must not be empty")

        known = set(names)
        memberships: dict[str, list[str]] = {}
        for pool_name, pool in self.pools.items():
            for account_name in pool.accounts:
                memberships.setdefault(account_name, []).append(pool_name)

        unknown = set(memberships).difference(known)
        if unknown:
            raise ValueError(f"unknown pool accounts: {', '.join(sorted(unknown))}")

        reused = {
            name: pool_names for name, pool_names in memberships.items() if len(pool_names) > 1
        }
        if reused:
            details = ", ".join(
                f"{name} ({', '.join(pool_names)})" for name, pool_names in sorted(reused.items())
            )
            raise ValueError(f"accounts assigned to multiple pools: {details}")

        unassigned = {
            account.name
            for account in self.accounts
            if account.enabled and account.name not in memberships
        }
        if unassigned:
            raise ValueError(
                f"enabled accounts missing from pools: {', '.join(sorted(unassigned))}"
            )

        return self

    @classmethod
    def load(cls, filepath: str) -> "AppConfig":
        return load_config(cls, filepath)


def load_config[T: BaseModel](config_cls: type[T], filepath: str) -> T:
    """Load and validate a Pydantic config from a TOML file with user-friendly errors."""
    try:
        with open(filepath, "rb") as fp:
            obj = tomllib.load(fp)
    except FileNotFoundError:
        raise SystemExit(f"❌ Config file not found: {filepath}")
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"❌ Invalid TOML syntax in {filepath}: {e}")

    try:
        return config_cls.model_validate(obj)
    except ValidationError as e:
        print(f"❌ Config validation failed for {filepath}\n", file=sys.stderr)
        errors = []
        for err in e.errors():
            field = ".".join(str(x) for x in err["loc"])
            msg = err["msg"]
            errors.append(f"  • {field}: {msg}")
        print("\n".join(errors), file=sys.stderr)
        print(f"\n💡 Fix the errors above in {filepath}", file=sys.stderr)
        raise SystemExit(1)
