import type { Group, Overview as OverviewData } from "../api";
import { useControls } from "../components/controls";
import { Empty, Kpi, WorkerBadge } from "../components/ui";
import { UpdateButton, UpdateProgress } from "../components/update";
import { ago, duration, pnlClass, time, usd } from "../format";
import { useResource } from "../live";
import { EventRow } from "./Activity";

export function Overview({ go }: { go: (page: string) => void }) {
  const { data } = useResource<OverviewData>("/api/overview", ["accounts", "groups", "workers", "events"], 20000);
  const { data: groups } = useResource<Group[]>("/api/groups", ["groups", "workers"]);
  const controls = useControls();
  if (!data) return <div className="muted pad">Завантаження…</div>;
  const sys = data.system;
  const allOnline = data.accounts_enabled > 0 && data.accounts_online === data.accounts_enabled;

  return (
    <div className="page">
      <div className="page-head">
        <h1>Overview</h1>
        <div className="actions">
          <button className="btn primary" onClick={() => controls.start({ all: true })}>
            START ALL
          </button>
          <button className="btn warn" onClick={() => controls.stop({ all: true })}>
            STOP ALL
          </button>
          <button className="btn" onClick={() => controls.restart({ all: true })}>
            RESTART ALL
          </button>
          <UpdateButton />
          <button className="btn danger" onClick={() => controls.close({ all: true })}>
            CLOSE ALL
          </button>
        </div>
      </div>

      <UpdateProgress groups={groups} />

      {data.orphans.length > 0 && (
        <div className="alert err">
          <b>Відкриті позиції без активного worker:</b>{" "}
          {data.orphans.map((o) => `${o.name} (${o.positions})`).join(", ")}. Перевірте їх і за потреби зробіть CLOSE.
          <button
            className="btn small danger"
            style={{ marginLeft: 12 }}
            onClick={() => controls.close({ accountIds: data.orphans.map((o) => o.id), label: "orphaned positions" })}
          >
            CLOSE orphaned
          </button>
        </div>
      )}

      <div className="kpis">
        <Kpi
          label="Accounts online"
          value={`${data.accounts_online} / ${data.accounts_enabled}`}
          sub={`${data.accounts_total} всього · ${data.accounts_error} з проблемами`}
          tone={allOnline ? "pos" : data.accounts_error ? "neg" : ""}
        />
        <Kpi label="Total Balance" value={usd(data.total_balance)} sub={`з ${data.balances_reported} accounts (дані Omni)`} />
        <Kpi label="Unrealized PnL" value={usd(data.unrealized_pnl, true)} tone={pnlClass(data.unrealized_pnl)} sub="mark vs entry" />
        <Kpi
          label="Realized PnL"
          value={data.realized_pnl === null ? "—" : usd(data.realized_pnl, true)}
          tone={pnlClass(data.realized_pnl)}
          sub="net після fees і funding (Omni)"
        />
        <Kpi label="Open Positions" value={data.open_positions} />
        <Kpi
          label="Workers"
          value={`${data.workers_active} / ${data.workers_total}`}
          sub={sys.workers_error ? `${sys.workers_error} error` : "active / груп"}
          tone={sys.workers_error ? "neg" : ""}
        />
        <Kpi label="Uptime" value={duration(sys.uptime_sec)} sub={`sync: ${ago(sys.monitor_last_sweep)}`} />
      </div>

      <div className="grid2">
        <div className="card">
          <div className="card-head">
            <h2>Проблеми accounts</h2>
            <button className="link" onClick={() => go("accounts")}>
              Accounts →
            </button>
          </div>
          {data.problems.length === 0 ? (
            <Empty>Проблем не виявлено</Empty>
          ) : (
            <table className="tbl compact">
              <tbody>
                {data.problems.map((p) => (
                  <tr key={p.id}>
                    <td className="nowrap">
                      <b>{p.name}</b>
                    </td>
                    <td className="neg small">{p.problem}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
        <div className="card">
          <div className="card-head">
            <h2>Workers</h2>
          </div>
          {!groups?.length ? (
            <Empty>Груп ще немає. Створіть групу на сторінці Accounts.</Empty>
          ) : (
            <table className="tbl compact">
              <tbody>
                {groups.map((g) => (
                  <tr key={g.id}>
                    <td>
                      <b>{g.name}</b> <span className="muted small">{g.accounts.map((a) => a.name).join(", ")}</span>
                    </td>
                    <td>
                      <WorkerBadge status={g.status} />
                      {g.restart_required && <span className="badge warn">restart required</span>}
                    </td>
                    <td className="small muted">{g.status === "running" ? duration(Date.now() / 1000 - (g.started_at ?? 0)) : ago(g.stopped_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </div>

      <div className="grid2">
        <div className="card">
          <div className="card-head">
            <h2>Останні помилки</h2>
            <button className="link" onClick={() => go("activity")}>
              Activity →
            </button>
          </div>
          {data.latest_errors.length === 0 ? <Empty>Немає</Empty> : data.latest_errors.map((e) => <EventRow key={e.id} e={e} compact />)}
        </div>
        <div className="card">
          <div className="card-head">
            <h2>Остання активність</h2>
          </div>
          {data.latest_activity.map((e) => (
            <EventRow key={e.id} e={e} compact />
          ))}
        </div>
      </div>

      <div className="card">
        <div className="card-head">
          <h2>Health</h2>
        </div>
        <div className="kv">
          <div>
            <span>Application</span>
            <b className="pos">OK</b>
          </div>
          <div>
            <span>Database</span>
            <b className={sys.db_ok ? "pos" : "neg"}>{sys.db_ok ? "OK" : "FAIL"}</b>
          </div>
          <div>
            <span>Omni connectivity</span>
            <b>{sys.omni_last_success ? `last OK ${ago(sys.omni_last_success)}` : "ще не було sync"}</b>
          </div>
          <div>
            <span>Proxies</span>
            <b>
              {sys.proxies_ok} OK · <span className={sys.proxies_failed ? "neg" : ""}>{sys.proxies_failed} failed</span> · {sys.proxies_unchecked}{" "}
              не перевірено
            </b>
          </div>
          <div>
            <span>Monitoring</span>
            <b>{sys.monitor_enabled ? `кожні ${sys.monitor_interval_sec}s / account` : "вимкнено"}</b>
          </div>
          {sys.mem_total_mb !== undefined && (
            <div>
              <span>RAM</span>
              <b>
                {sys.mem_available_mb} / {sys.mem_total_mb} MB вільно
              </b>
            </div>
          )}
          {sys.loadavg && (
            <div>
              <span>Load avg</span>
              <b>{sys.loadavg.map((x) => x.toFixed(2)).join(" ")}</b>
            </div>
          )}
          <div>
            <span>Server time</span>
            <b>{time(Date.now() / 1000)}</b>
          </div>
        </div>
      </div>
    </div>
  );
}
