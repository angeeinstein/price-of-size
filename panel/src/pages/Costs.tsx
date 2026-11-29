import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { PageTitle } from "@/components/Layout";
import { Card, CardBody, CardHeader, Stat } from "@/components/ui/card";
import { Empty, Table, Td, Th, Tr } from "@/components/ui/table";
import { api } from "@/lib/api";

type Costs = {
  days: number;
  per_day: { day: string; cost_usd: number; calls: number }[];
  per_stage: {
    stage: string; model: string; batch: boolean; calls: number;
    input_tokens: number; output_tokens: number; cache_read_tokens: number; cost_usd: number;
  }[];
  month: { state: string; spent_usd: number; hard_cap_usd: number; daily_allowance_usd: number };
};

const usd = (v: number) => `$${v.toFixed(v < 10 ? 2 : 0)}`;
const num = (v: number) => v.toLocaleString();

function DayBars({ data }: { data: Costs["per_day"] }) {
  if (!data.length) return <Empty>No LLM calls in this period.</Empty>;
  const max = Math.max(...data.map((d) => d.cost_usd), 0.0001);
  const day = (d: string) => new Date(d).toLocaleDateString(undefined, { month: "short", day: "numeric" });
  return (
    <div>
      <div className="flex h-32 items-end gap-1" aria-label="LLM cost per day">
        {data.map((d) => (
          <div key={d.day} className="flex-1 rounded-t bg-accent/70" style={{ height: `${(d.cost_usd / max) * 100}%` }}
            title={`${day(d.day)}: ${usd(d.cost_usd)}, ${num(d.calls)} calls`} />
        ))}
      </div>
      <div className="mt-1 flex justify-between text-xs text-muted">
        <span>{day(data[0].day)}</span>
        <span>highest {usd(max)} / day</span>
        <span>{day(data[data.length - 1].day)}</span>
      </div>
    </div>
  );
}

export function CostsPage() {
  const [days, setDays] = useState(30);
  const q = useQuery({ queryKey: ["costs", days], queryFn: () => api.get<Costs>(`/api/panel/costs?days=${days}`) });
  const c = q.data;
  const total = c?.per_stage.reduce((a, s) => a + s.cost_usd, 0) ?? 0;
  const calls = c?.per_stage.reduce((a, s) => a + s.calls, 0) ?? 0;
  const tone = c?.month.state === "exhausted" ? "bad" : c?.month.state === "warn" ? "warn" : "ok";
  return (
    <>
      <PageTitle title="Costs" subtitle="What the Claude API costs: per day, per stage and model"
        action={
          <select value={days} onChange={(e) => setDays(Number(e.target.value))} aria-label="Period"
            className="h-9 rounded-md border border-line bg-panel px-2 text-sm">
            {[7, 30, 90, 365].map((d) => <option key={d} value={d}>last {d} days</option>)}
          </select>
        } />
      {!c ? <div className="text-muted">Loading…</div> : (
        <>
          <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
            <Stat label="This month" value={usd(c.month.spent_usd)} hint={`of ${usd(c.month.hard_cap_usd)} hard cap`} tone={tone} />
            <Stat label="Allowance today" value={usd(c.month.daily_allowance_usd)} hint="what is left, spread over the month" />
            <Stat label={`Last ${c.days} days`} value={usd(total)} hint={`${num(calls)} calls`} />
            <Stat label="Per day" value={usd(total / Math.max(c.per_day.length, 1))} hint="on days with calls" />
          </div>
          <Card className="mt-6">
            <CardHeader title="Cost per day" subtitle={`last ${c.days} days`} />
            <CardBody><DayBars data={c.per_day} /></CardBody>
          </Card>
          <Card className="mt-6">
            <CardHeader title="Per stage and model" subtitle="Batch calls cost half; cached input is cheaper still" />
            {c.per_stage.length === 0 ? <Empty>No LLM calls in this period.</Empty> : (
              <Table>
                <thead><tr>
                  <Th>Stage</Th><Th>Model</Th><Th>Mode</Th><Th className="text-right">Calls</Th>
                  <Th className="text-right">Input tokens</Th><Th className="text-right">Output tokens</Th>
                  <Th className="text-right">Cost</Th><Th className="text-right">Share</Th>
                </tr></thead>
                <tbody>
                  {c.per_stage.map((s) => (
                    <Tr key={`${s.stage}-${s.model}-${s.batch}`}>
                      <Td className="font-medium">{s.stage}</Td>
                      <Td className="font-mono text-xs">{s.model}</Td>
                      <Td>{s.batch ? "batch" : "direct"}</Td>
                      <Td className="text-right tabular-nums">{num(s.calls)}</Td>
                      <Td className="text-right tabular-nums">{num(s.input_tokens)}
                        {s.cache_read_tokens > 0 && <span className="text-muted"> ({num(s.cache_read_tokens)} cached)</span>}</Td>
                      <Td className="text-right tabular-nums">{num(s.output_tokens)}</Td>
                      <Td className="text-right tabular-nums">{usd(s.cost_usd)}</Td>
                      <Td className="text-right tabular-nums text-muted">{total ? `${Math.round((s.cost_usd / total) * 100)}%` : "–"}</Td>
                    </Tr>
                  ))}
                </tbody>
              </Table>
            )}
          </Card>
        </>
      )}
    </>
  );
}
