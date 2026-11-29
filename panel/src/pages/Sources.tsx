import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useRef, useState } from "react";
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
      <div className="flex flex-wrap gap-3">
        <div className="w-full sm:w-64"><Label>Name</Label><Input value={name} disabled={!!source} onChange={(e) => setName(e.target.value)} /></div>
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
      <div className="flex flex-wrap gap-2">
        <Button onClick={() => save.mutate()} disabled={!name}>Save</Button>
        <Button variant="outline" onClick={onDone}>Cancel</Button>
      </div>
    </CardBody>
  );
}

type ImportRow = { name: string; change: "created" | "updated" | "unchanged"; status: string;
  discovered?: { sitemaps?: number; seeds?: number; waiting_for_robots?: number }; discover_error?: string; warning?: string };
type ImportResult = { dry_run: boolean; sources: ImportRow[] };

/** Accepts the export format ({"version": 1, "sources": [...]}) or a bare list. */
function parseImport(text: string): unknown[] {
  let parsed: unknown;
  try { parsed = JSON.parse(text); } catch { throw new Error("not valid JSON"); }
  const list = Array.isArray(parsed) ? parsed : (parsed as { sources?: unknown })?.sources;
  if (!Array.isArray(list) || list.length === 0) throw new Error('expected a list of sources or {"sources": [...]}');
  return list;
}

function SourceImporter({ onDone }: { onDone: () => void }) {
  const qc = useQueryClient();
  const [text, setText] = useState("");
  const [discover, setDiscover] = useState(true);
  const [result, setResult] = useState<ImportResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const run = useMutation({
    mutationFn: (dryRun: boolean) =>
      api.post<ImportResult>("/api/admin/sources/import", {
        sources: parseImport(text) as never, dry_run: dryRun, discover: discover && !dryRun,
      }),
    onSuccess: (r) => {
      setResult(r); setError(null);
      if (!r.dry_run) { setText(""); setFileName(null); }  // done: nothing left to import twice
      if (!r.dry_run) { qc.invalidateQueries({ queryKey: ["sources"] }); qc.invalidateQueries({ queryKey: ["jobs"] }); }
    },
    onError: (e) => { setResult(null); setError(e instanceof ApiError || e instanceof Error ? e.message : String(e)); },
  });
  const fileInput = useRef<HTMLInputElement>(null);
  const [fileName, setFileName] = useState<string | null>(null);
  const readFile = async (f: File | undefined) => {
    if (!f) return;
    setText(await f.text()); setFileName(f.name); setResult(null); setError(null);
    if (fileInput.current) fileInput.current.value = "";  // the same file can be loaded again
  };
  return (
    <CardBody className="space-y-3 border-b border-line">
      <p className="text-sm text-muted">
        Paste or load a JSON file: a list of sources, each <code>{"{"}"name", "type", "status", "config"{"}"}</code>,
        or a file from Export. A source with the same name is replaced (a missing type or status keeps
        the current one); others are left as they are. All are checked first: if one is wrong,
        nothing is saved.
      </p>
      <div className="flex items-center gap-3">
        <input ref={fileInput} type="file" accept="application/json,.json" aria-label="Sources file"
          onChange={(e) => readFile(e.target.files?.[0])} className="hidden" />
        <Button variant="outline" size="sm" onClick={() => fileInput.current?.click()}>Load file...</Button>
        <span className="text-sm text-muted">{fileName ?? "or paste the JSON below"}</span>
      </div>
      <textarea className="h-48 w-full rounded-md border border-line bg-panel p-2 font-mono text-xs outline-none focus:border-accent"
        value={text} onChange={(e) => { setText(e.target.value); setFileName(null); setResult(null); }} aria-label="Sources JSON"
        placeholder='{"sources": [{"name": "shop", "config": {"sitemaps": ["https://shop.example/sitemap.xml"]}}]}' />
      <label className="flex items-center gap-2 text-sm">
        <input type="checkbox" checked={discover} onChange={(e) => setDiscover(e.target.checked)} />
        Start discovery on the active sources after importing
      </label>
      {error && <p className="text-sm text-bad">{error}</p>}
      {result && (
        <div className="text-sm">
          <div className="mb-1 font-medium">{result.dry_run ? "Check: this would change" : "Imported"}</div>
          <ul className="space-y-0.5">
            {result.sources.map((r) => (
              <li key={r.name}>
                <span className="font-mono">{r.name}</span>{" "}
                <Badge tone={r.change === "unchanged" ? "muted" : "ok"}>{r.change}</Badge>{" "}
                <span className="text-muted">{r.status}</span>
                {r.discovered && <span className="text-muted"> · queued {r.discovered.sitemaps ?? 0} sitemaps
                  {r.discovered.waiting_for_robots ? `, ${r.discovered.waiting_for_robots} domains wait for robots.txt` : ""}</span>}
                {r.discover_error && <span className="text-bad"> · {r.discover_error}</span>}
                {r.warning && <span className="text-warn"> · {r.warning}</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
      <div className="flex flex-wrap gap-2">
        <Button variant="outline" disabled={!text.trim() || run.isPending} onClick={() => run.mutate(true)}>Check</Button>
        <Button disabled={!text.trim() || run.isPending} onClick={() => run.mutate(false)}>Import</Button>
        <Button variant="outline" onClick={onDone}>Close</Button>
      </div>
    </CardBody>
  );
}

function exportSources(rows: SourceRow[]) {
  const body = { version: 1, sources: rows.map(({ name, type, status, config }) => ({ name, type, status, config })) };
  const url = URL.createObjectURL(new Blob([JSON.stringify(body, null, 2) + "\n"], { type: "application/json" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = `sources-${new Date().toISOString().slice(0, 10)}.json`;
  a.click();
  URL.revokeObjectURL(url);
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
  // functional update: several messages can land before a re-render (Discover all)
  const say = (name: string, text: string) => setMsg((m) => ({ ...m, [name]: text }));
  const [discoveringAll, setDiscoveringAll] = useState(false);
  const discover = useMutation({
    mutationFn: (name: string) =>
      api.post<{ sitemaps: number; seeds: number; waiting_for_robots: number }>(`/api/admin/sources/${encodeURIComponent(name)}/discover`),
    onSuccess: (r, name) => {
      const waiting = r.waiting_for_robots ? `; ${r.waiting_for_robots} domains wait for robots.txt, their sitemaps follow` : "";
      say(name, `queued ${r.sitemaps} sitemaps, ${r.seeds} seeds${waiting}`);
      qc.invalidateQueries({ queryKey: ["jobs"] }); },
    onError: (e, name) => say(name, e instanceof ApiError ? e.message : String(e)),
  });
  const thumbs = useMutation({
    mutationFn: (name: string) =>
      api.post<{ missing: number; queued: number }>("/api/admin/thumbnails/backfill", { source: name }),
    onSuccess: (r, name) => say(name, r.missing
      ? `queued ${r.queued} missing thumbnails (after the pages: images only use what pages leave)`
      : "no thumbnails missing for products with a price and a size"),
    onError: (e, name) => say(name, e instanceof ApiError ? e.message : String(e)),
  });
  // one after the other, so each message lands and the coordinator is not hit 20 times at once
  const discoverAll = async () => {
    setDiscoveringAll(true);
    try {
      for (const s of sources.data?.filter((x) => x.status === "active") ?? []) {
        await discover.mutateAsync(s.name).catch(() => undefined);
      }
    } finally { setDiscoveringAll(false); }
  };
  return (
    <>
      <PageTitle title="Sources" subtitle="Where URLs come from: sitemaps, seeds and which pages count as products"
        action={admin && (
          <div className="flex flex-wrap gap-2">
            <Button variant="outline" disabled={discoveringAll || !sources.data?.some((s) => s.status === "active")}
              onClick={discoverAll}>{discoveringAll ? "Discovering..." : "Discover all active"}</Button>
            <Button variant="outline" disabled={!sources.data?.length} onClick={() => exportSources(sources.data ?? [])}>Export</Button>
            <Button variant="outline" onClick={() => setEditing("__import__")}>Import</Button>
            <Button onClick={() => setEditing("__new__")}>New source</Button>
          </div>
        )} />
      <Card>
        {editing === "__new__" && <SourceEditor onDone={() => setEditing(null)} />}
        {editing === "__import__" && <SourceImporter onDone={() => setEditing(null)} />}
        {sources.data?.length === 0 && !editing ? <Empty>No sources yet.</Empty> : null}
        {sources.data?.map((s) => (
          <div key={s.name} className="border-b border-line last:border-0">
            {editing === s.name ? <SourceEditor source={s} onDone={() => setEditing(null)} /> : (
              <div className="flex flex-col gap-3 px-4 py-4 sm:flex-row sm:items-start sm:justify-between md:px-5">
                <div className="min-w-0">
                  <div className="flex items-center gap-2 font-medium">{s.name}
                    <Badge tone={s.status === "active" ? "ok" : s.status === "deferred" ? "warn" : "muted"}>{s.status}</Badge></div>
                  {s.status === "deferred" && <DeferralLine config={s.config} />}
                  <pre className="mt-2 max-h-32 overflow-auto text-xs text-muted">{JSON.stringify(s.config, null, 2)}</pre>
                  {msg[s.name] && <div className="mt-1 text-sm text-muted">{msg[s.name]}</div>}
                </div>
                {admin && (
                  <div className="flex shrink-0 flex-wrap gap-2">
                    <Button size="sm" variant="outline" onClick={() => setEditing(s.name)}>Edit</Button>
                    <Button size="sm" variant="outline" disabled={thumbs.isPending}
                      title="Fetch missing thumbnails of this source's products with a price and a size"
                      onClick={() => thumbs.mutate(s.name)}>Thumbnails</Button>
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
