import { type ReactNode, useMemo, useState } from "react";
import { api } from "../api";
import { Empty, Kpi, useToast } from "../components/ui";
import { WeekCardButton } from "../components/weekcard";
import { ago, num, pnlClass, usd } from "../format";
import { useResource } from "../live";

type Row = {
  period: string;
  account: string;
  segment?: "main" | "test";
  trades: number;
  volume: string;
  pnl: string;
  burn: string;
  move_fees?: string;
  cost: string | null;
  points: string | null;
};
type Report = {
  period: "day" | "week";
  updated_at: number | null;
  refreshing: boolean;
  errors: { account: string; error: string }[];
  accounts: { name: string; group: string | null }[];
  rows: Row[];
  weekly_points: {
    period: string;
    account: string;
    segment?: "main" | "test";
    points: string;
    cost: string;
  }[];
  current_week: string;
  skew?: SkewRow[];
  points_forecast?: ForecastRow[];
};

// expected points of a (week, account): the week's spread paid x points per $ of spread of the
// 4 awarded weeks before it (lo / hi: the lowest / highest of them); awarded weeks keep what was
// expected before Omni awarded them, so the two can be compared
type ForecastRow = {
  period: string;
  account: string;
  segment?: "main" | "test";
  expected: string;
  lo: string;
  hi: string;
};
type Forecast = { expected: number; lo: number; hi: number };

function forecastSum(rows: ForecastRow[]): Forecast | null {
  if (!rows.length) return null;
  const f = rows.reduce(
    (a, r) => ({
      expected: a.expected + Number(r.expected),
      lo: a.lo + Number(r.lo),
      hi: a.hi + Number(r.hi),
    }),
    { expected: 0, lo: 0, hi: 0 },
  );
  return f.expected > 0 ? f : null;
}

function fmtFc(v: number): string {
  return v.toFixed(1);
}

// actual points against the forecast: «+4 %» / «−9 %»
function deviation(actual: number, expected: number): string {
  const d = (actual / expected - 1) * 100;
  return `${d >= 0 ? "+" : "−"}${Math.abs(d).toFixed(0)} %`;
}

function ForecastCell({
  f,
  actual,
}: {
  f: Forecast | null;
  actual: number | null;
}) {
  if (!f) return <td className="r mono muted">—</td>;
  return (
    <td className="r mono" title={`діапазон ${fmtFc(f.lo)}–${fmtFc(f.hi)}`}>
      {actual ? fmtFc(f.expected) : `≈${fmtFc(f.expected)}`}
      {actual ? (
        <span className={`small ${actual >= f.expected ? "pos" : "neg"}`}>
          {" "}
          {deviation(actual, f.expected)}
        </span>
      ) : null}
    </td>
  );
}

// trend skew P/L per period and group (already inside «Витрати»; shown apart)
type SkewRow = {
  period: string;
  group: string;
  trades: number;
  wins: number;
  pnl: string;
};
type SkewTotals = { trades: number; wins: number; pnl: number };

function skewSum(rows: SkewRow[]): SkewTotals {
  return rows.reduce(
    (a, r) => ({
      trades: a.trades + r.trades,
      wins: a.wins + r.wins,
      pnl: a.pnl + Number(r.pnl),
    }),
    {
      trades: 0,
      wins: 0,
      pnl: 0,
    },
  );
}

function signed(v: number): string {
  return `${v >= 0 ? "+" : "−"}${usd(Math.abs(v))}`;
}

function SkewKpi({ s }: { s: SkewTotals }) {
  return (
    <Kpi
      label="Заощаджено перекосом"
      value={s.trades ? signed(s.pnl) : "—"}
      tone={s.trades ? pnlClass(s.pnl) : ""}
      sub={
        s.trades
          ? `${s.trades} угод · ${Math.round((s.wins / s.trades) * 100)} % у плюс · уже у витратах`
          : "перекосу не було"
      }
    />
  );
}

// burn: closed positions (Omni realized_pnl + funding transfers): steady, open positions do not move it;
// balance: change of equity, includes the uPnL of open legs (sampled at different moments, so it jumps)
// spent: every dollar that left: closed positions + deposit / withdrawal fees (move fees)
type Totals = {
  trades: number;
  volume: number;
  burn: number;
  balance: number;
  moveFees: number;
  spent: number;
  points: number | null;
};

function sum(rows: Row[]): Totals {
  let points: number | null = null;
  const t = rows.reduce(
    (acc, r) => {
      if (r.points !== null) points = (points ?? 0) + Number(r.points);
      return {
        trades: acc.trades + r.trades,
        volume: acc.volume + Number(r.volume),
        burn: acc.burn + Number(r.burn),
        balance: acc.balance + Number(r.cost ?? r.burn),
        moveFees: acc.moveFees + Number(r.move_fees ?? 0),
      };
    },
    { trades: 0, volume: 0, burn: 0, balance: 0, moveFees: 0 },
  );
  return { ...t, spent: t.burn + t.moveFees, points };
}

function per10k(t: Totals): number | null {
  return t.volume > 0 ? (t.burn / t.volume) * 10000 : null;
}

function perPoint(t: Totals): number | null {
  return t.points && t.points > 0 ? t.spent / t.points : null;
}

// «угоди $x · рух коштів $y» under a total that includes move fees
function spentSub(t: Totals): string | undefined {
  return t.moveFees
    ? `угоди ${cost(t.burn)} · рух коштів ${cost(t.moveFees)}`
    : undefined;
}

// burn > 0 is a cost (shown red), burn < 0 is a net gain (shown green)
function cost(v: number | null): string {
  return v === null ? "—" : v < 0 ? `+${usd(-v)}` : usd(v);
}

function costClass(v: number | null): string {
  return v === null ? "" : pnlClass(-v);
}

function fmtPoints(v: number): string {
  return v.toLocaleString("en-US", { maximumFractionDigits: 4 });
}

function big(v: number): string {
  return v >= 1e6
    ? `$${(v / 1e6).toFixed(2)}M`
    : v >= 1e4
      ? `$${(v / 1e3).toFixed(1)}k`
      : usd(v);
}

type View = "day" | "week" | "all" | "tests" | "prefarm";
const VIEWS: { key: View; label: string }[] = [
  { key: "day", label: "По днях" },
  { key: "week", label: "По тижнях" },
  { key: "all", label: "За весь час" },
  { key: "tests", label: "Тести" },
  { key: "prefarm", label: "Пре-фарм" },
];

type Side = {
  volume: string;
  fills: number;
  burn: string;
  move_fees: string;
  accounts: number;
  balance: string;
  points?: string;
};
type TestsReport = {
  updated_at: number | null;
  tests: {
    group: string;
    status: string | null;
    since: number;
    hours: number;
    test: Side;
    main: Side;
    days: { day: string; hours: number; test: DaySide; main: DaySide }[];
    session: { since: number; hours: number; test: Side; main: Side } | null;
  }[];
};
type DaySide = {
  volume: string;
  fills: number;
  burn: string;
  move_fees: string;
};

type PrefarmReport = {
  updated_at: number | null;
  rows: {
    account: string;
    first_trade: number | null;
    added: number;
    fills: number;
    volume: string;
    realized_pnl: string;
    funding: string;
    fees: string;
    cost: string;
    points: string;
    weeks: { period: string; points: string }[];
  }[];
  actual: { cost: number; note: string; at: number } | null;
};

const fmtDate = (ts: number | null) =>
  ts === null
    ? "—"
    : new Date(ts * 1000).toLocaleDateString("uk-UA", {
        day: "2-digit",
        month: "2-digit",
        year: "2-digit",
      });

// What the accounts did before they were added to the dashboard (2026-12-04). Kept apart from
// the farm's figures: every other tab counts an account only from the moment it was added.
function PrefarmView() {
  const { data, reload } = useResource<PrefarmReport>(
    "/api/stats/prefarm",
    ["stats"],
    60000,
  );
  const toast = useToast();
  const [editing, setEditing] = useState(false);
  const [costIn, setCostIn] = useState("");
  const [noteIn, setNoteIn] = useState("");
  const saveActual = async (clear = false) => {
    const v = Number(costIn.replace(",", "."));
    if (!clear && (!costIn.trim() || !Number.isFinite(v)))
      return toast("err", "Вкажіть суму витрат числом");
    try {
      await api.put("/api/stats/prefarm/actual", {
        cost: clear ? null : v,
        note: noteIn,
      });
      setEditing(false);
      reload();
    } catch (e) {
      toast("err", String(e));
    }
  };
  if (!data || !data.updated_at)
    return (
      <div className="muted">
        Статистика завантажується з Omni (кілька хвилин після перезапуску)…
      </div>
    );
  const rows = data.rows;
  const T = rows.reduce(
    (a, r) => ({
      volume: a.volume + Number(r.volume),
      fills: a.fills + r.fills,
      pnl: a.pnl + Number(r.realized_pnl),
      funding: a.funding + Number(r.funding),
      fees: a.fees + Number(r.fees),
      cost: a.cost + Number(r.cost),
      points: a.points + Number(r.points),
    }),
    { volume: 0, fills: 0, pnl: 0, funding: 0, fees: 0, cost: 0, points: 0 },
  );
  const ppp = (c: number, p: number) => (p > 0 ? c / p : null);
  const actual = data.actual;
  const spent = actual ? actual.cost : T.cost;
  if (!rows.length)
    return (
      <div className="card">
        <Empty>Жоден account не торгував до додавання в дашборд.</Empty>
      </div>
    );
  const weeks = new Map<string, number>();
  for (const r of rows)
    for (const w of r.weeks)
      weeks.set(w.period, (weeks.get(w.period) ?? 0) + Number(w.points));
  return (
    <>
      <div className="kpis">
        <Kpi label="Обсяг" value={big(T.volume)} sub={`${T.fills} угод`} />
        <Kpi
          label={actual ? "Витрати (фактичні)" : "Витрати (лише Omni)"}
          value={cost(spent)}
          tone={costClass(spent)}
          sub={
            actual
              ? actual.note || "вписано вручну, з усіма біржами"
              : `PnL ${usd(T.pnl)} · funding ${usd(T.funding)} · комісії ${usd(T.fees)}`
          }
        />
        <Kpi
          label="Points"
          value={fmtPoints(T.points)}
          sub={`${weeks.size} тижнів`}
        />
        <Kpi
          label="Ціна 1 point"
          value={
            ppp(spent, T.points) === null ? "—" : cost(ppp(spent, T.points))
          }
          tone={costClass(ppp(spent, T.points))}
          sub={actual ? "з фактичних витрат" : undefined}
        />
      </div>
      <div className="card">
        {editing ? (
          <div className="row" style={{ gap: 8, flexWrap: "wrap" }}>
            <input
              className="input small"
              style={{ width: 120 }}
              placeholder="Сума, $"
              value={costIn}
              onChange={(e) => setCostIn(e.target.value)}
            />
            <input
              className="input small"
              style={{ flex: 1, minWidth: 220 }}
              placeholder="Примітка (напр. хедж Omni + Pacifica)"
              value={noteIn}
              onChange={(e) => setNoteIn(e.target.value)}
            />
            <button className="btn small primary" onClick={() => saveActual()}>
              Зберегти
            </button>
            {actual && (
              <button className="btn small" onClick={() => saveActual(true)}>
                Прибрати
              </button>
            )}
            <button className="btn small" onClick={() => setEditing(false)}>
              Скасувати
            </button>
          </div>
        ) : (
          <div className="row between" style={{ gap: 8, flexWrap: "wrap" }}>
            <span className="small muted">
              {actual
                ? `Фактичні витрати пре-фарму: ${usd(actual.cost)}. Omni бачить лише свою ногу (${cost(T.cost)}).`
                : "Omni бачить лише свою ногу. Якщо хедж був і на іншій біржі, впишіть фактичні витрати."}
            </span>
            <button
              className="btn small"
              onClick={() => {
                setCostIn(actual ? String(actual.cost) : "");
                setNoteIn(actual?.note ?? "");
                setEditing(true);
              }}
            >
              {actual ? "Змінити" : "Вписати фактичні витрати"}
            </button>
          </div>
        )}
      </div>
      <div className="card flush">
        <table className="tbl">
          <thead>
            <tr>
              <th>Account</th>
              <th>Перша угода</th>
              <th>Додано</th>
              <th className="r">Угод</th>
              <th className="r">Обсяг</th>
              <th
                className="r"
                title="Realized PnL + funding + комісії Omni (депозит / виведення)"
              >
                Витрати
              </th>
              <th className="r">Points</th>
              <th className="r">Ціна 1 point</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => {
              const c = Number(r.cost);
              const p = Number(r.points);
              return (
                <tr key={r.account}>
                  <td>{r.account}</td>
                  <td className="small muted">{fmtDate(r.first_trade)}</td>
                  <td className="small muted">{fmtDate(r.added)}</td>
                  <td className="r">{r.fills}</td>
                  <td className="r mono">{big(Number(r.volume))}</td>
                  <td
                    className={`r mono ${costClass(c)}`}
                    title={`PnL ${usd(Number(r.realized_pnl))} · funding ${usd(Number(r.funding))} · комісії ${usd(Number(r.fees))}`}
                  >
                    {cost(c)}
                  </td>
                  <td className="r mono">{p > 0 ? fmtPoints(p) : "—"}</td>
                  <td className={`r mono ${costClass(ppp(c, p))}`}>
                    {ppp(c, p) === null ? "—" : cost(ppp(c, p))}
                  </td>
                </tr>
              );
            })}
            <tr className="selected">
              <td>Разом</td>
              <td></td>
              <td></td>
              <td className="r">{T.fills}</td>
              <td className="r mono">{big(T.volume)}</td>
              <td className={`r mono ${costClass(T.cost)}`}>{cost(T.cost)}</td>
              <td className="r mono">{fmtPoints(T.points)}</td>
              <td className={`r mono ${costClass(ppp(T.cost, T.points))}`}>
                {ppp(T.cost, T.points) === null
                  ? "—"
                  : cost(ppp(T.cost, T.points))}
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <details className="fold">
        <summary>
          Points по тижнях <span className="muted">({weeks.size})</span>
        </summary>
        <table className="tbl compact">
          <thead>
            <tr>
              <th>Тиждень</th>
              <th className="r">Points</th>
            </tr>
          </thead>
          <tbody>
            {[...weeks.entries()]
              .sort((a, b) => b[0].localeCompare(a[0]))
              .map(([w, p]) => (
                <tr key={w}>
                  <td>{w}</td>
                  <td className="r mono">{p.toFixed(4)}</td>
                </tr>
              ))}
          </tbody>
        </table>
      </details>
      <p className="muted small">
        Усе, що accounts зробили до додавання в дашборд: угоди, realized PnL,
        funding і комісії Omni до моменту додавання, і тижні points, які випали
        з основної статистики (там account рахується лише з моменту додавання).
        Червоне = витрата, зелене = заробіток. Ці цифри не входять у інші
        вкладки.
      </p>
    </>
  );
}

function fmtSince(ts: number, hours: number): string {
  const d = new Date(ts * 1000).toLocaleString("uk-UA", {
    day: "2-digit",
    month: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
  const dur =
    hours >= 48 ? `${(hours / 24).toFixed(1)} дн` : `${hours.toFixed(1)} год`;
  return `з ${d} · ${dur}`;
}

// One table per strategy test: the whole test, the current run and each day. Volume per account
// per day so tests of different sizes and lengths compare; cost per $10k is the main figure.
function TestsView() {
  const { data } = useResource<TestsReport>(
    "/api/stats/tests",
    ["stats", "groups"],
    60000,
  );
  if (!data || !data.updated_at)
    return (
      <div className="muted">
        Статистика завантажується з Omni (кілька хвилин після перезапуску)…
      </div>
    );
  if (!data.tests.length)
    return (
      <div className="card">
        <Empty>
          Тестових груп немає. Перенесіть групу в «Тестування нових стратегій»
          на сторінці Accounts.
        </Empty>
      </div>
    );
  return (
    <>
      {data.tests.map((t) => {
        const n = Math.max(t.test.accounts, 1);
        const pts = Number(t.test.points ?? 0);
        const row = (
          label: ReactNode,
          s: DaySide,
          hours: number,
          strong = false,
        ) => {
          const vol = Number(s.volume);
          const burn = Number(s.burn);
          const p10k = vol > 0 ? (burn / vol) * 10000 : null;
          return (
            <tr key={String(label)} className={strong ? "selected" : ""}>
              <td className="nowrap">{label}</td>
              <td className="r mono">
                {big(vol / n / Math.max(hours / 24, 1 / 24))}
              </td>
              <td className="r mono">{big(vol)}</td>
              <td className={`r mono ${costClass(burn)}`}>{cost(burn)}</td>
              <td className={`r mono ${costClass(p10k)}`}>{cost(p10k)}</td>
            </tr>
          );
        };
        const days = t.days.filter((d) => Number(d.test.volume) > 0);
        return (
          <div className="card flush" key={t.group}>
            <div className="period-title" style={{ padding: "12px 14px 0" }}>
              <span>{t.group}</span>
              <span className="muted small">
                {t.test.accounts} ак · {usd(Number(t.test.balance) / n)} на ак
                {pts > 0 ? ` · ${fmtPoints(pts)} points` : ""}
                {t.status === "running" ? "" : ` · ${t.status ?? "stopped"}`}
              </span>
            </div>
            <table className="tbl">
              <thead>
                <tr>
                  <th></th>
                  <th className="r" title="Обсяг на 1 account за добу">
                    Обсяг / ак / добу
                  </th>
                  <th className="r">Обсяг</th>
                  <th className="r">Витрати</th>
                  <th className="r">на $10k</th>
                </tr>
              </thead>
              <tbody>
                {row(
                  <>
                    Весь тест{" "}
                    <span className="muted small">
                      {fmtSince(t.since, t.hours)}
                    </span>
                  </>,
                  t.test,
                  t.hours,
                  true,
                )}
                {t.session &&
                  row(
                    <>
                      Поточна сесія{" "}
                      <span className="muted small">
                        {fmtSince(t.session.since, t.session.hours)}
                      </span>
                    </>,
                    t.session.test,
                    t.session.hours,
                  )}
                {days.map((d) =>
                  row(
                    <>
                      {d.day}
                      {d.hours < 23.5 && (
                        <span className="muted small">
                          {" "}
                          · {d.hours.toFixed(1)} год
                        </span>
                      )}
                    </>,
                    d.test,
                    d.hours,
                  ),
                )}
              </tbody>
            </table>
          </div>
        );
      })}
      <p className="muted small">
        Тест рахується з моменту переносу групи в тестування або останнього
        «Скинути статистику тесту». Сесія — з останнього START групи. Дні —
        торгові, з 23:30 до 23:30 (від паузи до паузи), дні без угод не
        показано.
      </p>
    </>
  );
}

export function Stats() {
  const [view, setView] = useState<View>("day");
  const period = view === "day" ? "day" : "week"; // "all" is built from the weekly rows
  const [group, setGroup] = useState("");
  const [picked, setPicked] = useState<string | null>(null);
  const res = useResource<Report>(
    `/api/stats?period=${period}`,
    ["stats"],
    60000,
  );
  const { reload } = res;
  // until the report for the chosen period arrives show nothing, not the other period's rows
  const data = res.data && res.data.period === period ? res.data : null;
  const toast = useToast();

  const groups = useMemo(
    () =>
      [
        ...new Set(
          (data?.accounts ?? [])
            .map((a) => a.group)
            .filter((g): g is string => !!g),
        ),
      ].sort(),
    [data],
  );
  const groupOf = useMemo(
    () => new Map((data?.accounts ?? []).map((a) => [a.name, a.group])),
    [data],
  );
  // a test group against the main ones: the «Тести» view; here one group or all of them
  const inScope = (r: { account: string }) =>
    !group || groupOf.get(r.account) === group;
  const rows = (data?.rows ?? []).filter(inScope);
  const periods = [...new Set(rows.map((r) => r.period))].sort().reverse();
  const current =
    picked && periods.includes(picked) ? picked : (periods[0] ?? null);
  const weekly = (data?.weekly_points ?? []).filter(inScope);
  const pointsAll = weekly.reduce((acc, p) => acc + Number(p.points), 0);
  // cost of the weeks that already have points: the price moves only when Omni awards points
  const pointsCost = weekly.reduce((acc, p) => acc + Number(p.cost), 0);
  const pricePerPoint = pointsAll > 0 ? pointsCost / pointsAll : null;
  const pointsWeek = weekly
    .filter((p) => p.period === data?.current_week)
    .reduce((acc, p) => acc + Number(p.points), 0);
  const all = { ...sum(rows), points: pointsAll };
  // «За весь час» also counts what was done before the dashboard (the «Пре-фарм» tab): its
  // points and its real cost (entered by hand when the hedge used another venue). Whole farm only.
  const pre = useResource<PrefarmReport>(
    "/api/stats/prefarm",
    ["stats"],
    60000,
  ).data;
  const preRows = !group && pre ? pre.rows : [];
  const prePoints = preRows.reduce((a, r) => a + Number(r.points), 0);
  const preVolume = preRows.reduce((a, r) => a + Number(r.volume), 0);
  const preTrades = preRows.reduce((a, r) => a + r.fills, 0);
  const preCost =
    !group && pre?.actual
      ? pre.actual.cost
      : preRows.reduce((a, r) => a + Number(r.cost), 0);
  const withPre = preRows.length > 0;
  const priceAll =
    pointsAll + prePoints > 0
      ? (pointsCost + preCost) / (pointsAll + prePoints)
      : null;
  const skew = (data?.skew ?? []).filter((s) => !group || s.group === group);
  const skewOf = (p: string) => skewSum(skew.filter((s) => s.period === p));
  const forecast = (data?.points_forecast ?? []).filter(inScope);
  const forecastOf = (p: string | null | undefined) =>
    p ? forecastSum(forecast.filter((f) => f.period === p)) : null;
  const fNow = forecastOf(current); // the picked week (week view)
  const fWeek = forecastOf(data?.current_week); // this week (day view)
  const now = sum(rows.filter((r) => r.period === current));
  const byAccount = [
    ...new Set(rows.filter((r) => r.period === current).map((r) => r.account)),
  ]
    .sort()
    .map((a) => ({
      account: a,
      t: sum(rows.filter((r) => r.period === current && r.account === a)),
    }));

  const refresh = async () => {
    try {
      const r = await api.post<{ started: boolean }>("/api/stats/refresh");
      toast(
        r.started ? "info" : "err",
        r.started
          ? "Оновлення запущено. Перше завантаження історії може тривати кілька хвилин."
          : "Оновлення вже йде або було менше хвилини тому",
      );
      reload();
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  const isWeek = period === "week";
  const periodTable = (
    <div className="card flush">
      {!periods.length ? (
        <Empty>Немає угод</Empty>
      ) : (
        <table className="tbl">
          <thead>
            <tr>
              <th>{isWeek ? "Тиждень" : "День"}</th>
              <th className="r">Угод</th>
              <th className="r">Обсяг</th>
              <th className="r">Витрати</th>
              <th className="r">на $10k</th>
              <th
                className="r"
                title="Результат перекосу за трендом (уже входить у витрати)"
              >
                Перекіс
              </th>
              <th
                className="r"
                title="Комісії Omni за виведення й депозити (ребаланс): уже входять у «Витрати» і ціну поінта"
              >
                Рух коштів
              </th>
              {isWeek && (
                <th
                  className="r"
                  title="Скільки points очікували за спредом, сплаченим цього тижня (ціна поінта 4 попередніх тижнів); поруч — наскільки нарахування відрізнилось"
                >
                  Прогноз
                </th>
              )}
              {isWeek && <th className="r">Points</th>}
              {isWeek && <th className="r">$ / point</th>}
            </tr>
          </thead>
          <tbody>
            {periods.map((p) => {
              const t = sum(rows.filter((r) => r.period === p));
              const selectable = view !== "all";
              return (
                <tr
                  key={p}
                  className={
                    selectable
                      ? `clickable ${p === current ? "selected" : ""}`
                      : ""
                  }
                  onClick={selectable ? () => setPicked(p) : undefined}
                >
                  <td className="nowrap">{p}</td>
                  <td className="r">{t.trades}</td>
                  <td className="r mono">{big(t.volume)}</td>
                  <td className={`r mono ${costClass(t.spent)}`}>
                    {cost(t.spent)}
                  </td>
                  <td className={`r mono ${costClass(per10k(t))}`}>
                    {cost(per10k(t))}
                  </td>
                  <td
                    className={`r mono ${skewOf(p).trades ? pnlClass(skewOf(p).pnl) : "muted"}`}
                  >
                    {skewOf(p).trades ? signed(skewOf(p).pnl) : "—"}
                  </td>
                  <td className="r mono muted">
                    {t.moveFees ? cost(t.moveFees) : "—"}
                  </td>
                  {isWeek && (
                    <ForecastCell f={forecastOf(p)} actual={t.points} />
                  )}
                  {isWeek && (
                    <td className="r mono">
                      {t.points === null ? "—" : t.points.toFixed(4)}
                    </td>
                  )}
                  {isWeek && (
                    <td
                      className={`r mono ${t.points ? costClass(perPoint(t)) : "muted"}`}
                    >
                      {t.points ? cost(perPoint(t)) : "—"}
                    </td>
                  )}
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </div>
  );

  return (
    <div className="page">
      <div className="page-head">
        <h1>Статистика</h1>
        <div className="actions">
          {view !== "tests" && (
            <>
              <select
                className="input small"
                value={group}
                onChange={(e) => setGroup(e.target.value)}
                aria-label="Група"
              >
                <option value="">Усі групи</option>
                {groups.map((g) => (
                  <option key={g}>{g}</option>
                ))}
              </select>
            </>
          )}
          <span className="muted small">
            {data?.refreshing
              ? "оновлюється…"
              : `оновлено ${ago(data?.updated_at)}`}
          </span>
          <button
            className="btn small"
            disabled={data?.refreshing}
            onClick={refresh}
          >
            Оновити
          </button>
        </div>
      </div>

      <div className="tabs">
        {VIEWS.map((v) => (
          <button
            key={v.key}
            className={`tab ${view === v.key ? "on" : ""}`}
            onClick={() => (setView(v.key), setPicked(null))}
          >
            {v.label}
          </button>
        ))}
      </div>

      {data?.errors.length ? (
        <div className="alert warn">
          Не вдалося оновити:{" "}
          {data.errors.map((e) => `${e.account} (${e.error})`).join("; ")}
        </div>
      ) : null}

      {view === "tests" ? (
        <TestsView />
      ) : view === "prefarm" ? (
        <PrefarmView />
      ) : !data ? (
        <div className="muted">Завантаження…</div>
      ) : !data.updated_at && !data.rows.length ? (
        <div className="card">
          <Empty>
            Історія ще не завантажена. Вона підтягується автоматично через
            хвилину після старту і далі щогодини, або натисніть «Оновити».
          </Empty>
        </div>
      ) : view === "all" ? (
        <>
          <div className="kpis">
            <Kpi
              label="Обсяг"
              value={big(all.volume + preVolume)}
              sub={
                withPre
                  ? `${all.trades + preTrades} угод · пре-фарм ${big(preVolume)}`
                  : `${all.trades} угод`
              }
            />
            <Kpi
              label="Витрати"
              value={cost(all.spent + preCost)}
              tone={costClass(all.spent + preCost)}
              sub={
                withPre
                  ? `фарм ${cost(all.spent)} · пре-фарм ${cost(preCost)}`
                  : spentSub(all)
              }
            />
            <Kpi
              label="На $10k обсягу"
              value={cost(per10k(all))}
              tone={costClass(per10k(all))}
              sub="лише угоди"
            />
            <Kpi
              label="Points"
              value={fmtPoints(all.points + prePoints)}
              sub={
                withPre
                  ? `фарм ${fmtPoints(all.points)} · пре-фарм ${fmtPoints(prePoints)}`
                  : all.points
                    ? undefined
                    : "Omni ще не нарахував"
              }
            />
            <Kpi
              label="Ціна 1 point"
              value={priceAll === null ? "—" : cost(priceAll)}
              tone={costClass(priceAll)}
              sub={
                withPre && pricePerPoint !== null
                  ? `лише фарм ${cost(pricePerPoint)}`
                  : undefined
              }
            />
            <SkewKpi s={skewSum(skew)} />
          </div>
          {periodTable}
        </>
      ) : (
        <>
          <div className="period-title">
            <span>{current ?? "—"}</span>
            <span className="muted small">
              натисніть рядок у таблиці, щоб вибрати інший{" "}
              {view === "day" ? "день" : "тиждень"}
            </span>
            {isWeek && (
              <span style={{ marginLeft: "auto" }}>
                <WeekCardButton
                  data={
                    current && now.points && perPoint(now) !== null
                      ? {
                          period: current,
                          volume: now.volume,
                          points: now.points,
                          perPoint: perPoint(now)!,
                        }
                      : null
                  }
                  disabledReason="Omni ще не нарахував поінти за цей тиждень"
                />
              </span>
            )}
          </div>
          <div className="kpis">
            <Kpi
              label="Обсяг"
              value={big(now.volume)}
              sub={`${now.trades} угод`}
            />
            <Kpi
              label="Витрати"
              value={cost(now.spent)}
              tone={costClass(now.spent)}
              sub={spentSub(now)}
            />
            <Kpi
              label="На $10k обсягу"
              value={cost(per10k(now))}
              tone={costClass(per10k(now))}
              sub="лише угоди"
            />
            {isWeek ? (
              <>
                <Kpi
                  label="Points"
                  value={
                    now.points
                      ? fmtPoints(now.points)
                      : fNow
                        ? "—" // not awarded yet: only the forecast range below, no ≈ number that reads as a fact
                        : fmtPoints(0)
                  }
                  sub={
                    now.points
                      ? fNow
                        ? `прогноз ${fmtFc(fNow.expected)} · факт ${deviation(now.points, fNow.expected)}`
                        : undefined
                      : fNow
                        ? `прогноз · ${fmtFc(fNow.lo)}–${fmtFc(fNow.hi)}`
                        : "Omni ще не нарахував"
                  }
                />
                <Kpi
                  label="Ціна 1 point"
                  value={
                    now.points
                      ? cost(perPoint(now))
                      : fNow
                        ? `≈${cost(now.spent / fNow.expected)}`
                        : "—"
                  }
                  tone={
                    now.points
                      ? costClass(perPoint(now))
                      : fNow
                        ? costClass(now.spent / fNow.expected)
                        : ""
                  }
                  sub={
                    fNow
                      ? now.points
                        ? `прогноз ≈${cost(now.spent / fNow.expected)}`
                        : "прогноз за витратами тижня"
                      : undefined
                  }
                />
              </>
            ) : (
              <Kpi
                label="Points цього тижня"
                value={
                  pointsWeek
                    ? fmtPoints(pointsWeek)
                    : fWeek
                      ? `≈${fmtFc(fWeek.expected)}`
                      : fmtPoints(0)
                }
                sub={
                  pointsWeek
                    ? data.current_week
                    : fWeek
                      ? `прогноз ${fmtFc(fWeek.lo)}–${fmtFc(fWeek.hi)} · Omni нарахує в пт`
                      : "нараховуються щотижня"
                }
              />
            )}
            <SkewKpi s={current ? skewOf(current) : skewSum([])} />
          </div>
          {periodTable}

          <details className="fold">
            <summary>
              По accounts · {current ?? "—"}{" "}
              <span className="muted">({byAccount.length})</span>
            </summary>
            {!byAccount.length ? (
              <Empty>Немає даних</Empty>
            ) : (
              <table className="tbl compact">
                <thead>
                  <tr>
                    <th>Account</th>
                    <th>Група</th>
                    <th className="r">Угод</th>
                    <th className="r">Обсяг</th>
                    <th className="r">Витрати</th>
                    <th className="r">на $10k</th>
                    {isWeek && <th className="r">Points</th>}
                  </tr>
                </thead>
                <tbody>
                  {byAccount.map(({ account: a, t }) => (
                    <tr key={a}>
                      <td>{a}</td>
                      <td className="small muted">{groupOf.get(a) ?? "—"}</td>
                      <td className="r">{t.trades}</td>
                      <td className="r mono">{big(t.volume)}</td>
                      <td className={`r mono ${costClass(t.spent)}`}>
                        {cost(t.spent)}
                      </td>
                      <td className={`r mono ${costClass(per10k(t))}`}>
                        {cost(per10k(t))}
                      </td>
                      {isWeek && (
                        <td className="r mono">
                          {t.points === null ? "—" : t.points.toFixed(4)}
                        </td>
                      )}
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            <p className="muted small fold-note">
              У межах однієї угоди одна сторона хеджу заробляє, інша втрачає,
              тож окремий account може бути в плюсі чи в мінусі. Реальні витрати
              видно по групі або по всій фермі.
            </p>
          </details>
        </>
      )}

      {data && view !== "tests" && view !== "prefarm" && (
        <details className="hint">
          <summary>Як рахується</summary>
          <p>
            Обсяг — сума підтверджених угод Omni (відкриття і закриття обох
            сторін). Витрати — усе, що пішло: закриті позиції (realized PnL і
            funding, які Omni нараховує при закритті) плюс «Рух коштів» —
            комісії Omni за виведення й депозити ($0.10 за кожен; комісії бірж
            сюди не потрапляють). Червоне = витрата, зелене = чистий плюс.
            Відкриті позиції потрапляють у витрати, коли закриються. «На $10k» —
            лише угоди. Points Omni нараховує щотижня (у пт за тиждень чт–ср).
            Прогноз points: Omni дає поінти за спред, сплачений в угодах (ціна
            угоди проти mark), а не за обсяг, тож прогноз = спред тижня ×
            скільки поінтів давав $1 спреду за 4 попередні нараховані тижні
            (крипта приносить ~0.7 від індексів і металів). Для минулих тижнів
            показано, що очікували до нарахування. Дані оновлюються щогодини.
          </p>
        </details>
      )}
      {num(all.volume) === 0 && data?.updated_at ? (
        <p className="muted small">Угод за цим фільтром ще не було.</p>
      ) : null}
    </div>
  );
}
