import { BrowserRouter, Route, Routes } from "react-router";
import { AppLayout } from "@/components/layout/AppLayout";
import { ToastProvider } from "@/components/ui/toast";
import { HealthProvider } from "@/lib/health";
import { RefreshProvider } from "@/lib/refresh";
import { lazy, Suspense } from "react";
import { Skeleton } from "@/components/ui/feedback";

const Overview = lazy(() => import("@/pages/Overview"));
const Agents = lazy(() => import("@/pages/Agents"));
const NewExperiment = lazy(() => import("@/pages/NewExperiment"));
const Experiments = lazy(() => import("@/pages/Experiments"));
const ExperimentDetail = lazy(() => import("@/pages/ExperimentDetail"));
const Reports = lazy(() => import("@/pages/Reports"));
const Infrastructure = lazy(() => import("@/pages/Infrastructure"));
const Settings = lazy(() => import("@/pages/Settings"));
const NotFound = lazy(() => import("@/pages/NotFound"));

const page = (el: React.ReactNode) => <Suspense fallback={<Skeleton className="h-96" />}>{el}</Suspense>;

export default function App() {
  return (
    <RefreshProvider>
      <ToastProvider>
        <HealthProvider>
          <BrowserRouter>
            <Routes>
              <Route element={<AppLayout />}>
                <Route index element={page(<Overview />)} />
                <Route path="agents" element={page(<Agents />)} />
                <Route path="new" element={page(<NewExperiment />)} />
                <Route path="experiments" element={page(<Experiments />)} />
                <Route path="experiments/:id" element={page(<ExperimentDetail />)} />
                <Route path="reports" element={page(<Reports />)} />
                <Route path="infrastructure" element={page(<Infrastructure />)} />
                <Route path="settings" element={page(<Settings />)} />
                <Route path="*" element={page(<NotFound />)} />
              </Route>
            </Routes>
          </BrowserRouter>
        </HealthProvider>
      </ToastProvider>
    </RefreshProvider>
  );
}
