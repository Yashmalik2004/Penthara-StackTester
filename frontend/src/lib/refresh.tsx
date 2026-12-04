import { createContext, useCallback, useContext, useState, type ReactNode } from "react";

const RefreshContext = createContext<{ signal: number; refresh: () => void }>({
  signal: 0,
  refresh: () => {},
});

export function RefreshProvider({ children }: { children: ReactNode }) {
  const [signal, setSignal] = useState(0);
  const refresh = useCallback(() => setSignal((s) => s + 1), []);
  return <RefreshContext.Provider value={{ signal, refresh }}>{children}</RefreshContext.Provider>;
}

export const useRefreshSignal = () => useContext(RefreshContext).signal;
export const useRefresh = () => useContext(RefreshContext).refresh;
