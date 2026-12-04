import { AlertTriangle, Boxes, Network, RefreshCw } from "lucide-react";
import { PageHeader } from "@/components/PageHeader";
import { AppStatusBadge, ContainerBadge } from "@/components/status";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardBody, CardHeader } from "@/components/ui/card";
import { Callout, EmptyState, ErrorState, Skeleton } from "@/components/ui/feedback";
import { api } from "@/lib/api";
import { fmtRelative, fmtTime } from "@/lib/format";
import { useApi } from "@/lib/hooks";
import type { ComponentHealth, InfraParse } from "@/lib/types";

export default function Infrastructure() {
  const infra = useApi(api.infrastructure, [], { intervalMs: 15_000 });
  const d = infra.data;
  const compose = d?.compose;
  const health = d?.health;
  const byService = new Map(health?.components.map((c) => [c.service, c]) ?? []);
  const serviceNames = compose ? Object.keys(compose.services) : health?.components.map((c) => c.service) ?? [];

  return (
    <>
      <PageHeader
        title="Infrastructure"
        description="Services from docker-compose.yml, with Docker container state and application health shown as separate signals."
        actions={
          <Button size="sm" variant="outline" onClick={infra.reload} loading={infra.loading && !!d}>
            <RefreshCw className="size-3.5" /> Re-check
          </Button>
        }
      />
      {infra.error ? <ErrorState error={infra.error} onRetry={infra.reload} className="mb-4" /> : null}
      {!d && infra.loading ? <Skeleton className="h-96" /> : null}

      {d ? (
        <div className="space-y-4">
          <div className="grid gap-3 md:grid-cols-3">
            <Card className="px-4 py-3 text-[13px]">
              <div className="text-xs text-ink-3">Container state source</div>
              <div className="mt-1 text-ink">docker compose ps</div>
              <div className="mt-0.5 text-xs text-ink-3">{health!.docker.available ? "Available" : `Unavailable: ${health!.docker.reason}`}</div>
            </Card>
            <Card className="px-4 py-3 text-[13px]">
              <div className="text-xs text-ink-3">Application health source</div>
              <div className="mt-1 text-ink">HTTP checks (API /health, Toxiproxy /proxies)</div>
              <div className="mt-0.5 text-xs text-ink-3">Checked {fmtRelative(health!.checked_at)} · {fmtTime(health!.checked_at, true)}</div>
            </Card>
            <Card className="px-4 py-3 text-[13px]">
              <div className="text-xs text-ink-3">Active faults (Toxiproxy)</div>
              <div className="mt-1 text-ink">{health!.active_faults.length ? `${health!.active_faults.length} proxy(ies) affected` : "None detected"}</div>
              <div className="mt-0.5 text-xs text-ink-3">Toxics present or proxies disabled</div>
            </Card>
          </div>

          {health!.active_faults.length ? (
            <Callout tone="warn" icon={<AlertTriangle className="size-4 text-warn" />} title="Faults are currently active">
              <ul className="mt-1 space-y-0.5 font-mono text-xs">
                {health!.active_faults.map((f) => (
                  <li key={`${f.proxy_api}-${f.proxy}`}>
                    {f.proxy_api}/{f.proxy}: {f.enabled ? "" : "DISABLED "}
                    {f.toxics.map((t) => `${t.name} (${t.type})`).join(", ")}
                  </li>
                ))}
              </ul>
              <p className="mt-1.5 text-xs">If no experiment is running, a previous cleanup may have failed.</p>
            </Callout>
          ) : null}

          <Card>
            <CardHeader title="Services" description={d.compose_file} icon={<Boxes className="size-4" />} />
            {d.compose_error ? <Callout tone="warn" className="m-3">{d.compose_error}</Callout> : null}
            <div className="overflow-x-auto">
              <table className="w-full min-w-[900px] text-[13px]">
                <thead>
                  <tr className="border-b border-line text-left text-xs text-ink-3">
                    <th className="px-4 py-2 font-medium">Service</th>
                    <th className="px-3 py-2 font-medium">Container (Docker)</th>
                    <th className="px-3 py-2 font-medium">Application health</th>
                    <th className="px-3 py-2 font-medium">Depends on</th>
                    <th className="px-4 py-2 font-medium">Ports</th>
                  </tr>
                </thead>
                <tbody>
                  {serviceNames.map((name) => (
                    <ServiceRow key={name} name={name} compose={compose} comp={byService.get(name)} />
                  ))}
                </tbody>
              </table>
            </div>
          </Card>

          <Card>
            <CardHeader title="Toxiproxy proxies" description="Live state from each Toxiproxy control API" icon={<Network className="size-4" />} />
            <CardBody className="grid gap-4 md:grid-cols-2">
              {health!.components.filter((c) => c.kind === "proxy").map((c) => (
                <div key={c.id} className="rounded-md border border-line bg-panel-2 p-3">
                  <div className="mb-2 flex items-center justify-between">
                    <span className="text-[13px] font-medium text-ink">{c.name}</span>
                    <AppStatusBadge value={c.application.status} />
                  </div>
                  {c.application.proxies?.length ? (
                    c.application.proxies.map((p) => (
                      <div key={p.name} className="space-y-1 text-xs">
                        <div className="flex justify-between"><span className="text-ink-3">Proxy</span><span className="font-mono text-ink">{p.name}</span></div>
                        <div className="flex justify-between"><span className="text-ink-3">Enabled</span><span className="text-ink">{p.enabled ? "yes" : "no (partition)"}</span></div>
                        <div className="flex justify-between"><span className="text-ink-3">Listen → upstream</span><span className="font-mono text-ink-2">{p.listen} → {p.upstream}</span></div>
                        <div className="flex justify-between"><span className="text-ink-3">Toxics</span><span className="font-mono text-ink-2">{p.toxics.length ? p.toxics.map((t) => t.type).join(", ") : "none"}</span></div>
                      </div>
                    ))
                  ) : (
                    <p className="text-xs text-ink-3">{c.application.detail ?? "No proxy data."}</p>
                  )}
                </div>
              ))}
            </CardBody>
          </Card>
        </div>
      ) : null}
      {d && !serviceNames.length ? <EmptyState title="No services found" /> : null}
    </>
  );
}

function ServiceRow({ name, compose, comp }: { name: string; compose: InfraParse | null | undefined; comp?: ComponentHealth }) {
  const svc = compose?.services[name];
  const deps = compose?.dependency_graph.adjacency[name] ?? svc?.depends_on ?? [];
  const ports = comp?.container.published_ports.length ? comp.container.published_ports : svc?.ports ?? [];
  return (
    <tr className="border-b border-line align-top last:border-0">
      <td className="px-4 py-2.5">
        <div className="font-mono text-xs text-ink">{name}</div>
        <div className="mt-0.5 text-[11px] text-ink-3">{svc ? `${svc.role} · ${svc.image ?? `build ${svc.build}`}` : comp?.name}</div>
      </td>
      <td className="px-3 py-2.5">
        {comp ? (
          <>
            <ContainerBadge value={comp.container} />
            {comp.container.status_text ? <div className="mt-1 text-[11px] text-ink-3">{comp.container.status_text}</div> : null}
          </>
        ) : (
          <span className="text-xs text-ink-3">Not checked</span>
        )}
      </td>
      <td className="px-3 py-2.5">
        {comp ? (
          <>
            <AppStatusBadge value={comp.application.status} />
            <div className="mt-1 max-w-[280px] text-[11px] text-ink-3">
              {comp.application.detail}
              <div className="truncate" title={comp.application.source}>via {comp.application.source}</div>
            </div>
          </>
        ) : (
          <span className="text-xs text-ink-3">No application health check for this service</span>
        )}
      </td>
      <td className="px-3 py-2.5">
        {deps.length ? (
          <div className="flex flex-wrap gap-1">{deps.map((x) => <Badge key={x} className="font-mono">{x}</Badge>)}</div>
        ) : <span className="text-xs text-ink-3">—</span>}
      </td>
      <td className="px-4 py-2.5 font-mono text-xs text-ink-2">{ports.length ? ports.join(", ") : "—"}</td>
    </tr>
  );
}
