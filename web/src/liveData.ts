import { useEffect, useMemo, useRef, useSyncExternalStore } from "react";

import { fetchTick, type TickResponse } from "./api";

/**
 * The latest live tick, outside React state: the component that polls never re-renders on a
 * tick, only the ones that read it with useLiveTick (the price, the ladder's price, the charts).
 */
export interface LiveFeed {
  get: () => TickResponse | null;
  subscribe: (listener: () => void) => () => void;
}

function createFeed(): LiveFeed & { set: (t: TickResponse | null) => void } {
  let value: TickResponse | null = null;
  const listeners = new Set<() => void>();
  return {
    get: () => value,
    set: (t) => {
      if (t === value) return;
      value = t;
      listeners.forEach((l) => l());
    },
    subscribe: (l) => {
      listeners.add(l);
      return () => listeners.delete(l);
    },
  };
}

/**
 * The live price from the server's push stream (/api/stream), with polling every `seconds` as the
 * fallback while the stream (re)connects; 0 turns both off. Ticks that arrive within one frame are
 * applied once. A hidden tab closes the stream and stops polling; it catches up when shown. Calls
 * `onScan` when the server has a newer scan than `version`. The returned feed never changes.
 */
export function useLiveFeed(seconds: number, version: number, onScan: () => void): LiveFeed {
  const feed = useMemo(createFeed, []);
  const versionRef = useRef(version);
  versionRef.current = version;
  const onScanRef = useRef(onScan);
  onScanRef.current = onScan;

  useEffect(() => {
    feed.set(null);
    if (!seconds) return;
    let alive = true;
    let frame = 0;
    let pending: TickResponse | null = null;
    let stream: EventSource | null = null;

    const apply = (t: TickResponse) => {
      const prev = feed.get();
      if (!prev || prev.tick !== t.tick || prev.version !== t.version) feed.set(t);
      if (t.version > versionRef.current) onScanRef.current();
    };
    // One update per frame, however many ticks came in it. A hidden tab (another tab in front, the
    // window covered) gets no frames, so there a timer does it: the tab title keeps the live price.
    let timer: ReturnType<typeof setTimeout> | undefined;
    const flush = () => {
      frame = 0;
      timer = undefined;
      if (alive && pending) apply(pending);
      pending = null;
    };
    const push = (t: TickResponse) => {
      pending = t;
      if (frame || timer !== undefined) return;
      if (document.hidden) timer = setTimeout(flush, 250);
      else frame = requestAnimationFrame(flush);
    };
    // The stream stays open while the tab is hidden: the price in the tab title, and a chart on
    // another screen, keep moving.
    const open = () => {
      if (stream || typeof EventSource === "undefined") return;
      stream = new EventSource("/api/stream");
      stream.addEventListener("tick", (e) => {
        try {
          push(JSON.parse((e as MessageEvent<string>).data) as TickResponse);
        } catch {
          /* a broken message: the next one replaces it */
        }
      });
    };
    const close = () => {
      stream?.close();
      stream = null;
    };
    const poll = async () => {
      if (stream?.readyState === EventSource.OPEN) return;
      try {
        const t = await fetchTick();
        if (alive) push(t);
      } catch {
        /* the scan poll reports connection errors */
      }
    };
    // Shown again: catch up at once (a frame that was waiting may never come, the stream may have dropped).
    const onVisibility = () => {
      if (document.hidden) return;
      if (frame) {
        cancelAnimationFrame(frame);
        flush();
      }
      open();
      poll();
    };

    open();
    poll();
    const id = setInterval(poll, Math.max(500, seconds * 1000));
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      alive = false;
      close();
      clearInterval(id);
      cancelAnimationFrame(frame);
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [seconds, feed]);

  return feed;
}

const none = () => null;
const noSubscribe = () => () => {};

/** The latest tick of `feed` (null before the first, or without a feed); re-renders on each tick. */
export const useLiveTick = (feed: LiveFeed | null | undefined): TickResponse | null =>
  useSyncExternalStore(feed?.subscribe ?? noSubscribe, feed?.get ?? none);
