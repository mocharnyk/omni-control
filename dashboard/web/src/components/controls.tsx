// Critical actions: START (live-trading summary + confirm), STOP, RESTART, CLOSE / CLOSE ALL.
import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
import { api, ApiError, type ClosePreview, type Job, type StartSummary, type WorkerResult } from "../api";
import { fmtValue, usd } from "../format";
import { useOnJob } from "../live";
import { HoldButton, Modal, useToast } from "./ui";

type Target = { all: true } | { groupIds: number[]; label: string };
type CloseTarget = { all: true } | { accountIds: number[]; label: string };

type Controls = {
  start: (t: Target) => void;
  stop: (t: Target) => void;
  restart: (t: Target) => void;
  close: (t: CloseTarget) => void;
};

const Ctx = createContext<Controls | null>(null);

export function useControls(): Controls {
  const c = useContext(Ctx);
  if (!c) throw new Error("ControlsProvider missing");
  return c;
}

function body(t: Target) {
  return "all" in t ? { all: true } : { group_ids: t.groupIds };
}

function summarize(results: WorkerResult[]): string {
  const counts: Record<string, number> = {};
  results.forEach((r) => (counts[r.result] = (counts[r.result] ?? 0) + 1));
  return Object.entries(counts)
    .map(([k, v]) => `${k}: ${v}`)
    .join(", ");
}

export function ControlsProvider({ children }: { children: ReactNode }) {
  const toast = useToast();
  const [startTarget, setStartTarget] = useState<{ t: Target; restart: boolean } | null>(null);
  const [stopTarget, setStopTarget] = useState<Target | null>(null);
  const [closeTarget, setCloseTarget] = useState<CloseTarget | null>(null);

  const controls: Controls = {
    start: useCallback((t: Target) => setStartTarget({ t, restart: false }), []),
    restart: useCallback((t: Target) => setStartTarget({ t, restart: true }), []),
    stop: useCallback((t: Target) => setStopTarget(t), []),
    close: useCallback((t: CloseTarget) => setCloseTarget(t), []),
  };

  return (
    <Ctx.Provider value={controls}>
      {children}
      {startTarget && (
        <StartDialog
          target={startTarget.t}
          restart={startTarget.restart}
          onClose={() => setStartTarget(null)}
          onDone={(r) => toast(r.some((x) => x.result === "error") ? "err" : "ok", summarize(r) + errors(r))}
        />
      )}
      {stopTarget && (
        <StopDialog
          target={stopTarget}
          onClose={() => setStopTarget(null)}
          onDone={(r) => toast("ok", "STOP: " + summarize(r))}
        />
      )}
      {closeTarget && <CloseDialog target={closeTarget} onClose={() => setCloseTarget(null)} />}
    </Ctx.Provider>
  );
}

function errors(r: WorkerResult[]): string {
  const errs = r.filter((x) => x.error).map((x) => x.error);
  return errs.length ? ` — ${errs.join("; ")}` : "";
}

const SUMMARY_KEYS = ["leverage", "symbols", "symbols_per_trade", "trade_size_usd", "trade_size_pct", "trade_duration", "trade_cooldown", "market_hours", "use_limit", "first_as_prime", "max_primes", "group_size", "liquidation_close_pct", "position_roi_limit", "combined_roi_limit", "max_failures"];

function StartDialog({
  target,
  restart,
  onClose,
  onDone,
}: {
  target: Target;
  restart: boolean;
  onClose: () => void;
  onDone: (r: WorkerResult[]) => void;
}) {
  const [summary, setSummary] = useState<StartSummary | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [ack, setAck] = useState(false);
  const [interval, setInterval_] = useState(0);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api.post<StartSummary>("/api/workers/preview", body(target)).then(setSummary, (e: Error) => setError(e.message));
  }, [target]);

  const submit = async () => {
    setBusy(true);
    try {
      const r = await api.post<WorkerResult[]>(restart ? "/api/workers/restart" : "/api/workers/start", {
        ...body(target),
        confirm: true,
        ...(restart ? {} : { interval_sec: interval }),
      });
      onDone(r);
      onClose();
    } catch (e) {
      setError((e as ApiError).message);
    } finally {
      setBusy(false);
    }
  };

  const verb = restart ? "RESTART" : "START";
  const title = "all" in target ? `${verb} ALL` : `${verb}: ${target.label}`;
  const proxyProblems = summary?.groups.flatMap((g) => g.accounts.filter((a) => a.proxy_status !== "ok")) ?? [];
  const unregistered = summary?.groups.flatMap((g) => g.accounts.filter((a) => a.registered === false)) ?? [];

  return (
    <Modal
      title={title}
      onClose={onClose}
      wide
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Скасувати
          </button>
          <button className="btn primary" disabled={!summary?.valid || !ack || busy || !summary.worker_count} onClick={submit}>
            {busy ? "Запуск…" : `${verb} live trading`}
          </button>
        </>
      }
    >
      {error && <div className="alert err">{error}</div>}
      {!summary && !error && <div className="muted">Завантаження summary…</div>}
      {summary && (
        <>
          <div className="alert warn">
            Буде запущено <b>live trading</b> на Omni: {summary.worker_count} worker(s),{" "}
            {summary.groups.reduce((n, g) => n + g.accounts.length, 0)} accounts. Strategy v{summary.strategy_version}. Cloudflare solver:{" "}
            {summary.captcha_key_set ? "власний Astrum key" : "shared (автор)"}.
          </div>
          {proxyProblems.length > 0 && (
            <div className="alert err">
              Proxy не перевірений або не OK: {proxyProblems.map((a) => a.name).join(", ")}. Запустіть TEST.
            </div>
          )}
          {unregistered.length > 0 && (
            <div className="alert err">Не зареєстровані на Omni: {unregistered.map((a) => a.name).join(", ")}</div>
          )}
          {summary.groups.map((g) => (
            <div className="card inset" key={g.id}>
              <div className="row between">
                <b>Група {g.name}</b> <span className="muted small">профіль «{g.profile}»</span>
                <span className="muted">{g.accounts.length} accounts</span>
              </div>
              {g.issues.length > 0 && (
                <div className="alert err">
                  {g.issues.map((i) => (
                    <div key={i.field + i.message}>{i.message}</div>
                  ))}
                </div>
              )}
              <table className="tbl compact">
                <thead>
                  <tr>
                    <th>Account</th>
                    <th>Proxy</th>
                    <th className="r">Balance</th>
                  </tr>
                </thead>
                <tbody>
                  {g.accounts.map((a) => (
                    <tr key={a.name}>
                      <td>{a.name}</td>
                      <td>
                        <span className={a.proxy_status === "ok" ? "pos" : "neg"}>{a.proxy_status ?? "not tested"}</span>{" "}
                        <span className="muted">{a.proxy}</span>
                      </td>
                      <td className="r">{usd(a.balance)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <div className="kv">
                {SUMMARY_KEYS.filter((k) => k in g.strategy).map((k) => (
                  <div key={k}>
                    <span>{k}</span>
                    <b>{fmtValue(g.strategy[k])}</b>
                  </div>
                ))}
              </div>
            </div>
          ))}
          {!restart && summary.worker_count > 1 && (
            <label className="row small">
              Інтервал між стартами груп
              <select className="input small" value={interval} onChange={(e) => setInterval_(Number(e.target.value))}>
                {[
                  [0, "одразу (по 3 с)"],
                  [60, "1 хв"],
                  [120, "2 хв"],
                  [300, "5 хв"],
                  [600, "10 хв"],
                  [900, "15 хв"],
                ].map(([v, l]) => (
                  <option key={v} value={v}>
                    {l}
                  </option>
                ))}
              </select>
              {interval > 0 && (
                <span className="muted">
                  перша група стартує одразу, остання — через {Math.round(((summary.worker_count - 1) * interval) / 60)} хв. Черга працює на сервері;
                  STOP скасовує ще не запущені.
                </span>
              )}
            </label>
          )}
          <label className="check">
            <input type="checkbox" checked={ack} onChange={(e) => setAck(e.target.checked)} />
            Я перевірив summary і підтверджую запуск live trading
          </label>
        </>
      )}
    </Modal>
  );
}

function StopDialog({ target, onClose, onDone }: { target: Target; onClose: () => void; onDone: (r: WorkerResult[]) => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [interval, setInterval_] = useState(0);
  const [afterCycle, setAfterCycle] = useState(false);
  const many = "all" in target || target.groupIds.length > 1;
  const submit = async () => {
    setBusy(true);
    try {
      onDone(
        afterCycle
          ? await api.post<WorkerResult[]>("/api/workers/update", { ...body(target), mode: "stop" })
          : await api.post<WorkerResult[]>("/api/workers/stop", { ...body(target), interval_sec: many ? interval : 0 }),
      );
      onClose();
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  };
  return (
    <Modal
      title={"all" in target ? "STOP ALL" : `STOP: ${target.label}`}
      onClose={busy ? () => {} : onClose}
      footer={
        <>
          <button className="btn" onClick={onClose} disabled={busy}>
            Скасувати
          </button>
          <button className="btn warn" onClick={submit} disabled={busy}>
            {afterCycle
              ? busy
                ? "Ставлю…"
                : "STOP після угоди"
              : busy
                ? interval
                  ? "Ставлю в чергу…"
                  : "Зупинка… engine закриває позиції"
                : interval
                  ? "STOP по черзі"
                  : "STOP"}
          </button>
        </>
      }
    >
      {error && <div className="alert err">{error}</div>}
      <label className="row small">
        Коли зупинити
        <select className="input small" value={afterCycle ? "cycle" : "now"} onChange={(e) => setAfterCycle(e.target.value === "cycle")}>
          <option value="now">зараз (закрити позиції)</option>
          <option value="cycle">після завершення угоди</option>
        </select>
      </label>
      {afterCycle ? (
        <p>
          Кожна група доторгує поточну угоду до її звичайного закриття, нову не відкриє і зупиниться. Група без відкритої угоди зупиниться
          одразу. Це може тривати до найдовшої угоди; прогрес і «Скасувати» — у банері над групами.
        </p>
      ) : (
        <p>
          Worker отримає SIGINT, як при Ctrl-C. Engine сам закриє позиції (<code>close_all</code>) і завершиться. Це може зайняти до кількох
          хвилин.
        </p>
      )}
      {many && !afterCycle && (
        <label className="row small">
          Інтервал між зупинками груп
          <select className="input small" value={interval} onChange={(e) => setInterval_(Number(e.target.value))}>
            {[
              [0, "одразу всі"],
              [60, "1 хв"],
              [120, "2 хв"],
              [300, "5 хв"],
              [600, "10 хв"],
              [900, "15 хв"],
            ].map(([v, l]) => (
              <option key={v} value={v}>
                {l}
              </option>
            ))}
          </select>
          {interval > 0 && (
            <span className="muted">
              перша група зупиняється одразу, решта по черзі. Черга працює на сервері; START групи прибирає її з черги.
            </span>
          )}
        </label>
      )}
    </Modal>
  );
}

function CloseDialog({ target, onClose }: { target: CloseTarget; onClose: () => void }) {
  const [preview, setPreview] = useState<ClosePreview | null>(null);
  const [job, setJob] = useState<Job | null>(null);
  const [error, setError] = useState<string | null>(null);
  const isAll = "all" in target;
  const phrase = isAll ? "CLOSE ALL" : "CLOSE";
  const req = isAll ? { all: true } : { account_ids: target.accountIds };

  useEffect(() => {
    api.post<ClosePreview>("/api/close/preview", req).then(setPreview, (e: Error) => setError(e.message));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useOnJob((j) => {
    if (job && j.id === job.id) setJob(j);
  });

  useEffect(() => {
    if (!job || job.status !== "running") return;
    const id = setInterval(() => api.get<Job>(`/api/jobs/${job.id}`).then(setJob, () => {}), 2000);
    return () => clearInterval(id);
  }, [job]);

  const submit = async () => {
    try {
      setJob(await api.post<Job>("/api/close", { ...req, confirm: phrase }));
    } catch (e) {
      setError((e as Error).message);
    }
  };

  const running = job?.status === "running";
  return (
    <Modal
      title={isAll ? "CLOSE ALL" : `CLOSE: ${target.label}`}
      wide
      onClose={running ? () => {} : onClose}
      footer={
        job ? (
          <button className="btn" disabled={running} onClick={onClose}>
            {running ? "Виконується…" : "Готово"}
          </button>
        ) : (
          <>
            <button className="btn" onClick={onClose}>
              Скасувати
            </button>
            <HoldButton className="btn danger" disabled={!preview} onConfirm={submit}>
              {phrase} (утримати)
            </HoldButton>
          </>
        )
      }
    >
      {error && <div className="alert err">{error}</div>}
      {!job && preview && (
        <>
          <div className="kv">
            <div>
              <span>Accounts affected</span>
              <b>{preview.accounts.length}</b>
            </div>
            <div>
              <span>Open positions</span>
              <b>{preview.open_positions}</b>
            </div>
            <div>
              <span>Current balance</span>
              <b>{usd(preview.total_balance)}</b>
            </div>
            <div>
              <span>Strategy</span>
              <b>
                v{preview.strategy_version} · lev {fmtValue(preview.strategy.leverage)} · {fmtValue(preview.strategy.symbols)}
              </b>
            </div>
          </div>
          {preview.running_groups.length > 0 && (
            <div className="alert warn">
              Спочатку буде зупинено workers груп: <b>{preview.running_groups.map((g) => g.name).join(", ")}</b> (engine закриє свої позиції).
              {preview.also_stopped_accounts.length > 0 && (
                <> Це також зупинить торгівлю для: {preview.also_stopped_accounts.join(", ")}.</>
              )}
            </div>
          )}
          <p>
            Після закриття кожен account перевіряється повторно: успіх лише якщо на Omni 0 позицій і 0 pending orders. Щоб підтвердити, утримуйте кнопку{" "}
            <b>{phrase}</b> 2 секунди.
          </p>
        </>
      )}
      {job && (
        <div className="progress-list">
          <div className="muted">
            {job.status === "running" ? `Closing ${job.items.length} accounts…` : `Завершено: ${job.ok}/${job.items.length} verified flat`}
            {job.stopped_groups.length > 0 && ` · зупинено групи: ${job.stopped_groups.join(", ")}`}
          </div>
          {job.items.map((it, i) => (
            <div key={it.account_id} className="progress-item">
              <span className="mono muted">{String(i + 1).padStart(2, "0")}</span>
              <span>{it.name}</span>
              <span className={it.state === "ok" ? "pos" : it.state === "failed" ? "neg" : "muted"}>
                {it.state === "ok" ? "✓" : it.state === "failed" ? "✗" : "…"} {it.state}
              </span>
              <span className="muted small">{it.detail}</span>
            </div>
          ))}
        </div>
      )}
    </Modal>
  );
}
