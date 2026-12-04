import { useEffect, useRef, useState } from "react";
import { api } from "./api";
import type { Job } from "./types";

/** Poll a background job until it completes or fails. */
export function useJob(jobId: string | null | undefined, onDone?: (job: Job) => void) {
  const [job, setJob] = useState<Job>();
  const [error, setError] = useState<Error>();
  const doneRef = useRef(onDone);
  doneRef.current = onDone;

  useEffect(() => {
    setJob(undefined);
    setError(undefined);
    if (!jobId) return;
    let stopped = false;
    let timer: number | undefined;
    const tick = async () => {
      try {
        const j = await api.job(jobId);
        if (stopped) return;
        setJob(j);
        setError(undefined);
        if (j.status === "completed" || j.status === "failed" || j.status === "cancelled") {
          doneRef.current?.(j);
          return;
        }
      } catch (e) {
        if (stopped) return;
        setError(e as Error);
      }
      timer = window.setTimeout(tick, 1500);
    };
    tick();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [jobId]);

  return { job, error };
}
