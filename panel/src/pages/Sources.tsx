import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { PageTitle } from "@/components/Layout";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardBody } from "@/components/ui/card";
import { Input, Label } from "@/components/ui/input";
import { Empty } from "@/components/ui/table";
import { api, ApiError, type SourceRow } from "@/lib/api";
import { useIsAdmin } from "@/lib/auth";

const EXAMPLE = `{
  "domains": ["www.example-shop.at"],
  "product_url_pattern": "/p/[^/]+-\\\\d+/?$",
  "sitemaps": [],
  "seeds": [],
  "priority": 0
}`;

function SourceEditor({ source, onDone }: { source?: SourceRow; onDone: () => void }) {
  const qc = useQueryClient();
  const [name, setName] = useState(source?.name ?? "");
  const [config, setConfig] = useState(source ? JSON.stringify(source.config, null, 2) : EXAMPLE);
  const [status, setStatus] = useState(source?.status ?? "active");
  const [type, setType] = useState(source?.type ?? "scraper");
  const [error, setError] = useState<string | null>(null);
  const save = useMutation({
    mutationFn: async () => {
      let parsed: unknown;
      try { parsed = JSON.parse(config); } catch { throw new Error("config is not valid JSON"); }
      return api.put(`/api/admin/sources/${encodeURIComponent(name)}`, { type, status, config: parsed as Record<string, unknown> });
    },
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["sources"] }); onDone(); },
    onError: (e) => setError(e instanceof ApiError || e instanceof Error ? e.message : String(e)),
  });
  return (
    <CardBody className="space-y-3 border-b border-line">
      <div className="flex gap-3">
        <div className="w-64"><Label>Name</Label><Input value={name} disabled={!!source} onChange={(e) => setName(e.target.value)} /></div>
        <div><Label>Type</Label>
          <select value={type} onChange={(e) => setType(e.target.value)} className="h-9 rounded-md border border-line bg-panel px-2 text-sm">
            {["scraper", "api"].map((t) => <option key={t}>{t}</option>)}
          </select>
        </div>
        <div><Label>Status</Label>
          <select value={status} onChange={(e) => setStatus(e.target.value)} className="h-9 rounded-md border border-line bg-panel px-2 text-sm">
            {["active", "paused", "disabled", "deferred"].map((s) => <option key={s}>{s}</option>)}
          </select>
        </div>
      </div>
      {status === "deferred" && (
        <p className="text-xs text-muted">
          Deferred: left out for now and never crawled, but kept so the analysis knows which shops are
          missing and why. Add to the config, e.g. <code>"deferred": {"{"}"reason": "bot_block", "note":
          "403 on robots.txt", "retry_with": "permission", "checked_on": "2026-11-28"{"}"}</code>. Reasons:
          bot_block, geo_block, needs_browser, no_sitemap, site_down, no_structured_data, other.
          Retry with: browser, egress_country, category_discovery, permission, dataset, later.
        </p>
      )}
      <div><Label>Config (JSON)</Label>
        <textarea className="h-48 w-full rounded-md border border-line bg-panel p-2 font-mono text-xs outline-none focus:border-accent"
          value={config} onChange={(e) => setConfig(e.target.value)} aria-label="Source config" /></div>
      {error && <p className="text-sm text-bad">{error}</p>}
      <div className="flex gap-2">
        <Button onClick={() => save.mutate()} disabled={!name}>Save</Button>
        <Button variant="outline" onClick={onDone}>Cancel</Button>
      </div>
    </CardBody>
  );
}

type Deferral = { reason?: string; note?: string; retry_with?: string; checked_on?: string };

function DeferralLine({ config }: { config: Record<string, unknown> }) {
  const d = (config.deferred ?? {}) as Deferral;
  const parts = [
    d.reason?.replace(/_/g, " "),
    d.note,
    d.retry_with && `retry with: ${d.retry_with.replace(/_/g, " ")}`,
    d.checked_on && `checked ${d.checked_on}`,
  ].filter(Boolean);
  return <div className="mt-1 text-sm text-warn">{parts.join(" · ")}</div>;
}

export function SourcesPage() {
  const admin = useIsAdmin();
  const qc = useQueryClient();
  const sources = useQuery({ queryKey: ["sources"], queryFn: () => api.get<SourceRow[]>("/api/admin/sources") });
  const [editing, setEditing] = useState<string | null>(null);
  const [msg, setMsg] = useState<Record<string, string>>({});
  const discover = useMutation({
    mutationFn: (name: string) =>
      api.post<{ sitemaps: number; seeds: number; waiting_for_robots: number }>(`/api/admin/sources/${encodeURIComponent(name)}/discover`),
    onSuccess: (r, name) => {
      const waiting = r.waiting_for_robots ? `; ${r.waiting_for_robots} domains wait for robots.txt, their sitemaps follow` : "";
      setMsg({ ...msg, [name]: `queued ${r.sitemaps} sitemaps, ${r.seeds} seeds${waiting}` });
      qc.invalidateQueries({ queryKey: ["jobs"] }); },
    onError: (e, name) => setMsg({ ...msg, [name]: e instanceof ApiError ? e.message : String(e) }),
  });
  return (
    <>
      <PageTitle title="Sources" subtitle="Where URLs come from: sitemaps, seeds and which pages count as products"
        action={admin && <Button onClick={() => setEditing("__new__")}>New source</Button>} />
      <Card>
        {editing === "__new__" && <SourceEditor onDone={() => setEditing(null)} />}
        {sources.data?.length === 0 && editing !== "__new__" ? <Empty>No sources yet.</Empty> : null}
        {sources.data?.map((s) => (
          <div key={s.name} className="border-b border-line last:border-0">
            {editing === s.name ? <SourceEditor source={s} onDone={() => setEditing(null)} /> : (
              <div className="flex items-start justify-between gap-4 px-5 py-4">
                <div className="min-w-0">
                  <div className="flex items-center gap-2 font-medium">{s.name}
                    <Badge tone={s.status === "active" ? "ok" : s.status === "deferred" ? "warn" : "muted"}>{s.status}</Badge></div>
                  {s.status === "deferred" && <DeferralLine config={s.config} />}
                  <pre className="mt-2 max-h-32 overflow-auto text-xs text-muted">{JSON.stringify(s.config, null, 2)}</pre>
                  {msg[s.name] && <div className="mt-1 text-sm text-muted">{msg[s.name]}</div>}
                </div>
                {admin && (
                  <div className="flex shrink-0 gap-2">
                    <Button size="sm" variant="outline" onClick={() => setEditing(s.name)}>Edit</Button>
                    <Button size="sm" disabled={s.status !== "active"} onClick={() => discover.mutate(s.name)}>Discover</Button>
                  </div>
                )}
              </div>
            )}
          </div>
        ))}
      </Card>
    </>
  );
}
