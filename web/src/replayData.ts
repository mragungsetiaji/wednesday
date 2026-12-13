import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { fetchOlderCandles, fetchQuarters, fetchReplay, fetchReplayRange, fetchSessions, type Candle, type QuartersResponse, type ReplayResponse, type SessionsResponse } from "./api";

/** Replay speeds, in minutes of market time per second. */
export const SPEEDS = [1, 10, 60, 240] as const;

/** off: the live chart. pick: the live chart with the start line to drag. on: the replay. */
export type ReplayMode = "off" | "pick" | "on";

export interface Replay {
  mode: ReplayMode;
  at: number | null; // the replay clock (unix, feed clock), while on
  pickAt: number | null; // where the start line stands, while picking (null: not placed yet)
  started: number; // bumps on every start, so the charts fit their view again
  range: { first: number; last: number } | null;
  playing: boolean;
  speed: number;
  error: string | null;
  pick: (at?: number | null) => void; // show the start line (at the clock, when replaying)
  setPickAt: (at: number) => void;
  start: (at: number) => void;
  stop: () => void;
  step: (minutes: number) => void;
  setPlaying: (p: boolean) => void;
  setSpeed: (s: number) => void;
  setError: (e: string | null) => void;
}

/**
 * The bar replay clock, shared by every chart on the page: the trader drags a line on the chart to
 * where the replay starts (`pick`), then the clock moves through the stored history. Playing
 * advances `speed` minutes a second; each chart loads its own timeframe at the clock
 * ({@link useReplayView}), so a 4H and a 5M chart move together.
 */
export function useReplay(): Replay {
  const [mode, setMode] = useState<ReplayMode>("off");
  const [at, setAt] = useState<number | null>(null);
  const [pickAt, setPickAtRaw] = useState<number | null>(null);
  const [started, setStarted] = useState(0);
  const [range, setRange] = useState<{ first: number; last: number } | null>(null);
  const [playing, setPlaying] = useState(false);
  const [speed, setSpeed] = useState<number>(10);
  const [error, setError] = useState<string | null>(null);

  const clamp = useCallback((t: number) => {
    const whole = t - (((t % 60) + 60) % 60);
    if (!range) return whole;
    return Math.min(Math.max(whole, range.first), range.last);
  }, [range]);

  // Playing: the clock moves `speed` minutes per second, in 4 steps a second, and stops at the end.
  useEffect(() => {
    if (mode !== "on" || !playing) return;
    const id = setInterval(() => {
      setAt((cur) => {
        if (cur === null) return cur;
        const next = cur + Math.max(1, Math.round(speed / 4)) * 60;
        if (range && next >= range.last) {
          setPlaying(false);
          return range.last;
        }
        return next;
      });
    }, 250);
    return () => clearInterval(id);
  }, [mode, playing, speed, range]);

  const pick = useCallback((from?: number | null) => {
    setMode("pick");
    setPlaying(false);
    setPickAtRaw(from ?? null);
    setError(null);
    fetchReplayRange()
      .then(setRange)
      .catch((e) => setError(e instanceof Error ? e.message : String(e)));
  }, []);

  const start = useCallback((t: number) => {
    setAt(clamp(t));
    setMode("on");
    setPlaying(false);
    setStarted((n) => n + 1);
    setError(null);
  }, [clamp]);

  const stop = useCallback(() => {
    setMode("off");
    setPlaying(false);
    setAt(null);
    setPickAtRaw(null);
    setError(null);
  }, []);

  const setPickAt = useCallback((t: number) => setPickAtRaw(clamp(t)), [clamp]);
  const step = useCallback((minutes: number) => setAt((cur) => (cur === null ? cur : clamp(cur + minutes * 60))), [clamp]);
  return { mode, at, pickAt, started, range, playing, speed, error, pick, setPickAt, start, stop, step, setPlaying, setSpeed, setError };
}

// One request per (clock, timeframe, size), shared by every chart that shows it.
const shared = new Map<string, Promise<ReplayResponse>>();
function sharedReplay(at: number, tf: string, limit: number): Promise<ReplayResponse> {
  const key = `${at}|${tf}|${limit}`;
  let p = shared.get(key);
  if (!p) {
    p = fetchReplay(at, tf, limit);
    p.catch(() => shared.delete(key));
    shared.set(key, p);
    while (shared.size > 32) shared.delete(shared.keys().next().value!);
  }
  return p;
}

const OLDER_PAGE = 300; // candles per request when the chart scrolls back

export interface ReplayView {
  data: ReplayResponse | null; // the newest view received, of any timeframe (its scan stays on screen while another loads)
  chart: ReplayResponse | null; // this timeframe's, with older pages in front; null while it loads
  loadOlder: () => void;
}

/**
 * One chart's market at the replay clock `at` (null: not replaying): its timeframe's candles closed
 * by then, the forming one, and the scan. While the server is slower than the clock, the newest
 * clock wins and the ones in between are skipped. Scrolling left pages in older candles, which are
 * all before the clock.
 */
export function useReplayView(at: number | null, tf: string, limit: number, onError?: (msg: string) => void): ReplayView {
  const [data, setData] = useState<ReplayResponse | null>(null);
  const [older, setOlder] = useState<{ tf: string; candles: Candle[]; more: boolean }>({ tf, candles: [], more: true });
  const inFlight = useRef(false);
  const wanted = useRef<{ at: number; tf: string } | null>(null);
  const busy = useRef(false);
  const errRef = useRef(onError);
  errRef.current = onError;

  const load = useCallback(() => {
    if (inFlight.current || !wanted.current) return;
    inFlight.current = true;
    const want = wanted.current;
    sharedReplay(want.at, want.tf, limit)
      .then((res) => {
        if (wanted.current) setData(res);
      })
      .catch((e) => errRef.current?.(e instanceof Error ? e.message : String(e)))
      .finally(() => {
        inFlight.current = false;
        const now = wanted.current;
        if (now && (now.at !== want.at || now.tf !== want.tf)) load();
      });
  }, [limit]);

  useEffect(() => {
    if (at === null) {
      wanted.current = null;
      setData(null);
      return;
    }
    wanted.current = { at, tf };
    load();
  }, [at, tf, load]);

  // Older pages belong to one timeframe and one replay: drop them when either changes.
  useEffect(() => {
    setOlder({ tf, candles: [], more: true });
  }, [tf, at === null]);

  const chart = useMemo(() => {
    if (!data || data.timeframe !== tf) return null;
    if (older.tf !== tf || !older.candles.length || !data.candles.length) return data;
    const first = data.candles[0].time;
    return { ...data, candles: [...older.candles.filter((c) => c.time < first), ...data.candles] };
  }, [data, older, tf]);

  const loadOlder = useCallback(() => {
    if (busy.current || !chart || !chart.candles.length || older.tf !== tf || !older.more) return;
    busy.current = true;
    fetchOlderCandles(tf, chart.candles[0].time, OLDER_PAGE)
      .then((res) => setOlder((o) => (o.tf === tf
        ? { tf, candles: [...res.candles, ...o.candles], more: res.has_more && res.candles.length > 0 }
        : o)))
      .catch(() => setOlder((o) => (o.tf === tf ? { ...o, more: false } : o)))
      .finally(() => {
        busy.current = false;
      });
  }, [chart, older, tf]);

  return { data, chart, loadOlder };
}

/**
 * What `fetch` answers at the replay clock `at` (null: not replaying), built by the server from the
 * bars closed by then: the quarterly blocks, the killzones and reference levels. One request at a
 * time: while one is out, the newest clock waits its turn.
 */
function useAtClock<T>(at: number | null, fetch: (at: number) => Promise<T>): T | null {
  const [data, setData] = useState<T | null>(null);
  const inFlight = useRef(false);
  const wanted = useRef<number | null>(null);

  const load = useCallback(() => {
    if (inFlight.current || wanted.current === null) return;
    inFlight.current = true;
    const want = wanted.current;
    fetch(want)
      .then((res) => {
        if (wanted.current !== null) setData(res);
      })
      .catch(() => {
        /* it stays as it was; the replay bar shows errors from the candles */
      })
      .finally(() => {
        inFlight.current = false;
        if (wanted.current !== null && wanted.current !== want) load();
      });
  }, [fetch]);

  useEffect(() => {
    wanted.current = at;
    if (at === null) {
      setData(null);
      return;
    }
    load();
  }, [at, load]);

  return data;
}

/** The quarterly blocks at the replay clock (null: not replaying). */
export const useReplayQuarters = (at: number | null): QuartersResponse | null => useAtClock(at, fetchQuarters);

/** The killzones and reference levels (Asia high / low, previous day, week and month) at the replay clock. */
export const useReplaySessions = (at: number | null): SessionsResponse | null => useAtClock(at, fetchSessions);
