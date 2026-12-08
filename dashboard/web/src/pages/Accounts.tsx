import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { api, ApiError, type Account, type Group } from "../api";
import { useControls } from "../components/controls";
import { DepositDialog } from "../components/deposit";
import { ImportDialog } from "../components/importer";
import { RegroupDialog } from "../components/regroup";
import { UpdateProgress } from "../components/update";
import { Dot, Empty, Modal, WorkerBadge, useToast } from "../components/ui";
import { ago, pnlClass, shortAddr, usd } from "../format";
import { useResource } from "../live";

type TestStep = { step: string; ok: boolean; detail: string | null };
type TestResult = { ok: boolean; steps: TestStep[] };

const STEP_LABEL: Record<string, string> = {
  proxy: "Proxy",
  omni_login: "Omni connectivity / login",
  omni_registered: "Omni account registered",
  balance: "Balance",
};

type Filter = "all" | "problems" | "positions" | "running" | "stopped" | "invites";

const freeInvites = (a: Account) => (a.referral?.code && a.referral.max !== null ? a.referral.max - (a.referral.used ?? 0) : 0);
const bigUsd = (v: string | null | undefined) => {
  const n = v === null || v === undefined ? NaN : Number(v);
  return !Number.isFinite(n) ? "—" : n >= 1e6 ? `$${(n / 1e6).toFixed(2)}M` : `$${Math.round(n / 1e3)}k`;
};

function ReferralCell({ a }: { a: Account }) {
  const toast = useToast();
  const r = a.referral;
  if (!r) return <span className="muted small">—</span>;
  const free = freeInvites(a);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(r.code ?? "");
      toast("ok", `Скопійовано ${r.code}`);
    } catch {
      toast("err", "Не вдалося скопіювати");
    }
  };
  return (
    <div
      className="nowrap"
      title={[
        r.status ? `Статус: ${r.status}` : null,
        `Обсяг акаунта: ${bigUsd(r.own_volume)}`,
        `Обсяг рефералів: ${bigUsd(r.referred_volume)}`,
        r.referred_by ? `Сам зареєстрований за кодом ${r.referred_by}` : null,
      ]
        .filter(Boolean)
        .join("\n")}
    >
      {r.code ? (
        <>
          <button className="link mono small" title="Скопіювати" onClick={copy}>
            {r.code}
          </button>{" "}
          <span className={`small ${free > 0 ? "pos" : "muted"}`} title="Вільних запрошень з усіх">
            {free} з {r.max ?? "?"}
          </span>
        </>
      ) : (
        <span className="muted small">без коду{r.status && r.status !== "Unlocked" ? ` (${r.status})` : ""}</span>
      )}
      <div className="small faint">обсяг {bigUsd(r.own_volume)}</div>
    </div>
  );
}
const FILTERS: { key: Filter; label: string; test: (a: Account) => boolean }[] = [
  { key: "all", label: "Усі", test: () => true },
  {
    key: "problems",
    label: "Проблеми",
    test: (a) => !!a.last_error || a.registered === false || a.proxy_status === "failed" || a.proxy_ip_shared_with.length > 0,
  },
  { key: "positions", label: "Відкриті позиції", test: (a) => a.positions.length > 0 },
  { key: "running", label: "Група працює", test: (a) => ["running", "starting", "backoff"].includes(a.worker_status ?? "") },
  { key: "stopped", label: "Зупинені", test: (a) => !!a.group_id && !["running", "starting", "backoff"].includes(a.worker_status ?? "") },
  { key: "invites", label: "Вільні рефки", test: (a) => freeInvites(a) > 0 },
];

type SortKey = "name" | "group" | "points" | "ref" | "balance" | "upnl" | "realized";
const num = (v: string | number | null | undefined) => (v === null || v === undefined || v === "" ? -Infinity : Number(v));
const SORTS: Record<SortKey, (a: Account) => string | number> = {
  name: (a) => a.name,
  group: (a) => a.group_name ?? "~",
  points: (a) => num(a.points),
  ref: (a) => num(a.referral?.own_volume),
  balance: (a) => num(a.balance),
  upnl: (a) => (a.positions.length ? num(a.unrealized_pnl) : -Infinity),
  realized: (a) => num(a.realized_pnl),
};

type MenuItem = { label: string; run: () => void; danger?: boolean };

// One "⋯" button per row instead of eight: the actions open in a small menu.
function RowMenu({ items }: { items: MenuItem[] }) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent) => ref.current && !ref.current.contains(e.target as Node) && setOpen(false);
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, [open]);
  return (
    <div className="row-menu" ref={ref}>
      <button className="icon-btn small-icon" aria-label="Дії" onClick={() => setOpen((o) => !o)}>
        ⋯
      </button>
      {open && (
        <div className="menu-pop">
          {items.map((it) => (
            <button
              key={it.label}
              className={`menu-item ${it.danger ? "danger" : ""}`}
              onClick={() => {
                setOpen(false);
                it.run();
              }}
            >
              {it.label}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

export function Accounts() {
  const { data: accounts, reload } = useResource<Account[]>("/api/accounts", ["accounts", "groups", "workers"]);
  const { data: groups, reload: reloadGroups } = useResource<Group[]>("/api/groups", ["groups", "workers"]);
  const controls = useControls();
  const toast = useToast();
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [editing, setEditing] = useState<Account | "new" | null>(null);
  const [deleting, setDeleting] = useState<Account | null>(null);
  const [testResult, setTestResult] = useState<{ name: string; result: TestResult } | null>(null);
  const [proxySummary, setProxySummary] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [importing, setImporting] = useState(false);
  const [depositFor, setDepositFor] = useState<{ ids: number[]; label: string } | null>(null);

  const all = useMemo(() => accounts ?? [], [accounts]);
  const [filter, setFilter] = useState<Filter>("all");
  const counts = useMemo(() => Object.fromEntries(FILTERS.map((f) => [f.key, all.filter(f.test).length])), [all]);
  const [sort, setSort] = useState<{ key: SortKey; dir: 1 | -1 }>({ key: "name", dir: 1 });
  const list = useMemo(() => {
    const rows = all.filter(FILTERS.find((f) => f.key === filter)!.test);
    const val = SORTS[sort.key];
    return [...rows].sort((a, b) => {
      const x = val(a);
      const y = val(b);
      const c = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y), "uk", { numeric: true });
      return c * sort.dir;
    });
  }, [all, filter, sort]);
  const sortBy = (key: SortKey) =>
    setSort((s) => (s.key === key ? { key, dir: s.dir === 1 ? -1 : 1 } : { key, dir: key === "name" || key === "group" ? 1 : -1 }));
  const th = (key: SortKey, label: string, right = false) => (
    <th className={`sortable ${right ? "r" : ""} ${sort.key === key ? "sorted" : ""}`} onClick={() => sortBy(key)}>
      {label}
      <span className="sort-mark">{sort.key === key ? (sort.dir === 1 ? " ▲" : " ▼") : ""}</span>
    </th>
  );
  const selectedAccounts = list.filter((a) => selected.has(a.id));
  const selectedGroups = [...new Set(selectedAccounts.map((a) => a.group_id).filter((g): g is number => g !== null))];

  const toggle = (id: number) =>
    setSelected((s) => {
      const n = new Set(s);
      if (n.has(id)) n.delete(id);
      else n.add(id);
      return n;
    });

  const groupTarget = (ids: number[], label: string) => ({ groupIds: ids, label });

  const runTest = async (a: Account) => {
    setBusy(`test-${a.id}`);
    try {
      const result = await api.post<TestResult>(`/api/accounts/${a.id}/test`);
      setTestResult({ name: a.name, result });
    } catch (e) {
      toast("err", (e as Error).message);
    } finally {
      setBusy(null);
    }
  };

  const testAll = async () => {
    setBusy("proxies");
    try {
      const r = await api.post<{ total: number; ok: number; failed: number }>("/api/proxies/test-all");
      setProxySummary(`${r.ok} / ${r.total} OK${r.failed ? ` · ${r.failed} failed` : ""}`);
    } catch (e) {
      toast("err", (e as Error).message);
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="page">
      <div className="page-head">
        <h1>Accounts</h1>
        <div className="actions">
          {proxySummary && <span className={`badge ${proxySummary.includes("failed") ? "err" : "ok"}`}>{proxySummary}</span>}
          <button className="btn" disabled={busy === "proxies"} onClick={testAll}>
            {busy === "proxies" ? "Перевірка…" : "Перевірити проксі"}
          </button>
          <button className="btn" onClick={() => setImporting(true)}>
            Імпорт
          </button>
          <button className="btn primary" onClick={() => setEditing("new")}>
            Додати account
          </button>
        </div>
      </div>

      {selected.size > 0 && (
        <div className="selection-bar">
          <span>
            Обрано <b>{selected.size}</b> · груп {selectedGroups.length}
            {selectedAccounts.some((a) => !a.group_id) && " (деякі без групи)"}
          </span>
          <button className="btn small primary" disabled={!selectedGroups.length} onClick={() => controls.start(groupTarget(selectedGroups, "selected"))}>
            START
          </button>
          <button className="btn small warn" disabled={!selectedGroups.length} onClick={() => controls.stop(groupTarget(selectedGroups, "selected"))}>
            STOP
          </button>
          <button className="btn small" disabled={!selectedGroups.length} onClick={() => controls.restart(groupTarget(selectedGroups, "selected"))}>
            RESTART
          </button>
          <button className="btn small" onClick={() => setDepositFor({ ids: [...selected], label: `${selected.size} selected` })}>
            Deposit
          </button>
          <button className="btn small danger" onClick={() => controls.close({ accountIds: [...selected], label: `${selected.size} selected` })}>
            CLOSE
          </button>
          <button className="link" onClick={() => setSelected(new Set())}>
            очистити
          </button>
        </div>
      )}

      <UpdateProgress groups={groups} />
      <Groups section="main" groups={groups ?? []} accounts={all} reload={() => (reloadGroups(), reload())} />
      <Groups section="test" groups={groups ?? []} accounts={all} reload={() => (reloadGroups(), reload())} />

      <div className="chips">
        {FILTERS.map((f) => (
          <button key={f.key} className={`chip ${filter === f.key ? "on" : ""}`} onClick={() => setFilter(f.key)}>
            {f.label} <span className="chip-n">{counts[f.key]}</span>
          </button>
        ))}
      </div>

      <div className="card flush">
        {!all.length ? (
          <Empty>Ще немає accounts. Натисніть «Додати account».</Empty>
        ) : !list.length ? (
          <Empty>За цим фільтром нікого немає.</Empty>
        ) : (
          <div className="table-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th>
                    <input
                      type="checkbox"
                      aria-label="Обрати всі"
                      checked={selected.size === list.length}
                      onChange={(e) => setSelected(e.target.checked ? new Set(list.map((a) => a.id)) : new Set())}
                    />
                  </th>
                  {th("name", "Account")}
                  {th("group", "Група")}
                  {th("points", "Поінти", true)}
                  {th("ref", "Рефка")}
                  {th("balance", "Баланс", true)}
                  {th("upnl", "uPnL", true)}
                  {th("realized", "Realized", true)}
                  <th className="r">Поз.</th>
                  <th>Проксі</th>
                  <th>Синхр.</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {list.map((a) => {
                  const problem = a.last_error || (a.registered === false ? "не зареєстрований на Omni" : null);
                  return (
                    <tr key={a.id} className={problem ? "row-err" : !a.enabled ? "row-muted" : ""}>
                      <td>
                        <input type="checkbox" aria-label={`Обрати ${a.name}`} checked={selected.has(a.id)} onChange={() => toggle(a.id)} />
                      </td>
                      <td>
                        <div className="nowrap">
                          <b>{a.name}</b> {!a.enabled && <span className="badge muted">вимкнено</span>}
                        </div>
                        <div className="mono small faint">{shortAddr(a.address)}</div>
                      </td>
                      <td className="nowrap">
                        {a.group_name ?? <span className="muted">—</span>} {a.group_id && <WorkerBadge status={a.worker_status} />}
                      </td>
                      <td className="r mono" title="Поінти Omni, зароблені з моменту додавання в дашборд">
                        {a.points === null ? "—" : Number(a.points).toFixed(2)}
                      </td>
                      <td>
                        <ReferralCell a={a} />
                      </td>
                      <td className="r mono">{usd(a.balance)}</td>
                      <td className={`r mono ${pnlClass(a.unrealized_pnl)}`}>{a.positions.length ? usd(a.unrealized_pnl, true) : "—"}</td>
                      <td className={`r mono ${pnlClass(a.realized_pnl)}`}>{usd(a.realized_pnl, true)}</td>
                      <td className="r">{a.positions.length || "—"}</td>
                      <td
                        className="nowrap"
                        title={[
                          a.proxy_display,
                          a.proxy_ip ? `IP ${a.proxy_ip}` : null,
                          a.proxy_checked_at ? `перевірено ${ago(a.proxy_checked_at)}` : "не перевірено",
                          a.proxy_error,
                        ]
                          .filter(Boolean)
                          .join("\n")}
                      >
                        <Dot tone={a.proxy_status === "failed" || a.proxy_ip_shared_with.length ? "err" : a.proxy_status === "ok" ? "ok" : "muted"} />
                        <span className="small muted">
                          {a.proxy_status === "ok" && a.proxy_latency_ms ? `${a.proxy_latency_ms} ms` : a.proxy_status ?? "—"}
                        </span>
                        {a.proxy_ip_shared_with.length > 0 && (
                          <div className="small neg">IP спільний з {a.proxy_ip_shared_with.join(", ")}</div>
                        )}
                      </td>
                      <td>
                        <span className="small muted">{ago(a.last_sync)}</span>
                        {problem && (
                          <div className="small neg clamp" title={problem}>
                            {problem}
                          </div>
                        )}
                      </td>
                      <td className="r">
                        <RowMenu
                          items={[
                            ...(a.group_id
                              ? [
                                  { label: `START ${a.group_name}`, run: () => controls.start(groupTarget([a.group_id!], `група ${a.group_name}`)) },
                                  { label: `STOP ${a.group_name}`, run: () => controls.stop(groupTarget([a.group_id!], `група ${a.group_name}`)) },
                                  { label: `RESTART ${a.group_name}`, run: () => controls.restart(groupTarget([a.group_id!], `група ${a.group_name}`)) },
                                ]
                              : []),
                            { label: "Deposit", run: () => setDepositFor({ ids: [a.id], label: a.name }) },
                            { label: busy === `test-${a.id}` ? "Перевірка…" : "Перевірити", run: () => runTest(a) },
                            { label: "Редагувати", run: () => setEditing(a) },
                            { label: "CLOSE позиції", run: () => controls.close({ accountIds: [a.id], label: a.name }), danger: true },
                            { label: "Видалити", run: () => setDeleting(a), danger: true },
                          ]}
                        />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>


      {editing && (
        <AccountForm
          account={editing === "new" ? null : editing}
          groups={groups ?? []}
          onClose={() => setEditing(null)}
          onSaved={(r) => {
            setEditing(null);
            reload();
            if (r) setTestResult(r);
          }}
        />
      )}
      {importing && <ImportDialog onClose={() => setImporting(false)} onDone={() => (reload(), reloadGroups())} />}
      {depositFor && <DepositDialog
          accountIds={depositFor.ids}
          label={depositFor.label}
          addresses={Object.fromEntries(list.map((a) => [a.id, a.address]))}
          onClose={() => setDepositFor(null)}
        />}
      {deleting && <DeleteAccount account={deleting} onClose={() => setDeleting(null)} onDone={reload} />}
      {testResult && (
        <Modal title={`Test: ${testResult.name}`} onClose={() => setTestResult(null)}>
          <TestSteps result={testResult.result} />
        </Modal>
      )}
    </div>
  );
}

function TestSteps({ result }: { result: TestResult }) {
  return (
    <div className="progress-list">
      {result.steps.map((s) => (
        <div className="progress-item" key={s.step}>
          <span className={s.ok ? "pos" : "neg"}>{s.ok ? "✓" : "✗"}</span>
          <span>{STEP_LABEL[s.step] ?? s.step}</span>
          <span className="small muted">{s.detail}</span>
        </div>
      ))}
      <div className={`alert ${result.ok ? "ok" : "err"}`}>{result.ok ? "Account перевірено" : "Перевірка не пройдена"}</div>
    </div>
  );
}

function AccountForm({
  account,
  groups,
  onClose,
  onSaved,
}: {
  account: Account | null;
  groups: Group[];
  onClose: () => void;
  onSaved: (r: { name: string; result: TestResult } | null) => void;
}) {
  const [name, setName] = useState(account?.name ?? "");
  const [privkey, setPrivkey] = useState("");
  const [proxy, setProxy] = useState("");
  const [enabled, setEnabled] = useState(account?.enabled ?? true);
  const [groupId, setGroupId] = useState<number | "">(account?.group_id ?? "");
  const [error, setError] = useState<{ msg: string; field: string | null } | null>(null);
  const [busy, setBusy] = useState(false);

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      if (account) {
        await api.patch(`/api/accounts/${account.id}`, {
          name: name !== account.name ? name : null,
          privkey: privkey || null,
          proxy: proxy || null,
          enabled: enabled !== account.enabled ? enabled : null,
        });
        setPrivkey("");
        onSaved(null);
      } else {
        const r = await api.post<{ account: Account; test: TestResult }>("/api/accounts", {
          name,
          privkey,
          proxy,
          enabled,
          group_id: groupId === "" ? null : groupId,
        });
        setPrivkey("");
        onSaved({ name: r.account.name, result: r.test });
      }
    } catch (e) {
      const err = e as ApiError;
      setError({ msg: err.message, field: err.field });
      setBusy(false);
    }
  };

  return (
    <Modal
      title={account ? `Edit Account: ${account.name}` : "Add Account"}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Скасувати
          </button>
          <button className="btn primary" disabled={busy || !name || (!account && (!privkey || !proxy))} onClick={save}>
            {busy ? (account ? "Збереження…" : "Збереження і перевірка…") : "Save"}
          </button>
        </>
      }
    >
      <form className="form" autoComplete="off" onSubmit={(e) => e.preventDefault()}>
        {error && <div className="alert err">{error.msg}</div>}
        <label>
          Name
          <input className={`input ${error?.field === "name" ? "bad" : ""}`} value={name} onChange={(e) => setName(e.target.value)} placeholder="acc01" />
        </label>
        <label>
          Private Key {account && <span className="muted small">(збережений; введіть новий лише щоб замінити)</span>}
          <input
            className={`input mono ${error?.field === "privkey" ? "bad" : ""}`}
            type="password"
            autoComplete="new-password"
            spellCheck={false}
            value={privkey}
            onChange={(e) => setPrivkey(e.target.value)}
            placeholder={account ? "••••••••  (не змінювати)" : "0x…"}
          />
        </label>
        <label>
          Proxy {account && <span className="muted small">(поточний: {account.proxy_display ?? "—"})</span>}
          <input
            className={`input mono ${error?.field === "proxy" ? "bad" : ""}`}
            type="password"
            autoComplete="off"
            spellCheck={false}
            value={proxy}
            onChange={(e) => setProxy(e.target.value)}
            placeholder={account ? "не змінювати" : "http://user:pass@host:port або host:port:user:pass"}
          />
        </label>
        {!account && (
          <label>
            Група
            <select className="input" value={groupId} onChange={(e) => setGroupId(e.target.value === "" ? "" : Number(e.target.value))}>
              <option value="">— без групи —</option>
              {groups.map((g) => (
                <option key={g.id} value={g.id} disabled={g.status !== "stopped" && g.status !== "error"}>
                  {g.name}
                  {g.status !== "stopped" ? ` (${g.status})` : ""}
                </option>
              ))}
            </select>
          </label>
        )}
        <label className="check">
          <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} /> Enabled
        </label>
        <p className="muted small">
          Ключ і proxy шифруються на сервері (Fernet/PBKDF2, як у delta-farmer) і ніколи не повертаються у браузер. Після Save: validate → encrypt →
          save → test proxy → Omni login → verify.
        </p>
      </form>
    </Modal>
  );
}

function DeleteAccount({ account, onClose, onDone }: { account: Account; onClose: () => void; onDone: () => void }) {
  const [typed, setTyped] = useState("");
  const [error, setError] = useState<string | null>(null);
  const toast = useToast();
  const submit = async () => {
    try {
      await api.del(`/api/accounts/${account.id}`, { confirm: typed });
      toast("ok", `Account ${account.name} видалено`);
      onDone();
      onClose();
    } catch (e) {
      setError((e as Error).message);
    }
  };
  return (
    <Modal
      title={`Delete ${account.name}`}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Скасувати
          </button>
          <button className="btn danger" disabled={typed !== account.name} onClick={submit}>
            Delete
          </button>
        </>
      }
    >
      {error && <div className="alert err">{error}</div>}
      <p>
        Account і його зашифрований ключ буде видалено з dashboard. Кошти на Omni це не зачіпає. Введіть <code>{account.name}</code> для
        підтвердження:
      </p>
      <input className="input mono" value={typed} onChange={(e) => setTyped(e.target.value)} />
    </Modal>
  );
}

// MARK: Groups

function Groups({
  section,
  groups: allGroups,
  accounts,
  reload,
}: {
  section: "main" | "test";
  groups: Group[];
  accounts: Account[];
  reload: () => void;
}) {
  // main groups and strategy tests: a regroup of "all" never touches the test section
  const groups = allGroups.filter((g) => (g.section ?? "main") === section);
  const isTest = section === "test";
  const moveTo = async (ids: number[], to: "main" | "test") => {
    try {
      await api.post("/api/groups/section", { group_ids: ids, section: to });
      setPicked(new Set());
      reload();
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };
  const controls = useControls();
  const toast = useToast();
  const [newName, setNewName] = useState("");
  const [editing, setEditing] = useState<Group | null>(null);
  const [logFor, setLogFor] = useState<Group | null>(null);
  const [deleting, setDeleting] = useState<Group | null>(null);
  const [regrouping, setRegrouping] = useState<number[] | null>(null); // [] = all groups
  const [picked, setPicked] = useState<Set<number>>(new Set());
  const pickedIds = groups.filter((g) => picked.has(g.id)).map((g) => g.id);
  const togglePick = (id: number) =>
    setPicked((s) => {
      const n = new Set(s);
      if (n.has(id)) n.delete(id);
      else n.add(id);
      return n;
    });
  const pickedLabel = `${pickedIds.length} груп`;
  const byId = useMemo(() => new Map(accounts.map((a) => [a.id, a])), [accounts]);
  const [expanded, setExpanded] = useState<Set<number>>(new Set());
  const toggleExpanded = (id: number) =>
    setExpanded((s) => {
      const n = new Set(s);
      if (n.has(id)) n.delete(id);
      else n.add(id);
      return n;
    });
  const otherSection = isTest ? "main" : "test";
  const resetTest = async (ids: number[]) => {
    const names = groups.filter((g) => ids.includes(g.id)).map((g) => g.name).join(", ");
    if (!window.confirm(`Почати тест ${names} заново? Вся їхня статистика досі перейде в «Основні».`)) return;
    try {
      await api.post("/api/groups/test-reset", { group_ids: ids });
      toast("ok", `Тест ${names} почато заново`);
      setPicked(new Set());
      reload();
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };
  const moveLabel = isTest ? "Повернути в основні" : "Перенести в тестування";
  // apply the current profile without cutting a trade short: each group finishes its trade,
  // then starts again on its own (same as "Оновити після циклу", only for these groups)
  const running = (g: Group) => ["running", "starting", "backoff"].includes(g.status ?? "");
  const updateAfterTrade = async (ids: number[]) => {
    const chosen = groups.filter((g) => ids.includes(g.id) && running(g) && !g.draining);
    if (!chosen.length) {
      toast("err", "Немає запущених груп для оновлення");
      return;
    }
    const names = chosen.map((g) => g.name).join(", ");
    if (!window.confirm(`Оновити налаштування ${names} після поточної угоди? Кожна група доторгує угоду і стартує знову з поточним профілем.`)) return;
    try {
      const r = await api.post<{ result: string }[]>("/api/workers/update", {
        group_ids: chosen.map((g) => g.id),
        mode: "restart",
        interval_sec: 0,
      });
      const n = r.filter((x) => x.result === "draining").length;
      toast("ok", n ? `${n} груп доторговують угоду і перезапустяться` : "Групи перезапущено");
      setPicked(new Set());
      reload();
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };
  const needUpdate = groups.filter((g) => g.restart_required && running(g) && !g.draining);

  const queuedCount = groups.filter((g) => g.queued_at).length;
  const stopQueuedCount = groups.filter((g) => g.stop_queued_at).length;
  const cancelStopQueue = async () => {
    try {
      const r = await api.post<{ cancelled: number }>("/api/workers/stop-queue/cancel");
      toast("ok", `Чергу зупинок скасовано: ${r.cancelled} груп торгують далі`);
      reload();
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };
  const cancelQueue = async () => {
    try {
      const r = await api.post<{ cancelled: number }>("/api/workers/queue/cancel");
      toast("ok", `Чергу скасовано: ${r.cancelled} груп не буде запущено`);
      reload();
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  const create = async () => {
    try {
      await api.post("/api/groups", { name: newName });
      setNewName("");
      reload();
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  const toggleEnabled = async (g: Group) => {
    try {
      await api.patch(`/api/groups/${g.id}`, { enabled: !g.enabled });
      reload();
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };

  return (
    <div className="card">
      <div className="card-head">
        <h2>{isTest ? "Тестування нових стратегій" : "Групи"}</h2>
        <div className="row">
          {!isTest && (
            <>
              <input className="input small" placeholder="назва групи" value={newName} onChange={(e) => setNewName(e.target.value)} />
              <button className="btn small" disabled={!newName} onClick={create}>
                + Група
              </button>
              <button className="btn small" onClick={() => setRegrouping([])}>
                Перегрупувати всі
              </button>
            </>
          )}
          {needUpdate.length > 0 && (
            <button
              className="btn small"
              title="Групи з «restart required» доторговують поточну угоду і стартують з новими налаштуваннями"
              onClick={() => updateAfterTrade(needUpdate.map((g) => g.id))}
            >
              Оновити після угоди ({needUpdate.length})
            </button>
          )}
          {stopQueuedCount > 0 && (
            <button className="btn small warn" onClick={cancelStopQueue}>
              Скасувати чергу зупинок ({stopQueuedCount})
            </button>
          )}
          {queuedCount > 0 && (
            <button className="btn small warn" onClick={cancelQueue}>
              Скасувати чергу ({queuedCount})
            </button>
          )}
        </div>
      </div>
      {pickedIds.length > 0 && (
        <div className="selection-bar">
          <span>
            Обрано <b>{pickedIds.length}</b> груп
          </span>
          <button className="btn small primary" onClick={() => controls.start({ groupIds: pickedIds, label: pickedLabel })}>
            START
          </button>
          <button className="btn small warn" onClick={() => controls.stop({ groupIds: pickedIds, label: pickedLabel })}>
            STOP
          </button>
          <button className="btn small" onClick={() => updateAfterTrade(pickedIds)}>
            Оновити після угоди
          </button>
          <button className="btn small" onClick={() => setRegrouping(pickedIds)}>
            Перегрупувати вибрані
          </button>
          <button className="btn small" onClick={() => moveTo(pickedIds, otherSection)}>
            {moveLabel}
          </button>
          {isTest && (
            <button className="btn small" onClick={() => resetTest(pickedIds)}>
              Скинути статистику тесту
            </button>
          )}
          <button className="link" onClick={() => setPicked(new Set())}>
            очистити
          </button>
        </div>
      )}
      {!groups.length ? (
        <Empty>
          {isTest
            ? "Тут будуть групи для тестів стратегій. Перенесіть групу сюди через меню «⋯» → «Перенести в тестування»."
            : "Створіть групу і додайте в неї 2–5 accounts (або більше з group_size у Strategy)."}
        </Empty>
      ) : (
        <table className="tbl">
          <thead>
            <tr>
              <th>
                <input
                  type="checkbox"
                  aria-label="Обрати всі групи"
                  checked={pickedIds.length === groups.length}
                  onChange={(e) => setPicked(e.target.checked ? new Set(groups.map((g) => g.id)) : new Set())}
                />
              </th>
              <th>Група</th>
              <th>Accounts</th>
              <th>Стан</th>
              <th>Останнє</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {groups.map((g) => {
              const t = { groupIds: [g.id], label: `група ${g.name}` };
              const open = expanded.has(g.id);
              const members = g.accounts.map((m) => byId.get(m.id)).filter((a): a is Account => !!a);
              return (
                <Fragment key={g.id}>
                <tr
                  className={`clickable ${!g.enabled ? "row-muted" : ""} ${open ? "expanded" : ""}`}
                  onClick={(e) => {
                    // the row opens its accounts; buttons, menu and checkbox keep their own clicks
                    if ((e.target as HTMLElement).closest("button, input, a, .row-menu")) return;
                    toggleExpanded(g.id);
                  }}
                >
                  <td>
                    <input type="checkbox" aria-label={`Обрати ${g.name}`} checked={picked.has(g.id)} onChange={() => togglePick(g.id)} />
                  </td>
                  <td>
                    <b>{g.name}</b> {!g.enabled && <span className="badge muted">вимкнено</span>}
                    <div className="small faint">
                      {g.profile}
                      {isTest && g.test_since ? ` · тест з ${new Date(g.test_since * 1000).toLocaleString("uk-UA", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" })}` : ""}
                    </div>
                  </td>
                  <td className="small">{g.accounts.map((a) => (a.enabled ? a.name : `${a.name} (off)`)).join(" → ") || "—"}</td>
                  <td>
                    <WorkerBadge status={g.status} /> {g.restart_required && <span className="badge warn">restart required</span>}
                    {g.draining && <span className="badge warn">доторговує → {g.draining === "update" ? "оновлення" : g.draining === "stop" ? "стоп" : g.draining === "regroup" ? "перегрупування" : g.draining === "withdraw" ? "виведення" : "рестарт"}</span>}
                    {g.stop_queued_at && (
                      <span className="badge err">стоп о {new Date(g.stop_queued_at * 1000).toLocaleTimeString("uk-UA", { hour: "2-digit", minute: "2-digit" })}</span>
                    )}
                    {g.queued_at && (
                      <span className="badge warn">старт о {new Date(g.queued_at * 1000).toLocaleTimeString("uk-UA", { hour: "2-digit", minute: "2-digit" })}</span>
                    )}
                    {g.pid && <div className="small muted">pid {g.pid}</div>}
                    {g.restart_count > 0 && <div className="small muted">restarts: {g.restart_count}</div>}
                  </td>
                  <td className="small">
                    {g.last_error && (
                      <div className="neg clamp" title={g.last_error}>
                        {ago(g.last_error_at)}: {g.last_error} {g.exit_code !== null && `(exit ${g.exit_code})`}
                      </div>
                    )}
                    {g.last_success && (
                      <div className="muted clamp" title={g.last_success}>
                        ✓ {ago(g.last_success_at)}: {g.last_success}
                      </div>
                    )}
                  </td>
                  <td className="nowrap r">
                    <button className="btn xs primary" onClick={() => controls.start(t)}>
                      START
                    </button>
                    <button className="btn xs warn" onClick={() => controls.stop(t)}>
                      STOP
                    </button>
                    <button className="btn xs" onClick={() => setLogFor(g)}>
                      Лог
                    </button>
                    <RowMenu
                      items={[
                        ...(running(g) && !g.draining ? [{ label: "Оновити після угоди", run: () => updateAfterTrade([g.id]) }] : []),
                        { label: "RESTART", run: () => controls.restart(t) },
                        { label: moveLabel, run: () => moveTo([g.id], otherSection) },
                        ...(isTest ? [{ label: "Скинути статистику тесту", run: () => resetTest([g.id]) }] : []),
                        { label: "Склад групи", run: () => setEditing(g) },
                        { label: g.enabled ? "Вимкнути" : "Увімкнути", run: () => toggleEnabled(g) },
                        {
                          label: "CLOSE позиції",
                          run: () => controls.close({ accountIds: g.accounts.map((a) => a.id), label: `група ${g.name}` }),
                          danger: true,
                        },
                        { label: "Видалити групу", run: () => setDeleting(g), danger: true },
                      ]}
                    />
                  </td>
                </tr>
                {open && (
                  <tr className="sub-row">
                    <td />
                    <td colSpan={5}>
                      <table className="tbl compact sub-table">
                        <thead>
                          <tr>
                            <th>Account</th>
                            <th className="r">Баланс</th>
                            <th className="r">uPnL</th>
                            <th className="r">Realized</th>
                            <th className="r">Поз.</th>
                            <th>Проксі</th>
                            <th>Синхр.</th>
                          </tr>
                        </thead>
                        <tbody>
                          {members.map((a, i) => (
                            <tr key={a.id} className={a.last_error ? "row-err" : !a.enabled ? "row-muted" : ""}>
                              <td className="nowrap">
                                <span className="faint small">{i + 1}.</span> <b>{a.name}</b>
                                {!a.enabled && <span className="badge muted">вимкнено</span>}
                              </td>
                              <td className="r mono">{usd(a.balance)}</td>
                              <td className={`r mono ${pnlClass(a.unrealized_pnl)}`}>{a.positions.length ? usd(a.unrealized_pnl, true) : "—"}</td>
                              <td className={`r mono ${pnlClass(a.realized_pnl)}`}>{usd(a.realized_pnl, true)}</td>
                              <td className="r">{a.positions.length || "—"}</td>
                              <td className="nowrap">
                                <Dot tone={a.proxy_status === "failed" || a.proxy_ip_shared_with.length ? "err" : a.proxy_status === "ok" ? "ok" : "muted"} />
                                <span className="small muted">{a.proxy_latency_ms ? `${a.proxy_latency_ms} ms` : a.proxy_status ?? "—"}</span>
                              </td>
                              <td>
                                <span className="small muted">{ago(a.last_sync)}</span>
                                {a.last_error && (
                                  <div className="small neg clamp" title={a.last_error}>
                                    {a.last_error}
                                  </div>
                                )}
                              </td>
                            </tr>
                          ))}
                          <tr className="sub-total">
                            <td className="muted">Разом</td>
                            <td className="r mono">{usd(members.reduce((x, a) => x + Number(a.balance ?? 0), 0))}</td>
                            <td className="r mono">{usd(members.reduce((x, a) => x + (a.positions.length ? Number(a.unrealized_pnl ?? 0) : 0), 0), true)}</td>
                            <td className="r mono">{usd(members.reduce((x, a) => x + Number(a.realized_pnl ?? 0), 0), true)}</td>
                            <td colSpan={3} />
                          </tr>
                        </tbody>
                      </table>
                    </td>
                  </tr>
                )}
                </Fragment>
              );
            })}
          </tbody>
        </table>
      )}
      {editing && <MembersEditor group={editing} accounts={accounts} groups={groups} onClose={() => setEditing(null)} onSaved={reload} />}
      {logFor && <WorkerLog group={logFor} onClose={() => setLogFor(null)} />}
      {regrouping && (
        <RegroupDialog
          groupIds={regrouping}
          groupNames={groups.filter((g) => regrouping.includes(g.id)).map((g) => g.name)}
          onClose={() => setRegrouping(null)}
          onDone={() => (setPicked(new Set()), reload())}
        />
      )}
      {deleting && <DeleteGroup group={deleting} onClose={() => setDeleting(null)} onDone={reload} />}
    </div>
  );
}

function MembersEditor({
  group,
  accounts,
  groups,
  onClose,
  onSaved,
}: {
  group: Group;
  accounts: Account[];
  groups: Group[];
  onClose: () => void;
  onSaved: () => void;
}) {
  const [members, setMembers] = useState<number[]>(group.accounts.map((a) => a.id));
  const [error, setError] = useState<string | null>(null);
  const byId = new Map(accounts.map((a) => [a.id, a]));
  const groupName = new Map(groups.map((g) => [g.id, g.name]));
  const available = accounts.filter((a) => !members.includes(a.id));

  const move = (i: number, d: number) =>
    setMembers((m) => {
      const n = [...m];
      const j = i + d;
      if (j < 0 || j >= n.length) return m;
      [n[i], n[j]] = [n[j]!, n[i]!];
      return n;
    });

  const save = async () => {
    try {
      await api.put(`/api/groups/${group.id}/members`, { account_ids: members });
      onSaved();
      onClose();
    } catch (e) {
      setError((e as Error).message);
    }
  };

  return (
    <Modal
      title={`Accounts групи ${group.name}`}
      onClose={onClose}
      wide
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Скасувати
          </button>
          <button className="btn primary" onClick={save}>
            Зберегти
          </button>
        </>
      }
    >
      {error && <div className="alert err">{error}</div>}
      <div className="grid2">
        <div>
          <h4>У групі ({members.length})</h4>
          {members.map((id, i) => (
            <div className="member" key={id}>
              <span className="mono muted">{i + 1}.</span>
              <span>{byId.get(id)?.name}</span>
              <span className="spacer" />
              <button className="btn xs" onClick={() => move(i, -1)} aria-label="Вгору">
                ↑
              </button>
              <button className="btn xs" onClick={() => move(i, 1)} aria-label="Вниз">
                ↓
              </button>
              <button className="btn xs" onClick={() => setMembers((m) => m.filter((x) => x !== id))}>
                −
              </button>
            </div>
          ))}
        </div>
        <div>
          <h4>Доступні</h4>
          {available.map((a) => (
            <div className="member" key={a.id}>
              <span>{a.name}</span>
              {a.group_id && <span className="small muted">зараз у {groupName.get(a.group_id)}</span>}
              <span className="spacer" />
              <button className="btn xs" onClick={() => setMembers((m) => [...m, a.id])}>
                +
              </button>
            </div>
          ))}
        </div>
      </div>
      <p className="muted small">
        Один account може бути лише в одній групі. Без group_size група має містити 2–5 enabled accounts. Змінювати склад можна лише при
        зупиненому worker.
      </p>
    </Modal>
  );
}

function WorkerLog({ group, onClose }: { group: Group; onClose: () => void }) {
  const { data } = useResource<{ lines: string[] }>(`/api/workers/${group.id}/log?limit=400`, ["events"], 5000);
  return (
    <Modal title={`Worker log: ${group.name}`} onClose={onClose} wide>
      <pre className="log">{data?.lines.join("\n") || "Порожньо (worker ще не запускався в цій сесії)"}</pre>
    </Modal>
  );
}

function DeleteGroup({ group, onClose, onDone }: { group: Group; onClose: () => void; onDone: () => void }) {
  const [typed, setTyped] = useState("");
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    try {
      await api.del(`/api/groups/${group.id}`, { confirm: typed });
      onDone();
      onClose();
    } catch (e) {
      setError((e as Error).message);
    }
  };
  return (
    <Modal
      title={`Delete group ${group.name}`}
      onClose={onClose}
      footer={
        <>
          <button className="btn" onClick={onClose}>
            Скасувати
          </button>
          <button className="btn danger" disabled={typed !== group.name} onClick={submit}>
            Delete
          </button>
        </>
      }
    >
      {error && <div className="alert err">{error}</div>}
      <p>
        Accounts групи залишаться, але стануть без групи. Введіть <code>{group.name}</code>:
      </p>
      <input className="input mono" value={typed} onChange={(e) => setTyped(e.target.value)} />
    </Modal>
  );
}
