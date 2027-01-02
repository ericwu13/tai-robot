import { useEffect, useState } from "preact/hooks";

/** A reply this late is given up, so a dead tunnel cannot stall the polling. */
const TIMEOUT_MS = 15_000;

export interface Poll<T> {
  /** The last good reply; a failure keeps it. */
  data: T | null;
  /** When it arrived (`Date.now()`). */
  at: number | null;
  failed: boolean;
  /** Loads again at once. */
  refresh: () => void;
}

/** Runs `start` while the tab is visible. What it returns stops it again. */
function useWhileVisible(start: () => () => void, deps: unknown[]) {
  useEffect(() => {
    let stop = () => {};
    const follow = () => {
      stop();
      stop = document.hidden ? () => {} : start();
    };
    follow();
    document.addEventListener("visibilitychange", follow);
    return () => {
      document.removeEventListener("visibilitychange", follow);
      stop();
    };
  }, deps);
}

/**
 * Loads now and then `everyMs` after each reply, so slow replies never pile up.
 * Paused while the tab is hidden; coming back loads at once.
 */
export function usePoll<T>(load: (signal: AbortSignal) => Promise<T>, everyMs: number): Poll<T> {
  const [asked, setAsked] = useState(0);
  const [poll, setPoll] = useState<Poll<T>>({
    data: null,
    at: null,
    failed: false,
    refresh: () => setAsked((n) => n + 1),
  });
  useWhileVisible(() => {
    let stopped = false;
    let request: AbortController;
    let timer: ReturnType<typeof setTimeout>;
    const run = async () => {
      request = new AbortController();
      timer = setTimeout(() => request.abort(), TIMEOUT_MS);
      let next: (last: Poll<T>) => Poll<T>;
      try {
        const data = await load(request.signal);
        next = (last) => ({ ...last, data, at: Date.now(), failed: false });
      } catch {
        next = (last) => ({ ...last, failed: true });
      }
      if (stopped) return;
      clearTimeout(timer);
      setPoll(next);
      timer = setTimeout(run, everyMs);
    };
    run();
    return () => {
      stopped = true;
      clearTimeout(timer);
      request.abort();
    };
  }, [load, everyMs, asked]);
  return poll;
}

/** The clock, once a second while the tab is visible. */
export function useNow(): number {
  const [now, setNow] = useState(Date.now);
  useWhileVisible(() => {
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  return now;
}
