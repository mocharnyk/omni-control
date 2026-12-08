# Strategy parameters: catalog, validation and rendering.
# Validation is delegated to delta-farmer's own models (TradeConfig + runner._check_cfg), so the
# dashboard can never accept a value the engine would reject or silently ignore.
import difflib
import json
import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, cast

from pydantic import ValidationError

from lib.errors import AppError
from strategy.models import MarketHoursMode, TradeConfig

# Starting values: the friend's verified config, mapped 1:1 onto engine v0.10.1 names.
# - `first_as_main` is the engine's legacy alias of `first_as_prime` (engine maps it the same way).
# - `pnl_limit` does not exist in this engine version (removed upstream in 66c8898) and is omitted;
#   the engine defaults for position_roi_limit / combined_roi_limit apply.
STARTING_STRATEGY: dict[str, Any] = {
    "leverage": 10,
    "symbols": ["US100S", "US500S", "XAUS", "XAGS"],
    "symbols_per_trade": 1,
    "market_hours": "strict",
    "trade_size_pct": 0.85,
    "trade_duration": {"min": "3h", "max": "4h"},
    "trade_cooldown": {"min": "10m", "max": "16m"},
    "first_as_prime": False,
}

# UI metadata. Kinds: int, float, bool, enum, symbols, duration, range_float, range_duration.
# label: plain Ukrainian name · simple: shown in the simple view · percent: UI shows value × 100 %.
PARAMS: dict[str, dict[str, Any]] = {
    # --- Основне (simple view) ---
    "symbols": {
        "kind": "symbols",
        "group": "Основне",
        "simple": True,
        "label": "Що торгувати",
        "help": "Список символів Omni. Кожну угоду бот бере випадковий символ із цього списку.",
    },
    "leverage": {
        "kind": "int",
        "group": "Основне",
        "simple": True,
        "label": "Плече",
        "min": 1,
        "max": 49,
        "help": "Плече кожної позиції. Від нього залежить, як далеко ліквідація: на Omni приблизно 1 / (2 × плече), тобто ~5% при 10x.",
    },
    "trade_size_pct": {
        "kind": "float",
        "group": "Основне",
        "simple": True,
        "percent": True,
        "label": "Розмір угоди, % від максимуму",
        "min": 0.01,
        "max": 1.0,
        "step": 0.01,
        "help": "Яку частку максимально можливого розміру (баланс × плече) брати. Або цей параметр, або сума в $.",
    },
    "trade_size_usd": {
        "kind": "range_float",
        "group": "Основне",
        "simple": True,
        "label": "Розмір угоди, $ (загалом)",
        "help": "Сума всієї угоди в $: половина йде на long, половина на short. Або цей параметр, або % від максимуму.",
    },
    "trade_duration": {
        "kind": "range_duration",
        "group": "Основне",
        "simple": True,
        "label": "Скільки тримати позиції",
        "help": "Від і до: кожна угода триває випадковий час у цих межах. Формат: 15m, 3h.",
    },
    "trade_cooldown": {
        "kind": "range_duration",
        "group": "Основне",
        "simple": True,
        "label": "Пауза між угодами",
        "help": "Від і до: скільки чекати після закриття перед наступною угодою.",
    },
    "liquidation_close_pct": {
        "kind": "float",
        "group": "Основне",
        "simple": True,
        "percent": True,
        "label": "Закривати біля ліквідації",
        "min_exclusive": 0,
        "max_exclusive": 1,
        "step": 0.05,
        "nullable": True,
        "help": "Закрити угоду, коли ціна пройшла цей відсоток шляху від входу до ліквідації (90% = за крок до ліквідації). Вимкнено, якщо порожньо.",
    },
    "market_hours": {
        "kind": "enum",
        "group": "Основне",
        "simple": True,
        "label": "Години ринку",
        "options": [m.value for m in MarketHoursMode],
        "option_labels": {
            "auto": "Ринок відкритий на вході",
            "strict": "Ринок відкритий на вході і на виході",
            "off": "Не перевіряти",
        },
        "help": "Для індексів і металів, які мають години торгівлі: коли дозволено відкривати угоду.",
    },
    "max_primes": {
        "kind": "int",
        "group": "Основне",
        "simple": True,
        "label": "Головних accounts до",
        "min": 1,
        "max": 2,
        "help": "1: одна головна позиція проти решти (як завжди). 2: ~75 % угод з 2 головними accounts (нерівний поділ), решта з 1 (лише в групах від 4 accounts).",
    },
    "smart_symbols": {
        "kind": "bool",
        "group": "Основне",
        "simple": True,
        "label": "Розумний вибір тікера",
        "help": "Перед кожною угодою група питає котирування по всіх тікерах на свій розмір і не бере ті, де спред набагато гірший за найкращий. Серед решти вибір випадковий. Вимкнено: тікер завжди випадковий, як раніше.",
    },
    "smart_spread_ratio": {
        "kind": "float",
        "group": "Розумна торгівля",
        "label": "Відкидати тікер, якщо спред гірший у (×)",
        "min": 1.0,
        "max": 10.0,
        "step": 0.1,
        "help": "1.5: тікер пропускається, якщо його спред більш ніж у 1.5 раза гірший за найдешевший у цю мить. Працює лише з увімкненим розумним вибором.",
    },
    "max_groups_per_symbol": {
        "kind": "int",
        "group": "Основне",
        "simple": True,
        "label": "Макс. груп на один тікер",
        "min": 1,
        "max": 50,
        "help": "Скільки груп одночасно можуть тримати один тікер, щоб усі не збирались на найдешевшому. Якщо зайнято, група бере наступний за ціною. Працює лише з увімкненим розумним вибором.",
    },
    "exit_search_min": {
        "kind": "int",
        "group": "Розумна торгівля",
        "label": "Шукати вихід за … хв до кінця угоди",
        "min": 0,
        "max": 60,
        "help": "В останні N хвилин угоди група на кожній перевірці (раз на 15 с) дивиться спред на закриття і закривається, щойно він не гірший за вхідний або звичайний для тікера. Якщо гарного моменту не було, закривається вчасно. 0 = закривати рівно за часом.",
    },
    "exit_extend_min": {
        "kind": "int",
        "group": "Розумна торгівля",
        "label": "Сплеск на закритті: чекати до … хв",
        "min": 0,
        "max": 60,
        "help": "Якщо угоді час закриватись, а спред на закриття — сплеск (гірший за звичайний для тікера у вказану кількість разів), угода триває далі і закривається, щойно сплеск минув, але не довше N хвилин. Ніколи не тримає угоду в закриття ринку. Потрібен пошук виходу. 0 = вимкнено.",
    },
    "exit_extend_ratio": {
        "kind": "float",
        "group": "Розумна торгівля",
        "label": "Сплеск на закритті — гірший за звичайний у (×)",
        "min": 1.0,
        "max": 10.0,
        "step": 0.1,
        "help": "2: угода чекає, поки спред на закриття більш ніж удвічі гірший за звичайний (медіана останніх замірів тікера).",
    },
    "trend_skew_unit": {
        "kind": "enum",
        "group": "Перекіс за трендом",
        "simple": True,
        "label": "Одиниця",
        "options": ["usd", "pct"],
        "option_labels": {"usd": "$ на угоду", "pct": "% від сторони угоди"},
        "help": "$: однакова сума для всіх груп. %: частка від однієї сторони угоди (2.5 = 2.5 %), тож мала група нахиляється менше, велика більше. Діє на обидва поля перекосу. У % максимум 20.",
    },
    "trend_skew_usd": {
        "kind": "float",
        "group": "Перекіс за трендом",
        "simple": True,
        "label": "Загальний (решта тікерів)",
        "min": 0,
        "max": 500,
        "step": 1,
        "help": "Якщо на вході є тренд, нога проти тренду менша на цю суму: група трохи в лонгу при рості й у шорті при падінні. Маржа не росте. Результат перекосу пишеться в лог після кожної угоди («Trend skew result»). 0 = вимкнено, угода рівно захеджована.",
    },
    "trend_skew_by_symbol": {
        "kind": "symbol_amounts",
        "group": "Перекіс за трендом",
        "simple": True,
        "label": "По тікерах",
        "help": "Окрема сума перекосу для вибраних тікерів, наприклад «XAUS=60, US2KS=30». Для решти тікерів діє «Загальний». 0 для тікера = без перекосу. Порожньо = скрізь загальна сума.",
    },
    "trend_fast_min": {
        "kind": "int",
        "group": "Розумна торгівля",
        "label": "Тренд: коротке вікно, хв",
        "min": 5,
        "max": 240,
        "help": "Середня ціна за останні N хвилин порівнюється із середньою за довге вікно. Ціни дашборд збирає щохвилини.",
    },
    "trend_slow_min": {
        "kind": "int",
        "group": "Розумна торгівля",
        "label": "Тренд: довге вікно, хв",
        "min": 15,
        "max": 1440,
        "help": "Має бути довшим за коротке. Поки ціни зібрані менш ніж за 80 % цього вікна, тренду «немає даних» і угода рівна.",
    },
    "trend_min_pct": {
        "kind": "float",
        "group": "Розумна торгівля",
        "label": "Тренд: поріг, %",
        "min": 0,
        "max": 5,
        "step": 0.005,
        "help": "Коротка середня має відрізнятися від довгої щонайменше на стільки відсотків, інакше тренду немає і перекосу не буде. 0.02 % ≈ 9 пунктів на US30S.",
    },
    "trend_filter_24h": {
        "kind": "bool",
        "group": "Перекіс за трендом",
        "simple": True,
        "label": "Фільтр 24 год (перекіс лише за денним трендом)",
        "help": "Так: перекіс ставиться, лише якщо день іде в той самий бік, що й сигнал (середня за довге вікно вище/нижче середньої за 24 год І ціна вище/нижче, ніж 24 год тому). Інакше угода рівна. Бектест на золоті за рік: прибуток перекосу ~2× кращий, найгірший день удвічі менший, угод з перекосом удвічі менше; але це все одно на межі шуму. Потрібна історія цін за добу (після першого запуску чекає ~24 год).",
    },
    "entry_spread_ratio": {
        "kind": "float",
        "group": "Розумна торгівля",
        "label": "Вхід: чекати, якщо спред гірший за звичайний у (×)",
        "min": 0,
        "max": 10,
        "step": 0.1,
        "help": "Звичайний спред = медіана останніх замірів тікера. 1.5: якщо зараз сплеск (спред більш ніж у 1.5 раза гірший), група чекає до 5 хв, поки звузиться. 0 = вимкнено (лише загальний поріг входу).",
    },
    "fit_market_close": {
        "kind": "bool",
        "group": "Розумна торгівля",
        "label": "Підлаштовувати угоди під закриття ринку",
        "help": "Лише для строгих годин ринку. Так: угода, що закінчилась би в нічну перерву 23:00–00:00, тримається до відкриття (+2–10 хв) замість пропуску циклу; перед закриттям на вихідні угода вкорочується, щоб закритись за 5–15 хв до закриття.",
    },
    "min_trade_before_close_min": {
        "kind": "int",
        "group": "Розумна торгівля",
        "label": "Мінімальна угода перед вихідними, хв",
        "min": 5,
        "max": 240,
        "help": "Якщо до закриття на вихідні лишається менше, нова угода не відкривається.",
    },
    "prime_by_balance": {
        "kind": "bool",
        "group": "Розумна торгівля",
        "label": "Головний account — з урахуванням балансу",
        "help": "Головний account бере половину угоди, тож його баланс обмежує розмір. Так: багатші accounts стають головними частіше (вага = баланс²), але не завжди. Ні: випадково.",
    },
    # --- Розширені ---
    "symbols_per_trade": {
        "kind": "int",
        "group": "Технічне",
        "label": "Символів в одній угоді",
        "min": 1,
        "max": 4,
        "help": "Скільки символів торгувати одночасно. Якщо більше 1, у списку має бути рівно стільки символів.",
    },
    "first_as_prime": {
        "kind": "bool",
        "group": "Технічне",
        "label": "Перший account групи завжди головний",
        "help": "Так: перший account у списку групи завжди відкриває головну позицію. Ні: випадково кожну угоду.",
    },
    "trade_heartbeat": {
        "kind": "duration",
        "group": "Технічне",
        "label": "Як часто перевіряти позиції",
        "help": "Інтервал перевірки стопів під час угоди.",
    },
    "position_roi_limit": {
        "kind": "float",
        "group": "Технічне",
        "percent": True,
        "label": "Стоп: рух ціни однієї позиції",
        "min_exclusive": 0,
        "max_exclusive": 1,
        "step": 0.01,
        "help": "Закрити угоду, якщо ціна однієї позиції змінилась на стільки відсотків від входу.",
    },
    "combined_roi_limit": {
        "kind": "float",
        "group": "Технічне",
        "percent": True,
        "label": "Стоп: сумарний результат угоди",
        "min_exclusive": 0,
        "max_exclusive": 1,
        "step": 0.01,
        "help": "Закрити угоду, якщо сумарний результат long і short досяг стількох відсотків від розміру.",
    },
    "max_failures": {
        "kind": "int",
        "group": "Технічне",
        "label": "Зупинитись після N помилок підряд",
        "min": 0,
        "help": "0 — не зупинятись, повторювати з паузою, що зростає (3 хв → 60 хв).",
    },
    "max_entry_spread_pct": {
        "kind": "float",
        "group": "Технічне",
        "label": "Макс. спред на вході, %",
        "min_exclusive": 0,
        "step": 0.01,
        "help": "Не відкривати угоду, поки різниця цін long і short більша за це значення (у відсотках).",
    },
    "entry_gate_wait": {
        "kind": "duration",
        "group": "Технічне",
        "label": "Скільки чекати хорошого спреду",
        "help": "Якщо за цей час спред не став прийнятним, угода пропускається.",
    },
    "entry_gate_poll": {
        "kind": "duration",
        "group": "Технічне",
        "label": "Як часто перевіряти спред",
        "help": "Від 1 до 10 секунд.",
    },
    "use_limit": {
        "kind": "bool",
        "group": "Технічне",
        "label": "Limit-ордер для головної позиції",
        "help": "Так: головна позиція відкривається і закривається limit-ордером (дешевше, але довше). Ні: усе market.",
    },
    "limit_wait": {
        "kind": "duration",
        "group": "Технічне",
        "label": "Скільки чекати limit-ордер",
        "help": "Одне вікно очікування заповнення limit-ордера.",
    },
    "limit_wait_retries": {
        "kind": "int",
        "group": "Технічне",
        "label": "Скільки разів чекати / перевиставляти limit",
        "min": 0,
        "help": "Додаткові вікна очікування, якщо ціна стоїть, або перевиставлення, якщо ціна пішла.",
    },
    "limit_market_fallback": {
        "kind": "bool",
        "group": "Технічне",
        "label": "Добрати market-ордером",
        "help": "Якщо limit так і не заповнився — добрати залишок market-ордером.",
    },
    "group_size": {
        "kind": "int",
        "group": "Технічне",
        "label": "Ділити групу на підгрупи по N",
        "min": 2,
        "max": 5,
        "nullable": True,
        "help": "Для груп більше 5 accounts: торгувати підгрупами по N паралельно. Кількість accounts має ділитися на N.",
    },
    "regroup_interval": {
        "kind": "duration",
        "group": "Технічне",
        "label": "Перегруповувати за балансом кожні",
        "nullable": True,
        "help": "Тільки разом з поділом на підгрупи: періодично змішувати accounts за балансом.",
    },
}

# Fields the engine reads from TOML but cannot set to "none" (omitting them means engine default).
NOT_NULLABLE = {name for name, meta in PARAMS.items() if not meta.get("nullable")}


def defaults() -> dict[str, Any]:
    """Engine defaults, JSON-friendly."""
    out: dict[str, Any] = {}
    for name, field in TradeConfig.model_fields.items():
        if field.is_required():
            continue
        out[name] = _jsonable(field.get_default(call_default_factory=True))
    return out


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if hasattr(value, "value") and isinstance(getattr(value, "value"), str):
        return value.value  # StrEnum
    if hasattr(value, "model_dump"):
        return value.model_dump()
    return value


# MARK: Validation


@dataclass
class Issue:
    field: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"field": self.field, "message": self.message}


def _check_value_shapes(values: dict[str, Any], scope: str) -> list[Issue]:
    issues: list[Issue] = []
    for key, value in values.items():
        if key not in PARAMS:
            issues.append(Issue(f"{scope}.{key}", "параметр не підтримується engine"))
            continue
        if value is None and key in NOT_NULLABLE:
            issues.append(
                Issue(
                    f"{scope}.{key}",
                    "не може бути порожнім; приберіть override, щоб використати default",
                )
            )
        if isinstance(value, float) and not math.isfinite(value):
            issues.append(Issue(f"{scope}.{key}", "має бути скінченним числом"))
        if PARAMS[key]["kind"] == "bool" and value is not None and not isinstance(value, bool):
            issues.append(Issue(f"{scope}.{key}", "має бути true/false"))
    return issues


def merge(global_values: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    merged = {**global_values, **overrides}
    return {k: v for k, v in merged.items() if v is not None}


def validate_trade_config(
    values: dict[str, Any], scope: str
) -> tuple[TradeConfig | None, list[Issue]]:
    issues = _check_value_shapes(values, scope)
    if issues:
        return None, issues
    try:
        return TradeConfig.model_validate(values), []
    except ValidationError as e:
        for err in e.errors():
            loc = ".".join(str(x) for x in err["loc"]) or "config"
            issues.append(Issue(f"{scope}.{loc}", err["msg"]))
        return None, issues


def validate_group(
    global_values: dict[str, Any], overrides: dict[str, Any], account_count: int, scope: str
) -> list[Issue]:
    """Validate one worker group exactly like `apps/omni.py trade` would at startup."""
    from strategy.runner import _check_cfg

    cfg, issues = validate_trade_config(merge(global_values, overrides), scope)
    if cfg is None:
        return issues
    try:
        _check_cfg(cfg, cast(list[Any], [None] * account_count))  # only len() is used
    except AppError as e:
        issues.append(Issue(scope, str(e)))
    return issues


def validate_global(values: dict[str, Any]) -> list[Issue]:
    _, issues = validate_trade_config(values, "strategy")
    if not issues and ("trade_size_usd" in values) == ("trade_size_pct" in values):
        issues.append(Issue("strategy", "потрібен рівно один з trade_size_usd або trade_size_pct"))
    return issues


# MARK: Rendering (TOML the engine loads)


def toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float | Decimal):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("non-finite float")
        return repr(float(value)) if isinstance(value, float) else str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)  # JSON escapes are valid TOML basic strings
    if isinstance(value, list):
        return "[" + ", ".join(toml_value(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{k} = {toml_value(v)}" for k, v in value.items()) + " }"
    raise TypeError(f"unsupported TOML value: {type(value).__name__}")


def render_strategy(values: dict[str, Any]) -> str:
    ordered = [k for k in PARAMS if k in values]
    return "".join(f"{k} = {toml_value(values[k])}\n" for k in ordered)


def diff_text(old: str, new: str, old_label: str, new_label: str) -> str:
    lines = difflib.unified_diff(
        old.splitlines(keepends=True),
        new.splitlines(keepends=True),
        fromfile=old_label,
        tofile=new_label,
    )
    return "".join(lines)


# MARK: Profiles
# A profile is a complete, named strategy (engine TradeConfig values). Each group runs one profile.
# Stored per version as strategy_json = {"profiles": {...}, "default": name}, groups_json = {group: profile}.

DEFAULT_PROFILE = "Робочий"
PROFILE_NAME_MAX = 32


def normalize_config(
    strategy: dict[str, Any], groups: dict[str, Any]
) -> tuple[dict[str, dict[str, Any]], str, dict[str, str]]:
    """Return (profiles, default_profile, group -> profile) for new and legacy version formats.

    Legacy format (before profiles): strategy = global values, groups = {group: overrides}.
    Every group with overrides becomes its own profile named after the group, so the effective
    engine values of every group stay byte-for-byte identical.
    """
    if "profiles" in strategy:
        profiles = {k: dict(v) for k, v in strategy["profiles"].items()}
        default = strategy.get("default") or next(iter(profiles), DEFAULT_PROFILE)
        return profiles, default, {k: str(v) for k, v in groups.items()}

    profiles = {DEFAULT_PROFILE: dict(strategy)}
    mapping: dict[str, str] = {}
    for group, overrides in groups.items():
        if isinstance(overrides, dict) and overrides:
            profiles[group] = merge(strategy, overrides)
            mapping[group] = group
    return profiles, DEFAULT_PROFILE, mapping


def profile_name_issue(name: str) -> str | None:
    if not name or name != name.strip():
        return "назва профілю не може бути порожньою або з пробілами на краях"
    if len(name) > PROFILE_NAME_MAX:
        return f"назва профілю — максимум {PROFILE_NAME_MAX} символи"
    if any(ord(c) < 32 for c in name):
        return "назва профілю містить недопустимі символи"
    return None


def render_labeled(values: dict[str, Any]) -> str:
    """Engine TOML lines with the plain Ukrainian label as a comment (for diffs)."""
    lines = []
    for key in PARAMS:
        if key in values:
            lines.append(f"{key} = {toml_value(values[key])}  # {PARAMS[key]['label']}\n")
    return "".join(lines)


def config_doc(profiles: dict[str, dict[str, Any]], default: str, groups: dict[str, str]) -> str:
    doc = ""
    for name in sorted(profiles):
        mark = " (основний)" if name == default else ""
        doc += f"# Профіль «{name}»{mark}\n" + render_labeled(profiles[name]) + "\n"
    doc += "# Групи → профіль\n"
    for group in sorted(groups):
        doc += f"{group} = «{groups[group]}»\n"
    return doc
