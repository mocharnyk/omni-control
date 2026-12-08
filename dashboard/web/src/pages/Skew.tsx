import { useMemo, useState } from "react";
import { Empty, Kpi } from "../components/ui";
import { ago, duration, pnlClass, price, time, usd } from "../format";
import { useResource } from "../live";

type OpenLean = {
  group: string;
  symbol: string;
  lean: "long" | "short";
  usd: number;
  qty: number;
  trend: number;
  opened_at: number;
  entry_price: number | null;
  price: number | null;
  move: number | null;
  pnl: number | null;
  long: number;
  short: number;
};

type Closed = {
  ts: number;
  day: string;
  group: string;
  symbol: string;
  lean: "long" | "short";
  qty: number;
  usd: number | null;
  opened_at: number | null;
  trend: number;
  move: number;
  pnl: number;
  best: number | null;
  best_min: number | null;
  worst: number | null;
  worst_min: number | null;
};

type Report = { now: number; open: OpenLean[]; trades: Closed[] };

const PERIODS = [
  [1, "Сьогодні"],
  [7, "7 днів"],
  [30, "30 днів"],
  [400, "Усе"],
] as const;

const PAGE = 100;

function pct(v: number | null | undefined, digits = 3): string {
  if (v === null || v === undefined) return "—";
  return `${v > 0 ? "+" : v < 0 ? "−" : ""}${Math.abs(v).toFixed(digits)}%`;
}

function Lean({ side }: { side: "long" | "short" }) {
  return <span className={side === "long" ? "pos" : "neg"}>{side.toUpperCase()}</span>;
}

type Sum = { key: string; trades: number; wins: number; pnl: number; won: number; lost: number; worst: number };

function summarize(rows: Closed[], keyOf: (t: Closed) => string): Sum[] {
  const m = new Map<string, Sum>();
  for (const t of rows) {
    const k = keyOf(t);
    const s = m.get(k) ?? { key: k, trades: 0, wins: 0, pnl: 0, won: 0, lost: 0, worst: 0 };
    s.trades += 1;
    s.pnl += t.pnl;
    if (t.pnl > 0) {
      s.wins += 1;
      s.won += t.pnl;
    } else s.lost += t.pnl;
    s.worst = Math.min(s.worst, t.pnl);
    m.set(k, s);
  }
  return [...m.values()];
}

function SumTable({ title, rows, first }: { title: string; rows: Sum[]; first: string }) {
  return (
    <div className="card flush">
      <div className="card-head">
        <h2>{title}</h2>
      </div>
      <div className="table-wrap">
        <table className="tbl compact">
          <thead>
            <tr>
              <th>{first}</th>
              <th className="r">Угод</th>
              <th className="r">У плюс</th>
              <th className="r hide-sm">Заробили</th>
              <th className="r hide-sm">Втратили</th>
              <th className="r hide-sm">Найгірша</th>
              <th className="r">P/L</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((s) => (
              <tr key={s.key}>
                <td>
                  <b>{s.key}</b>
                </td>
                <td className="r mono">{s.trades}</td>
                <td className="r mono">
                  {s.wins} <span className="muted small">({Math.round((s.wins / s.trades) * 100)}%)</span>
                </td>
                <td className="r mono pos hide-sm">{usd(s.won, true)}</td>
                <td className="r mono neg hide-sm">{usd(s.lost, true)}</td>
                <td className={`r mono hide-sm ${pnlClass(s.worst)}`}>{usd(s.worst, true)}</td>
                <td className={`r mono ${pnlClass(s.pnl)}`}>
                  <b>{usd(s.pnl, true)}</b>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export function Skew() {
  const [days, setDays] = useState<number>(1);
  const { data } = useResource<Report>(`/api/skew?days=${days}`, ["workers"], 30000);
  const [fSymbol, setFSymbol] = useState("");
  const [fGroup, setFGroup] = useState("");
  const [onlyLoss, setOnlyLoss] = useState(false);
  const [shown, setShown] = useState(PAGE);

  const open = data?.open ?? [];
  const all = data?.trades ?? [];
  const trades = useMemo(
    () => all.filter((t) => (!fSymbol || t.symbol === fSymbol) && (!fGroup || t.group === fGroup) && (!onlyLoss || t.pnl < 0)),
    [all, fSymbol, fGroup, onlyLoss],
  );
  const symbols = [...new Set(all.map((t) => t.symbol))].sort();
  const groups = [...new Set(all.map((t) => t.group))].sort();

  const openPnl = open.reduce((s, o) => s + (o.pnl ?? 0), 0);
  const openLong = open.filter((o) => o.lean === "long").reduce((s, o) => s + o.usd, 0);
  const openShort = open.filter((o) => o.lean === "short").reduce((s, o) => s + o.usd, 0);

  const filtered = trades;
  const total = summarize(filtered, () => "all")[0];
  const bySymbol = summarize(filtered, (t) => t.symbol).sort((a, b) => a.pnl - b.pnl);
  const byDay = summarize(filtered, (t) => t.day).sort((a, b) => (a.key < b.key ? 1 : -1));
  const byGroup = summarize(filtered, (t) => t.group).sort((a, b) => a.pnl - b.pnl);

  return (
    <div className="page">
      <div className="page-head">
        <h1>Перекіс</h1>
        <div className="actions">
          <div className="seg">
            {PERIODS.map(([d, label]) => (
              <button
                key={d}
                className={days === d ? "on" : ""}
                onClick={() => {
                  setDays(d);
                  setShown(PAGE);
                }}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
      </div>

      {!data ? (
        <div className="muted">Завантаження…</div>
      ) : (
        <>
          <div className="card flush">
            <div className="card-head">
              <h2>Зараз відкрито</h2>
              <span className="small">
                <span className="pos">long {usd(openLong)}</span> · <span className="neg">short {usd(openShort)}</span> · P/L зараз{" "}
                <b className={`mono ${pnlClass(openPnl)}`}>{usd(openPnl, true)}</b>
              </span>
            </div>
            {!open.length ? (
              <Empty>Зараз жодна група не має перекосу</Empty>
            ) : (
              <div className="table-wrap">
                <table className="tbl compact">
                  <thead>
                    <tr>
                      <th>Група</th>
                      <th>Symbol</th>
                      <th>Перекіс</th>
                      <th className="r">Сума</th>
                      <th className="r hide-sm">Тренд на вході</th>
                      <th className="r hide-sm">Вхід</th>
                      <th className="r hide-sm">Зараз</th>
                      <th className="r">Рух</th>
                      <th className="r">P/L зараз</th>
                      <th className="hide-sm">Відкрито</th>
                    </tr>
                  </thead>
                  <tbody>
                    {open.map((o) => (
                      <tr key={o.group}>
                        <td>
                          <b>{o.group}</b>
                        </td>
                        <td>{o.symbol}</td>
                        <td>
                          <Lean side={o.lean} />
                        </td>
                        <td className="r mono">{usd(o.usd)}</td>
                        <td className="r mono hide-sm">{pct(o.trend)}</td>
                        <td className="r mono hide-sm">{price(o.entry_price)}</td>
                        <td className="r mono hide-sm">{price(o.price)}</td>
                        <td className={`r mono ${pnlClass(o.move === null ? null : o.lean === "long" ? o.move : -o.move)}`}>{pct(o.move)}</td>
                        <td className={`r mono ${pnlClass(o.pnl)}`}>{o.pnl === null ? "—" : usd(o.pnl, true)}</td>
                        <td className="small muted hide-sm">{ago(o.opened_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div className="actions" style={{ margin: "16px 0 8px" }}>
            <select className="input small" value={fSymbol} onChange={(e) => setFSymbol(e.target.value)} aria-label="Symbol">
              <option value="">Усі symbols</option>
              {symbols.map((s) => (
                <option key={s}>{s}</option>
              ))}
            </select>
            <select className="input small" value={fGroup} onChange={(e) => setFGroup(e.target.value)} aria-label="Група">
              <option value="">Усі групи</option>
              {groups.map((g) => (
                <option key={g}>{g}</option>
              ))}
            </select>
            <label className="small">
              <input type="checkbox" checked={onlyLoss} onChange={(e) => setOnlyLoss(e.target.checked)} /> лише мінусові
            </label>
          </div>

          {!total ? (
            <div className="card">
              <Empty>За цей період закритих угод з перекосом немає</Empty>
            </div>
          ) : (
            <>
              <div className="kpis">
                <Kpi label="P/L перекосу" value={usd(total.pnl, true)} tone={pnlClass(total.pnl)} sub={`${total.trades} угод`} />
                <Kpi label="У плюс" value={`${Math.round((total.wins / total.trades) * 100)}%`} sub={`${total.wins} з ${total.trades}`} />
                <Kpi label="Заробили" value={usd(total.won, true)} tone="pos" sub={total.wins ? `в середньому ${usd(total.won / total.wins, true)}` : undefined} />
                <Kpi
                  label="Втратили"
                  value={usd(total.lost, true)}
                  tone="neg"
                  sub={total.trades - total.wins ? `в середньому ${usd(total.lost / (total.trades - total.wins), true)}` : undefined}
                />
              </div>

              <div className="grid2">
                <SumTable title="По symbols" rows={bySymbol} first="Symbol" />
                <SumTable title="По групах" rows={byGroup} first="Група" />
              </div>
              {days > 1 && <SumTable title="По днях" rows={byDay} first="День" />}

              <div className="card flush">
                <div className="card-head">
                  <h2>Історія угод</h2>
                  <span className="muted small">найновіші зверху · {filtered.length} угод</span>
                </div>
                <div className="table-wrap">
                  <table className="tbl compact">
                    <thead>
                      <tr>
                        <th>Закрито</th>
                        <th>Група</th>
                        <th>Symbol</th>
                        <th>Перекіс</th>
                        <th className="r hide-sm">Сума</th>
                        <th className="r hide-sm">Тренд</th>
                        <th className="r hide-sm">Тривала</th>
                        <th className="r">Рух</th>
                        <th className="r hide-sm" title="Найкращий / найгірший момент угоди для перекосу (зміна ціни в його бік) і на якій хвилині">
                          Найкраще / найгірше
                        </th>
                        <th className="r">P/L</th>
                      </tr>
                    </thead>
                    <tbody>
                      {filtered.slice(0, shown).map((t, i) => (
                        <tr key={`${t.ts}-${t.group}-${i}`}>
                          <td className="small">{time(t.ts)}</td>
                          <td>
                            <b>{t.group}</b>
                          </td>
                          <td>{t.symbol}</td>
                          <td>
                            <Lean side={t.lean} />
                          </td>
                          <td className="r mono hide-sm">{t.usd === null ? "—" : usd(t.usd)}</td>
                          <td className="r mono hide-sm">{pct(t.trend)}</td>
                          <td className="r small muted hide-sm">{t.opened_at ? duration(t.ts - t.opened_at) : "—"}</td>
                          <td className={`r mono ${pnlClass(t.lean === "long" ? t.move : -t.move)}`}>{pct(t.move)}</td>
                          <td className="r small mono hide-sm">
                            {t.best === null ? (
                              "—"
                            ) : (
                              <>
                                <span className={pnlClass(t.best)}>{pct(t.best)}</span>
                                <span className="muted"> @{t.best_min}хв</span> /{" "}
                                <span className={pnlClass(t.worst)}>{pct(t.worst)}</span>
                                <span className="muted"> @{t.worst_min}хв</span>
                              </>
                            )}
                          </td>
                          <td className={`r mono ${pnlClass(t.pnl)}`}>
                            <b>{usd(t.pnl, true)}</b>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
                {filtered.length > shown && (
                  <div style={{ padding: 12, textAlign: "center" }}>
                    <button className="btn small" onClick={() => setShown((n) => n + PAGE)}>
                      Показати ще ({filtered.length - shown})
                    </button>
                  </div>
                )}
              </div>
            </>
          )}
        </>
      )}
      <p className="muted small">
        Перекіс — це нога проти тренду, менша на «Суму»: група трохи в лонгу при рості й у шорті при падінні. Його P/L = кількість перекосу × зміна
        ціни за угоду; він уже входить у витрати статистики (вони рахуються від балансу), тут показаний окремо. «P/L зараз» для відкритих угод
        орієнтовний: за ціною, яку дашборд записує щохвилини; фінальний результат із логу групи може трохи відрізнятись. «Рух» зелений, якщо
        ціна пішла в бік перекосу. «Найкраще / найгірше» — максимальний і мінімальний рух у бік перекосу протягом угоди та хвилина, коли він був.
        День торгівлі — з 23:30 до 23:30 за Берліном.
      </p>
    </div>
  );
}
