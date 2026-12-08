# Minimal Bitget (spot v2), Gate (v4) and MEXC (spot v3) clients for the rebalance: USDC balance, the
# Arbitrum network of USDC (fee / minimum), withdrawal to a wallet and its status. API keys are
# stored encrypted (vault) and never leave the backend. Keys must be IP- and address-whitelisted.
import base64
import hashlib
import hmac
import json
import re
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol
from urllib.parse import urlencode

import httpx

from .db import Database
from .store import StoreError
from .vault import decrypt, encrypt

# exchanges with API keys; bitget2: a second Bitget account (its own keys and deposit addresses)
EXCHANGES = ("bitget", "bitget2", "gate", "mexc")
ARB_RE = re.compile(r"arb", re.I)
ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
# native USDC on Arbitrum, the token Omni accepts (not the bridged USDC.e)
ARB_USDC = "0xaf88d065e77c8cc2239327c5edb3a432268e5831"
# USDC on BNB Chain (BEP20): exchange <-> exchange only (free and fast on Bitget and MEXC);
# Omni deposits and account top-ups always use Arbitrum
BSC_USDC = "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d"
NETWORKS = ("arbitrum", "bsc")
TIMEOUT = 20.0


class ExchangeError(StoreError):
    pass


@dataclass(frozen=True)
class UsdcNetwork:
    name: str  # exchange's own network id, e.g. "ArbitrumOne" / "ARB"
    fee: Decimal
    minimum: Decimal
    withdraw_enabled: bool
    contract: str = ""  # token contract as the exchange lists it (MEXC needs it to withdraw)


class Exchange(Protocol):
    name: str

    async def usdc_balance(self) -> Decimal: ...
    async def usdc_network(self, network: str = "arbitrum") -> UsdcNetwork: ...
    async def withdraw_usdc(
        self, address: str, amount: Decimal, network: str = "arbitrum"
    ) -> str: ...
    async def withdrawal_status(
        self, withdrawal_id: str, coin: str = "USDC"
    ) -> str: ...  # pending | ok | failed
    # native ETH on Arbitrum: gas for the accounts' wallets
    async def eth_balance(self) -> Decimal: ...
    async def eth_network(self) -> UsdcNetwork: ...
    async def withdraw_eth(self, address: str, amount: Decimal) -> str: ...
    async def deposit_addresses(self, network: str = "arbitrum") -> list[str]: ...


def _pick_bsc(networks: list[tuple[str, dict[str, Any]]], contract_key: str, names: set[str]):
    for name, d in networks:
        if name in names and str(d.get(contract_key) or "").lower() == BSC_USDC:
            return name, d
    raise ExchangeError(
        "USDC у мережі BEP20 (BNB Chain) не знайдено: " + ", ".join(n for n, _ in networks)
    )


def _check_network(network: str) -> None:
    if network not in NETWORKS:
        raise ExchangeError("Мережа: arbitrum або bsc")


def _evm_addresses(values: list[Any]) -> list[str]:
    return list(dict.fromkeys(str(v) for v in values if v and ADDRESS_RE.match(str(v))))


def _pick_arbitrum(
    networks: list[tuple[str, dict[str, Any]]], contract_key: str
) -> tuple[str, dict[str, Any]]:
    found = [(n, d) for n, d in networks if ARB_RE.search(n) and "nova" not in n.lower()]
    if not found:
        raise ExchangeError(
            "USDC у мережі Arbitrum не знайдено: " + ", ".join(n for n, _ in networks)
        )
    for name, d in found:
        contract = str(d.get(contract_key) or "").lower()
        if not contract or contract == ARB_USDC:
            return name, d
    raise ExchangeError(
        f"USDC в Arbitrum на біржі має інший контракт ({found[0][1].get(contract_key)}), "
        "а Omni приймає лише нативний USDC"
    )


class Bitget:
    name = "bitget"
    base = "https://api.bitget.com"

    def __init__(self, api_key: str, secret: str, passphrase: str, name: str = "bitget"):
        self.api_key, self.secret, self.passphrase = api_key, secret, passphrase
        self.name = name

    async def _call(
        self, method: str, path: str, params: dict | None = None, body: dict | None = None
    ) -> Any:
        query = urlencode(params or {})
        payload = json.dumps(body) if body else ""
        ts = str(int(time.time() * 1000))
        prehash = ts + method.upper() + path + (f"?{query}" if query else "") + payload
        sign = base64.b64encode(
            hmac.new(self.secret.encode(), prehash.encode(), hashlib.sha256).digest()
        ).decode()
        headers = {
            "ACCESS-KEY": self.api_key,
            "ACCESS-SIGN": sign,
            "ACCESS-TIMESTAMP": ts,
            "ACCESS-PASSPHRASE": self.passphrase,
            "Content-Type": "application/json",
            "locale": "en-US",
        }
        url = self.base + path + (f"?{query}" if query else "")
        async with httpx.AsyncClient(timeout=TIMEOUT) as http:
            rep = await http.request(method, url, headers=headers, content=payload or None)
        try:
            data = rep.json()
        except ValueError:
            raise ExchangeError(f"Bitget {rep.status_code}: {rep.text[:200]}") from None
        if rep.status_code != 200 or str(data.get("code")) != "00000":
            raise ExchangeError(f"Bitget {rep.status_code}: {data.get('code')} {data.get('msg')}")
        return data.get("data")

    async def usdc_balance(self) -> Decimal:
        rows = await self._call("GET", "/api/v2/spot/account/assets", {"coin": "USDC"})
        return sum((Decimal(str(r.get("available") or 0)) for r in rows or []), Decimal(0))

    async def usdc_network(self, network: str = "arbitrum") -> UsdcNetwork:
        _check_network(network)
        coins = await self._call("GET", "/api/v2/spot/public/coins", {"coin": "USDC"})
        chains = [(c["chain"], c) for coin in coins or [] for c in coin.get("chains", [])]
        if network == "bsc":
            name, c = _pick_bsc(chains, "contractAddress", {"BEP20"})
        else:
            name, c = _pick_arbitrum(chains, "contractAddress")
        return UsdcNetwork(
            name=name,
            fee=Decimal(str(c.get("withdrawFee") or 0)),
            minimum=Decimal(str(c.get("minWithdrawAmount") or 0)),
            withdraw_enabled=str(c.get("withdrawable", "true")).lower() == "true",
        )

    async def withdraw_usdc(self, address: str, amount: Decimal, network: str = "arbitrum") -> str:
        net = await self.usdc_network(network)
        data = await self._call(
            "POST",
            "/api/v2/spot/wallet/withdrawal",
            body={
                "coin": "USDC",
                "transferType": "on_chain",
                "address": address,
                "chain": net.name,
                "size": str(amount),
                "clientOid": uuid.uuid4().hex,
            },
        )
        return str(data["orderId"])

    async def eth_balance(self) -> Decimal:
        rows = await self._call("GET", "/api/v2/spot/account/assets", {"coin": "ETH"})
        return sum((Decimal(str(r.get("available") or 0)) for r in rows or []), Decimal(0))

    async def eth_network(self) -> UsdcNetwork:
        coins = await self._call("GET", "/api/v2/spot/public/coins", {"coin": "ETH"})
        for coin in coins or []:
            for c in coin.get("chains", []):
                if c.get("chain") == "ArbitrumOne" and not c.get("contractAddress"):
                    return UsdcNetwork(
                        name="ArbitrumOne",
                        fee=Decimal(str(c.get("withdrawFee") or 0)),
                        minimum=Decimal(str(c.get("minWithdrawAmount") or 0)),
                        withdraw_enabled=str(c.get("withdrawable", "true")).lower() == "true",
                    )
        raise ExchangeError("Bitget: ETH у мережі Arbitrum не знайдено")

    async def withdraw_eth(self, address: str, amount: Decimal) -> str:
        net = await self.eth_network()
        data = await self._call(
            "POST",
            "/api/v2/spot/wallet/withdrawal",
            body={
                "coin": "ETH",
                "transferType": "on_chain",
                "address": address,
                "chain": net.name,
                "size": str(amount),
                "clientOid": uuid.uuid4().hex,
            },
        )
        return str(data["orderId"])

    async def deposit_addresses(self, network: str = "arbitrum") -> list[str]:
        net = await self.usdc_network(network)
        data = await self._call(
            "GET", "/api/v2/spot/wallet/deposit-address", {"coin": "USDC", "chain": net.name}
        )
        if str((data or {}).get("chain")) != net.name:
            return []
        return _evm_addresses([(data or {}).get("address")])

    async def withdrawal_status(self, withdrawal_id: str, coin: str = "USDC") -> str:
        now = int(time.time() * 1000)
        rows = await self._call(
            "GET",
            "/api/v2/spot/wallet/withdrawal-records",
            {
                "coin": coin,
                "orderId": withdrawal_id,
                "startTime": now - 7 * 86400_000,
                "endTime": now,
            },
        )
        for r in rows or []:
            if str(r.get("orderId")) == withdrawal_id:
                status = str(r.get("status", "")).lower()
                return "ok" if status == "success" else "failed" if status == "fail" else "pending"
        return "pending"


class Mexc:
    name = "mexc"
    base = "https://api.mexc.com"
    DONE, FAILED = {"7"}, {"8", "9"}  # SUCCESS / FAILED, CANCEL

    def __init__(self, api_key: str, secret: str):
        self.api_key, self.secret = api_key, secret

    async def _call(self, method: str, path: str, params: dict | None = None) -> Any:
        q = dict(params or {})
        q["timestamp"] = int(time.time() * 1000)
        q["recvWindow"] = 5000
        query = urlencode(q)
        sign = hmac.new(self.secret.encode(), query.encode(), hashlib.sha256).hexdigest()
        url = f"{self.base}{path}?{query}&signature={sign}"
        headers = {"X-MEXC-APIKEY": self.api_key, "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=TIMEOUT) as http:
            rep = await http.request(method, url, headers=headers)
        try:
            data = rep.json()
        except ValueError:
            raise ExchangeError(f"MEXC {rep.status_code}: {rep.text[:200]}") from None
        if rep.status_code != 200:
            msg = data.get("msg") if isinstance(data, dict) else data
            raise ExchangeError(f"MEXC {rep.status_code}: {msg}")
        return data

    async def usdc_balance(self) -> Decimal:
        data = await self._call("GET", "/api/v3/account")
        for b in data.get("balances", []):
            if b.get("asset") == "USDC":
                return Decimal(str(b.get("free") or 0))
        return Decimal(0)

    async def usdc_network(self, network: str = "arbitrum") -> UsdcNetwork:
        _check_network(network)
        coins = await self._call("GET", "/api/v3/capital/config/getall")
        nets = [
            (n.get("netWork") or n.get("network"), n)
            for coin in coins
            if coin.get("coin") == "USDC"
            for n in coin.get("networkList", [])
        ]
        if network == "bsc":
            name, n = _pick_bsc([(x, d) for x, d in nets if x], "contract", {"BSC"})
        else:
            name, n = _pick_arbitrum([(x, d) for x, d in nets if x], "contract")
        return UsdcNetwork(
            name=name,
            fee=Decimal(str(n.get("withdrawFee") or 0)),
            minimum=Decimal(str(n.get("withdrawMin") or 0)),
            withdraw_enabled=bool(n.get("withdrawEnable", True)),
            contract=str(n.get("contract") or ""),
        )

    async def withdraw_usdc(self, address: str, amount: Decimal, network: str = "arbitrum") -> str:
        net = await self.usdc_network(network)
        if not net.contract:
            raise ExchangeError("MEXC не повідомила контракт USDC для цієї мережі")
        data = await self._call(
            "POST",
            "/api/v3/capital/withdraw",
            {
                "coin": "USDC",
                "address": address,
                "amount": str(amount),
                "netWork": net.name,
                # "ARB" is both native USDC and USDC.e: the contract says which one (required)
                "contractAddress": net.contract,
            },
        )
        return str(data["id"])

    async def eth_balance(self) -> Decimal:
        data = await self._call("GET", "/api/v3/account")
        for b in data.get("balances", []):
            if b.get("asset") == "ETH":
                return Decimal(str(b.get("free") or 0))
        return Decimal(0)

    async def eth_network(self) -> UsdcNetwork:
        coins = await self._call("GET", "/api/v3/capital/config/getall")
        for coin in coins:
            if coin.get("coin") != "ETH":
                continue
            for n in coin.get("networkList", []):
                name = str(n.get("name") or n.get("network") or "")
                if (n.get("netWork") == "ARB" or "Arbitrum One" in name) and "Nova" not in name:
                    return UsdcNetwork(
                        name=str(n.get("netWork") or n.get("network")),
                        fee=Decimal(str(n.get("withdrawFee") or 0)),
                        minimum=Decimal(str(n.get("withdrawMin") or 0)),
                        withdraw_enabled=bool(n.get("withdrawEnable", True)),
                        contract=str(n.get("contract") or ""),
                    )
        raise ExchangeError("MEXC: ETH у мережі Arbitrum не знайдено")

    async def withdraw_eth(self, address: str, amount: Decimal) -> str:
        net = await self.eth_network()
        params = {"coin": "ETH", "address": address, "amount": str(amount), "netWork": net.name}
        if net.contract:
            params["contractAddress"] = net.contract
        data = await self._call("POST", "/api/v3/capital/withdraw", params)
        return str(data["id"])

    async def deposit_addresses(self, network: str = "arbitrum") -> list[str]:
        # MEXC lists native USDC as "Arbitrum One(ARB)" and USDC.e as "Arbitrum One(ARB-Bridged)",
        # both with netWork "ARB": only the exact native name is accepted
        _check_network(network)
        wanted = "BNB Smart Chain(BEP20)" if network == "bsc" else "Arbitrum One(ARB)"
        rows = await self._call("GET", "/api/v3/capital/deposit/address", {"coin": "USDC"})
        return _evm_addresses(
            [
                r.get("address")
                for r in rows or []
                if r.get("coin") == "USDC" and r.get("network") == wanted
            ]
        )

    async def withdrawal_status(self, withdrawal_id: str, coin: str = "USDC") -> str:
        rows = await self._call("GET", "/api/v3/capital/withdraw/history", {"coin": coin})
        for r in rows or []:
            if str(r.get("id")) == withdrawal_id:
                status = str(r.get("status"))
                return (
                    "ok"
                    if status in self.DONE
                    else "failed"
                    if status in self.FAILED
                    else "pending"
                )
        return "pending"


class Gate:
    """Gate API v4 (spot account + wallet). Chains: ARBEVM (Arbitrum One), BSC (BEP20)."""

    name = "gate"
    base = "https://api.gateio.ws"
    prefix = "/api/v4"
    CHAINS = {"arbitrum": "ARBEVM", "bsc": "BSC"}
    DONE = {"DONE"}
    FAILED = {"CANCEL", "FAIL", "INVALID", "REJECT", "LOCKED"}

    def __init__(self, api_key: str, secret: str, name: str = "gate"):
        self.api_key, self.secret = api_key, secret
        self.name = name

    async def _call(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        body: dict | None = None,
        signed: bool = True,
    ) -> Any:
        query = urlencode(params or {})
        payload = json.dumps(body) if body else ""
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if signed:
            ts = str(int(time.time()))
            body_hash = hashlib.sha512(payload.encode()).hexdigest()
            prehash = "\n".join([method.upper(), self.prefix + path, query, body_hash, ts])
            headers |= {
                "KEY": self.api_key,
                "Timestamp": ts,
                "SIGN": hmac.new(
                    self.secret.encode(), prehash.encode(), hashlib.sha512
                ).hexdigest(),
            }
        url = self.base + self.prefix + path + (f"?{query}" if query else "")
        async with httpx.AsyncClient(timeout=TIMEOUT) as http:
            rep = await http.request(method, url, headers=headers, content=payload or None)
        try:
            data = rep.json()
        except ValueError:
            raise ExchangeError(f"Gate {rep.status_code}: {rep.text[:200]}") from None
        if rep.status_code >= 300:
            label = data.get("label") if isinstance(data, dict) else ""
            msg = data.get("message") if isinstance(data, dict) else str(data)[:200]
            raise ExchangeError(f"Gate {rep.status_code}: {label} {msg}")
        return data

    async def _balance(self, currency: str) -> Decimal:
        rows = await self._call("GET", "/spot/accounts", {"currency": currency})
        return sum((Decimal(str(r.get("available") or 0)) for r in rows or []), Decimal(0))

    async def _network(self, currency: str, chain: str, contract: str | None) -> UsdcNetwork:
        chains = await self._call(
            "GET", "/wallet/currency_chains", {"currency": currency}, signed=False
        )
        c = next((x for x in chains or [] if x.get("chain") == chain), None)
        if c is None:
            raise ExchangeError(f"Gate: {currency} у мережі {chain} не знайдено")
        if contract is not None and str(c.get("contract_address") or "").lower() != contract:
            raise ExchangeError(
                f"Gate: {currency} у {chain} має інший контракт ({c.get('contract_address')})"
            )
        status = await self._call("GET", "/wallet/withdraw_status", {"currency": currency})
        row = next((r for r in status or [] if r.get("currency") == currency), {}) or {}
        fees = row.get("withdraw_fix_on_chains") or {}
        fee = fees.get(chain, row.get("withdraw_fix"))
        if fee is None:
            raise ExchangeError(f"Gate: невідома комісія {currency} {chain}")
        return UsdcNetwork(
            name=chain,
            fee=Decimal(str(fee)),
            minimum=Decimal(str(c.get("withdraw_amount_min") or 0)),
            withdraw_enabled=not int(c.get("is_withdraw_disabled") or 0)
            and not int(c.get("is_disabled") or 0),
            contract=str(c.get("contract_address") or ""),
        )

    async def usdc_balance(self) -> Decimal:
        return await self._balance("USDC")

    async def usdc_network(self, network: str = "arbitrum") -> UsdcNetwork:
        _check_network(network)
        contract = BSC_USDC if network == "bsc" else ARB_USDC
        return await self._network("USDC", self.CHAINS[network], contract)

    async def _withdraw(self, currency: str, chain: str, address: str, amount: Decimal) -> str:
        data = await self._call(
            "POST",
            "/withdrawals",
            body={
                "currency": currency,
                "address": address,
                "amount": str(amount),
                "chain": chain,
                "withdraw_order_id": uuid.uuid4().hex[:32],
            },
        )
        return str(data["id"])

    async def withdraw_usdc(self, address: str, amount: Decimal, network: str = "arbitrum") -> str:
        net = await self.usdc_network(network)
        return await self._withdraw("USDC", net.name, address, amount)

    async def eth_balance(self) -> Decimal:
        return await self._balance("ETH")

    async def eth_network(self) -> UsdcNetwork:
        return await self._network("ETH", "ARBEVM", "")  # native ETH: no contract

    async def withdraw_eth(self, address: str, amount: Decimal) -> str:
        return await self._withdraw("ETH", "ARBEVM", address, amount)

    async def deposit_addresses(self, network: str = "arbitrum") -> list[str]:
        chain = self.CHAINS[network]
        data = await self._call("GET", "/wallet/deposit_address", {"currency": "USDC"})
        rows = (data or {}).get("multichain_addresses") or []
        return _evm_addresses(
            [
                r.get("address")
                for r in rows
                if r.get("chain") == chain and not r.get("obtain_failed")
            ]
        )

    async def withdrawal_status(self, withdrawal_id: str, coin: str = "USDC") -> str:
        now = int(time.time())
        rows = await self._call(
            "GET",
            "/wallet/withdrawals",
            {"currency": coin, "from": now - 7 * 86400, "to": now, "limit": 100},
        )
        for r in rows or []:
            if str(r.get("id")) == withdrawal_id:
                status = str(r.get("status", "")).upper()
                return (
                    "ok"
                    if status in self.DONE
                    else "failed"
                    if status in self.FAILED
                    else "pending"
                )
        return "pending"


# MARK: Keys (encrypted in settings)


def is_bitget(name: str) -> bool:
    return name.startswith("bitget")


def _key(name: str) -> str:
    if name not in EXCHANGES:
        raise ExchangeError("Біржа: " + ", ".join(EXCHANGES), status=404)
    return f"exchange_{name}_enc"


def save_keys(db: Database, name: str, api_key: str, secret: str, passphrase: str = "") -> None:
    if not api_key.strip() or not secret.strip():
        raise ExchangeError("Потрібні API key і secret")
    if is_bitget(name) and not passphrase.strip():
        raise ExchangeError("Для Bitget потрібен passphrase")
    payload = {
        "api_key": api_key.strip(),
        "secret": secret.strip(),
        "passphrase": passphrase.strip(),
    }
    db.set_setting(_key(name), encrypt(json.dumps(payload)))


def delete_keys(db: Database, name: str) -> None:
    db.delete_setting(_key(name))


def keys_status(db: Database) -> dict[str, dict[str, Any]]:
    out = {}
    for name in EXCHANGES:
        enc = db.get_setting(_key(name))
        hint = None
        if enc:
            try:
                hint = "…" + json.loads(decrypt(enc))["api_key"][-4:]
            except Exception:
                hint = "?"
        out[name] = {"configured": bool(enc), "key_hint": hint}
    return out


def load_exchange(db: Database, name: str) -> Exchange:
    enc = db.get_setting(_key(name))
    if not enc:
        raise ExchangeError(f"API-ключ {name} не налаштовано")
    k = json.loads(decrypt(enc))
    if is_bitget(name):
        return Bitget(k["api_key"], k["secret"], k.get("passphrase", ""), name=name)
    if name == "gate":
        return Gate(k["api_key"], k["secret"], name=name)
    return Mexc(k["api_key"], k["secret"])
