// "Update after the cycle": groups finish their current trade, then restart with the new settings,
// or (code update) the dashboard restarts itself once all are done and starts them again.
import { useState } from "react";
import { api, type Group, type UpdateStatus } from "../api";
import { useResource } from "../live";
import { Modal, useToast } from "./ui";

type Mode = "restart" | "update";

export function UpdateButton() {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button className="btn" onClick={() => setOpen(true)} title="Групи доторговують поточну угоду і перезапускаються з оновленням">
        Оновити після циклу
      </button>
      {open && <UpdateDialog onClose={() => setOpen(false)} />}
    </>
  );
}

function UpdateDialog({ onClose }: { onClose: () => void }) {
  const [mode, setMode] = useState<Mode>("restart");
  const [interval, setInterval_] = useState(120);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const toast = useToast();
  const submit = async () => {
    setBusy(true);
    try {
      const r = await api.post<{ result: string }[]>("/api/workers/update", { all: true, mode, interval_sec: mode === "update" ? interval : 0 });
      const n = r.filter((x) => x.result === "draining").length;
      toast("ok", n ? `${n} груп доторговують угоди` : mode === "update" ? "Активних груп немає — дашборд перезапускається" : "Активних груп немає");
      onClose();
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  };
  return (
    <Modal
      title="Оновити після циклу"
      onClose={busy ? () => {} : onClose}
      footer={
        <>
          <button className="btn" onClick={onClose} disabled={busy}>
            Скасувати
          </button>
          <button className="btn primary" onClick={submit} disabled={busy}>
            {busy ? "Надсилаю…" : "Почати"}
          </button>
        </>
      }
    >
      {error && <div className="alert err">{error}</div>}
      <p>
        Кожна група <b>доторговує поточну угоду</b> до кінця (позиції не закриваються достроково) і не відкриває нову. Група в паузі між
        угодами зупиняється одразу.
      </p>
      <label className="check">
        <input type="radio" name="update-mode" checked={mode === "restart"} onChange={() => setMode("restart")} />
        <span>
          <b>Застосувати нові налаштування</b>
          <br />
          <span className="small muted">Кожна група одразу після своєї угоди стартує знову з поточним профілем. Решта торгують далі.</span>
        </span>
      </label>
      <label className="check">
        <input type="radio" name="update-mode" checked={mode === "update"} onChange={() => setMode("update")} />
        <span>
          <b>Оновлення коду</b>
          <br />
          <span className="small muted">
            Чекає, поки доторгують <b>усі</b> групи, потім дашборд перезапускається з новим кодом і запускає ті самі групи. Можна піти — все
            станеться саме.
          </span>
        </span>
      </label>
      {mode === "update" && (
        <label className="row small">
          Після оновлення запускати групи з інтервалом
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
      <p className="small muted">Це може тривати до найдовшої угоди (зараз до ~3 год). До завершення можна натиснути «Скасувати оновлення».</p>
    </Modal>
  );
}

export function UpdateProgress({ groups }: { groups: Group[] | null }) {
  const { data, reload } = useResource<UpdateStatus>("/api/workers/update", ["groups", "workers"], 15000);
  const toast = useToast();
  if (!data) return null;
  const draining = Object.keys(data.draining).map(Number);
  if (!draining.length && !data.plan && !data.regroup && !data.restarting) return null;
  const name = (id: number) => groups?.find((g) => g.id === id)?.name ?? `#${id}`;
  const cancel = async () => {
    try {
      const r = await api.post<{ cancelled: number }>("/api/workers/update/cancel");
      toast("ok", `Скасовано: ${r.cancelled} груп торгують далі`);
      reload();
    } catch (e) {
      toast("err", (e as Error).message);
    }
  };
  if (data.restarting) {
    return (
      <div className="alert">
        <b>Усі групи доторгували.</b> Дашборд перезапускається з оновленням і запустить групи знову ({data.plan?.groups.length ?? 0}). Сторінка
        перепідключиться сама за ~15 с.
      </div>
    );
  }
  const rg = data.regroup;
  if (rg && rg.kind === "withdraw" && rg.running) {
    // "STOP now" stops the groups one by one, then the money moves (progress table on Ребаланс)
    const live = rg.groups.filter((g) => {
      const st = groups?.find((x) => x.id === g)?.status;
      return st === "running" || st === "starting" || st === "stopping";
    });
    const stopping = !!rg.stop_now && live.length > 0;
    return (
      <div className="alert">
        <div className="row">
          <span>
            {stopping ? (
              <>
                <b>Виведення:</b> зупинено {rg.groups.length - live.length} з {rg.groups.length} груп (по одній, з паузою). Ще торгують:{" "}
                {live.map(name).join(", ")}
              </>
            ) : (
              <>
                <b>Виведення:</b> кошти виводяться ({rg.groups.length} груп стоять). Прогрес по accounts — на сторінці «Ребаланс»; там же «Пауза» /
                «Скасувати решту». Після виведення групи стартують знову по черзі.
              </>
            )}
          </span>
        </div>
      </div>
    );
  }
  const total = data.plan ? data.plan.groups.length : data.regroup ? data.regroup.groups.length : draining.length;
  const done = total - draining.length;
  const modes = Object.values(data.draining);
  const stopOnly = !data.plan && modes.length > 0 && modes.every((m) => m === "stop");
  const title = data.plan
    ? "Оновлення після циклу (код)"
    : data.regroup
      ? data.regroup.kind === "withdraw"
        ? data.regroup.running
          ? "Виведення після угоди: кошти виводяться"
          : "Виведення після угоди"
        : "Перегрупування після угоди"
      : stopOnly
        ? "STOP після угоди"
        : "Оновлення після циклу (налаштування)";
  return (
    <div className="alert">
      <div className="row">
        <span>
          <b>{title}:</b> доторгували {done} з {total}.{" "}
          {draining.length > 0 && <span className="muted">Ще торгують: {draining.map(name).join(", ")}</span>}
        </span>
        <span className="spacer" />
        <button className="btn small warn" onClick={cancel}>
          {data.regroup
            ? data.regroup.kind === "withdraw"
              ? "Скасувати виведення"
              : "Скасувати перегрупування"
            : stopOnly
              ? "Скасувати STOP"
              : "Скасувати оновлення"}
        </button>
      </div>
    </div>
  );
}
