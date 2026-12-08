// Operator-initiated deposit: plan (wallet USDC → Omni), typed DEPOSIT confirmation, live progress.
import { useEffect, useState } from "react";
import { api, ApiError, type Job } from "../api";
import { usd } from "../format";
import { useOnJob } from "../live";
import { HoldButton, Modal, useToast } from "./ui";

type PlanRow = { id: number; name: string; exchange?: string; wallet?: string; native?: string | null; amount: string; status: string; problem: boolean };
type Plan = { mode: string; value: string; rows: PlanRow[]; total: string; count: number; spacing_sec: number[]; busy: boolean };
type DepositItem = { account_id: number; name: string; amount: string; state: string; detail: string | null };
type DepositJob = Omit<Job, "items" | "stopped_groups"> & { items: DepositItem[] };

const STATE_ICON: Record<string, string> = { ok: "✓", failed: "✗", skipped: "–", depositing: "…", waiting: "⏳", pending: "·" };

const MIN_WALLET = 10;
const MIN_EXCHANGE = 5; // exchanges refuse smaller USDC withdrawals
const MAX_EXCHANGE = 500; // per account, same cap as the rebalance

// straight from an exchange: what each account needs on Omni (target mode) or the fixed amount
function exchangeTopUps(plan: Plan, mode: string, value: string): { account_id: number; name: string; amount: number }[] {
  const v = Number(value) || 0;
  return plan.rows
    .map((r) => {
      const need = mode === "target" ? v - Number(r.exchange ?? 0) : v;
      return { account_id: r.id, name: r.name, amount: Math.min(Math.round(need * 100) / 100, MAX_EXCHANGE) };
    })
    .filter((t) => t.amount >= MIN_EXCHANGE);
}

function TopUpHint({ address }: { address: string }) {
  const toast = useToast();
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(address);
      toast("ok", "Адресу скопійовано");
    } catch {
      toast("err", "Не вдалося скопіювати — виділіть адресу вручну");
    }
  };
  return (
    <div className="topup">
      <span className="small muted">Поповніть USDC в мережі Arbitrum:</span>
      <code className="addr">{address}</code>
      <button className="btn xs" onClick={copy}>
        Копіювати
      </button>
    </div>
  );
}

export function DepositDialog({
  accountIds,
  label,
  addresses,
  onClose,
}: {
  accountIds: number[];
  label: string;
  addresses: Record<number, string>;
  onClose: () => void;
}) {
  const [mode, setMode] = useState<"target" | "amount">("target");
  const [value, setValue] = useState("200");
  const [plan, setPlan] = useState<Plan | null>(null);
  const [loading, setLoading] = useState(false);
  const [job, setJob] = useState<DepositJob | null>(null);
  const [error, setError] = useState<string | null>(null);

  useOnJob((j) => {
    if (job && j.id === job.id) setJob(j as unknown as DepositJob);
  });

  useEffect(() => {
    if (!job || job.status !== "running") return;
    const id = setInterval(() => api.get<DepositJob>(`/api/jobs/${job.id}`).then(setJob, () => {}), 5000);
    return () => clearInterval(id);
  }, [job]);

  const calc = async () => {
    setLoading(true);
    setError(null);
    try {
      setPlan(await api.post<Plan>("/api/deposits/preview", { account_ids: accountIds, mode, value }));
    } catch (e) {
      setError((e as ApiError).message);
      setPlan(null);
    } finally {
      setLoading(false);
    }
  };

  const submit = async () => {
    try {
      setJob(await api.post<DepositJob>("/api/deposits", { account_ids: accountIds, mode, value, confirm: "DEPOSIT" }));
    } catch (e) {
      setError((e as Error).message);
    }
  };

  const fromExchange = async () => {
    if (!plan) return;
    const topups = exchangeTopUps(plan, mode, value);
    try {
      setJob(await api.post<DepositJob>("/api/rebalance/run", { stage: "distribute", confirm: "DISTRIBUTE", topups }));
    } catch (e) {
      setError((e as Error).message);
    }
  };

  const running = job?.status === "running";
  const stale = plan && (plan.mode !== mode || Number(plan.value) !== Number(value));

  return (
    <Modal
      title={`Deposit: ${label}`}
      wide
      onClose={onClose} // the job runs on the server: closing the dialog does not stop it
      footer={
        job ? (
          <button className="btn" onClick={onClose}>
            {running ? "Закрити (виконується далі на сервері)" : "Готово"}
          </button>
        ) : (
          <>
            <button className="btn" onClick={onClose}>
              Скасувати
            </button>
            <HoldButton className="btn primary" disabled={!plan || !!stale || plan.count === 0 || plan.busy} onConfirm={submit}>
              DEPOSIT {plan && !stale ? usd(plan.total) : ""} (утримати)
            </HoldButton>
          </>
        )
      }
    >
      {error && <div className="alert err">{error}</div>}
      {!job && (
        <>
          <p className="small muted">
            USDC з гаманця account в Arbitrum → баланс Omni. Використовується функція delta-farmer <code>deposit</code>: перевірений permit і
            transfer через Omni, потім очікування підтвердження (до 30 хв на кожен). Accounts обробляються по черзі з паузою{" "}
            {plan ? `${plan.spacing_sec[0] ?? 0}–${plan.spacing_sec[1] ?? 0}` : "20–60"} с. Якщо депозит не
            підтвердився, черга зупиняється без повторів.
          </p>
          <div className="row">
            <div className="seg">
              <button className={mode === "target" ? "on" : ""} onClick={() => setMode("target")}>
                Довнести до балансу
              </button>
              <button className={mode === "amount" ? "on" : ""} onClick={() => setMode("amount")}>
                Фіксована сума
              </button>
            </div>
            <span className="muted">$</span>
            <input className="input mono small" inputMode="decimal" value={value} onChange={(e) => setValue(e.target.value)} aria-label="Сума, $" />
            <span className="small muted">{mode === "target" ? "цільовий баланс на Omni для кожного account" : "на кожен account"}</span>
            <button className="btn small" disabled={loading} onClick={calc}>
              {loading ? "Рахую…" : "Порахувати"}
            </button>
          </div>
          {plan && (
            <>
              {stale && <div className="alert warn">Параметри змінились, натисніть «Порахувати» ще раз.</div>}
              {plan.busy && <div className="alert warn">Інший депозит уже виконується.</div>}
              <table className="tbl compact">
                <thead>
                  <tr>
                    <th>Account</th>
                    <th className="r">Гаманець USDC</th>
                    <th className="r">ETH</th>
                    <th className="r">Баланс Omni</th>
                    <th className="r">Буде внесено</th>
                    <th>Статус</th>
                  </tr>
                </thead>
                <tbody>
                  {plan.rows.map((r) => (
                    <tr key={r.id}>
                      <td>
                        {r.name}
                        {r.wallet !== undefined && Number(r.wallet) < MIN_WALLET && addresses[r.id] && <TopUpHint address={addresses[r.id]!} />}
                      </td>
                      <td className="r mono">{usd(r.wallet)}</td>
                      <td className="r mono small">{r.native ? Number(r.native).toFixed(5) : "—"}</td>
                      <td className="r mono">{usd(r.exchange)}</td>
                      <td className="r mono">
                        <b>{Number(r.amount) > 0 ? usd(r.amount) : "—"}</b>
                      </td>
                      <td className={`small ${r.problem ? "neg" : "pos"}`}>{r.status}</td>
                    </tr>
                  ))}
                </tbody>
                <tfoot>
                  <tr>
                    <td colSpan={4}>Разом ({plan.count} accounts)</td>
                    <td className="r mono">
                      <b>{usd(plan.total)}</b>
                    </td>
                    <td></td>
                  </tr>
                </tfoot>
              </table>
              {!stale && exchangeTopUps(plan, mode, value).length > 0 && (
                <div className="row">
                  <HoldButton className="btn small" disabled={plan.busy} onConfirm={fromExchange}>
                    Поповнити з біржі: {usd(exchangeTopUps(plan, mode, value).reduce((s, t) => s + t.amount, 0))} (утримати)
                  </HoldButton>
                  <span className="small muted">
                    USDC з MEXC / Bitget → гаманець account → Omni, без ручного переказу (до ~30 хв на account, кожен до $500, від $5).
                  </span>
                </div>
              )}
              {plan.count > 0 && !stale && (
                <>
                  <p>
                    Безпосередньо перед кожним депозитом баланс гаманця перевіряється ще раз. Для запуску утримуйте кнопку <b>DEPOSIT</b> 2 секунди.
                  </p>
                </>
              )}
            </>
          )}
        </>
      )}
      {job && (
        <div className="progress-list">
          <div className="muted">
            {running ? "Депозити виконуються… прогрес видно і в Activity." : `Завершено: ${job.ok}/${job.items.length} підтверджено`}
          </div>
          {job.items.map((it, i) => (
            <div key={it.account_id} className="progress-item">
              <span className="mono muted">{String(i + 1).padStart(2, "0")}</span>
              <span>
                {it.name} {Number(it.amount) > 0 && <span className="mono small">{usd(it.amount)}</span>}
              </span>
              <span className={it.state === "ok" ? "pos" : it.state === "failed" ? "neg" : "muted"}>
                {STATE_ICON[it.state] ?? "·"} {it.state}
              </span>
              <span className="muted small">{it.detail}</span>
            </div>
          ))}
        </div>
      )}
    </Modal>
  );
}
