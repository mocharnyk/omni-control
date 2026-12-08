import { useEffect, useMemo, useState } from "react";
import { api, type ParamMeta, type StrategyPreview, type StrategyState, type StrategyValues, type Version } from "../api";
import { Modal, useToast } from "../components/ui";
import { fmtValue, time, usd } from "../format";
import { useResource } from "../live";

type Draft = { profiles: Record<string, StrategyValues>; def: string; groups: Record<string, string> };

// the typed text is kept as is (a trailing comma or space stays while typing); the list is
// parsed from it and only re-synced when the value changes from outside (reset, version load)
function toSymbols(text: string): string[] {
  return text
    .split(/[,;\s]+/)
    .map((s) => s.trim().toUpperCase())
    .filter(Boolean);
}

function SymbolsInput({ id, value, onChange }: { id: string; value: unknown; onChange: (v: unknown) => void }) {
  const list = Array.isArray(value) ? value.map(String) : toSymbols(String(value ?? ""));
  const key = list.join(",");
  const [text, setText] = useState(list.join(", "));
  useEffect(() => {
    if (toSymbols(text).join(",") !== key) setText(list.join(", "));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  return (
    <input
      id={id}
      className="input mono"
      value={text}
      placeholder="US100S, XAUS"
      onChange={(e) => {
        setText(e.target.value);
        onChange(toSymbols(e.target.value));
      }}
      onBlur={() => setText(toSymbols(text).join(", "))}
    />
  );
}

// "XAUS=60, US2KS=30" <-> {XAUS: 60, US2KS: 30}; a pair without a valid number is kept as NaN so
// the server reports it instead of the pair silently disappearing
function toAmounts(text: string): Record<string, number> {
  const out: Record<string, number> = {};
  for (const part of text.split(/[,;]+/)) {
    const [k, v] = part.split(/[=:\s]+/).filter(Boolean);
    if (!k) continue;
    out[k.trim().toUpperCase()] = v === undefined ? NaN : Number(v.replace(",", "."));
  }
  return out;
}

function amountsText(v: unknown): string {
  if (!v || typeof v !== "object") return "";
  return Object.entries(v as Record<string, unknown>)
    .map(([k, x]) => `${k}=${String(x)}`)
    .join(", ");
}

function AmountsInput({ id, value, onChange }: { id: string; value: unknown; onChange: (v: unknown) => void }) {
  const key = amountsText(value);
  const [text, setText] = useState(key);
  useEffect(() => {
    if (amountsText(toAmounts(text)) !== key) setText(key);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  return (
    <input
      id={id}
      className="input mono"
      value={text}
      placeholder="XAUS=60, US2KS=30"
      onChange={(e) => {
        setText(e.target.value);
        onChange(toAmounts(e.target.value));
      }}
      onBlur={() => setText(amountsText(toAmounts(text)))}
    />
  );
}

function clone<T>(v: T): T {
  return JSON.parse(JSON.stringify(v)) as T;
}

function fromState(s: StrategyState): Draft {
  return { profiles: clone(s.version.profiles), def: s.version.default, groups: { ...s.group_profiles } };
}

// "3h", "15m", "90s", "1h30m" → seconds (display estimates only; the engine validates for real)
function parseDuration(v: unknown): number | null {
  if (typeof v === "number") return v;
  if (typeof v !== "string" || !v.trim()) return null;
  const re = /(\d+(?:\.\d+)?)\s*([dhms])/g;
  let total = 0;
  let found = false;
  for (const m of v.matchAll(re)) {
    found = true;
    total += Number(m[1]) * { d: 86400, h: 3600, m: 60, s: 1 }[m[2] as "d" | "h" | "m" | "s"];
  }
  return found ? total : Number.isFinite(Number(v)) ? Number(v) : null;
}

function rangeAvg(v: unknown): number | null {
  if (!v || typeof v !== "object") return null;
  const r = v as { min?: unknown; max?: unknown };
  const a = parseDuration(r.min);
  const b = parseDuration(r.max);
  return a !== null && b !== null ? (a + b) / 2 : null;
}

function hours(sec: number): string {
  return sec >= 3600 ? `${(sec / 3600).toFixed(1).replace(/\.0$/, "")} год` : `${Math.round(sec / 60)} хв`;
}

function toNumber(raw: string, int: boolean, percent = false): number | string {
  const t = raw.trim().replace(",", ".");
  if (!t) return raw;
  const n = int ? Number.parseInt(t, 10) : Number(t);
  if (!Number.isFinite(n) || (int && !/^-?\d+$/.test(t))) return raw;
  return percent ? Math.round(n * 1e6) / 1e8 : n;
}

function shown(v: unknown, meta: ParamMeta): string {
  if (v === undefined || v === null) return "";
  if (meta.percent && typeof v === "number") return String(Math.round(v * 1e6) / 1e4);
  return String(v);
}

function display(v: unknown, meta: ParamMeta): string {
  if (v === undefined || v === null) return "вимкнено";
  if (meta.percent && typeof v === "number") return `${Math.round(v * 1e4) / 100}%`;
  if (meta.kind === "bool") return v ? "так" : "ні";
  if (meta.kind === "enum" && typeof v === "string") return meta.option_labels?.[v] ?? v;
  if (meta.kind === "duration" && typeof v === "number") return `${v}s`;
  return fmtValue(v);
}

// MARK: Inputs

function Field({ name, meta, value, onChange }: { name: string; meta: ParamMeta; value: unknown; onChange: (v: unknown) => void }) {
  const id = `p-${name}`;
  switch (meta.kind) {
    case "bool":
      return (
        <select id={id} className="input" value={String(value)} onChange={(e) => onChange(e.target.value === "true")}>
          <option value="true">так</option>
          <option value="false">ні</option>
        </select>
      );
    case "enum":
      return (
        <select id={id} className="input" value={String(value)} onChange={(e) => onChange(e.target.value)}>
          {meta.options?.map((o) => (
            <option key={o} value={o}>
              {meta.option_labels?.[o] ?? o}
            </option>
          ))}
        </select>
      );
    case "symbols":
      return <SymbolsInput id={id} value={value} onChange={onChange} />;
    case "symbol_amounts":
      return <AmountsInput id={id} value={value} onChange={onChange} />;
    case "int":
    case "float":
      return (
        <div className="row">
          <input
            id={id}
            className="input mono"
            inputMode="decimal"
            value={shown(value, meta)}
            onChange={(e) => onChange(toNumber(e.target.value, meta.kind === "int", meta.percent))}
          />
          {meta.percent && <span className="muted">%</span>}
        </div>
      );
    case "duration":
      return <input id={id} className="input mono" value={String(value ?? "")} placeholder="15s / 5m / 3h" onChange={(e) => onChange(e.target.value.trim())} />;
    case "range_float":
    case "range_duration": {
      const r = (value && typeof value === "object" ? value : { min: "", max: "" }) as { min: unknown; max: unknown };
      const conv = (s: string) => (meta.kind === "range_float" ? toNumber(s, false) : s.trim());
      return (
        <div className="row">
          <span className="muted small">від</span>
          <input className="input mono" aria-label={`${meta.label}: від`} value={String(r.min ?? "")} onChange={(e) => onChange({ min: conv(e.target.value), max: r.max })} />
          <span className="muted small">до</span>
          <input className="input mono" aria-label={`${meta.label}: до`} value={String(r.max ?? "")} onChange={(e) => onChange({ min: r.min, max: conv(e.target.value) })} />
        </div>
      );
    }
  }
}

function Param({
  name,
  meta,
  values,
  defaults,
  issues,
  set,
  unset,
}: {
  name: string;
  meta: ParamMeta;
  values: StrategyValues;
  defaults: StrategyValues;
  issues: string[];
  set: (k: string, v: unknown) => void;
  unset: (k: string) => void;
}) {
  const explicit = name in values;
  const hasDefault = name in defaults;
  return (
    <div className={`param ${issues.length ? "bad" : ""} ${explicit ? "explicit" : ""}`}>
      <div className="param-head">
        <label htmlFor={`p-${name}`}>{meta.label}</label>
        <span className="spacer" />
        {explicit && hasDefault && (
          <button className="link small" onClick={() => unset(name)}>
            як за замовчуванням
          </button>
        )}
        {!explicit && (
          <button className="link small" onClick={() => set(name, clone(defaults[name] ?? (meta.kind.startsWith("range") ? { min: "", max: "" } : "")))}>
            змінити
          </button>
        )}
      </div>
      {explicit ? (
        <Field name={name} meta={meta} value={values[name]} onChange={(v) => set(name, v)} />
      ) : (
        <div className="inherited">{display(defaults[name], meta)} <span className="muted small">(за замовчуванням)</span></div>
      )}
      <Hint text={meta.help} name={name} />
      {issues.map((m) => (
        <div key={m} className="small neg">
          {m}
        </div>
      ))}
    </div>
  );
}

// the explanation of a field is hidden until asked: the page stays short
function Hint({ text, name }: { text: string; name?: string }) {
  const [open, setOpen] = useState(false);
  return open ? (
    <div className="param-help small muted" onClick={() => setOpen(false)}>
      {text} {name && <span className="mono">{name}</span>}
    </div>
  ) : (
    <button className="link small hint-btn" onClick={() => setOpen(true)}>
      що це?
    </button>
  );
}

// MARK: Calculator

function Calculator({ values, defaults, balances }: { values: StrategyValues; defaults: StrategyValues; balances: number[] }) {
  const [manual, setManual] = useState("200");
  const lev = Number(values.leverage ?? defaults.leverage ?? 10) || 10;
  const minBal = balances.length >= 2 ? Math.min(...balances) : Number(manual) || 0;
  let perSide: number | null = null;
  let perSideMax: number | null = null;
  if (typeof values.trade_size_pct === "number") {
    perSide = 0.96 * values.trade_size_pct * lev * minBal; // engine: calc_total_from_pct (prime share 50%)
  } else if (values.trade_size_usd && typeof values.trade_size_usd === "object") {
    const r = values.trade_size_usd as { min?: unknown; max?: unknown };
    const a = Number(r.min);
    const b = Number(r.max);
    if (Number.isFinite(a) && Number.isFinite(b)) {
      perSide = a / 2;
      perSideMax = b / 2;
    }
  }
  const liqDist = 1 / (2 * lev); // observed on Omni: isolated margin, maintenance = 50% of initial
  const guard = typeof values.liquidation_close_pct === "number" ? values.liquidation_close_pct : null;
  const dur = rangeAvg(values.trade_duration);
  const cool = rangeAvg(values.trade_cooldown);
  const cycle = dur !== null && cool !== null ? dur + cool + 60 : null;
  const perDay = cycle ? 86400 / cycle : null;
  const volumeDay = perSide !== null && perDay ? perSide * 2 * 2 * perDay : null; // open+close of long+short

  return (
    <div className="card calc">
      <div className="card-head">
        <h2>Що це означає</h2>
      </div>
      {balances.length >= 2 ? (
        <p className="small muted">Баланси групи: {balances.map((b) => usd(b)).join(", ")} (береться найменший)</p>
      ) : (
        <label className="small muted row">
          Баланс на account, $
          <input className="input small mono" value={manual} onChange={(e) => setManual(e.target.value)} />
        </label>
      )}
      <div className="calc-rows">
        <div>
          <span>На кожну сторону (long і short)</span>
          <b>{perSide === null ? "—" : perSideMax !== null ? `${usd(perSide)} – ${usd(perSideMax)}` : `≈ ${usd(perSide)}`}</b>
        </div>
        <div>
          <span>Застава на позицію</span>
          <b>{perSide === null ? "—" : `≈ ${usd(perSide / lev)}`}</b>
        </div>
        <div>
          <span>Ліквідація при русі ціни на</span>
          <b className="neg">≈ {(liqDist * 100).toFixed(1)}%</b>
        </div>
        <div>
          <span>Автозакриття при русі на</span>
          <b className={guard ? "pos" : "neg"}>{guard ? `≈ ${(liqDist * guard * 100).toFixed(1)}%` : "вимкнено"}</b>
        </div>
        <div>
          <span>Одна угода з паузою</span>
          <b>{cycle ? `≈ ${hours(cycle)}` : "—"}</b>
        </div>
        <div>
          <span>Угод на добу</span>
          <b>{perDay ? `≈ ${perDay.toFixed(1)}` : "—"}</b>
        </div>
        <div>
          <span>Обсяг групи на добу</span>
          <b>{volumeDay === null ? "—" : `≈ ${usd(volumeDay)}`}</b>
        </div>
      </div>
      <p className="small muted">
        Оцінка. Розмір рахується як у engine; ліквідація ≈ 1 / (2 × плече) — так Omni рахує маржу за даними з наших тестових угод. Точну ціну
        ліквідації видно на сторінці Positions.
      </p>
    </div>
  );
}

// MARK: Page

export function Strategy() {
  const { data, reload } = useResource<StrategyState>("/api/strategy", ["strategy", "groups", "accounts"], 60000);
  const { data: versions, reload: reloadVersions } = useResource<Version[]>("/api/strategy/versions", ["strategy"], 60000);
  const toast = useToast();
  const [draft, setDraft] = useState<Draft | null>(null);
  const [baseVersion, setBaseVersion] = useState<number | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [advanced, setAdvanced] = useState(false);
  const [preview, setPreview] = useState<StrategyPreview | null>(null);
  const [applying, setApplying] = useState<{ restart: boolean } | null>(null);
  const [note, setNote] = useState("");
  const [naming, setNaming] = useState<{ mode: "new" | "rename"; value: string } | null>(null);
  const [viewVersion, setViewVersion] = useState<Version | null>(null);
  const [calcGroup, setCalcGroup] = useState<string>("");

  useEffect(() => {
    if (data && draft === null) {
      setDraft(fromState(data));
      setBaseVersion(data.version.id);
    }
  }, [data, draft]);

  const dirty = useMemo(() => {
    if (!data || !draft) return false;
    const cur = fromState(data);
    return JSON.stringify(cur) !== JSON.stringify(draft);
  }, [data, draft]);

  useEffect(() => {
    if (!draft) return;
    const t = setTimeout(() => {
      api.post<StrategyPreview>("/api/strategy/preview", { profiles: draft.profiles, default: draft.def, groups: draft.groups }).then(setPreview, () => {});
    }, 400);
    return () => clearTimeout(t);
  }, [draft]);

  if (!data || !draft) return <div className="muted pad">Завантаження…</div>;

  const names = Object.keys(draft.profiles);
  const current = selected && names.includes(selected) ? selected : draft.def in draft.profiles ? draft.def : (names[0] ?? "");
  const values = draft.profiles[current] ?? {};
  const outdated = data.version.id !== baseVersion;
  const params = Object.entries(data.params);
  const simple = params.filter(([, m]) => m.simple);
  const simpleGroups = [...new Set(simple.map(([, m]) => m.group))];
  const advancedGroups = [...new Set(params.filter(([, m]) => !m.simple).map(([, m]) => m.group))];
  const usedBy = (p: string) => data.group_list.filter((g) => (draft.groups[g.name] ?? draft.def) === p).map((g) => g.name);
  const issuesFor = (key: string) =>
    (preview?.issues ?? []).filter((i) => i.field.startsWith(`profiles.${current}.${key}`)).map((i) => i.message);
  const profileIssues = (preview?.issues ?? []).filter((i) => i.field === `profiles.${current}`).map((i) => i.message);
  const otherIssues = (preview?.issues ?? []).filter((i) => !i.field.startsWith(`profiles.${current}`));
  const restartNeeded = preview?.restart_required ?? [];

  const setValues = (next: StrategyValues) => setDraft({ ...draft, profiles: { ...draft.profiles, [current]: next } });
  const set = (k: string, v: unknown) => setValues({ ...values, [k]: v });
  const unset = (k: string) => {
    const n = { ...values };
    delete n[k];
    setValues(n);
  };

  const sizeMode = "trade_size_usd" in values ? "usd" : "pct";
  const switchSize = (mode: "usd" | "pct") => {
    const n = { ...values };
    delete n.trade_size_pct;
    delete n.trade_size_usd;
    if (mode === "pct") n.trade_size_pct = 0.1;
    else n.trade_size_usd = { min: 40, max: 60 };
    setValues(n);
  };

  const calcCandidates = data.group_list.filter((g) => g.balances.length >= 2);
  const calcSource = calcCandidates.find((g) => g.name === calcGroup) ?? calcCandidates.find((g) => usedBy(current).includes(g.name));
  const calcBalances = (calcSource?.balances ?? []).map(Number).filter((n) => Number.isFinite(n));

  const reset = () => {
    setDraft(fromState(data));
    setBaseVersion(data.version.id);
  };

  const submitName = () => {
    if (!naming) return;
    const name = naming.value.trim();
    if (!name) return;
    if (draft.profiles[name] && name !== current) return toast("err", "Профіль з такою назвою вже є");
    if (naming.mode === "new") {
      setDraft({ ...draft, profiles: { ...draft.profiles, [name]: clone(values) } });
    } else {
      const profiles: Record<string, StrategyValues> = {};
      for (const [k, v] of Object.entries(draft.profiles)) profiles[k === current ? name : k] = v;
      const groups = Object.fromEntries(Object.entries(draft.groups).map(([g, p]) => [g, p === current ? name : p]));
      setDraft({ profiles, def: draft.def === current ? name : draft.def, groups });
    }
    setSelected(name);
    setNaming(null);
  };

  const removeProfile = () => {
    if (usedBy(current).length) return toast("err", `Профіль використовують групи: ${usedBy(current).join(", ")}. Спершу оберіть їм інший.`);
    if (current === draft.def) return toast("err", "Основний профіль не можна видалити. Зробіть основним інший.");
    const profiles = { ...draft.profiles };
    delete profiles[current];
    setDraft({ ...draft, profiles });
    setSelected(draft.def);
  };

  const apply = async (restart: boolean) => {
    try {
      const r = await api.post<{ version: Version; restarting: { name: string }[]; restart_required: { name: string }[]; restart_error: string | null }>("/api/strategy/apply", {
        profiles: draft.profiles,
        default: draft.def,
        groups: draft.groups,
        base_version: baseVersion,
        note: note || null,
        confirm: true,
        restart,
      });
      toast(
        "ok",
        `Збережено v${r.version.id}` +
          (r.restarting.length ? ` · перезапуск після поточної угоди: ${r.restarting.map((g) => g.name).join(", ")}` : "") +
          (r.restart_error ? ` · не перезапущено: ${r.restart_error}` : "") +
          (r.restart_required.length ? ` · потрібен перезапуск: ${r.restart_required.map((g) => g.name).join(", ")}` : ""),
      );
      setApplying(null);
      setNote("");
      setDraft(null);
      reload();
      reloadVersions();
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  return (
    <div className="page">
      <div className="page-head">
        <h1>Стратегія</h1>
        <div className="actions">
          <span className="muted small">
            Версія v{data.version.id} · {time(data.version.created_at)}
          </span>
          <button className="btn" disabled={!dirty} onClick={reset}>
            Скасувати зміни
          </button>
          <button className="btn primary" disabled={!dirty || !preview?.valid || outdated} onClick={() => setApplying({ restart: false })}>
            Зберегти
          </button>
          {restartNeeded.length > 0 && (
            <button className="btn warn" disabled={!dirty || !preview?.valid || outdated} onClick={() => setApplying({ restart: true })}>
              Зберегти і перезапустити після угоди ({restartNeeded.length})
            </button>
          )}
        </div>
      </div>

      {outdated && (
        <div className="alert warn">
          Стратегію змінено в іншій вкладці (v{data.version.id}).{" "}
          <button className="link" onClick={reset}>
            Завантажити актуальну
          </button>
        </div>
      )}
      {preview && !preview.valid && otherIssues.length > 0 && (
        <div className="alert err">
          {otherIssues.map((i) => (
            <div key={i.field + i.message}>
              {i.field.startsWith("profiles.") ? `Профіль «${i.field.split(".")[1]}»: ` : ""}
              {i.message}
            </div>
          ))}
        </div>
      )}
      {preview?.valid && dirty && (
        <div className="alert ok">
          Зміни коректні.{" "}
          {restartNeeded.length
            ? `Щоб застосувати до запущених груп (${restartNeeded.map((g) => g.name).join(", ")}), потрібен перезапуск.`
            : "Запущені групи не зачеплені, перезапуск не потрібен."}
        </div>
      )}

      <div className="card">
        <div className="card-head">
          <h2>Профілі</h2>
          <span className="small muted">Профіль — готовий набір налаштувань. Кожна група торгує за одним профілем.</span>
        </div>
        <div className="tabs">
          {names.map((n) => (
            <button key={n} className={`tab ${n === current ? "active" : ""}`} onClick={() => setSelected(n)}>
              {n}
              {n === draft.def && <span className="badge ok">основний</span>}
              {usedBy(n).length > 0 && <span className="muted small"> · {usedBy(n).length} гр.</span>}
            </button>
          ))}
          <button className="tab" onClick={() => setNaming({ mode: "new", value: "" })}>
            + Новий
          </button>
        </div>
        <div className="row profile-actions">
          <span className="small muted">
            «{current}»: {usedBy(current).length ? `групи ${usedBy(current).join(", ")}` : "не використовується"}
          </span>
          <span className="spacer" />
          <button className="btn xs" onClick={() => setNaming({ mode: "rename", value: current })}>
            Перейменувати
          </button>
          {current !== draft.def && (
            <button className="btn xs" onClick={() => setDraft({ ...draft, def: current })}>
              Зробити основним
            </button>
          )}
          <button className="btn xs ghost-danger" onClick={removeProfile}>
            Видалити
          </button>
        </div>
        {naming && (
          <div className="row">
            <input
              className="input"
              autoFocus
              placeholder={naming.mode === "new" ? `Назва нового профілю (копія «${current}»)` : "Нова назва"}
              value={naming.value}
              onChange={(e) => setNaming({ ...naming, value: e.target.value })}
              onKeyDown={(e) => e.key === "Enter" && submitName()}
            />
            <button className="btn primary small" onClick={submitName}>
              {naming.mode === "new" ? "Створити" : "Перейменувати"}
            </button>
            <button className="btn small" onClick={() => setNaming(null)}>
              Скасувати
            </button>
          </div>
        )}
        {profileIssues.map((m) => (
          <div key={m} className="alert err">
            {m}
          </div>
        ))}
      </div>

      <div className="strategy-layout">
        <div className="card">
          {simpleGroups.map((grp, gi) => (
            <div key={grp}>
              {gi === 0 ? (
                <div className="card-head">
                  <h2>{grp}</h2>
                </div>
              ) : (
                <h4 className="adv-title">{grp}</h4>
              )}
          <div className="params">
            {simple.filter(([, m]) => m.group === grp).map(([name, meta]) => {
              if (name === "trade_size_usd") return null;
              if (name === "trade_size_pct") {
                const key = sizeMode === "pct" ? "trade_size_pct" : "trade_size_usd";
                const m = data.params[key]!;
                return (
                  <div key="size" className={`param explicit ${issuesFor(key).length ? "bad" : ""}`}>
                    <div className="param-head">
                      <label>Розмір угоди</label>
                      <span className="spacer" />
                      <div className="seg">
                        <button className={sizeMode === "pct" ? "on" : ""} onClick={() => sizeMode !== "pct" && switchSize("pct")}>
                          % від максимуму
                        </button>
                        <button className={sizeMode === "usd" ? "on" : ""} onClick={() => sizeMode !== "usd" && switchSize("usd")}>
                          сума в $
                        </button>
                      </div>
                    </div>
                    <Field name={key} meta={m} value={values[key]} onChange={(v) => set(key, v)} />
                    <Hint text={m.help} />
                    {issuesFor(key).map((x) => (
                      <div key={x} className="small neg">
                        {x}
                      </div>
                    ))}
                  </div>
                );
              }
              if (name === "liquidation_close_pct") {
                const on = typeof values[name] === "number";
                return (
                  <div key={name} className={`param explicit ${issuesFor(name).length ? "bad" : ""}`}>
                    <div className="param-head">
                      <label htmlFor={`p-${name}`}>{meta.label}</label>
                      <span className="spacer" />
                      <label className="check small">
                        <input type="checkbox" checked={on} onChange={(e) => (e.target.checked ? set(name, 0.9) : unset(name))} /> увімкнено
                      </label>
                    </div>
                    {on ? <Field name={name} meta={meta} value={values[name]} onChange={(v) => set(name, v)} /> : <div className="inherited neg">вимкнено</div>}
                    <Hint text={meta.help} />
                    {issuesFor(name).map((x) => (
                      <div key={x} className="small neg">
                        {x}
                      </div>
                    ))}
                  </div>
                );
              }
              return <Param key={name} name={name} meta={meta} values={values} defaults={data.defaults} issues={issuesFor(name)} set={set} unset={unset} />;
            })}
          </div>
            </div>
          ))}

          <button className="btn small advanced-toggle" onClick={() => setAdvanced((a) => !a)}>
            {advanced ? "▾ Сховати розширені налаштування" : "▸ Розширені налаштування"}
          </button>
          {advanced &&
            advancedGroups.map((grp) => (
              <div key={grp}>
                <h4 className="adv-title">{grp}</h4>
                <div className="params">
                  {params
                    .filter(([, m]) => !m.simple && m.group === grp)
                    .map(([name, meta]) => (
                      <Param key={name} name={name} meta={meta} values={values} defaults={data.defaults} issues={issuesFor(name)} set={set} unset={unset} />
                    ))}
                </div>
              </div>
            ))}
        </div>

        <div>
          {calcCandidates.length > 1 && (
            <select className="input small" value={calcSource?.name ?? ""} onChange={(e) => setCalcGroup(e.target.value)} aria-label="Група для розрахунку">
              {calcCandidates.map((g) => (
                <option key={g.name} value={g.name}>
                  баланси групи {g.name}
                </option>
              ))}
            </select>
          )}
          <Calculator values={values} defaults={data.defaults} balances={calcBalances} />
        </div>
      </div>

      <div className="card">
        <div className="card-head">
          <h2>Групи і профілі</h2>
        </div>
        {data.group_list.length === 0 ? (
          <div className="muted small">Груп ще немає. Створіть їх на сторінці Accounts.</div>
        ) : (
          <table className="tbl compact">
            <thead>
              <tr>
                <th>Група</th>
                <th>Accounts</th>
                <th>Стан</th>
                <th>Профіль</th>
              </tr>
            </thead>
            <tbody>
              {data.group_list.map((g) => (
                <tr key={g.id}>
                  <td>
                    <b>{g.name}</b>
                  </td>
                  <td className="small">{g.accounts.join(", ") || "—"}</td>
                  <td className="small">
                    {g.status}
                    {restartNeeded.some((r) => r.id === g.id) && <span className="badge warn">потрібен перезапуск</span>}
                  </td>
                  <td>
                    <select
                      className="input small"
                      aria-label={`Профіль групи ${g.name}`}
                      value={draft.groups[g.name] ?? draft.def}
                      onChange={(e) => setDraft({ ...draft, groups: { ...draft.groups, [g.name]: e.target.value } })}
                    >
                      {names.map((n) => (
                        <option key={n} value={n}>
                          {n}
                        </option>
                      ))}
                    </select>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <p className="small muted">Нові групи автоматично отримують основний профіль.</p>
      </div>

      <div className="card">
        <div className="card-head">
          <h2>Історія змін</h2>
          <button
            className="btn small"
            onClick={() => {
              setDraft({ ...draft, profiles: { ...draft.profiles, [current]: clone(data.starting) } });
              toast("info", `У «${current}» завантажено стартові значення. Перевірте і збережіть.`);
            }}
          >
            Стартові значення в «{current}»
          </button>
        </div>
        <table className="tbl compact">
          <thead>
            <tr>
              <th>Версія</th>
              <th>Час</th>
              <th>Хто</th>
              <th>Нотатка</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {(versions ?? []).map((v) => (
              <tr key={v.id}>
                <td>
                  v{v.id} {v.id === data.version.id && <span className="badge ok">поточна</span>}
                </td>
                <td className="small">{time(v.created_at)}</td>
                <td className="small">{v.author}</td>
                <td className="small">{v.note}</td>
                <td className="r nowrap">
                  <button className="btn xs" onClick={() => setViewVersion(v)}>
                    Переглянути
                  </button>
                  {v.id !== data.version.id && (
                    <button
                      className="btn xs"
                      onClick={() => {
                        const groups = Object.fromEntries(
                          data.group_list.map((g) => [g.name, v.groups[g.name] && v.profiles[v.groups[g.name]!] ? v.groups[g.name]! : v.default]),
                        );
                        setDraft({ profiles: clone(v.profiles), def: v.default, groups });
                        setNote(`повернення до v${v.id}`);
                        toast("info", `v${v.id} завантажено. Перевірте зміни і натисніть «Зберегти».`);
                      }}
                    >
                      Повернути
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {applying && preview && (
        <Modal
          title={applying.restart ? "Зберегти і перезапустити після угоди" : "Зберегти зміни"}
          wide
          onClose={() => setApplying(null)}
          footer={
            <>
              <button className="btn" onClick={() => setApplying(null)}>
                Скасувати
              </button>
              <button className={`btn ${applying.restart ? "warn" : "primary"}`} onClick={() => apply(applying.restart)}>
                {applying.restart ? `Зберегти і перезапустити після угоди (${restartNeeded.length})` : "Зберегти"}
              </button>
            </>
          }
        >
          <p>
            Буде створено нову версію, а v{data.version.id} залишиться в історії.
            {restartNeeded.length > 0 &&
              (applying.restart
                ? ` Групи ${restartNeeded.map((g) => g.name).join(", ")} доторгують поточну угоду до кінця (позиції не закриваються достроково) і одразу стартують з новими налаштуваннями. Група в паузі між угодами перезапускається одразу.`
                : ` Запущені групи (${restartNeeded.map((g) => g.name).join(", ")}) працюватимуть зі старими налаштуваннями до перезапуску.`)}
          </p>
          <pre className="diff">
            {preview.diff.split("\n").map((l, i) => (
              <div key={i} className={l.startsWith("+") && !l.startsWith("+++") ? "add" : l.startsWith("-") && !l.startsWith("---") ? "del" : ""}>
                {l}
              </div>
            ))}
          </pre>
          <input className="input" placeholder="Нотатка (необов'язково)" value={note} onChange={(e) => setNote(e.target.value)} />
        </Modal>
      )}
      {viewVersion && (
        <Modal title={`Версія v${viewVersion.id}`} onClose={() => setViewVersion(null)} wide>
          {Object.entries(viewVersion.profiles).map(([n, vals]) => (
            <div key={n} className="card inset">
              <b>
                {n}
                {n === viewVersion.default && " (основний)"}
              </b>
              <div className="kv">
                {Object.entries(vals).map(([k, v]) => (
                  <div key={k}>
                    <span>{data.params[k]?.label ?? k}</span>
                    <b>{data.params[k] ? display(v, data.params[k]!) : fmtValue(v)}</b>
                  </div>
                ))}
              </div>
            </div>
          ))}
          <div className="small muted">
            Групи: {Object.entries(viewVersion.groups).map(([g, p]) => `${g} → ${p}`).join(", ") || "усі на основному профілі"}
          </div>
        </Modal>
      )}
    </div>
  );
}
