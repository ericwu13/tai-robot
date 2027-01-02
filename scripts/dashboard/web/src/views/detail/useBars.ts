import { useCallback, useEffect, useRef, useState } from "preact/hooks";
import { getBars } from "../../api";
import { usePoll } from "../../app/usePoll";
import { join, NONE, type Series } from "./bars";

const POLL_MS = 10_000;

export interface Bars {
  series: Series;
  loaded: boolean;
  failed: boolean;
  loadingOlder: boolean;
  /** Loads the days before the oldest one, one request at a time. */
  loadOlder: () => void;
}

/** A bot's candles: the newest days, kept up to date, and older ones on demand. */
export function useBars(bot: string): Bars {
  const [series, setSeries] = useState(NONE);
  const [loadingOlder, setLoadingOlder] = useState(false);
  // Two loads can overlap, so each builds on what is here when it lands.
  const latest = useRef(NONE);
  const keep = (next: Series) => {
    latest.current = next;
    setSeries(next);
  };

  const poll = usePoll(
    useCallback(
      async (signal: AbortSignal) => {
        const after = latest.current.newest;
        const got = await getBars(bot, { after }, signal);
        if (after && !got.complete)
          // Asleep for longer than one reply holds: start over.
          keep(join(NONE, await getBars(bot, {}, signal)));
        else keep(join(latest.current, got));
        return true;
      },
      [bot],
    ),
    POLL_MS,
  );

  const older = useRef<AbortController | null>(null);
  useEffect(() => () => older.current?.abort(), []);
  const loadOlder = async () => {
    const before = latest.current.oldest;
    if (older.current || !latest.current.more) return;
    older.current = new AbortController();
    setLoadingOlder(true);
    try {
      const got = await getBars(bot, { before }, older.current.signal);
      if (latest.current.oldest === before) keep(join(latest.current, got, true));
    } catch {
      // Scrolling on asks again.
    }
    older.current = null;
    setLoadingOlder(false);
  };
  return { series, loaded: !!poll.data, failed: poll.failed, loadingOlder, loadOlder };
}
