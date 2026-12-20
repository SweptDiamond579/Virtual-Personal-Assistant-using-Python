"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Bot, CalendarDays, FolderGit2, KeyRound, Laptop, Link2, Link2Off, Mail, MessageSquare, NotebookPen, Plug, Plus, Trash2 } from "lucide-react";
import { useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { DesktopPairing } from "@/components/DesktopPairing";
import { Button, Chip, ErrorNote, FieldLabel, LoadingRows, PageHeader, Panel, statusTone } from "@/components/ui";
import { del, get, post } from "@/lib/api";
import { dateTime } from "@/lib/format";

interface IntegrationInfo {
  id: string;
  name: string;
  implemented: boolean;
  status: string;
  account: string | null;
  auth: string;
  capabilities: string[];
  connected_at?: string | null;
  oauth?: boolean;
  configured?: boolean;
  last_error?: string | null;
  redirect_uri?: string;
  env?: string;
  feeds?: { id: string; label: string; host: string; status: string; last_error: string | null }[];
}

const ICONS: Record<string, typeof Plug> = {
  github: FolderGit2,
  smtp: Mail,
  desktop: Laptop,
  anthropic: Bot,
  google: CalendarDays,
  microsoft: Mail,
  notion: NotebookPen,
  slack: MessageSquare,
  ics: CalendarDays,
};

function OAuthConnect({ info }: { info: IntegrationInfo }) {
  const qc = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  if (info.status === "not_configured") {
    return (
      <div className="mt-3 space-y-1 text-xs text-ink-3">
        <p>
          Not configured on this server. Register your own OAuth app with {info.name.split(" ")[0]}, set{" "}
          <span className="font-mono text-ice">{info.env}</span> in the server environment and restart.
        </p>
        <p>
          Redirect URI to register: <span className="break-all font-mono text-ice">{info.redirect_uri}</span>
        </p>
      </div>
    );
  }
  if (info.status === "connected" || info.status === "error") {
    return (
      <div className="mt-3 space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs text-ink-2">
            Connected as <span className="font-mono text-ice">{info.account}</span> · {dateTime(info.connected_at)}
          </span>
          <Button
            variant="danger"
            className="ml-auto h-7 text-xs"
            icon={Link2Off}
            onClick={async () => {
              await del(`/api/integrations/oauth/${info.id}`);
              await qc.invalidateQueries({ queryKey: ["integrations"] });
            }}
          >
            Disconnect & delete tokens
          </Button>
        </div>
        {info.status === "error" && <p className="text-xs text-danger">Needs reconnecting: {info.last_error}</p>}
      </div>
    );
  }
  return (
    <div className="mt-3 space-y-2">
      <Button
        variant="primary"
        className="h-8 text-xs"
        icon={Link2}
        loading={busy}
        onClick={async () => {
          setBusy(true);
          setError(null);
          try {
            const { url } = await post<{ url: string }>(`/api/integrations/oauth/${info.id}/start`);
            window.location.assign(url); // the provider's consent screen; it redirects back here
          } catch (err) {
            setError(err);
            setBusy(false);
          }
        }}
      >
        Connect {info.name.split(" (")[0]}
      </Button>
      <ErrorNote error={error} />
    </div>
  );
}

function IcsFeeds({ info }: { info: IntegrationInfo }) {
  const qc = useQueryClient();
  const [label, setLabel] = useState("");
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const refresh = () => qc.invalidateQueries({ queryKey: ["integrations"] });
  return (
    <div className="mt-3 space-y-3">
      {info.feeds?.map((f) => (
        <div key={f.id} className="flex items-center gap-2 text-xs">
          <CalendarDays className="size-3.5 text-ink-3" aria-hidden />
          <span className="text-ink-2">{f.label}</span>
          <span className="font-mono text-ink-4">{f.host}</span>
          {f.status === "error" && <Chip tone="danger" title={f.last_error ?? undefined}>error</Chip>}
          <Button variant="ghost" className="ml-auto h-7 text-xs text-danger" icon={Trash2} onClick={async () => { await del(`/api/integrations/ics/${f.id}`); await refresh(); }}>
            Remove
          </Button>
        </div>
      ))}
      <form
        className="space-y-2"
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          setError(null);
          try {
            await post("/api/integrations/ics", { label, url });
            setLabel("");
            setUrl("");
            await refresh();
          } catch (err) {
            setError(err);
          } finally {
            setBusy(false);
          }
        }}
      >
        <p className="text-xs text-ink-3">
          Paste a calendar&apos;s secret iCal address (Google: Settings → &ldquo;Secret address in iCal format&rdquo;; Outlook: Publish calendar → ICS).
          The address is validated, stored encrypted and never shown again.
        </p>
        <div className="grid gap-2 sm:grid-cols-[8rem_1fr_auto]">
          <div>
            <FieldLabel htmlFor="ics-label">Label</FieldLabel>
            <input id="ics-label" className="field" value={label} onChange={(e) => setLabel(e.target.value)} placeholder="Work" />
          </div>
          <div>
            <FieldLabel htmlFor="ics-url">Feed URL</FieldLabel>
            <input id="ics-url" type="password" autoComplete="off" className="field font-mono" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://…/basic.ics" />
          </div>
          <Button type="submit" variant="primary" className="self-end" icon={Plus} loading={busy} disabled={!label || url.length < 12}>Add feed</Button>
        </div>
        <ErrorNote error={error} />
      </form>
    </div>
  );
}

function OAuthReturnNotice() {
  const params = useSearchParams();
  const connected = params.get("connected");
  const error = params.get("error");
  if (!connected && !error) return null;
  return (
    <p role="status" className={`mb-4 rounded-md border px-3 py-2 text-xs ${error ? "border-danger/40 text-danger" : "border-success/40 text-success"}`}>
      {error ? `Connection failed: ${error}` : `Connected ${connected}.`}
    </p>
  );
}

function GitHubConnect({ info }: { info: IntegrationInfo }) {
  const qc = useQueryClient();
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const refresh = () => qc.invalidateQueries({ queryKey: ["integrations"] });
  if (info.status === "connected") {
    return (
      <div className="mt-3 flex flex-wrap items-center gap-2">
        <span className="text-xs text-ink-2">Connected as <span className="font-mono text-ice">{info.account}</span> · {dateTime(info.connected_at)}</span>
        <Button variant="danger" className="ml-auto h-7 text-xs" icon={Link2Off} onClick={async () => { await del("/api/integrations/github"); await refresh(); }}>
          Revoke & delete token
        </Button>
      </div>
    );
  }
  return (
    <form
      className="mt-3 space-y-2"
      onSubmit={async (e) => {
        e.preventDefault();
        setBusy(true);
        setError(null);
        try {
          await post("/api/integrations/github", { token });
          setToken("");
          await refresh();
        } catch (err) {
          setError(err);
        } finally {
          setBusy(false);
        }
      }}
    >
      <p className="text-xs text-ink-3">
        Public repositories work without a token (rate-limited). For private repos, create a{" "}
        <span className="text-ice">fine-grained personal access token</span> with read-only Contents, Issues, Pull requests and Actions
        (add Issues: write only if you want JARVIS to open issues). The token is validated, encrypted at rest and never shown again.
      </p>
      <FieldLabel htmlFor="gh-token">Personal access token</FieldLabel>
      <div className="flex gap-2">
        <input id="gh-token" type="password" autoComplete="off" className="field font-mono" value={token} onChange={(e) => setToken(e.target.value)} placeholder="github_pat_…" />
        <Button type="submit" variant="primary" icon={KeyRound} loading={busy} disabled={token.length < 20}>Connect</Button>
      </div>
      <ErrorNote error={error} />
    </form>
  );
}

export default function Integrations() {
  const { data, isLoading } = useQuery({ queryKey: ["integrations"], queryFn: () => get<IntegrationInfo[]>("/api/integrations") });
  return (
    <>
      <PageHeader
        title="Integrations"
        description="Only real connections are shown as connected. Every credential is stored encrypted on the server and can be revoked here."
      />
      <Suspense fallback={null}>
        <OAuthReturnNotice />
      </Suspense>
      {isLoading ? <LoadingRows rows={5} /> : (
        <div className="grid gap-4 lg:grid-cols-2">
          {data?.map((i) => {
            const Icon = ICONS[i.id] ?? Plug;
            return (
              <Panel key={i.id} title={i.name} icon={Icon} actions={<Chip tone={statusTone(i.status)}>{i.status.replace("_", " ")}</Chip>} className={!i.implemented ? "opacity-70" : undefined}>
                <div className="text-xs text-ink-3">Auth: {i.auth}</div>
                <ul className="mt-2 flex flex-wrap gap-1.5">
                  {i.capabilities.map((c) => <li key={c}><Chip>{c}</Chip></li>)}
                </ul>
                {i.id === "github" && <GitHubConnect info={i} />}
                {i.id === "smtp" && i.status !== "connected" && (
                  <p className="mt-3 text-xs text-ink-3">Set <span className="font-mono text-ice">SMTP_HOST</span>, <span className="font-mono text-ice">SMTP_USERNAME</span>, <span className="font-mono text-ice">SMTP_PASSWORD</span> and <span className="font-mono text-ice">SMTP_FROM</span> in the server environment (e.g. a Gmail app password) and restart.</p>
                )}
                {i.id === "anthropic" && i.status !== "connected" && (
                  <p className="mt-3 text-xs text-ink-3">Set <span className="font-mono text-ice">ANTHROPIC_API_KEY</span> in the server environment and restart. Keys never reach the browser.</p>
                )}
                {i.id === "desktop" && <div className="mt-3"><DesktopPairing /></div>}
                {i.oauth && <OAuthConnect info={i} />}
                {i.id === "ics" && <IcsFeeds info={i} />}
                {!i.implemented && <p className="mt-3 text-xs text-ink-4">Not implemented in this beta. Shown so you know it is planned, not connected.</p>}
              </Panel>
            );
          })}
        </div>
      )}
    </>
  );
}
