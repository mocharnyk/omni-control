// Week result card (2026-12-04): a 1200x675 PNG of one awarded week (volume, points, $ per point)
// branded «Vari soft · Mocharnyk», drawn on a canvas in the browser, to download or copy for posting.
import { useEffect, useRef, useState } from "react";
import { Modal, useToast } from "./ui";

export type WeekCardData = {
  period: string;
  volume: number;
  points: number;
  perPoint: number;
};

const W = 1200;
const H = 675;
const MONTHS: Record<string, string> = {
  Jan: "01",
  Feb: "02",
  Mar: "03",
  Apr: "04",
  May: "05",
  Jun: "06",
  Jul: "07",
  Aug: "08",
  Sep: "09",
  Oct: "10",
  Nov: "11",
  Dec: "12",
};
const FONT = "Inter, 'Segoe UI', system-ui, -apple-system, sans-serif";

// «W51 Nov26-Dec02» -> { week: "W51", range: "26.11 — 02.12" }
function parsePeriod(p: string): { week: string; range: string } {
  const m = p.match(/^(W\d+)\s+([A-Z][a-z]{2})(\d{2})-([A-Z][a-z]{2})(\d{2})$/);
  if (!m) return { week: p, range: "" };
  const [, week = p, m1 = "", d1 = "", m2 = "", d2 = ""] = m;
  return { week, range: `${d1}.${MONTHS[m1] ?? "??"} — ${d2}.${MONTHS[m2] ?? "??"}` };
}

function fmtVolume(v: number): string {
  return v >= 1e6
    ? `$${(v / 1e6).toFixed(2)}M`
    : v >= 1e3
      ? `$${(v / 1e3).toFixed(1)}K`
      : `$${v.toFixed(0)}`;
}

function draw(c: HTMLCanvasElement, d: WeekCardData) {
  const g = c.getContext("2d");
  if (!g) return;
  c.width = W;
  c.height = H;

  // background: deep navy with two soft glows and a faint grid
  g.fillStyle = "#0b0e14";
  g.fillRect(0, 0, W, H);
  const glow = (x: number, y: number, r: number, color: string) => {
    const rg = g.createRadialGradient(x, y, 0, x, y, r);
    rg.addColorStop(0, color);
    rg.addColorStop(1, "rgba(11,14,20,0)");
    g.fillStyle = rg;
    g.fillRect(0, 0, W, H);
  };
  glow(1020, 90, 560, "rgba(94,234,212,0.20)");
  glow(120, 640, 520, "rgba(126,166,224,0.18)");
  g.strokeStyle = "rgba(255,255,255,0.035)";
  g.lineWidth = 1;
  for (let x = 0; x <= W; x += 60) {
    g.beginPath();
    g.moveTo(x + 0.5, 0);
    g.lineTo(x + 0.5, H);
    g.stroke();
  }
  for (let y = 0; y <= H; y += 60) {
    g.beginPath();
    g.moveTo(0, y + 0.5);
    g.lineTo(W, y + 0.5);
    g.stroke();
  }
  // rising arrow from the dates to the top right (decor only, not data)
  const pts: [number, number][] = [
    [40, 600],
    [180, 572],
    [290, 586],
    [420, 520],
    [530, 538],
    [680, 452],
    [790, 470],
    [930, 380],
    [1030, 396],
    [1150, 250],
  ];
  const line = g.createLinearGradient(40, 0, 1150, 0);
  line.addColorStop(0, "rgba(94,234,212,0)");
  line.addColorStop(1, "rgba(94,234,212,0.45)");
  g.strokeStyle = line;
  g.lineWidth = 4;
  g.lineJoin = "round";
  g.lineCap = "round";
  g.beginPath();
  pts.forEach(([x, y], i) => (i ? g.lineTo(x, y) : g.moveTo(x, y)));
  g.stroke();
  const [[px, py], [ex, ey]] = pts.slice(-2) as [[number, number], [number, number]];
  const ang = Math.atan2(ey - py, ex - px);
  g.fillStyle = "rgba(94,234,212,0.5)";
  g.beginPath();
  g.moveTo(ex + 6 * Math.cos(ang), ey + 6 * Math.sin(ang));
  g.lineTo(ex - 22 * Math.cos(ang - 0.45), ey - 22 * Math.sin(ang - 0.45));
  g.lineTo(ex - 22 * Math.cos(ang + 0.45), ey - 22 * Math.sin(ang + 0.45));
  g.closePath();
  g.fill();

  // brand
  const L = 72;
  g.textBaseline = "alphabetic";
  g.fillStyle = "#5eead4";
  g.beginPath();
  g.roundRect(L, 70, 14, 46, 4);
  g.fill();
  g.fillStyle = "#f4f7fb";
  g.font = `800 40px ${FONT}`;
  g.fillText("VARI SOFT", L + 30, 106);
  const brandW = g.measureText("VARI SOFT").width;
  g.fillStyle = "rgba(244,247,251,0.55)";
  g.font = `500 18px ${FONT}`;
  g.letterSpacing = "6px";
  g.fillText("MOCHARNYK", L + 30 + brandW + 22, 104);
  g.letterSpacing = "0px";

  // week number, top right
  const { week, range } = parsePeriod(d.period);
  g.fillStyle = "rgba(244,247,251,0.45)";
  g.font = `600 30px ${FONT}`;
  g.fillText(week, W - L - g.measureText(week).width, 106);

  // the results, centred: three cards
  const top = 205;
  const gap = 24;
  const boxW = (W - 2 * L - 2 * gap) / 3;
  const boxH = 230;
  const metrics: [string, string][] = [
    ["Volume", fmtVolume(d.volume)],
    ["Points", d.points.toFixed(2)],
    ["Price per point", `$${d.perPoint.toFixed(2)}`],
  ];
  g.textAlign = "center";
  metrics.forEach(([label, value], i) => {
    const x = L + i * (boxW + gap);
    g.fillStyle = "rgba(15,19,27,0.72)";
    g.strokeStyle = i === 1 ? "rgba(94,234,212,0.55)" : "rgba(255,255,255,0.10)";
    g.lineWidth = i === 1 ? 2 : 1;
    g.beginPath();
    g.roundRect(x, top, boxW, boxH, 22);
    g.fill();
    g.stroke();
    g.fillStyle = i === 1 ? "#5eead4" : "rgba(244,247,251,0.6)";
    g.font = `600 22px ${FONT}`;
    g.letterSpacing = "3px";
    g.fillText(label.toUpperCase(), x + boxW / 2, top + 74);
    g.letterSpacing = "0px";
    g.fillStyle = "#f4f7fb";
    let size = 76;
    g.font = `800 ${size}px ${FONT}`;
    while (g.measureText(value).width > boxW - 40 && size > 40) {
      size -= 2;
      g.font = `800 ${size}px ${FONT}`;
    }
    g.fillText(value, x + boxW / 2, top + 165);
  });
  g.textAlign = "left";

  // footer: the dates, small
  g.fillStyle = "rgba(244,247,251,0.55)";
  g.font = `500 22px ${FONT}`;
  g.fillText(range ? `Weekly result · ${range}` : "Weekly result", L, H - 56);
  g.fillStyle = "rgba(244,247,251,0.35)";
  g.font = `500 18px ${FONT}`;
  const note = "Omni · Variational";
  g.fillText(note, W - L - g.measureText(note).width, H - 58);
}

export function WeekCardButton({
  data,
  disabledReason,
}: {
  data: WeekCardData | null;
  disabledReason?: string;
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button
        className="btn small"
        disabled={!data}
        title={
          data ? "Згенерувати картинку з результатом тижня" : disabledReason
        }
        onClick={() => setOpen(true)}
      >
        🖼 Картка тижня
      </button>
      {open && data && (
        <WeekCardModal data={data} onClose={() => setOpen(false)} />
      )}
    </>
  );
}

function WeekCardModal({
  data,
  onClose,
}: {
  data: WeekCardData;
  onClose: () => void;
}) {
  const ref = useRef<HTMLCanvasElement>(null);
  const toast = useToast();
  useEffect(() => {
    let live = true;
    document.fonts.ready.then(
      () => live && ref.current && draw(ref.current, data),
    );
    if (ref.current) draw(ref.current, data);
    return () => {
      live = false;
    };
  }, [data]);

  const name = `vari-soft-${parsePeriod(data.period).week.toLowerCase()}.png`;
  const download = () => {
    const a = document.createElement("a");
    a.href = ref.current!.toDataURL("image/png");
    a.download = name;
    a.click();
  };
  const copy = () =>
    ref.current!.toBlob(async (blob) => {
      try {
        if (!blob) throw new Error("no image");
        await navigator.clipboard.write([
          new ClipboardItem({ "image/png": blob }),
        ]);
        toast("ok", "Картинку скопійовано");
      } catch {
        toast("err", "Браузер не дав скопіювати — скористайтесь «Завантажити»");
      }
    }, "image/png");

  return (
    <Modal
      title={`Картка тижня · ${data.period}`}
      onClose={onClose}
      wide
      footer={
        <>
          <button className="btn" onClick={copy}>
            Скопіювати
          </button>
          <button className="btn primary" onClick={download}>
            Завантажити PNG
          </button>
        </>
      }
    >
      <canvas
        ref={ref}
        style={{
          width: "100%",
          height: "auto",
          borderRadius: 12,
          display: "block",
        }}
      />
    </Modal>
  );
}
