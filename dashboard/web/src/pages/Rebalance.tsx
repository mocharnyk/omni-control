// Rebalance: exchange deposit address per account, the plan, exchange API keys and the two
// operator-run stages (collect surplus to the exchanges, distribute from them).
import { useEffect, useState } from "react";
import { api, type Account, type Group } from "../api";
import { HoldButton, Kpi, useToast } from "../components/ui";
import { time, usd } from "../format";
import { UpdateProgress } from "../components/update";
import { useOnJob, useResource } from "../live";

type AddrRow = {
  account_id: number;
  name: string;
  exchange: string | null;
  address: string | null;
};
type ParsedRow = {
  line: number;
  account: string;
  exchange: string;
  address: string;
  error: string | null;
};
type PlanItem = {
  account_id: number;
  name: string;
  group: string | null;
  balance: string;
  target: string;
  send: string;
  receive: string;
  need: string;
  exchange: string | null;
  issues: string[];
};
type Plan = {
  exchange_funds: string;
  average: string;
  target: string;
  threshold: string;
  fee_reserve: string;
  items: PlanItem[];
  summary: {
    senders: number;
    receivers: number;
    send_total: string;
    receive_total: string;
    per_exchange: Record<string, { in: string; out: string }>;
    without_address: string[];
    groups_running: string[];
  };
};
type KeyStatus = Record<
  string,
  { configured: boolean; key_hint: string | null }
>;
type ExCheck = Record<
  string,
  {
    ok: boolean;
    usdc?: string;
    network?: string;
    fee?: string;
    minimum?: string;
    withdraw_enabled?: boolean;
    error?: string;
  }
>;
type JobItem = {
  account_id: number;
  name: string;
  amount: string;
  exchange: string | null;
  state: string;
  detail: string | null;
  funds_at: string | null;
};
type Job = {
  id: string;
  kind: string;
  status: string;
  items: JobItem[];
  paused?: boolean;
  cancelled?: boolean;
  ok: number;
  failed: number;
  queued?: Job[]; // top-ups waiting behind this job (/api/rebalance/current)
};
type KeyForm = {
  name: string;
  api_key: string;
  secret: string;
  passphrase: string;
};
type TransferPreview = {
  src: string;
  dst: string;
  src_usdc: string;
  dst_usdc: string;
  network: string;
  fee: string;
  minimum: string;
  withdraw_enabled: boolean;
  max: string;
  addresses: string[];
};

// bitget2: a second Bitget account with its own API key and deposit addresses
const EXCHANGE_NAMES = ["bitget", "bitget2", "gate", "mexc"] as const;
const EX_LABEL: Record<string, string> = {
  bitget: "Bitget",
  bitget2: "Bitget 2",
  gate: "Gate",
  mexc: "MEXC",
  binance: "Binance",
};
const TRANSFER_ROUTES = EXCHANGE_NAMES.flatMap((s) =>
  EXCHANGE_NAMES.filter((d) => d !== s).map((d) => `${s}>${d}`),
);

type TabKey = "withdraw" | "transfer" | "fill" | "settings" | "history";
const TABS: { key: TabKey; label: string }[] = [
  { key: "withdraw", label: "Вивести з Omni" },
  { key: "transfer", label: "Між біржами" },
  { key: "fill", label: "Поповнити" },
  { key: "settings", label: "Біржі й адреси" },
  { key: "history", label: "Історія" },
]; // API keys; binance is address only

type GasOverview = {
  low: string;
  accounts: {
    account_id: number;
    name: string;
    group: string | null;
    eth: string | null;
  }[];
  exchanges: Record<
    string,
    {
      ok: boolean;
      eth?: string;
      fee?: string;
      minimum?: string;
      withdraw_enabled?: boolean;
      error?: string;
    }
  >;
};

export function Rebalance() {
  const toast = useToast();
  const [addrs, setAddrs] = useState<AddrRow[] | null>(null);
  const [text, setText] = useState("");
  const [parsed, setParsed] = useState<ParsedRow[] | null>(null);
  const [mode, setMode] = useState<"avg" | "min">("avg");
  const [minimum, setMinimum] = useState("180");
  const [threshold, setThreshold] = useState("15");
  const [jitter, setJitter] = useState("3");
  // "" = the whole farm; a group id = level only that group to its own average
  const [planGroup, setPlanGroup] = useState("");
  const [groupList, setGroupList] = useState<Group[]>([]);
  useEffect(() => {
    api
      .get<Group[]>("/api/groups")
      .then(setGroupList)
      .catch(() => {});
  }, []);
  const [plan, setPlan] = useState<Plan | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [keys, setKeys] = useState<KeyStatus | null>(null);
  const [keyForm, setKeyForm] = useState<KeyForm | null>(null);
  const [exCheck, setExCheck] = useState<ExCheck | null>(null);
  const [confirmStage, setConfirmStage] = useState<
    "collect" | "distribute" | null
  >(null);
  const [job, setJob] = useState<Job | null>(null);
  // jobs the server starts on its own (withdraw after the trade / STOP now) show up live
  useOnJob((j) => {
    if (j.kind.startsWith("rebalance_") && String(j.status) !== "queued") setJob(j as unknown as Job);
  });
  const { data: liveGroups } = useResource<Group[]>("/api/groups", ["groups", "workers"]);
  // a finished job the operator closed stays hidden (also after a reload); a new one shows again
  const DISMISSED = "rebalance-dismissed-job";
  const dismissed = () => {
    try {
      return localStorage.getItem(DISMISSED);
    } catch {
      return null;
    }
  };
  const closeJob = () => {
    if (!job) return;
    try {
      localStorage.setItem(DISMISSED, job.id);
    } catch {
      /* private mode: hidden until the reload */
    }
    setJob(null);
  };
  const loadCurrent = () =>
    api.get<Job | null>("/api/rebalance/current").then(
      (j) => j && !(j.id === dismissed() && j.status !== "running" && !j.queued?.length) && setJob(j),
      () => {},
    );
  // a top-up while another job runs is queued behind it: keep showing the running one
  const startJob = async (body: Record<string, unknown>) => {
    const j = await api.post<Job>("/api/rebalance/run", body);
    if (j.status === "queued") {
      toast("ok", "Додано в кінець черги: почнеться після поточного розподілу");
      await loadCurrent();
    } else {
      setJob(j);
    }
  };
  const [tab, setTab] = useState<TabKey>(() => {
    try {
      return (localStorage.getItem("rebalance-tab") as TabKey) || "fill";
    } catch {
      return "fill";
    }
  });
  const pickTab = (t: TabKey) => {
    setTab(t);
    try {
      localStorage.setItem("rebalance-tab", t);
    } catch {
      /* private window */
    }
  };
  const [omniTotal, setOmniTotal] = useState<number | null>(null);
  useEffect(() => {
    api
      .get<{ total_balance: string }>("/api/overview")
      .then((o) => setOmniTotal(Number(o.total_balance)))
      .catch(() => {});
  }, [job?.status]);
  // withdraw all: test run on one account with a small amount first, then everyone
  const [waTest, setWaTest] = useState(true);
  const [waAccount, setWaAccount] = useState("");
  const [waMax, setWaMax] = useState("5");
  // exchange -> exchange transfer
  const [trRoute, setTrRoute] = useState("bitget>mexc");
  const [trSrc, trDst] = trRoute.split(">") as [string, string];
  const [trNet, setTrNet] = useState<"bsc" | "arbitrum">("bsc");
  const [tr, setTr] = useState<TransferPreview | null>(null);
  const [trAddr, setTrAddr] = useState("");
  const [trAmount, setTrAmount] = useState("");
  // gas: native ETH on Arbitrum from an exchange to the wallets that need it
  const [gas, setGas] = useState<GasOverview | null>(null);
  const [gasLoading, setGasLoading] = useState(false);
  const [gasPicked, setGasPicked] = useState<Set<number>>(new Set());
  const [gasEth, setGasEth] = useState("0.001");
  const loadGas = async () => {
    setGasLoading(true);
    try {
      const g = await api.get<GasOverview>("/api/rebalance/gas");
      setGas(g);
      setGasPicked(
        new Set(
          g.accounts
            .filter((a) => a.eth !== null && Number(a.eth) < Number(g.low))
            .map((a) => a.account_id),
        ),
      );
    } catch (e) {
      toast("err", (e as Error).message);
    } finally {
      setGasLoading(false);
    }
  };
  const sendGas = async () => {
    try {
      const body = {
        stage: "gas",
        account_ids: [...gasPicked],
        eth: Number(gasEth),
        confirm: "GAS",
      };
      await startJob(body);
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };
  // distribute to one account (test / manual top-up)
  const [dtRows, setDtRows] = useState<{ account: string; amount: string }[]>([
    { account: "", amount: "10" },
  ]);
  const setDtRow = (
    i: number,
    patch: Partial<{ account: string; amount: string }>,
  ) =>
    setDtRows((rows) => rows.map((r, j) => (j === i ? { ...r, ...patch } : r)));
  const dtPicked = dtRows.map((r) => r.account).filter(Boolean);
  const dtValid =
    dtRows.every((r) => r.account && Number(r.amount) > 0) &&
    new Set(dtPicked).size === dtPicked.length;
  const dtTotal = dtRows.reduce((acc, r) => acc + (Number(r.amount) || 0), 0);
  const [dtPause, setDtPause] = useState("");
  // distribute / top-ups: "" = the cheapest exchange that has the money, else only this one
  const [source, setSource] = useState("");
  const sourceSelect = (
    <label className="row small" title="Звідки платити поповнення">
      З біржі
      <select className="input small" value={source} onChange={(e) => setSource(e.target.value)}>
        <option value="">авто (найдешевша, де вистачає)</option>
        {EXCHANGE_NAMES.map((n) => (
          <option key={n} value={n}>
            {EX_LABEL[n]}
            {exCheck?.[n]?.ok ? ` · ${usd(exCheck[n].usdc ?? "0")} · комісія ${exCheck[n].fee}` : ""}
          </option>
        ))}
      </select>
    </label>
  );
  // fill the list: every account below the target gets the difference (test groups optional)
  const [fillTo, setFillTo] = useState("");
  const [fillTests, setFillTests] = useState(false);
  const fillUp = async () => {
    const target = Number(fillTo);
    if (!(target > 0)) return toast("err", "Вкажіть цільовий баланс");
    try {
      const [accs, groups] = await Promise.all([
        api.get<Account[]>("/api/accounts"),
        api.get<Group[]>("/api/groups"),
      ]);
      const test = new Set(groups.filter((g) => g.section === "test").map((g) => g.name));
      const rows = accs
        // a top-up goes exchange -> the account's own wallet: no exchange address needed
        .filter((a) => a.balance !== null)
        .filter((a) => fillTests || !a.group_name || !test.has(a.group_name))
        // the plan's "Розкид при роздачі": each balance lands within +-jitter of the target
        .map((a) => {
          const j = Number(jitter) || 0;
          const off = (Math.random() * 2 - 1) * j;
          // cents too, so no two top-ups look the same
          return { a, need: Math.round((target - Number(a.balance) + off) * 100) / 100 };
        })
        .filter((x) => x.need >= 5) // below the exchange minimum withdrawal
        .sort((x, y) => x.a.name.localeCompare(y.a.name, undefined, { numeric: true }))
        .map((x) => ({ account: String(x.a.id), amount: Math.min(x.need, 500).toFixed(2) }));
      if (!rows.length) return toast("ok", `Усі accounts уже не нижче $${target}`);
      setDtRows(rows);
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  const loadAddrs = () =>
    api
      .get<AddrRow[]>("/api/rebalance/addresses")
      .then(setAddrs, (e: Error) => setError(e.message));
  const loadKeys = () =>
    api.get<KeyStatus>("/api/rebalance/exchanges").then(setKeys, () => {});
  useEffect(() => {
    loadAddrs();
    loadKeys();
    // a job keeps running when the page is closed: show it again on return
    loadCurrent();
  }, []);
  useEffect(() => {
    if (!job || (job.status !== "running" && !job.queued?.length)) return;
    // the current job and the queue behind it (the next one shows up when this one ends)
    const t = setInterval(loadCurrent, 3000);
    return () => clearInterval(t);
  }, [job]);

  const check = async (confirm: boolean) => {
    try {
      const r = await api.post<{ rows: ParsedRow[]; saved: number }>(
        "/api/rebalance/addresses",
        { text, confirm },
      );
      setParsed(r.rows);
      if (confirm) {
        toast("ok", `Адреси збережено: ${r.saved}`);
        setText("");
        setParsed(null);
        loadAddrs();
      }
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  const loadPlan = async () => {
    setError(null);
    const q = new URLSearchParams({ mode, threshold });
    if (mode === "min") q.set("minimum", minimum);
    if (planGroup) q.set("group_id", planGroup);
    try {
      setPlan(await api.get<Plan>(`/api/rebalance/plan?${q}`));
    } catch (e) {
      setError((e as Error).message);
    }
  };

  const saveKeys = async () => {
    if (!keyForm) return;
    try {
      setKeys(
        await api.put<KeyStatus>(
          `/api/rebalance/exchanges/${keyForm.name}`,
          keyForm,
        ),
      );
      setKeyForm(null);
      toast("ok", "Ключ збережено (зашифровано)");
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };
  const removeKeys = async (name: string) => {
    if (!window.confirm(`Видалити API-ключ ${name}?`)) return;
    try {
      setKeys(await api.del<KeyStatus>(`/api/rebalance/exchanges/${name}`));
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };
  const checkExchanges = async () => {
    try {
      setExCheck(await api.post<ExCheck>("/api/rebalance/exchanges/check"));
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };
  const runStage = async () => {
    if (!confirmStage) return;
    try {
      const body = {
        stage: confirmStage,
        mode,
        threshold: Number(threshold),
        minimum: mode === "min" ? Number(minimum) : null,
        jitter: confirmStage === "distribute" ? Number(jitter) || 0 : 0,
        group_id: planGroup ? Number(planGroup) : null,
        source: confirmStage === "distribute" ? source : "",
        confirm: phrase,
      };
      await startJob(body);
      setConfirmStage(null);
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  const withdrawAll = async () => {
    try {
      const body = {
        stage: "withdraw_all",
        confirm: "WITHDRAW ALL",
        account_ids: waTest && waAccount ? [Number(waAccount)] : [],
        max_amount: waTest ? Number(waMax) : null,
      };
      await startJob(body);
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  const loadTransfer = async () => {
    setTr(null);
    try {
      const p = await api.post<TransferPreview>(
        `/api/rebalance/transfer/preview?src=${trSrc}&dst=${trDst}&network=${trNet}`,
      );
      setTr(p);
      setTrAddr(p.addresses[0] ?? "");
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };
  const runTransfer = async () => {
    try {
      const body = {
        stage: "transfer",
        src: trSrc,
        dst: trDst,
        network: trNet,
        address: trAddr,
        amount: trAmount ? Number(trAmount) : null,
        confirm: "TRANSFER",
      };
      await startJob(body);
      setTr(null);
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };
  const distributeOne = async () => {
    try {
      const topups = dtRows.map((r) => ({
        account_id: Number(r.account),
        amount: Number(r.amount),
      }));
      const pause_min = Number(dtPause) > 0 ? Number(dtPause) : undefined;
      const body = { stage: "distribute", topups, pause_min, source, confirm: "DISTRIBUTE" };
      await startJob(body);
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  // pause / resume / cancel the rest: the account being moved right now always finishes
  const controlJob = async (action: "pause" | "resume" | "cancel", id = job?.id) => {
    if (!id) return;
    try {
      await api.post<Job>(`/api/rebalance/jobs/${id}/${action}`, {});
      await loadCurrent();
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  const phrase = confirmStage === "collect" ? "COLLECT" : "DISTRIBUTE";
  const withAddr = addrs?.filter((a) => a.address).length ?? 0;
  const parsedBad = parsed?.filter((r) => r.error).length ?? 0;

  return (
    <div className="page">
      <div className="page-head">
        <h1>Ребаланс</h1>
      </div>
      <div className="stat-strip">
        <div>
          <span>В Omni</span>
          <b>{omniTotal === null ? "—" : usd(omniTotal)}</b>
        </div>
        {EXCHANGE_NAMES.map((n) => (
          <div key={n}>
            <span>{EX_LABEL[n]}</span>
            <b>{exCheck?.[n]?.ok ? usd(exCheck[n].usdc ?? "0") : "—"}</b>
          </div>
        ))}
        <div>
          <span>Accounts з адресою</span>
          <b>{withAddr}</b>
        </div>
        <button className="btn small" onClick={checkExchanges}>
          Оновити біржі
        </button>
      </div>
      <div className="tabs">
        {TABS.map((t) => (
          <button
            key={t.key}
            className={`tab ${tab === t.key ? "on" : ""}`}
            onClick={() => pickTab(t.key)}
          >
            {t.label}
          </button>
        ))}
      </div>
      <UpdateProgress groups={liveGroups} />
      {error && <div className="alert err">{error}</div>}
      {job && (
        <div className="card">
          <div className="card-head">
            <h2>
              {job.kind.endsWith("gas")
                ? "ETH на газ"
                : job.kind.endsWith("withdraw_all") || job.kind.endsWith("withdraw")
                  ? "Виведення"
                  : job.kind.endsWith("transfer")
                    ? "Переказ між біржами"
                    : job.kind.endsWith("collect")
                      ? "Збір"
                      : "Розподіл"}
              :{" "}
              {job.status === "running"
                ? job.paused
                  ? "на паузі"
                  : "виконується"
                : job.status === "done"
                  ? "готово"
                  : job.status === "cancelled"
                    ? "скасовано"
                    : "зупинено"}
            </h2>
            <span className="row">
              {job.status === "running" && !job.cancelled && (
                <>
                  <button className="btn small" onClick={() => controlJob(job.paused ? "resume" : "pause")}>
                    {job.paused ? "Продовжити" : "Пауза"}
                  </button>
                  <button
                    className="btn small warn"
                    onClick={() =>
                      window.confirm("Скасувати акаунти, які ще не почались? Поточний переказ завершиться.") &&
                      controlJob("cancel")
                    }
                  >
                    Скасувати решту
                  </button>
                </>
              )}
              <span className="muted small">
                ok {job.ok} · помилок {job.failed} · всього {job.items.length}
              </span>
              {job.status !== "running" && !job.queued?.length && (
                <button className="icon-btn" title="Закрити" aria-label="Закрити" onClick={closeJob}>
                  ×
                </button>
              )}
            </span>
          </div>
          <table className="table">
            <thead>
              <tr>
                <th>Account</th>
                <th className="r">Сума</th>
                <th>Біржа</th>
                <th>Стан</th>
                <th>Деталі</th>
              </tr>
            </thead>
            <tbody>
              {job.items.map((it) => (
                <tr key={it.account_id}>
                  <td>{it.name}</td>
                  <td className="r mono">
                    {job.kind.endsWith("gas")
                      ? `${Number(it.amount).toFixed(6)} ETH`
                      : usd(it.amount)}
                  </td>
                  <td>{it.exchange ?? ""}</td>
                  <td
                    className={
                      it.state === "failed"
                        ? "neg"
                        : it.state === "ok"
                          ? "pos"
                          : ""
                    }
                  >
                    {it.state}
                  </td>
                  <td className="small">
                    {it.detail}
                    {it.funds_at && (
                      <div className="neg">кошти зараз: {it.funds_at}</div>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {!!job.queued?.length && (
            <div className="small" style={{ padding: "8px 12px" }}>
              <b>Далі в черзі:</b>
              {job.queued.map((q) => (
                <div key={q.id} className="row">
                  <span className="mono">
                    {q.items.map((it) => `${it.name} ${usd(it.amount)}`).join(" · ")}
                  </span>
                  <button
                    className="btn xs warn"
                    onClick={() =>
                      window.confirm("Прибрати це поповнення з черги?") && controlJob("cancel", q.id)
                    }
                  >
                    Прибрати
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
      {tab === "withdraw" && (
        <>
          <WithdrawSum />
          <div className="card">
            <div className="card-head">
              <h2>Вивести все на біржі</h2>
              <span className="muted small">
                {[...EXCHANGE_NAMES, "binance"]
                  .map(
                    (ex) =>
                      `${EX_LABEL[ex]}: ${addrs?.filter((a) => a.address && a.exchange === ex).length ?? 0}`,
                  )
                  .join(" · ")}
              </span>
            </div>
            <details className="hint">
              <summary>Як це працює</summary>
              <p>
                Для кожного account з адресою біржі: весь доступний баланс Omni
                → його гаманець → його адреса біржі (USDC, Arbitrum). По 4
                accounts одночасно; після першої помилки нові не стартують.
                Групи цих accounts мають бути зупинені (відкриті позиції
                блокують виведення), на гаманцях потрібен ETH на газ. Спершу
                зробіть тест на одному account з малою сумою і перевірте, що
                кошти дійшли на біржу.
              </p>
            </details>
            <div className="row">
              <label className="row small">
                <input
                  type="checkbox"
                  checked={waTest}
                  onChange={(e) => setWaTest(e.target.checked)}
                />{" "}
                тест
              </label>
              {waTest && (
                <>
                  <select
                    className="input small"
                    value={waAccount}
                    onChange={(e) => setWaAccount(e.target.value)}
                  >
                    <option value="">— account —</option>
                    {(addrs ?? [])
                      .filter((a) => a.address)
                      .map((a) => (
                        <option key={a.account_id} value={a.account_id}>
                          {a.name} → {a.exchange} {a.address?.slice(0, 8)}…
                        </option>
                      ))}
                  </select>
                  <label className="row small">
                    сума, $
                    <input
                      className="input small mono"
                      value={waMax}
                      onChange={(e) => setWaMax(e.target.value)}
                    />
                  </label>
                </>
              )}
              <HoldButton
                className="btn warn"
                disabled={
                  job?.status === "running" ||
                  (waTest && (!waAccount || !(Number(waMax) > 0)))
                }
                onConfirm={withdrawAll}
              >
                {waTest
                  ? "Тестове виведення (утримати)"
                  : `Вивести все (${withAddr} accounts) — утримати`}
              </HoldButton>
            </div>
          </div>
        </>
      )}
      {tab === "transfer" && (
        <>
          <div className="card">
            <div className="card-head">
              <h2>Переказ між біржами</h2>
            </div>
            <details className="hint">
              <summary>Як це працює</summary>
              <p>
                USDC з однієї біржі на депозитну адресу іншої (BEP20 або
                Arbitrum). Адресу дашборд бере з API біржі-отримувача для
                обраної мережі і перевіряє, що обидві біржі мають той самий
                контракт USDC. На біржі-відправнику ця адреса має бути в
                адресній книзі саме для цієї мережі. Поповнення accounts і
                депозити в Omni завжди йдуть через Arbitrum, з найдешевшої біржі
                (MEXC).
              </p>
            </details>
            <div className="row">
              <select
                className="input small"
                value={trRoute}
                onChange={(e) => (setTrRoute(e.target.value), setTr(null))}
              >
                {TRANSFER_ROUTES.map((r) => {
                  const [s, d] = r.split(">") as [string, string];
                  return (
                    <option key={r} value={r}>
                      {EX_LABEL[s]} → {EX_LABEL[d]}
                    </option>
                  );
                })}
              </select>
              <select
                className="input small"
                value={trNet}
                onChange={(e) => (
                  setTrNet(e.target.value as "bsc" | "arbitrum"),
                  setTr(null)
                )}
              >
                <option value="bsc">
                  BEP20 (BNB Chain): без комісії, швидко
                </option>
                <option value="arbitrum">Arbitrum One</option>
              </select>
              <button className="btn small" onClick={loadTransfer}>
                Перевірити
              </button>
            </div>
            {tr && (
              <>
                <div className="kpis">
                  <Kpi
                    label={tr.src.toUpperCase()}
                    value={usd(tr.src_usdc)}
                    sub={`комісія ${tr.fee} · мін. ${tr.minimum} · ${tr.network}`}
                  />
                  <Kpi
                    label={tr.dst.toUpperCase()}
                    value={usd(tr.dst_usdc)}
                    sub="зараз на біржі"
                  />
                  <Kpi
                    label="Можна переказати"
                    value={usd(tr.max)}
                    sub={
                      tr.withdraw_enabled
                        ? "весь баланс мінус комісія"
                        : "виведення вимкнено біржею"
                    }
                  />
                </div>
                {tr.addresses.length === 0 ? (
                  <div className="alert err">
                    У {tr.dst} немає депозитної адреси USDC у мережі{" "}
                    {trNet === "bsc" ? "BEP20" : "Arbitrum One"}: створіть її на
                    біржі.
                  </div>
                ) : (
                  <div className="row">
                    <label className="row small">
                      на адресу {tr.dst}
                      <select
                        className="input small mono"
                        value={trAddr}
                        onChange={(e) => setTrAddr(e.target.value)}
                      >
                        {tr.addresses.map((a) => (
                          <option key={a} value={a}>
                            {a}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="row small">
                      сума, $
                      <input
                        className="input small mono"
                        value={trAmount}
                        onChange={(e) => setTrAmount(e.target.value)}
                        placeholder={`усе (${tr.max})`}
                      />
                    </label>
                    <HoldButton
                      className="btn warn"
                      disabled={!trAddr || job?.status === "running"}
                      onConfirm={runTransfer}
                    >
                      Переказати (утримати)
                    </HoldButton>
                  </div>
                )}
              </>
            )}
          </div>
        </>
      )}
      {tab === "fill" && (
        <>
          <div className="card">
            <div className="card-head">
              <h2>План</h2>
            </div>
            <div className="row">
              <label className="row small">
                Хто
                <select
                  className="input small"
                  value={planGroup}
                  onChange={(e) => {
                    setPlanGroup(e.target.value);
                    setPlan(null);
                  }}
                >
                  <option value="">усі accounts</option>
                  {groupList.map((g) => (
                    <option key={g.id} value={String(g.id)}>
                      лише група {g.name} (до її середнього)
                    </option>
                  ))}
                </select>
              </label>
              <label className="row small">
                Режим
                <select
                  className="input small"
                  value={mode}
                  onChange={(e) => setMode(e.target.value as "avg" | "min")}
                >
                  <option value="avg">вирівняти до середнього</option>
                  <option value="min">підтягнути до мінімуму</option>
                </select>
              </label>
              {mode === "min" && (
                <label className="row small">
                  Мінімум, $
                  <input
                    className="input small mono"
                    value={minimum}
                    onChange={(e) => setMinimum(e.target.value)}
                  />
                </label>
              )}
              <label className="row small">
                Не чіпати, якщо різниця менше, $
                <input
                  className="input small mono"
                  value={threshold}
                  onChange={(e) => setThreshold(e.target.value)}
                />
              </label>
              <label className="row small">
                Розкид при роздачі, ±$
                <input
                  className="input small mono"
                  value={jitter}
                  onChange={(e) => setJitter(e.target.value)}
                />
              </label>
              <button className="btn primary small" onClick={loadPlan}>
                Порахувати
              </button>
            </div>
            {plan && (
              <>
                <div className="kpis">
                  <Kpi
                    label="Середній баланс"
                    value={usd(plan.average)}
                    sub={
                      planGroup
                        ? `ціль ${usd(plan.target)} · середнє лише групи; ${usd(plan.exchange_funds)} на біржах платять поповнення`
                        : `ціль ${usd(plan.target)} · з урахуванням ${usd(plan.exchange_funds)} на біржах`
                    }
                  />
                  <Kpi
                    label="Отримають («Роздати з бірж»)"
                    value={plan.summary.receivers}
                    sub={`${usd(plan.summary.receive_total)} · резерв на комісію ${usd(plan.fee_reserve)}/акаунт`}
                  />
                </div>
                {plan.summary.groups_running.length > 0 && (
                  <div className="alert">
                    Групи працюють: {plan.summary.groups_running.join(", ")}.
                    «Роздати» можна і так; «Зібрати надлишок» — лише після STOP.
                  </div>
                )}
                {plan.summary.without_address.length > 0 && (
                  <div className="alert err">
                    Без адреси біржі (не можуть віддати надлишок):{" "}
                    {plan.summary.without_address.join(", ")}
                  </div>
                )}
                <div className="row">
                  {sourceSelect}
                  <button
                    className="btn primary"
                    onClick={() => setConfirmStage("distribute")}
                  >
                    Роздати з бірж
                  </button>
                  <button
                    className="btn warn"
                    onClick={() => setConfirmStage("collect")}
                    disabled={job?.status === "running" || plan.summary.senders === 0}
                    title="Надлишок accounts вище цілі → їхні біржі. Групи мають бути зупинені."
                  >
                    Зібрати надлишок на біржі ({plan.summary.senders},{" "}
                    {usd(plan.summary.send_total)})
                  </button>
                </div>
                {confirmStage && (
                  <div className="alert">
                    <p>
                      {confirmStage === "collect"
                        ? "Для кожного, хто віддає: виведення з Omni на його гаманець, потім переказ USDC на його адресу біржі. Групи цих accounts мають бути зупинені."
                        : "Для кожного, кому бракує: виведення з біржі на його гаманець, потім депозит в Omni. Кошти мають уже бути зараховані на біржах."}{" "}
                      Щоб почати, утримуйте кнопку 2 секунди.
                    </p>
                    <div className="row">
                      <HoldButton className="btn small primary" onConfirm={runStage}>
                        Почати (утримати)
                      </HoldButton>
                      <button
                        className="btn small"
                        onClick={() => setConfirmStage(null)}
                      >
                        Скасувати
                      </button>
                    </div>
                  </div>
                )}
                <table className="table">
                  <thead>
                    <tr>
                      <th>Account</th>
                      <th>Група</th>
                      <th className="r">Баланс</th>
                      <th className="r">Ціль</th>
                      <th className="r">Віддає</th>
                      <th className="r">Отримує</th>
                      <th>Біржа</th>
                      <th>Примітки</th>
                    </tr>
                  </thead>
                  <tbody>
                    {plan.items.map((it) => (
                      <tr key={it.account_id}>
                        <td>{it.name}</td>
                        <td className="muted">{it.group ?? "—"}</td>
                        <td className="r mono">{usd(it.balance)}</td>
                        <td className="r mono muted">{usd(it.target)}</td>
                        <td className="r mono neg">
                          {Number(it.send) > 0 ? usd(it.send) : ""}
                        </td>
                        <td className="r mono pos">
                          {Number(it.receive) > 0 ? usd(it.receive) : ""}
                        </td>
                        <td>{it.exchange ?? ""}</td>
                        <td className="small muted">{it.issues.join("; ")}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </>
            )}
          </div>

          <div className="card">
            <div className="card-head">
              <h2>Поповнити accounts</h2>
            </div>
            <details className="hint">
              <summary>Як це працює</summary>
              <p>
                Ручне поповнення: кожному account своя сума, по черзі з паузою
                20–60 с. Біржа з найменшою комісією → гаманець account → депозит
                в Omni. Група може торгувати; на гаманці потрібен ETH на газ.
              </p>
            </details>
            <div className="row">
              <label className="row small">
                Підтягнути всіх до $
                <input
                  className="input small mono"
                  value={fillTo}
                  onChange={(e) => setFillTo(e.target.value)}
                  placeholder="225"
                />
              </label>
              <label className="row small">
                <input
                  type="checkbox"
                  checked={fillTests}
                  onChange={(e) => setFillTests(e.target.checked)}
                />
                з тестовими групами
              </label>
              <span className="muted small">розкид ±${Number(jitter) || 0} (поле «Розкид при роздачі» вище)</span>
              <button className="btn small" onClick={fillUp}>
                Заповнити список
              </button>
            </div>
            {dtRows.map((r, i) => (
              <div className="row" key={i}>
                <select
                  className="input small"
                  value={r.account}
                  onChange={(e) => setDtRow(i, { account: e.target.value })}
                >
                  <option value="">— account —</option>
                  {(addrs ?? []).map((a) => (
                    <option
                      key={a.account_id}
                      value={a.account_id}
                      disabled={
                        a.account_id !== Number(r.account) &&
                        dtPicked.includes(String(a.account_id))
                      }
                    >
                      {a.name}
                    </option>
                  ))}
                </select>
                <label className="row small">
                  сума, $
                  <input
                    className="input small mono"
                    value={r.amount}
                    onChange={(e) => setDtRow(i, { amount: e.target.value })}
                  />
                </label>
                {dtRows.length > 1 && (
                  <button
                    className="btn xs"
                    aria-label="Прибрати рядок"
                    onClick={() =>
                      setDtRows((rows) => rows.filter((_, j) => j !== i))
                    }
                  >
                    ×
                  </button>
                )}
              </div>
            ))}
            <div className="row">
              <button
                className="btn small"
                onClick={() =>
                  setDtRows((rows) => [
                    ...rows,
                    {
                      account: "",
                      amount: rows[rows.length - 1]?.amount ?? "10",
                    },
                  ])
                }
              >
                + account
              </button>
              <span className="muted small">
                {dtRows.length} · разом <b className="mono">{usd(dtTotal)}</b>
              </span>
            </div>
            <div className="row">
              {sourceSelect}
              <label className="row small">
                Пауза між accounts, хв
                <input
                  className="input small mono"
                  value={dtPause}
                  onChange={(e) => setDtPause(e.target.value)}
                  placeholder="20–60 с"
                />
              </label>
              {Number(dtPause) > 0 && dtRows.length > 1 && (
                <span className="muted small">
                  ±20 % · уся черга ~{Math.round(((dtRows.length - 1) * Number(dtPause)) / 6) / 10} год
                </span>
              )}
            </div>
            <div className="row">
              <HoldButton
                className="btn primary"
                disabled={!dtValid}
                onConfirm={distributeOne}
              >
                Поповнити (утримати)
              </HoldButton>
            </div>
          </div>

          <div className="card">
            <div className="card-head">
              <h2>ETH на газ</h2>
              <button
                className="btn small"
                disabled={gasLoading}
                onClick={loadGas}
              >
                {gasLoading ? "Перевіряю…" : "Перевірити гаманці"}
              </button>
            </div>
            <details className="hint">
              <summary>Як це працює</summary>
              <p>
                ETH в Arbitrum на гаманці account потрібен, щоб відправити USDC
                з гаманця на біржу (виведення з Omni, збір). Біржа з найменшим
                мінімумом виведення → гаманець, по черзі з паузою. Сума
                піднімається до мінімуму біржі. Позначені гаманці з менш ніж{" "}
                {gas?.low ?? "0.0001"} ETH.
              </p>
            </details>
            {gas && (
              <>
                <div className="row small muted">
                  {Object.entries(gas.exchanges).map(([name, x]) => (
                    <span key={name}>
                      {name}:{" "}
                      {x.ok ? (
                        <>
                          <b className="mono">{x.eth}</b> ETH · мін. {x.minimum}{" "}
                          · комісія {x.fee}
                          {x.withdraw_enabled ? "" : " · виведення вимкнено"}
                        </>
                      ) : (
                        <span className="neg">{x.error}</span>
                      )}
                    </span>
                  ))}
                </div>
                <table className="tbl compact">
                  <thead>
                    <tr>
                      <th></th>
                      <th>Account</th>
                      <th>Група</th>
                      <th className="r">ETH</th>
                    </tr>
                  </thead>
                  <tbody>
                    {gas.accounts
                      .filter(
                        (a) =>
                          a.eth === null ||
                          Number(a.eth) < Number(gas.low) * 3 ||
                          gasPicked.has(a.account_id),
                      )
                      .map((a) => (
                        <tr key={a.account_id}>
                          <td>
                            <input
                              type="checkbox"
                              aria-label={`Обрати ${a.name}`}
                              checked={gasPicked.has(a.account_id)}
                              onChange={() =>
                                setGasPicked((s) => {
                                  const n = new Set(s);
                                  if (n.has(a.account_id))
                                    n.delete(a.account_id);
                                  else n.add(a.account_id);
                                  return n;
                                })
                              }
                            />
                          </td>
                          <td>{a.name}</td>
                          <td className="small muted">{a.group ?? "—"}</td>
                          <td
                            className={`r mono ${a.eth !== null && Number(a.eth) < Number(gas.low) ? "neg" : ""}`}
                          >
                            {a.eth === null ? "—" : Number(a.eth).toFixed(6)}
                          </td>
                        </tr>
                      ))}
                  </tbody>
                </table>
                <p className="muted small">
                  Показано гаманці з малим ETH; решта мають достатньо.
                </p>
                <div className="row">
                  <label className="row small">
                    ETH на гаманець
                    <input
                      className="input small mono"
                      value={gasEth}
                      onChange={(e) => setGasEth(e.target.value)}
                    />
                  </label>
                  <span className="muted small">
                    {gasPicked.size} гаманців · разом{" "}
                    <b className="mono">
                      {(gasPicked.size * (Number(gasEth) || 0)).toFixed(4)}
                    </b>{" "}
                    ETH
                  </span>
                </div>
                <div className="row">
                  <HoldButton
                    className="btn primary"
                    disabled={
                      !gasPicked.size ||
                      !(Number(gasEth) > 0) ||
                      job?.status === "running"
                    }
                    onConfirm={sendGas}
                  >
                    Відправити ETH (утримати)
                  </HoldButton>
                </div>
              </>
            )}
          </div>
        </>
      )}
      {tab === "history" && <RebalanceHistory />}
      {tab === "settings" && (
        <>
          <div className="card">
            <div className="card-head">
              <h2>Біржі</h2>
              <button className="btn small" onClick={checkExchanges}>
                Перевірити біржі
              </button>
            </div>
            <details className="hint">
              <summary>Як це працює</summary>
              <p>
                API-ключ з правом виведення, <b>whitelist IP сервера</b> і{" "}
                <b>whitelist адрес</b> (гаманці accounts). Ключі зберігаються
                зашифрованими і більше не показуються.
              </p>
            </details>
            <table className="table">
              <tbody>
                {EXCHANGE_NAMES.map((name) => {
                  const c = exCheck?.[name];
                  return (
                    <tr key={name}>
                      <td>
                        <b>{EX_LABEL[name]}</b>
                      </td>
                      <td>
                        {keys?.[name]?.configured ? (
                          `ключ ${keys[name].key_hint}`
                        ) : (
                          <span className="muted">не налаштовано</span>
                        )}
                      </td>
                      <td className="small">
                        {c &&
                          (c.ok ? (
                            <span className="pos">
                              USDC {usd(c.usdc)} · мережа {c.network} · комісія{" "}
                              {c.fee} · мін. {c.minimum}
                              {c.withdraw_enabled === false && (
                                <span className="neg">
                                  {" "}
                                  · виведення вимкнено
                                </span>
                              )}
                            </span>
                          ) : (
                            <span className="neg">{c.error}</span>
                          ))}
                      </td>
                      <td className="r">
                        <button
                          className="btn small"
                          onClick={() =>
                            setKeyForm({
                              name,
                              api_key: "",
                              secret: "",
                              passphrase: "",
                            })
                          }
                        >
                          {keys?.[name]?.configured
                            ? "Замінити ключ"
                            : "Додати ключ"}
                        </button>{" "}
                        {keys?.[name]?.configured && (
                          <button
                            className="btn small danger"
                            onClick={() => removeKeys(name)}
                          >
                            Видалити
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {keyForm && (
              <div className="row">
                <input
                  className="input small mono"
                  type="password"
                  placeholder="API key"
                  value={keyForm.api_key}
                  onChange={(e) =>
                    setKeyForm({ ...keyForm, api_key: e.target.value })
                  }
                />
                <input
                  className="input small mono"
                  type="password"
                  placeholder="Secret"
                  value={keyForm.secret}
                  onChange={(e) =>
                    setKeyForm({ ...keyForm, secret: e.target.value })
                  }
                />
                {keyForm.name.startsWith("bitget") && (
                  <input
                    className="input small mono"
                    type="password"
                    placeholder="Passphrase"
                    value={keyForm.passphrase}
                    onChange={(e) =>
                      setKeyForm({ ...keyForm, passphrase: e.target.value })
                    }
                  />
                )}
                <button className="btn small primary" onClick={saveKeys}>
                  Зберегти {EX_LABEL[keyForm.name]}
                </button>
                <button className="btn small" onClick={() => setKeyForm(null)}>
                  Скасувати
                </button>
              </div>
            )}
          </div>

          <div className="card">
            <div className="card-head">
              <h2>Адреси бірж</h2>
              <span className="muted small">
                {withAddr} з {addrs?.length ?? 0} accounts мають адресу
              </span>
            </div>
            <details className="hint">
              <summary>Як це працює</summary>
              <p>
                По одному рядку: <code>account, біржа, адреса</code>. Біржа:{" "}
                <code>bitget</code>, <code>bitget2</code> (другий акаунт
                Bitget), <code>gate</code>, <code>mexc</code> або <code>binance</code> (лише
                адреса, без API). Адреса депозиту USDC у мережі
                <b> Arbitrum</b> на біржі (0x…). Збереження «все або нічого»:
                якщо хоч один рядок з помилкою, нічого не зберігається.
              </p>
            </details>
            <textarea
              className="input mono"
              rows={8}
              placeholder={"m29, bitget, 0x1234...\nm30, mexc, 0xabcd..."}
              value={text}
              onChange={(e) => {
                setText(e.target.value);
                setParsed(null);
              }}
            />
            <div className="row">
              <button
                className="btn small"
                onClick={() => check(false)}
                disabled={!text.trim()}
              >
                Перевірити
              </button>
              <button
                className="btn small primary"
                onClick={() => check(true)}
                disabled={!parsed || parsedBad > 0}
              >
                Зберегти
              </button>
              {parsed && (
                <span className={parsedBad ? "neg small" : "pos small"}>
                  {parsedBad
                    ? `помилок: ${parsedBad}`
                    : `усе гаразд: ${parsed.length} рядків`}
                </span>
              )}
            </div>
            {parsed && parsedBad > 0 && (
              <ul className="small neg">
                {parsed
                  .filter((r) => r.error)
                  .map((r) => (
                    <li key={r.line}>
                      рядок {r.line}: {r.error}
                    </li>
                  ))}
              </ul>
            )}
            {addrs && withAddr > 0 && (
              <table className="table">
                <thead>
                  <tr>
                    <th>Account</th>
                    <th>Біржа</th>
                    <th>Адреса</th>
                  </tr>
                </thead>
                <tbody>
                  {addrs
                    .filter((a) => a.address)
                    .map((a) => (
                      <tr key={a.account_id}>
                        <td>{a.name}</td>
                        <td>{a.exchange}</td>
                        <td className="mono small">{a.address}</td>
                      </tr>
                    ))}
                </tbody>
              </table>
            )}
          </div>
        </>
      )}
    </div>
  );
}

type HistoryRun = {
  kind: string;
  author: string;
  started_at: number;
  finished_at: number | null;
  total: string;
  accounts: number;
  ok: number;
  failed: number;
  status: string;
  items: { ts: number; account: string | null; ok: boolean; detail: string }[];
};

const KIND_LABEL: Record<string, string> = {
  collect: "Збір надлишку",
  distribute: "Роздача з бірж",
  withdraw_all: "Вивести все",
  withdraw: "Вивести суму",
  transfer: "Між біржами",
  gas: "Газ (ETH)",
};

// past runs, read back from the event log (also the ones before this page existed)
function RebalanceHistory() {
  const [days, setDays] = useState(30);
  const [runs, setRuns] = useState<HistoryRun[] | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const load = async () => {
    try {
      setRuns(await api.get<HistoryRun[]>(`/api/rebalance/history?days=${days}`));
      setErr(null);
    } catch (e) {
      setErr((e as Error).message);
    }
  };
  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [days]);
  return (
    <div className="card">
      <div className="card-head">
        <h2>Історія операцій</h2>
        <div className="row">
          <select className="input small" value={days} onChange={(e) => setDays(Number(e.target.value))}>
            <option value={7}>7 днів</option>
            <option value={30}>30 днів</option>
            <option value={90}>90 днів</option>
          </select>
          <button className="btn small" onClick={load}>
            Оновити
          </button>
        </div>
      </div>
      {err && <div className="alert err">{err}</div>}
      {runs && runs.length === 0 && <p className="muted">Операцій за цей період немає.</p>}
      {runs && runs.length > 0 && (
        <table className="table">
          <thead>
            <tr>
              <th>Коли</th>
              <th>Операція</th>
              <th className="r">Сума</th>
              <th className="r">Успішно</th>
              <th>Хто</th>
              <th>Деталі</th>
            </tr>
          </thead>
          <tbody>
            {runs.map((r) => (
              <tr key={`${r.started_at}-${r.kind}`}>
                <td className="small mono">{time(r.started_at)}</td>
                <td>{KIND_LABEL[r.kind] ?? r.kind}</td>
                <td className="r mono">{r.total}</td>
                <td className={`r ${r.failed || r.status === "failed" ? "neg" : r.status === "running" ? "" : "pos"}`}>
                  {r.status === "running" ? "триває · " : ""}
                  {r.ok}/{r.accounts}
                </td>
                <td className="small">{r.author}</td>
                <td className="small">
                  {r.items.length > 0 && (
                    <details>
                      <summary>{r.items.length} записів</summary>
                      {r.items.map((i, n) => (
                        <div key={n} className={i.ok ? "" : "neg"}>
                          <span className="mono">{time(i.ts)}</span> {i.account ? <b>{i.account}</b> : null} {i.detail}
                        </div>
                      ))}
                    </details>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

type WithdrawPlan = {
  amount: string;
  total: string;
  short: string;
  regroup: boolean;
  items: { account_id: number; name: string; group: string; balance: string; take: string; after: string }[];
  groups: string[];
  balance_before: string;
  capacity_before: string;
  capacity_after: string;
  no_address: string[];
};

// "a sum from the richest": the plan keeps as much trading capacity as possible; the groups it
// touches finish their trade, the money goes to their exchange addresses, then they start again
function WithdrawSum() {
  const toast = useToast();
  const [amount, setAmount] = useState("3000");
  const [floor, setFloor] = useState("200");
  const [minMove, setMinMove] = useState("15");
  const [regroup, setRegroup] = useState(false);
  const [interval, setInterval_] = useState(120);
  const [stopGap, setStopGap] = useState(60);
  const [plan, setPlan] = useState<WithdrawPlan | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const body = () => ({
    amount: Number(amount),
    floor: Number(floor),
    min_move: Number(minMove),
    regroup,
    interval_sec: interval,
    stop_gap_sec: stopGap,
  });
  const calc = async () => {
    setErr(null);
    try {
      setPlan(await api.post<WithdrawPlan>("/api/rebalance/withdraw-sum/preview", body()));
    } catch (e) {
      setErr((e as Error).message);
      setPlan(null);
    }
  };
  const start = async (now: boolean) => {
    if (!plan) return;
    setBusy(true);
    try {
      const r = await api.post<{ groups: { result: string }[] }>("/api/rebalance/withdraw-sum", { ...body(), now, confirm: "WITHDRAW" });
      const n = r.groups.filter((x) => x.result === "draining" || x.result === "stopping").length;
      toast(
        "ok",
        !n ? "Групи вже стоять: виведення почалось" : now ? `${n} груп зупиняються, потім виведення` : `${n} груп доторговують угоди, потім виведення`,
      );
      setPlan(null);
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const stale = plan && (Number(plan.amount) !== Number(amount) || plan.regroup !== regroup);
  const capBefore = plan ? Number(plan.capacity_before) : 0;
  const capAfter = plan ? Number(plan.capacity_after) : 0;
  return (
    <div className="card">
      <div className="card-head">
        <h2>Вивести суму з найбагатших</h2>
      </div>
      <details className="hint">
        <summary>Як це працює</summary>
        <p>
          Бот рахує, з якого account скільки взяти, щоб після виведення ферма торгувала якомога більшим обсягом. Розмір угоди групи визначає її
          найбідніший account, тож спершу береться те, що лежить понад мінімум своєї групи (на обсяг не впливає), а решта — рівно з найбагатших
          груп. Нижче «мінімуму на account» не опускається нікого. Групи, яких це стосується, доторговують поточну угоду, кошти йдуть на адреси
          бірж цих accounts, потім групи стартують знову (решта торгують). З «перегрупувати» зупиняються всі основні групи, а після виведення
          вони перегруповуються за балансом. Суми перераховуються на балансах у момент виведення.
        </p>
      </details>
      {err && <div className="alert err">{err}</div>}
      <div className="row wrap">
        <label className="small muted row">
          Сума, $
          <input className="input small mono" value={amount} onChange={(e) => setAmount(e.target.value)} />
        </label>
        <label className="small muted row">
          Мінімум на account, $
          <input className="input small mono" value={floor} onChange={(e) => setFloor(e.target.value)} />
        </label>
        <label className="small muted row">
          Мін. переказ, $
          <input className="input small mono" value={minMove} onChange={(e) => setMinMove(e.target.value)} />
        </label>
        <label className="check small">
          <input type="checkbox" checked={regroup} onChange={(e) => setRegroup(e.target.checked)} />
          <span>перегрупувати за балансом після</span>
        </label>
        <label className="small muted row">
          Старт груп з інтервалом
          <select className="input small" value={interval} onChange={(e) => setInterval_(Number(e.target.value))}>
            {[
              [0, "одразу"],
              [60, "1 хв"],
              [120, "2 хв"],
              [300, "5 хв"],
            ].map(([v, l]) => (
              <option key={v} value={v}>
                {l}
              </option>
            ))}
          </select>
        </label>
        <label className="small muted row" title="Лише для «STOP зараз»: групи зупиняються по одній з паузою (±30 %)">
          Пауза між зупинками
          <select className="input small" value={stopGap} onChange={(e) => setStopGap(Number(e.target.value))}>
            {[
              [0, "без паузи"],
              [30, "30 с"],
              [60, "1 хв"],
              [120, "2 хв"],
              [300, "5 хв"],
            ].map(([v, l]) => (
              <option key={v} value={v}>
                {l}
              </option>
            ))}
          </select>
        </label>
        <button className="btn small primary" onClick={calc}>
          Порахувати
        </button>
      </div>
      {plan && (
        <>
          {stale && <div className="alert warn">Параметри змінились — натисніть «Порахувати».</div>}
          <div className="alert ok">
            {usd(plan.total)} з {plan.items.length} accounts
            {Number(plan.short) > 0 && <b className="neg"> (не вистачає {usd(plan.short)})</b>}. Зупиняться після угоди:{" "}
            {regroup ? "усі основні групи" : plan.groups.join(", ")}. Робочий капітал: {usd(capBefore)} → {usd(capAfter)} (
            {capBefore ? `${(((capAfter - capBefore) / capBefore) * 100).toFixed(1)} %` : "—"}).
            {plan.no_address.length > 0 && ` Без адреси біржі (не чіпаються): ${plan.no_address.join(", ")}.`}
          </div>
          <table className="table">
            <thead>
              <tr>
                <th>Account</th>
                <th>Група</th>
                <th className="r">Зараз</th>
                <th className="r">Виводимо</th>
                <th className="r">Лишиться</th>
              </tr>
            </thead>
            <tbody>
              {plan.items.map((i) => (
                <tr key={i.account_id}>
                  <td>{i.name}</td>
                  <td>{i.group}</td>
                  <td className="r mono">{usd(i.balance)}</td>
                  <td className="r mono neg">−{usd(i.take)}</td>
                  <td className="r mono">{usd(i.after)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="small muted">
            «Вивести після угоди»: {regroup ? "усі основні групи" : plan.groups.join(", ")} доторгують поточну угоду, потім{" "}
            {usd(plan.total)} буде виведено, і групи стартують знову{regroup ? " (після перегрупування за балансом)" : ""}. «STOP
            зараз»: групи зупиняються одразу{stopGap ? ` (по одній, пауза ~${stopGap >= 60 ? `${stopGap / 60} хв` : `${stopGap} с`})` : ""},
            відкриті позиції закриваються. Кнопку треба утримати 2 секунди.
          </p>
          <div className="row">
            <HoldButton
              className="btn small"
              disabled={busy || !!stale || !plan.items.length}
              onConfirm={() => start(false)}
            >
              Вивести після угоди (утримати)
            </HoldButton>
            <HoldButton
              className="btn small warn"
              disabled={busy || !!stale || !plan.items.length}
              onConfirm={() => start(true)}
            >
              STOP зараз і вивести (утримати)
            </HoldButton>
          </div>
        </>
      )}
    </div>
  );
}
