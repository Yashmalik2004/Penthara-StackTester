import { createContext, useContext, type ReactNode } from "react";
import { api } from "./api";
import { useApi, type AsyncState } from "./hooks";
import type { HealthSnapshot } from "./types";

interface HealthCtx {
  backend: AsyncState<{ status: string; version: string }>;
  infra: AsyncState<HealthSnapshot>;
}
const Ctx = createContext<HealthCtx | null>(null);

/** One shared poller for the control plane and infrastructure health. */
export function HealthProvider({ children }: { children: ReactNode }) {
  const backend = useApi(api.ping, [], { intervalMs: 10_000 });
  const infra = useApi(api.health, [], { intervalMs: 15_000, enabled: !backend.error });
  return <Ctx.Provider value={{ backend, infra }}>{children}</Ctx.Provider>;
}

export function useHealth(): HealthCtx {
  const v = useContext(Ctx);
  if (!v) throw new Error("useHealth outside HealthProvider");
  return v;
}
