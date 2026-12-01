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
import { fmtAgo } from "@/lib/utils";

type Config = Record<string, unknown>;

const LIST_FIELDS = [
  { key: "sitemaps", label: "Sitemaps", hint: "One per line. Sitemap indexes are followed; robots.txt sitemaps of the domains below are added." },
  { key: "domains", label: "Domains", hint: "One per line, e.g. www.shop.example: its robots.txt sitemaps are used." },
  { key: "seeds", label: "Seed pages", hint: "One per line: pages fetched directly (optional)." },
  { key: "allow_domains", label: "Other allowed hosts", hint: "One per line: product pages on other hosts than the sitemap's (optional)." },
  { key: "listings", label: "Category pages", hint: "One per line, for shops without a sitemap: their links to products are fetched (needs a product URL pattern)." },
] as const;
const TEXT_FIELDS = [
  { key: "product_url_pattern", label: "Product URL pattern", hint: "Regular expression; sitemap URLs matching it are fetched as product pages (empty: all).", placeholder: "/p/[^/]+-\\d+/?$" },
  { key: "sitemap_url_pattern", label: "Child sitemap pattern", hint: "Regular expression; which child sitemaps of an index to follow (empty: all).", placeholder: "prod-de-AT_\\d+\\.xml$" },
  { key: "listing_url_pattern", label: "More category pages", hint: "Regular expression; links on category pages to follow as more category pages (subcategories, page 2).", placeholder: "/c/|[?&]page=\\d+" },
] as const;
const REASONS = ["bot_block", "geo_block", "needs_browser", "no_sitemap", "site_down", "no_structured_data", "other"];
const RETRY = ["browser", "egress_country", "category_discovery", "permission", "dataset", "later"];
const KNOWN = new Set([...LIST_FIELDS.map((f) => f.key), ...TEXT_FIELDS.map((f) => f.key),
  "priority", "sample_share", "sample_key_pattern", "state_attributes", "deferred"]);

const textarea = "w-full rounded-md border border-line bg-panel p-2 font-mono text-xs outline-none focus:border-accent";
const selectCls = "h-9 rounded-md border border-line bg-panel px-2 text-sm";

function asList(v: unknown): string { return Array.isArray(v) ? v.join("\n") : ""; }
function fromList(text: string): string[] { return text.split("\n").map((x) => x.trim()).filter(Boolean); }

/** The source config as form fields; keys the form does not know are kept as they are. */
function ScraperForm({ config, setConfig, deferred }: { config: Config; setConfig: (c: Config) => void; deferred: boolean }) {
  const set = (key: string, value: unknown) => {
    const next = { ...config };
    if (value === undefined || value === "" || (Array.isArray(value) && value.length === 0)) delete next[key];
    else next[key] = value;
    setConfig(next);
  };
  const d = (config.deferred ?? {}) as Record<string, string>;
  const setDeferral = (key: string, value: string) => {
    const nd = { ...d, [key]: value };
    if (!value) delete nd[key];
    set("deferred", Object.keys(nd).length ? nd : undefined);
  };
  const others = Object.keys(config).filter((k) => !KNOWN.has(k));
  return (
    <div className="space-y-3">
      <div className="grid gap-3 md:grid-cols-2">
        {LIST_FIELDS.map((f) => (
          <div key={f.key}><Label>{f.label}</Label>
            <textarea className={`${textarea} h-20`} aria-label={f.label} defaultValue={asList(config[f.key])}
              onBlur={(e) => set(f.key, fromList(e.target.value))} />
            <p className="mt-0.5 text-xs text-muted">{f.hint}</p>
          </div>
        ))}
        {TEXT_FIELDS.map((f) => (
          <div key={f.key}><Label>{f.label}</Label>
            <Input className="font-mono text-xs" aria-label={f.label} placeholder={f.placeholder}
              value={(config[f.key] as string) ?? ""} onChange={(e) => set(f.key, e.target.value)} />
            <p className="mt-0.5 text-xs text-muted">{f.hint}</p>
          </div>
        ))}
      </div>
      <div className="flex flex-wrap gap-3">
        <div className="w-32"><Label>Sample share</Label>
          <Input type="number" min={0.01} max={1} step={0.01} aria-label="Sample share" placeholder="all"
            value={(config.sample_share as number | undefined) ?? ""}
            onChange={(e) => set("sample_share", e.target.value === "" ? undefined : Number(e.target.value))} /></div>
        <div className="min-w-0 flex-1"><Label>Sample by (pattern, optional)</Label>
          <Input className="font-mono text-xs" aria-label="Sample key pattern" placeholder="-(\d{8})/?$ : the article number"
            value={(config.sample_key_pattern as string) ?? ""} onChange={(e) => set("sample_key_pattern", e.target.value)} /></div>
        <label className="flex items-center gap-2 self-end pb-2 text-sm" title="The page's state holds only this product (checked for Lagerhaus): read the sizes listed in it">
          <input type="checkbox" aria-label="Sizes from page state" checked={config.state_attributes === true}
            onChange={(e) => set("state_attributes", e.target.checked ? true : undefined)} />
          Sizes from page state
        </label>
        <div className="w-24"><Label>Priority</Label>
          <Input type="number" step={1} aria-label="Priority" value={(config.priority as number | undefined) ?? 0}
            onChange={(e) => set("priority", e.target.value === "" || Number(e.target.value) === 0 ? undefined : Math.trunc(Number(e.target.value)))} /></div>
      </div>
      {deferred && (
        <div className="rounded-md border border-warn/40 bg-warn/5 p-3">
          <p className="mb-2 text-xs text-muted">Deferred: never crawled, but kept so the analysis knows which shops are missing and why.</p>
          <div className="flex flex-wrap gap-3">
            <div><Label>Reason</Label>
              <select className={selectCls} aria-label="Reason" value={d.reason ?? ""} onChange={(e) => setDeferral("reason", e.target.value)}>
                <option value="">choose…</option>{REASONS.map((r) => <option key={r} value={r}>{r.replace(/_/g, " ")}</option>)}
              </select></div>
            <div><Label>Retry with</Label>
              <select className={selectCls} aria-label="Retry with" value={d.retry_with ?? ""} onChange={(e) => setDeferral("retry_with", e.target.value)}>
                <option value="">–</option>{RETRY.map((r) => <option key={r} value={r}>{r.replace(/_/g, " ")}</option>)}
              </select></div>
            <div><Label>Checked on</Label>
              <Input type="date" aria-label="Checked on" value={d.checked_on ?? ""} onChange={(e) => setDeferral("checked_on", e.target.value)} /></div>
            <div className="min-w-0 flex-1"><Label>Note</Label>
              <Input aria-label="Note" value={d.note ?? ""} onChange={(e) => setDeferral("note", e.target.value)} /></div>
          </div>
        </div>
      )}
      {others.length > 0 && <p className="text-xs text-muted">Also in the config (kept, edit as JSON): {others.join(", ")}</p>}
    </div>
  );
}

function SourceEditor({ source, onDone }: { source?: SourceRow; onDone: () => void }) {
  const qc = useQueryClient();
  const [name, setName] = useState(source?.name ?? "");
  const [config, setConfig] = useState<Config>(source?.config ?? {});
  const [status, setStatus] = useState(source?.status ?? "active");
  const [type, setType] = useState(source?.type ?? "scraper");
  const [asJson, setAsJson] = useState(type !== "scraper");
  const [json, setJson] = useState(JSON.stringify(config, null, 2));
  const [error, setError] = useState<string | null>(null);
  const parsed = (): Config => {
    if (!asJson) return config;
    let v: unknown;
    try { v = JSON.parse(json); } catch { throw new Error("config is not valid JSON"); }
    if (!v || typeof v !== "object" || Array.isArray(v)) throw new Error("config must be a JSON object");
    return v as Config;
  };
  const toggleJson = () => {
    setError(null);
    if (asJson) {
      try { setConfig(parsed()); setAsJson(false); } catch (e) { setError((e as Error).message); }
    } else { setJson(JSON.stringify(config, null, 2)); setAsJson(true); }
  };
  const save = useMutation({
    mutationFn: async () => api.put(`/api/admin/sources/${encodeURIComponent(name)}`, { type, status, config: parsed() }),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["sources"] }); onDone(); },
    onError: (e) => setError(e instanceof ApiError || e instanceof Error ? e.message : String(e)),
  });
  return (
    <CardBody className="space-y-3 border-b border-line bg-bg/40">
      <div className="flex flex-wrap items-end gap-3">
        <div className="w-full sm:w-64"><Label>Name</Label><Input value={name} disabled={!!source} onChange={(e) => setName(e.target.value)} placeholder="e.g. obi" /></div>
        <div><Label>Type</Label>
          <select value={type} onChange={(e) => { setType(e.target.value); if (e.target.value !== "scraper" && !asJson) toggleJson(); }} className={selectCls}>
            {["scraper", "api"].map((t) => <option key={t}>{t}</option>)}
          </select>
        </div>
        <div><Label>Status</Label>
          <select value={status} onChange={(e) => setStatus(e.target.value)} className={selectCls}>
            {["active", "paused", "disabled", "deferred"].map((s) => <option key={s}>{s}</option>)}
          </select>
        </div>
        {type === "scraper" && (
          <label className="ml-auto flex items-center gap-2 text-sm text-muted">
            <input type="checkbox" checked={asJson} onChange={toggleJson} /> Edit as JSON
          </label>
        )}
      </div>
      {asJson ? (
        <div><Label>Config (JSON)</Label>
          <textarea className={`${textarea} h-48`} value={json} onChange={(e) => setJson(e.target.value)} aria-label="Source config" /></div>
      ) : (
        <ScraperForm config={config} setConfig={setConfig} deferred={status === "deferred"} />
      )}
      {error && <p className="text-sm text-bad">{error}</p>}
      <div className="flex flex-wrap gap-2">
        <Button onClick={() => save.mutate()} disabled={!name || save.isPending}>Save</Button>
        <Button variant="outline" onClick={onDone}>Cancel</Button>
      </div>
    </CardBody>
  );
}

/** A readable line per config instead of its JSON (which stays one click away). */
function ConfigSummary({ config }: { config: Config }) {
  const list = (k: string) => (Array.isArray(config[k]) ? (config[k] as string[]) : []);
  const parts: [string, string][] = [];
  if (list("sitemaps").length) parts.push(["sitemaps", list("sitemaps").length === 1 ? list("sitemaps")[0] : `${list("sitemaps").length}`]);
  if (list("domains").length) parts.push(["domains", list("domains").join(", ")]);
  if (list("seeds").length) parts.push(["seeds", String(list("seeds").length)]);
  if (list("listings").length) parts.push(["category pages", String(list("listings").length)]);
  if (config.product_url_pattern) parts.push(["products", String(config.product_url_pattern)]);
  if (config.sitemap_url_pattern) parts.push(["child sitemaps", String(config.sitemap_url_pattern)]);
  if (config.sample_share) parts.push(["sample", `${Math.round(Number(config.sample_share) * 100)}%`]);
  if (config.priority) parts.push(["priority", String(config.priority)]);
  if (config.adapter) parts.push(["adapter", String(config.adapter)]);
  return (
    <div className="mt-2">
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs">
        {parts.map(([k, v]) => (
          <span key={k} className="min-w-0 max-w-full truncate"><span className="text-muted">{k}:</span> <span className="font-mono">{v}</span></span>
        ))}
      </div>
      <details className="mt-1 text-xs">
        <summary className="cursor-pointer text-muted hover:text-fg">config as JSON</summary>
        <pre className="mt-1 max-h-48 overflow-auto rounded bg-bg p-2 text-muted">{JSON.stringify(config, null, 2)}</pre>
      </details>
    </div>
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
      api.post<{ sitemaps: number; listings?: number; seeds: number; waiting_for_robots: number }>(`/api/admin/sources/${encodeURIComponent(name)}/discover`),
    onSuccess: (r, name) => {
      const waiting = r.waiting_for_robots ? `; ${r.waiting_for_robots} domains wait for robots.txt, their sitemaps follow` : "";
      const listings = r.listings ? `, ${r.listings} category pages` : "";
      say(name, `queued ${r.sitemaps} sitemaps${listings}, ${r.seeds} seeds${waiting}`);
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
                    <Badge tone={s.status === "active" ? "ok" : s.status === "deferred" ? "warn" : "muted"}>{s.status}</Badge>
                    {s.discovered_at && <span className="text-xs font-normal text-muted">discovered {fmtAgo(s.discovered_at)}</span>}</div>
                  {s.status === "deferred" && <DeferralLine config={s.config} />}
                  <ConfigSummary config={s.config} />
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
