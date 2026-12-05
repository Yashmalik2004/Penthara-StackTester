import { KeyRound } from "lucide-react";
import type { ReactNode } from "react";
import { PageHeader } from "@/components/PageHeader";
import { Badge } from "@/components/ui/badge";
import { Card, CardBody, CardHeader } from "@/components/ui/card";
import { Callout, ErrorState, Skeleton } from "@/components/ui/feedback";
import { api } from "@/lib/api";
import { useApi } from "@/lib/hooks";

export default function Settings() {
  const s = useApi(api.settings, []);
  const d = s.data;
  const a = d?.analyzer;
  return (
    <>
      <PageHeader
        title="Settings"
        description="Effective control-plane configuration. Values are read from environment variables when the API starts; they are not editable here."
      />
      {s.error ? <ErrorState error={s.error} onRetry={s.reload} /> : null}
      {!d && s.loading ? <Skeleton className="h-80" /> : null}
      {d && a ? (
        <div className="grid gap-4 xl:grid-cols-2">
          <Card>
            <CardHeader title="AI agents" icon={<KeyRound className="size-4" />} />
            <CardBody className="space-y-3">
              <Item k="OPENAI_API_KEY">
                {d.openai_api_key_configured ? <Badge tone="good">Configured</Badge> : <Badge tone="warn">Not set</Badge>}
              </Item>
              <Item k="Planner model">{d.planner_model}</Item>
              <div className="pt-1 text-[11px] font-semibold uppercase tracking-wide text-ink-3">Resilience Analysis Agent</div>
              <Item k="Analyzer provider" env={a.env_vars.provider}>{a.provider} <SourceTag value={a.sources.provider} /></Item>
              <Item k="Analyzer model" env={a.env_vars.model}><Mono>{a.model ?? "—"}</Mono> <SourceTag value={a.sources.model} /></Item>
              <Item k="Analyzer temperature" env={a.env_vars.temperature}>{a.temperature ?? "—"} <SourceTag value={a.sources.temperature} /></Item>
              <Item k="LLM request timeout" env={a.env_vars.timeout_seconds}>{a.timeout_seconds != null ? `${a.timeout_seconds} s` : "—"} <SourceTag value={a.sources.timeout_seconds} /></Item>
              {!a.valid ? (
                <Callout tone="critical" title="Invalid Analyzer configuration">
                  {a.error} Analyses will fail until this is corrected and the backend is restarted.
                </Callout>
              ) : null}
              <p className="text-[12px] text-ink-3">
                Every analysis uses this configuration. The Resilience Analysis Agent runs only when explicitly started
                (Start Analysis in the dashboard, or <code>run_executor.py --analyze</code>). It is read from
                environment variables by the backend, so changes require a backend restart; it cannot be edited here.
                The API key is never sent to the browser.
              </p>
              {!d.openai_api_key_configured ? (
                <Callout tone="warn">
                  The Planner and Analyzer need an OpenAI key. Set it in the shell that starts the API, e.g.
                  <code className="mt-1 block font-mono text-xs text-ink">$env:OPENAI_API_KEY = "YOUR_OPENAI_API_KEY"</code>
                  Fault injection, metrics and resilience scoring work without it.
                </Callout>
              ) : null}
            </CardBody>
          </Card>
          <Card>
            <CardHeader title="Target stack" />
            <CardBody className="space-y-3">
              <Item k="Application API" env="STACKTESTER_API_BASE_URL"><Mono>{d.api_base_url}</Mono></Item>
              <Item k="Health check" env="STACKTESTER_HEALTHCHECK_URL"><Mono>{d.healthcheck_url}</Mono></Item>
              {Object.entries(d.proxy_api_map).map(([k, v]) => (
                <Item key={k} k={`Toxiproxy (${k})`} env={`STACKTESTER_TOXIPROXY_${k === "redis" ? "REDIS" : "POSTGRES"}_URL`}><Mono>{v}</Mono></Item>
              ))}
            </CardBody>
          </Card>
          <Card>
            <CardHeader title="Storage" />
            <CardBody className="space-y-3">
              <Item k="Project root" env="STACKTESTER_PROJECT_ROOT"><Mono>{d.project_root}</Mono></Item>
              <Item k="Dashboard data" env="STACKTESTER_DATA_DIR"><Mono>{d.data_dir}</Mono></Item>
              <Item k="RCA reports"><Mono>{d.reports_dir}</Mono></Item>
              <Item k="Compose project" env="STACKTESTER_COMPOSE_PROJECT"><Mono>{d.compose_project ?? "(from docker-compose.yml name)"}</Mono></Item>
              <Item k="Compose file">
                <Mono>{d.compose_file}</Mono> {d.compose_file_exists ? null : <Badge tone="warn">missing</Badge>}
              </Item>
            </CardBody>
          </Card>
          <Card>
            <CardHeader title="Limits & access" />
            <CardBody className="space-y-3">
              <Item k="Max fault duration">{d.max_duration_seconds} s</Item>
              <Item k="Cooldown between experiments" env="STACKTESTER_COOLDOWN_SECONDS">{d.cooldown_seconds} s</Item>
              <Item k="Recovery observation window" env="STACKTESTER_RECOVERY_WINDOW_SECONDS">{d.recovery_window_seconds} s</Item>
              <Item k="Pre-flight readiness timeout" env="STACKTESTER_PREFLIGHT_TIMEOUT_SECONDS">{d.preflight_timeout_seconds} s</Item>
              <Item k="Bandwidth probe payload" env="STACKTESTER_BANDWIDTH_PAYLOAD_BYTES">{d.bandwidth_probe_payload_bytes} bytes</Item>
              <Item k="Max Compose upload">{d.max_compose_kb} KB</Item>
              <Item k="CORS origins" env="STACKTESTER_CORS_ORIGINS"><Mono>{d.cors_origins.join(", ")}</Mono></Item>
              <Item k="Authentication"><Badge tone="neutral">Not implemented (local use only)</Badge></Item>
              <Item k="Control-plane version">{d.version}</Item>
            </CardBody>
          </Card>
        </div>
      ) : null}
    </>
  );
}

function Item({ k, env, children }: { k: string; env?: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-1 border-b border-line pb-2.5 text-[13px] last:border-0 last:pb-0 sm:flex-row sm:items-center sm:justify-between">
      <div>
        <div className="text-ink-2">{k}</div>
        {env ? <div className="font-mono text-[11px] text-ink-3">{env}</div> : null}
      </div>
      <div className="flex min-w-0 items-center gap-2 text-ink">{children}</div>
    </div>
  );
}

const Mono = ({ children }: { children: ReactNode }) => <span className="break-all font-mono text-xs">{children}</span>;

function SourceTag({ value }: { value: string | undefined }) {
  if (!value) return null;
  return <Badge tone={value === "env" ? "accent" : "neutral"}>{value === "env" ? "from env" : "default"}</Badge>;
}
