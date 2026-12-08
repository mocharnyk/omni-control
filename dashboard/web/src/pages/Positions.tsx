import { useMemo, useState } from "react";
import type { Account, Position } from "../api";
import { useControls } from "../components/controls";
import { Empty, WorkerBadge } from "../components/ui";
import { ago, pnlClass, price, qty, usd } from "../format";
import { useResource } from "../live";

type Row = Position & { account: string; account_id: number; group: string | null; timestamp: number | null };

const NO_GROUP = "Без групи";

function notionalOf(r: Row): number {
  return Number(r.size) * Number(r.mark_price ?? r.entry_price);
}

function PositionsTable({ rows, running, showGroup }: { rows: Row[]; running: (r: Row) => boolean; showGroup: boolean }) {
  const controls = useControls();
  return (
    <div className="table-wrap">
      <table className="tbl">
        <thead>
          <tr>
            <th>Account</th>
            <th>Symbol</th>
            <th>Side</th>
            <th className="r">Size</th>
            <th className="r hide-sm">Entry Price</th>
            <th className="r">Mark Price</th>
            <th className="r hide-sm">Notional</th>
            <th className="r hide-sm">Leverage</th>
            <th className="r">Liq. Price</th>
            <th className="r">PnL</th>
            <th className="hide-sm">Updated</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={`${r.account_id}-${r.symbol}-${i}`}>
              <td>
                <b>{r.account}</b> {showGroup && <span className="small muted">{r.group}</span>}
                {!running(r) && <span className="badge err">orphaned</span>}
              </td>
              <td>{r.symbol}</td>
              <td className={r.side === "long" ? "pos" : "neg"}>{r.side.toUpperCase()}</td>
              <td className="r mono">{qty(r.size)}</td>
              <td className="r mono hide-sm">{price(r.entry_price)}</td>
              <td className="r mono">{price(r.mark_price)}</td>
              <td className="r mono hide-sm">{usd(notionalOf(r))}</td>
              <td className="r hide-sm">{r.leverage ? `${r.leverage}x` : "—"}</td>
              <td className="r muted">{r.liquidation_price ? price(r.liquidation_price) : "n/a"}</td>
              <td className={`r mono ${pnlClass(r.pnl)}`}>{usd(r.pnl, true)}</td>
              <td className="small muted hide-sm">{ago(r.timestamp)}</td>
              <td>
                <button className="btn xs danger" onClick={() => controls.close({ accountIds: [r.account_id], label: r.account })}>
                  CLOSE
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function GroupCard({ name, rows, accounts, running }: { name: string; rows: Row[]; accounts: Account[]; running: (r: Row) => boolean }) {
  const controls = useControls();
  const members = accounts.filter((a) => (a.group_name ?? NO_GROUP) === name);
  const status = members[0]?.worker_status ?? null;
  const groupId = members[0]?.group_id ?? null;
  const symbols = [...new Set(rows.map((r) => r.symbol))];
  const long = rows.filter((r) => r.side === "long").reduce((s, r) => s + notionalOf(r), 0);
  const short = rows.filter((r) => r.side === "short").reduce((s, r) => s + notionalOf(r), 0);
  const pnl = rows.reduce((s, r) => s + (r.pnl ? Number(r.pnl) : 0), 0);
  const imbalance = long + short > 0 ? Math.abs(long - short) / Math.max(long, short) : 0;
  const ids = [...new Set(rows.map((r) => r.account_id))];

  return (
    <div className="card flush">
      <div className="group-head">
        <div className="row">
          <h3>{name}</h3>
          {groupId && <WorkerBadge status={status} />}
          <span className="muted small">{symbols.join(", ")}</span>
          <span className="muted small">
            {rows.length} поз. · {members.length} accounts
          </span>
        </div>
        <div className="row">
          <span className="small">
            <span className="pos">long {usd(long)}</span> · <span className="neg">short {usd(short)}</span> ·{" "}
            <span className={imbalance > 0.02 ? "neg" : "muted"} title="Різниця long і short — група має бути майже нейтральною">
              Δ {(imbalance * 100).toFixed(1)}%
            </span>
          </span>
          <b className={`mono ${pnlClass(pnl)}`}>{usd(pnl, true)}</b>
          <button className="btn xs danger" onClick={() => controls.close({ accountIds: ids, label: `група ${name}` })}>
            CLOSE групу
          </button>
        </div>
      </div>
      <PositionsTable rows={rows} running={running} showGroup={false} />
    </div>
  );
}

export function Positions() {
  const { data } = useResource<Row[]>("/api/positions", ["accounts"], 20000);
  const { data: accounts } = useResource<Account[]>("/api/accounts", ["accounts", "workers"]);
  const [view, setView] = useState<"groups" | "list">("groups");
  const [fAccount, setFAccount] = useState("");
  const [fSymbol, setFSymbol] = useState("");
  const [fSide, setFSide] = useState("");
  const [fStatus, setFStatus] = useState("");

  const workerByAccount = useMemo(() => new Map((accounts ?? []).map((a) => [a.id, a.worker_status])), [accounts]);
  const running = (r: Row) => workerByAccount.get(r.account_id) === "running";
  const rows = (data ?? []).filter(
    (r) =>
      (!fAccount || r.account === fAccount) &&
      (!fSymbol || r.symbol === fSymbol) &&
      (!fSide || r.side === fSide) &&
      (!fStatus || (fStatus === "managed" ? running(r) : !running(r))),
  );
  const accountsList = [...new Set((data ?? []).map((r) => r.account))].sort();
  const symbols = [...new Set((data ?? []).map((r) => r.symbol))].sort();
  const totalPnl = rows.reduce((s, r) => s + (r.pnl ? Number(r.pnl) : 0), 0);
  const notional = rows.reduce((s, r) => s + notionalOf(r), 0);
  const groups = [...new Set(rows.map((r) => r.group ?? NO_GROUP))].sort((a, b) => (a === NO_GROUP ? 1 : b === NO_GROUP ? -1 : a.localeCompare(b)));

  return (
    <div className="page">
      <div className="page-head">
        <h1>Positions</h1>
        <div className="actions">
          <div className="seg">
            <button className={view === "groups" ? "on" : ""} onClick={() => setView("groups")}>
              По групах
            </button>
            <button className={view === "list" ? "on" : ""} onClick={() => setView("list")}>
              Списком
            </button>
          </div>
          <select className="input small" value={fAccount} onChange={(e) => setFAccount(e.target.value)} aria-label="Account">
            <option value="">Усі accounts</option>
            {accountsList.map((a) => (
              <option key={a}>{a}</option>
            ))}
          </select>
          <select className="input small" value={fSymbol} onChange={(e) => setFSymbol(e.target.value)} aria-label="Symbol">
            <option value="">Усі symbols</option>
            {symbols.map((s) => (
              <option key={s}>{s}</option>
            ))}
          </select>
          <select className="input small" value={fSide} onChange={(e) => setFSide(e.target.value)} aria-label="Side">
            <option value="">Long + Short</option>
            <option value="long">Long</option>
            <option value="short">Short</option>
          </select>
          <select className="input small" value={fStatus} onChange={(e) => setFStatus(e.target.value)} aria-label="Status">
            <option value="">Будь-який статус</option>
            <option value="managed">Worker running</option>
            <option value="orphaned">Без worker (orphaned)</option>
          </select>
        </div>
      </div>

      {!rows.length ? (
        <div className="card">
          <Empty>Відкритих позицій немає</Empty>
        </div>
      ) : (
        <>
          <div className="kv positions-total">
            <div>
              <span>Позицій</span>
              <b>{rows.length}</b>
            </div>
            <div>
              <span>Notional</span>
              <b>{usd(notional)}</b>
            </div>
            <div>
              <span>PnL</span>
              <b className={pnlClass(totalPnl)}>{usd(totalPnl, true)}</b>
            </div>
          </div>
          {view === "groups" ? (
            groups.map((g) => (
              <GroupCard key={g} name={g} rows={rows.filter((r) => (r.group ?? NO_GROUP) === g)} accounts={accounts ?? []} running={running} />
            ))
          ) : (
            <div className="card flush">
              <PositionsTable rows={rows} running={running} showGroup />
            </div>
          )}
        </>
      )}
      <p className="muted small">
        PnL рахується від entry до mark price (indicative quote Omni). Δ — різниця між long і short у групі: delta-neutral група має бути
        близько 0% (червоним, якщо більше 2%). Дані оновлюються monitoring-ом кожні ~60s на account.
      </p>
    </div>
  );
}
