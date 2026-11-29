import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { PageTitle } from "@/components/Layout";
import { Card, CardBody, CardHeader } from "@/components/ui/card";
import { Empty } from "@/components/ui/table";
import { api, type SourceRow } from "@/lib/api";

type Scatter = {
  x: string;
  n: number;
  total: number;  // every product with a price and this scalar; n of them are drawn
  points: { id: string; t: string | null; s: string | null; p: number; x: number }[];
  fit: { slope: number; intercept: number } | null;
};

const SCALARS: Record<string, { label: string; unit: string }> = {
  mass: { label: "Mass", unit: "kg" },
  volume: { label: "Bounding-box volume", unit: "m³" },
  longest: { label: "Longest dimension", unit: "m" },
  charlen: { label: "Characteristic length (a·b·c)^⅓", unit: "m" },
};

const W = 900, H = 520, PAD = { l: 64, r: 16, t: 16, b: 48 };

function decades(lo: number, hi: number) {
  const out = [];
  for (let e = Math.floor(lo); e <= Math.ceil(hi); e++) out.push(e);
  return out;
}

function fmtPow(e: number) {
  if (e >= -2 && e <= 4) return String(10 ** e).replace(/\.0+$/, "");
  return `1e${e}`;
}

function LogLog({ data, unit }: { data: Scatter; unit: string }) {
  const lx = data.points.map((p) => Math.log10(p.x));
  const ly = data.points.map((p) => Math.log10(p.p));
  const [x0, x1] = [Math.floor(Math.min(...lx)), Math.ceil(Math.max(...lx)) || 1];
  const [y0, y1] = [Math.floor(Math.min(...ly)), Math.ceil(Math.max(...ly)) || 1];
  const sx = (v: number) => PAD.l + ((v - x0) / Math.max(x1 - x0, 1)) * (W - PAD.l - PAD.r);
  const sy = (v: number) => H - PAD.b - ((v - y0) / Math.max(y1 - y0, 1)) * (H - PAD.t - PAD.b);
  const fit = data.fit;
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="w-full" role="img" aria-label="Price against size, log-log">
      {decades(x0, x1).map((e) => (
        <g key={`x${e}`}>
          <line x1={sx(e)} x2={sx(e)} y1={PAD.t} y2={H - PAD.b} className="stroke-line" />
          <text x={sx(e)} y={H - PAD.b + 18} textAnchor="middle" className="fill-muted text-[11px]">{fmtPow(e)}</text>
        </g>
      ))}
      {decades(y0, y1).map((e) => (
        <g key={`y${e}`}>
          <line x1={PAD.l} x2={W - PAD.r} y1={sy(e)} y2={sy(e)} className="stroke-line" />
          <text x={PAD.l - 8} y={sy(e) + 4} textAnchor="end" className="fill-muted text-[11px]">{fmtPow(e)} €</text>
        </g>
      ))}
      <text x={(W + PAD.l) / 2} y={H - 8} textAnchor="middle" className="fill-muted text-xs">{unit} (log)</text>
      {data.points.map((p, i) => (
        <circle key={p.id} cx={sx(lx[i])} cy={sy(ly[i])} r={3} className="fill-accent/50">
          <title>{`${p.t ?? "?"} (${p.s ?? "?"}): ${p.p.toFixed(2)} €, ${p.x.toPrecision(3)} ${unit}`}</title>
        </circle>
      ))}
      {fit && (
        <line x1={sx(x0)} y1={sy(fit.intercept + fit.slope * x0)} x2={sx(x1)} y2={sy(fit.intercept + fit.slope * x1)}
          className="stroke-bad" strokeWidth={1.5} strokeDasharray="6 4" />
      )}
    </svg>
  );
}

export function ExplorerPage() {
  const [x, setX] = useState("mass");
  const [source, setSource] = useState("");
  const [limit, setLimit] = useState(5000);
  const sources = useQuery({ queryKey: ["sources"], queryFn: () => api.get<SourceRow[]>("/api/admin/sources") });
  const params = new URLSearchParams({ x, limit: String(limit), ...(source ? { source } : {}) });
  const q = useQuery({ queryKey: ["scatter", x, source, limit], queryFn: () => api.get<Scatter>(`/api/panel/scatter?${params}`) });
  const select = "h-8 rounded-md border border-line bg-panel px-2 text-sm";
  const scalar = SCALARS[x];
  return (
    <>
      <PageTitle title="Explorer" subtitle="Price against size, one point per product (canonical price, most trustworthy measurement)" />
      <Card>
        <CardHeader
          title={`Price vs. ${scalar.label.toLowerCase()}`}
          subtitle={q.data ? (q.data.n < q.data.total
            ? `${q.data.n.toLocaleString()} of ${q.data.total.toLocaleString()} products shown (a fixed sample)`
            : `${q.data.total.toLocaleString()} products`)
            + (q.data.fit ? ` · log-log slope ${q.data.fit.slope.toFixed(2)} over all ${q.data.total.toLocaleString()}` : "") : "…"}
          action={
            <div className="flex flex-wrap gap-2">
              <select value={source} onChange={(e) => setSource(e.target.value)} aria-label="Source" className={select}>
                <option value="">all sources</option>
                {sources.data?.filter((s) => s.status !== "deferred").map((s) => <option key={s.name} value={s.name}>{s.name}</option>)}
              </select>
              <select value={limit} onChange={(e) => setLimit(Number(e.target.value))} aria-label="Points shown" className={select}>
                {[2000, 5000, 20000].map((n) => <option key={n} value={n}>{n.toLocaleString()} points</option>)}
              </select>
              <select value={x} onChange={(e) => setX(e.target.value)} aria-label="Size scalar" className={select}>
                {Object.entries(SCALARS).map(([k, v]) => <option key={k} value={k}>{v.label}</option>)}
              </select>
            </div>
          }
        />
        <CardBody>
          {q.data && q.data.n > 0 ? <LogLog data={q.data} unit={scalar.unit} /> :
            <Empty>No products with a price and a plausible {scalar.label.toLowerCase()} yet.</Empty>}
        </CardBody>
      </Card>
      <Coverage x={x} source={source} unit={scalar.unit} label={scalar.label} />
    </>
  );
}

type CoverageData = { x: string; total: number; cells: { top: string | null; decade: number; n: number }[] };

function decadeLabel(e: number, unit: string) {
  const v = 10 ** e;
  const s = e >= -3 && e <= 4 ? String(v) : `1e${e}`;
  return `${s} ${unit}`;
}

/** Products per size decade and top-level category: where the data is thick, where
 *  thin, and which ends need other sources. Shading is logarithmic in the count. */
function Coverage({ x, source, unit, label }: { x: string; source: string; unit: string; label: string }) {
  const params = new URLSearchParams({ x, ...(source ? { source } : {}) });
  const q = useQuery({ queryKey: ["coverage", x, source], queryFn: () => api.get<CoverageData>(`/api/panel/coverage?${params}`) });
  const d = q.data;
  if (!d) return null;
  const decades = d.cells.map((c) => c.decade);
  const lo = Math.min(...decades), hi = Math.max(...decades);
  const cols = decades.length ? Array.from({ length: hi - lo + 1 }, (_, i) => lo + i) : [];
  const tops = [...new Set(d.cells.map((c) => c.top ?? "unclassified"))].sort((a, b) =>
    a === "unclassified" ? 1 : b === "unclassified" ? -1 : a.localeCompare(b));
  const count = new Map(d.cells.map((c) => [`${c.top ?? "unclassified"}|${c.decade}`, c.n]));
  const perDecade = cols.map((e) => d.cells.filter((c) => c.decade === e).reduce((a, c) => a + c.n, 0));
  const max = Math.max(...d.cells.map((c) => c.n), 1);
  const shade = (n: number) => (n ? 0.12 + 0.88 * (Math.log10(n + 1) / Math.log10(max + 1)) : 0);
  return (
    <Card className="mt-6">
      <CardHeader title={`Coverage by ${label.toLowerCase()}`}
        subtitle={`${d.total.toLocaleString()} products per size decade (columns) and top-level category (rows); empty cells are gaps`} />
      {!cols.length ? <Empty>No products yet.</Empty> : (
        <div className="overflow-x-auto p-4">
          <table className="text-xs">
            <thead>
              <tr>
                <th />
                {cols.map((e) => <th key={e} className="whitespace-nowrap px-1 pb-1 text-right font-normal text-muted">{decadeLabel(e, unit)}</th>)}
              </tr>
            </thead>
            <tbody>
              {tops.map((t) => (
                <tr key={t}>
                  <td className="max-w-[14rem] truncate pr-3 text-muted" title={t}>{t}</td>
                  {cols.map((e) => {
                    const n = count.get(`${t}|${e}`) ?? 0;
                    return (
                      <td key={e} className="p-0.5">
                        <div className={`h-6 min-w-[2.75rem] rounded px-1 text-right leading-6 tabular-nums ${shade(n) > 0.6 ? "text-white" : ""}`}
                          style={{ background: n ? `color-mix(in srgb, var(--accent) ${Math.round(shade(n) * 100)}%, transparent)` : undefined }}
                          title={`${t}, ${decadeLabel(e, unit)} to ${decadeLabel(e + 1, unit)}: ${n.toLocaleString()}`}>
                          {n ? n.toLocaleString() : <span className="text-line">·</span>}
                        </div>
                      </td>
                    );
                  })}
                </tr>
              ))}
              <tr>
                <td className="pr-3 pt-1 font-medium">all</td>
                {perDecade.map((n, i) => <td key={cols[i]} className="px-1 pt-1 text-right font-medium tabular-nums">{n.toLocaleString()}</td>)}
              </tr>
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}
