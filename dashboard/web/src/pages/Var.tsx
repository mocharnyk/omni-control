// VAR airdrop checklist (2026-12-01): every account has to register and sign the VAR Airdrop T&C in
// the Omni app (by hand, by the operator); the tick here only records that it was done.
import { useState } from "react";
import { api } from "../api";
import { Empty, useToast } from "../components/ui";
import { time } from "../format";
import { useResource } from "../live";

type Row = { id: number; name: string; address: string; group: string | null; at: number | null; by: string | null };

const DEADLINE = Date.UTC(2027, 1, 27); // 27.02.2027 00:00 UTC

export function Var() {
  const { data, reload } = useResource<Row[]>("/api/var-terms", ["var_terms", "accounts"], 60000);
  const toast = useToast();
  const [onlyTodo, setOnlyTodo] = useState(false);
  const [saving, setSaving] = useState<number | null>(null);

  const rows = data ?? [];
  const done = rows.filter((r) => r.at).length;
  const list = onlyTodo ? rows.filter((r) => !r.at) : rows;
  const daysLeft = Math.ceil((DEADLINE - Date.now()) / 86400000);

  const toggle = async (r: Row) => {
    setSaving(r.id);
    try {
      await api.put(`/api/var-terms/${r.id}`, { done: !r.at });
      reload();
    } catch (e) {
      toast("err", (e as Error).message);
    } finally {
      setSaving(null);
    }
  };
  const copy = async (address: string) => {
    try {
      await navigator.clipboard.writeText(address);
      toast("ok", "Адресу скопійовано");
    } catch {
      toast("err", "Не вдалося скопіювати");
    }
  };

  return (
    <div className="page">
      <div className="page-head">
        <h1>VAR дроп</h1>
        <div className="actions">
          <label className="small">
            <input type="checkbox" checked={onlyTodo} onChange={(e) => setOnlyTodo(e.target.checked)} /> лише не зроблені
          </label>
        </div>
      </div>

      <div className="kv positions-total">
        <div>
          <span>Прийняли T&amp;C</span>
          <b className={done === rows.length && rows.length ? "pos" : ""}>
            {done} з {rows.length}
          </b>
        </div>
        <div>
          <span>Лишилось</span>
          <b className={rows.length - done ? "neg" : "pos"}>{rows.length - done}</b>
        </div>
        <div>
          <span>Дедлайн 27.02.2027</span>
          <b>{daysLeft > 0 ? `${daysLeft} дн.` : "минув"}</b>
        </div>
      </div>

      <div className="card flush">
        {!data ? (
          <div className="muted" style={{ padding: 16 }}>
            Завантаження…
          </div>
        ) : !list.length ? (
          <Empty>{onlyTodo ? "Усі акаунти прийняли T&C 🎉" : "Акаунтів немає"}</Empty>
        ) : (
          <div className="table-wrap">
            <table className="tbl compact">
              <thead>
                <tr>
                  <th>Прийняв</th>
                  <th>Account</th>
                  <th>Група</th>
                  <th>Адреса</th>
                  <th className="hide-sm">Коли</th>
                </tr>
              </thead>
              <tbody>
                {list.map((r) => (
                  <tr key={r.id} className={r.at ? "row-muted" : ""}>
                    <td>
                      <input
                        type="checkbox"
                        aria-label={`${r.name}: прийняв T&C`}
                        checked={!!r.at}
                        disabled={saving === r.id}
                        onChange={() => toggle(r)}
                        style={{ width: 18, height: 18 }}
                      />
                    </td>
                    <td>
                      <b>{r.name}</b>
                    </td>
                    <td className="muted">{r.group ?? "—"}</td>
                    <td>
                      <button className="link mono small" title="Скопіювати адресу" onClick={() => copy(r.address)}>
                        {r.address}
                      </button>
                    </td>
                    <td className="small muted hide-sm">{r.at ? `${time(r.at)}${r.by ? ` · ${r.by}` : ""}` : "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
      <p className="muted small">
        Реєстрацію й підпис VAR Airdrop Terms and Conditions робиш вручну в додатку Omni для кожної адреси; галочка тут лише відмічає, що
        це зроблено (в Omni нічого не надсилається). Хто підписав до першого cutoff (дату ще оголосять), отримає токени на TGE; хто пізніше,
        але до 27.02.2027 00:00 UTC, отримає їх у другій хвилі; після дедлайну алокація згорає.
      </p>
    </div>
  );
}
