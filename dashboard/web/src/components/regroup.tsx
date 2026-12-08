// Re-form all groups or only the chosen ones: preview the plan, confirm, done. Nothing is started.
import { useEffect, useState } from "react";
import { api, type StrategyState } from "../api";
import { usd } from "../format";
import { useControls } from "./controls";
import { Modal, useToast } from "./ui";

type PlanGroup = { name: string; accounts: { id: number; name: string; balance: string | null }[]; min_balance: number | null };
type Plan = {
  groups: PlanGroup[];
  method: "balance" | "random";
  seed: number;
  profile: string;
  max_size: number;
  prefix: string;
  accounts: number;
  disabled: string[];
  replaces: string[];
  keeps?: string[];
  blockers: string[];
};

export function RegroupDialog({
  groupIds = [],
  groupNames = [],
  onClose,
  onDone,
}: {
  groupIds?: number[]; // empty = all groups
  groupNames?: string[];
  onClose: () => void;
  onDone: () => void;
}) {
  const toast = useToast();
  const controls = useControls();
  const [maxSize, setMaxSize] = useState(5);
  const [method, setMethod] = useState<"balance" | "random">("balance");
  const [prefix, setPrefix] = useState("g");
  const [profile, setProfile] = useState("");
  const [profiles, setProfiles] = useState<string[]>([]);
  const [plan, setPlan] = useState<Plan | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // "after": groups finish their current trade, then the dashboard regroups and starts them
  const [when, setWhen] = useState<"now" | "after">("after");
  const [interval, setInterval_] = useState(120);

  useEffect(() => {
    api.get<StrategyState>("/api/strategy").then(
      (s) => {
        setProfiles(Object.keys(s.version.profiles));
        setProfile(s.version.default);
      },
      () => {},
    );
  }, []);

  const calc = async (reseed = true) => {
    setBusy(true);
    setError(null);
    try {
      setPlan(
        await api.post<Plan>("/api/groups/regroup/preview", {
          max_size: maxSize,
          method,
          prefix,
          profile: profile || null,
          seed: reseed ? null : plan?.seed ?? null,
          group_ids: groupIds,
        }),
      );
    } catch (e) {
      setError((e as Error).message);
      setPlan(null);
    } finally {
      setBusy(false);
    }
  };

  const applyAfter = async () => {
    setBusy(true);
    try {
      const r = await api.post<{ result: string }[]>("/api/workers/regroup-after-cycle", {
        max_size: maxSize,
        method,
        prefix,
        profile: profile || null,
        group_ids: groupIds,
        interval_sec: interval,
      });
      const n = r.filter((x) => x.result === "draining").length;
      toast("ok", n ? `${n} груп доторговують угоди, потім перегрупування і старт` : "Групи вже стоять: перегруповую і запускаю");
      onDone();
      onClose();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const apply = async () => {
    if (when === "after") return applyAfter();
    if (!plan) return;
    setBusy(true);
    try {
      await api.post("/api/groups/regroup", {
        max_size: plan.max_size,
        method: plan.method,
        prefix: plan.prefix,
        profile: plan.profile,
        seed: plan.seed,
        group_ids: groupIds,
        confirm: true,
      });
      toast("ok", `Створено ${plan.groups.length} груп. Усі STOPPED — запуск кнопкою START / START ALL.`);
      onDone();
      onClose();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const stale = !!plan && (plan.max_size !== maxSize || plan.method !== method || plan.prefix !== prefix || plan.profile !== profile);

  return (
    <Modal
      title={groupIds.length ? `Перегрупувати: ${groupNames.join(", ")}` : "Перегрупувати всі групи"}
      wide
      onClose={busy ? () => {} : onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Скасувати
          </button>
          <button className="btn" disabled={busy} onClick={() => calc(true)}>
            {plan && method === "random" ? "Перемішати ще раз" : "Порахувати"}
          </button>
          <button
            className="btn primary"
            disabled={busy || (when === "now" && (!plan || stale || plan.blockers.length > 0))}
            onClick={apply}
          >
            {when === "after" ? "Перегрупувати після угод" : "Перегрупувати"}
          </button>
        </>
      }
    >
      {error && <div className="alert err">{error}</div>}
      <div className="row wrap">
        <div className="seg">
          <button className={when === "after" ? "on" : ""} onClick={() => setWhen("after")}>
            Після поточних угод
          </button>
          <button className={when === "now" ? "on" : ""} onClick={() => setWhen("now")}>
            Зараз (групи зупинені)
          </button>
        </div>
        {when === "after" && (
          <label className="small muted row">
            Старт нових груп з інтервалом
            <select className="input small" value={interval} onChange={(e) => setInterval_(Number(e.target.value))}>
              {[
                [0, "одразу (по 3 с)"],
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
        )}
      </div>
      {when === "after" && (
        <div className="alert">
          Групи <b>доторговують поточну угоду</b> і не відкривають нову. Коли закінчать усі, дашборд перегрупує accounts за поточними балансами
          (план нижче — орієнтовний, баланси ще зміняться) і запустить нові групи по черзі. Скасувати можна кнопкою «Скасувати перегрупування»;
          групи, що вже зупинились, тоді стартують знову.
        </div>
      )}
      <div className="row wrap">
        <label className="small muted row">
          Макс. у групі
          <select className="input small" value={maxSize} onChange={(e) => setMaxSize(Number(e.target.value))}>
            {[2, 3, 4, 5].map((n) => (
              <option key={n} value={n}>
                {n}
              </option>
            ))}
          </select>
        </label>
        <div className="seg">
          <button className={method === "balance" ? "on" : ""} onClick={() => setMethod("balance")}>
            За балансом
          </button>
          <button className={method === "random" ? "on" : ""} onClick={() => setMethod("random")}>
            Випадково
          </button>
        </div>
        <label className="small muted row">
          Префікс
          <input className="input small" value={prefix} onChange={(e) => setPrefix(e.target.value)} />
        </label>
        <label className="small muted row">
          Профіль
          <select className="input small" value={profile} onChange={(e) => setProfile(e.target.value)}>
            {profiles.map((p) => (
              <option key={p}>{p}</option>
            ))}
          </select>
        </label>
      </div>
      <details className="hint">
        <summary>Як це працює</summary>
        <p>
          {groupIds.length
            ? `Accounts лише з груп ${groupNames.join(", ")} розподіляються наново; інші групи працюють далі і не змінюються. Зупиненими мають бути лише вибрані групи.`
            : "Усі enabled accounts розподіляються наново; поточні групи буде замінено. Зупиненими мають бути всі групи."}{" "}
          Групи рівного розміру (різниця не більше 1). «За балансом» ставить поруч accounts з близькими балансами — розмір угоди в групі рахується від
          найменшого. Відкритих позицій бути не повинно.
        </p>
      </details>
      {plan && (
        <>
          {stale && <div className="alert warn">Параметри змінились — натисніть «Порахувати».</div>}
          {when === "now" && plan.blockers.length > 0 && (
            <div className="alert err">
              {plan.blockers.map((b) => (
                <div key={b}>{b}</div>
              ))}
              <button
                className="btn small warn"
                style={{ marginTop: 8 }}
                onClick={() => controls.stop(groupIds.length ? { groupIds, label: groupNames.join(", ") } : { all: true })}
              >
                {groupIds.length ? "STOP вибрані" : "STOP ALL"}
              </button>
            </div>
          )}
          <div className="alert ok">
            {plan.accounts} accounts → {plan.groups.length} груп ({plan.groups.map((g) => g.accounts.length).join("+")}), профіль «{plan.profile}».
            {plan.replaces.length > 0 && ` Замінить групи: ${plan.replaces.join(", ")}.`}
            {plan.keeps && plan.keeps.length > 0 && ` Без змін: ${plan.keeps.join(", ")}.`}
            {plan.disabled.length > 0 && ` Disabled без групи: ${plan.disabled.join(", ")}.`}
          </div>
          <table className="tbl compact">
            <thead>
              <tr>
                <th>Група</th>
                <th>Accounts</th>
                <th className="r">Мін. баланс</th>
              </tr>
            </thead>
            <tbody>
              {plan.groups.map((g) => (
                <tr key={g.name}>
                  <td>
                    <b>{g.name}</b>
                  </td>
                  <td className="small">{g.accounts.map((a) => `${a.name} (${usd(a.balance)})`).join(", ")}</td>
                  <td className="r mono">{usd(g.min_balance)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </Modal>
  );
}
