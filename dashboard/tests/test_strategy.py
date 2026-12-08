# 15 Config validation: engine-backed validation, versions/backup, diff, restart detection, rendering
import tomllib

import pytest

from dashboard import strategy as st
from strategy.models import TradeConfig

from .conftest import add_account, make_group


def test_catalog_matches_engine_fields():
    assert set(st.PARAMS) == set(TradeConfig.model_fields)


def test_starting_strategy_is_valid_for_engine():
    assert st.validate_global(st.STARTING_STRATEGY) == []
    cfg = TradeConfig.model_validate(st.STARTING_STRATEGY)
    assert cfg.leverage == 10 and cfg.trade_size_pct == 0.85
    assert int(cfg.trade_duration.min) == 3 * 3600 and int(cfg.trade_cooldown.max) == 16 * 60
    assert cfg.market_hours.value == "strict" and cfg.first_as_prime is False


@pytest.mark.parametrize(
    ("patch", "field"),
    [
        ({"pnl_limit": 0.2}, "pnl_limit"),  # removed from this engine version
        ({"first_as_main": False}, "first_as_main"),  # legacy alias: use first_as_prime
        ({"leverage": 50}, "leverage"),
        ({"leverage": 0}, "leverage"),
        ({"symbols": []}, "symbols"),
        ({"symbols_per_trade": 5}, "symbols_per_trade"),
        ({"trade_size_pct": 1.5}, "trade_size_pct"),
        ({"trade_duration": {"min": "4h", "max": "3h"}}, "trade_duration"),
        ({"trade_cooldown": {"min": "soon", "max": "later"}}, "trade_cooldown"),
        ({"market_hours": "sometimes"}, "market_hours"),
        ({"use_limit": "yes"}, "use_limit"),
        ({"max_entry_spread_pct": None}, "max_entry_spread_pct"),
        ({"trend_skew_by_symbol": {"XAUS": 900}}, "trend_skew_by_symbol"),
        ({"trend_skew_by_symbol": {"XAUS": None}}, "trend_skew_by_symbol"),  # "XAUS=" in the UI
        ({"trend_skew_by_symbol": {"XA US": 5}}, "trend_skew_by_symbol"),
    ],
)
def test_rejects_values_engine_does_not_support(patch, field):
    issues = st.validate_global({**st.STARTING_STRATEGY, **patch})
    assert issues, patch
    assert any(field in i.field for i in issues)


def test_trade_size_modes_are_exclusive():
    both = {**st.STARTING_STRATEGY, "trade_size_usd": {"min": 100, "max": 150}}
    assert st.validate_global(both)
    neither = {k: v for k, v in st.STARTING_STRATEGY.items() if k != "trade_size_pct"}
    assert st.validate_global(neither)


def test_group_rules_mirror_engine():
    base = st.STARTING_STRATEGY
    assert st.validate_group(base, {}, 2, "g") == []
    assert st.validate_group(base, {}, 5, "g") == []
    assert "up to 5" in st.validate_group(base, {}, 6, "g")[0].message
    assert st.validate_group(base, {"group_size": 2}, 6, "g") == []
    assert "divisible" in st.validate_group(base, {"group_size": 4}, 6, "g")[0].message
    assert st.validate_group(base, {"symbols_per_trade": 2}, 2, "g")  # needs exactly 2 symbols


W = st.DEFAULT_PROFILE


def cfg_body(profiles, default=W, groups=None, **extra):
    return {"profiles": profiles, "default": default, "groups": groups or {}, **extra}


def test_preview_apply_versions_and_diff(client, auth):
    v1 = client.get("/api/strategy").json()["version"]
    assert v1["profiles"] == {W: st.STARTING_STRATEGY} and v1["default"] == W

    new = {W: {**v1["profiles"][W], "leverage": 8}}
    p = client.post("/api/strategy/preview", json=cfg_body(new)).json()
    assert p["valid"] and p["changed"]
    assert "-leverage = 10  # Плече" in p["diff"] and "+leverage = 8  # Плече" in p["diff"]

    bad = client.post(
        "/api/strategy/preview", json=cfg_body({W: {**new[W], "pnl_limit": 0.2}})
    ).json()
    assert not bad["valid"] and bad["issues"][0]["field"] == f"profiles.{W}.pnl_limit"

    body = cfg_body(new, base_version=v1["id"], note="lower lev")
    assert client.post("/api/strategy/apply", json=body, headers=auth).status_code == 400
    r = client.post("/api/strategy/apply", json={**body, "confirm": True}, headers=auth)
    assert r.status_code == 200
    v2 = r.json()["version"]
    assert v2["id"] > v1["id"] and v2["profiles"][W]["leverage"] == 8

    # stale base version → conflict; previous version kept as backup
    r = client.post("/api/strategy/apply", json={**body, "confirm": True}, headers=auth)
    assert r.status_code == 409
    versions = client.get("/api/strategy/versions").json()
    assert [v["id"] for v in versions][:2] == [v2["id"], v1["id"]]
    old = client.get(f"/api/strategy/versions/{v1['id']}").json()
    assert old["profiles"][W]["leverage"] == 10


def test_apply_rejects_invalid(client, auth):
    v = client.get("/api/strategy").json()["version"]
    body = cfg_body({W: {**v["profiles"][W], "leverage": 99}}, base_version=v["id"], confirm=True)
    assert client.post("/api/strategy/apply", json=body, headers=auth).status_code == 400
    assert client.get("/api/strategy").json()["version"]["id"] == v["id"]


def test_profiles_assign_groups_and_render(client, auth):
    a = [add_account(client, auth, i)["id"] for i in range(4)]
    g1 = make_group(client, auth, "g1", a[:2])["id"]
    make_group(client, auth, "g2", a[2:])
    v = client.get("/api/strategy").json()["version"]
    test = {
        **v["profiles"][W],
        "trade_size_pct": 0.01,
        "trade_duration": {"min": "10m", "max": "15m"},
    }
    body = cfg_body({W: v["profiles"][W], "Тест": test}, groups={"g1": "Тест"})
    p = client.post("/api/strategy/preview", json=body).json()
    assert p["valid"], p["issues"]
    assert "g1 = «Тест»" in p["diff"] and "g2 = «Робочий»" in p["diff"]
    r = client.post(
        "/api/strategy/apply", json={**body, "base_version": v["id"], "confirm": True}, headers=auth
    )
    assert r.status_code == 200
    groups = {g["name"]: g for g in client.get("/api/groups").json()}
    assert groups["g1"]["profile"] == "Тест" and groups["g2"]["profile"] == W

    svc = client.app.state.svc
    path, _ = svc.store.render_worker(g1)
    text = path.read_text(encoding="utf-8")
    assert "profile=Тест" in text
    parsed = tomllib.loads(text)
    assert parsed["trade_size_pct"] == 0.01 and parsed["trade_duration"]["min"] == "10m"


def test_profile_in_use_cannot_be_removed(client, auth):
    a = [add_account(client, auth, i)["id"] for i in range(2)]
    make_group(client, auth, "g1", a)
    v = client.get("/api/strategy").json()["version"]
    two = {W: v["profiles"][W], "Тест": v["profiles"][W]}
    client.post(
        "/api/strategy/apply",
        json=cfg_body(two, groups={"g1": "Тест"}, base_version=v["id"], confirm=True),
        headers=auth,
    )
    p = client.post(
        "/api/strategy/preview", json=cfg_body({W: v["profiles"][W]}, groups={"g1": "Тест"})
    ).json()
    assert not p["valid"] and "не існує" in p["issues"][0]["message"]
    p = client.post("/api/strategy/preview", json=cfg_body(two, default="Нема")).json()
    assert not p["valid"]
    p = client.post(
        "/api/strategy/preview", json=cfg_body({" x": v["profiles"][W]}, default=" x")
    ).json()
    assert not p["valid"]


def test_group_rules_use_assigned_profile(client, auth):
    ids = [add_account(client, auth, i)["id"] for i in range(6)]
    make_group(client, auth, "six", ids)
    v = client.get("/api/strategy").json()["version"]
    base = v["profiles"][W]
    p = client.post("/api/strategy/preview", json=cfg_body({W: base})).json()
    assert not p["valid"] and "up to 5" in p["issues"][0]["message"]
    split = {**base, "group_size": 3}
    p = client.post(
        "/api/strategy/preview", json=cfg_body({W: base, "По 3": split}, groups={"six": "По 3"})
    ).json()
    assert p["valid"], p["issues"]


def test_incomplete_group_does_not_block_saving(client, auth):
    make_group(client, auth, "lonely", [add_account(client, auth, 1)["id"]])
    v = client.get("/api/strategy").json()["version"]
    p = client.post("/api/strategy/preview", json=cfg_body(v["profiles"])).json()
    assert p["valid"]


def test_restart_required_only_for_running_changed_groups(client, auth):
    a = [add_account(client, auth, i)["id"] for i in range(4)]
    g1 = make_group(client, auth, "g1", a[:2])["id"]
    make_group(client, auth, "g2", a[2:])
    client.post("/api/workers/start", json={"group_ids": [g1], "confirm": True}, headers=auth)
    v = client.get("/api/strategy").json()["version"]
    base = v["profiles"][W]
    same = client.post("/api/strategy/preview", json=cfg_body({W: base})).json()
    assert same["restart_required"] == []
    # identical values under another name: no restart needed
    renamed = client.post(
        "/api/strategy/preview", json=cfg_body({W: base, "Копія": base}, groups={"g1": "Копія"})
    ).json()
    assert renamed["restart_required"] == []
    changed = client.post(
        "/api/strategy/preview", json=cfg_body({W: {**base, "leverage": 5}})
    ).json()
    assert [g["name"] for g in changed["restart_required"]] == ["g1"]

    r = client.post(
        "/api/strategy/apply",
        json=cfg_body({W: {**base, "leverage": 5}}, base_version=v["id"], confirm=True),
        headers=auth,
    ).json()
    assert [g["name"] for g in r["restart_required"]] == ["g1"]
    groups = {g["name"]: g for g in client.get("/api/groups").json()}
    assert groups["g1"]["restart_required"] is True and groups["g2"]["restart_required"] is False
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_legacy_versions_migrate_to_profiles_without_value_changes(settings, gateway):
    """A database from before profiles (global + group overrides) keeps identical engine values."""
    import json

    from dashboard.db import Database
    from dashboard.store import Store

    settings.ensure_dirs()
    db = Database(settings.db_path)
    now = 1.0
    db.run(
        "INSERT INTO groups(name, overrides_json, created_at, updated_at) VALUES ('TEST', ?, ?, ?)",
        (json.dumps({"trade_size_pct": 0.01}), now, now),
    )
    db.run("INSERT INTO groups(name, created_at, updated_at) VALUES ('main', ?, ?)", (now, now))
    legacy = {**st.STARTING_STRATEGY, "liquidation_close_pct": 0.9}
    db.run(
        "INSERT INTO config_versions(created_at, author, note, strategy_json, groups_json) "
        "VALUES (?, 'admin', 'v3', ?, ?)",
        (now, json.dumps(legacy), json.dumps({"TEST": {"trade_size_pct": 0.01}, "main": {}})),
    )
    store = Store(db, settings.workers_dir)

    v = store.current_version()
    assert v["id"] == 2 and "Перехід на профілі" in v["note"]
    assert v["profiles"][W] == legacy
    assert v["profiles"]["TEST"] == {**legacy, "trade_size_pct": 0.01}
    assert store.group_profiles() == {"TEST": "TEST", "main": W}
    Store(db, settings.workers_dir)  # idempotent
    assert store.current_version()["id"] == 2
    assert (
        store.get_version(1)["profiles"]["TEST"]["trade_size_pct"] == 0.01
    )  # old versions readable


def test_rendered_worker_config_loads_in_engine(client, auth, settings, monkeypatch):
    """Integration boundary: the file a worker gets must load with the engine's own OmniConfig."""
    import lib.crypto as crypto
    from apps.omni import OmniConfig

    ids = [add_account(client, auth, i)["id"] for i in range(2)]
    gid = make_group(client, auth, "g", ids)["id"]
    svc = client.app.state.svc
    path, _ = svc.store.render_worker(gid)
    text = path.read_text()
    assert "pw-secret" not in text and "0x01010101" not in text  # only enc: values on disk
    assert tomllib.loads(text)["leverage"] == 10

    monkeypatch.setattr(
        crypto._get_encryption_password, "cached_password", "test-master-password", raising=False
    )
    cfg = OmniConfig.load(str(path))
    assert [a.name for a in cfg.accounts] == ["acc0", "acc1"]
    assert (
        cfg.accounts[0].proxy == "http://user0:pw-secret-0@10.0.0.1:8000"
    )  # engine proxy decrypt patch
    assert cfg.strategy is not None and cfg.strategy.leverage == 10
    assert cfg.strategy.symbols == ["US100S", "US500S", "XAUS", "XAGS"]


def test_save_and_restart_waits_for_the_trade(client, auth, monkeypatch):
    a = [add_account(client, auth, i)["id"] for i in range(2)]
    g1 = make_group(client, auth, "g1", a)["id"]
    client.post("/api/workers/start", json={"group_ids": [g1], "confirm": True}, headers=auth)
    v = client.get("/api/strategy").json()["version"]
    pm = client.app.state.svc.pm
    drained, hard = [], []
    monkeypatch.setattr(pm, "drain", lambda ids, mode, interval_sec=0: drained.append((ids, mode)))
    monkeypatch.setattr(pm, "restart_many", lambda ids, **kw: hard.append(ids))
    body = cfg_body({W: {**v["profiles"][W], "leverage": 5}}, base_version=v["id"], confirm=True)
    r = client.post("/api/strategy/apply", json={**body, "restart": True}, headers=auth).json()
    assert drained == [([g1], "restart")] and hard == []  # never a hard restart (closes trades)
    assert [g["name"] for g in r["restarting"]] == ["g1"] and r["restart_required"] == []
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_save_and_restart_reports_when_drain_refused(client, auth, monkeypatch):
    from dashboard.process_manager import WorkerError

    a = [add_account(client, auth, i)["id"] for i in range(2)]
    g1 = make_group(client, auth, "g1", a)["id"]
    client.post("/api/workers/start", json={"group_ids": [g1], "confirm": True}, headers=auth)
    v = client.get("/api/strategy").json()["version"]

    def refuse(ids, mode, interval_sec=0):
        raise WorkerError("Оновлення вже виконується — спершу скасуйте його", status=409)

    monkeypatch.setattr(client.app.state.svc.pm, "drain", refuse)
    body = cfg_body({W: {**v["profiles"][W], "leverage": 5}}, base_version=v["id"], confirm=True)
    r = client.post("/api/strategy/apply", json={**body, "restart": True}, headers=auth)
    assert r.status_code == 200  # the version is saved anyway
    r = r.json()
    assert r["restarting"] == [] and [g["name"] for g in r["restart_required"]] == ["g1"]
    assert "Оновлення вже виконується" in r["restart_error"]
    client.post("/api/workers/stop", json={"all": True}, headers=auth)


def test_per_symbol_skew_renders_for_the_engine():
    values = {**st.STARTING_STRATEGY, "trend_skew_usd": 5, "trend_skew_by_symbol": {"XAUS": 60}}
    assert st.validate_global(values) == []
    cfg = TradeConfig.model_validate(tomllib.loads(st.render_strategy(values)))
    assert cfg.skew_value("XAUS") == 60 and cfg.skew_value("US100S") == 5
