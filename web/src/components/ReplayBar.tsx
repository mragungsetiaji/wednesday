import { useEffect } from "react";

import { SPEEDS, type Replay } from "../replayData";

/** Minutes in a timeframe name: "5M" → 5, "4H" → 240. */
export const tfMinutes = (tf: string) => {
  const n = parseInt(tf, 10) || 1;
  const u = tf.toUpperCase();
  return u.endsWith("D") ? n * 1440 : u.endsWith("H") ? n * 60 : n;
};

/** Unix seconds on the feed clock, shown as that clock's date and time. */
export const fmtClock = (t: number) => new Date(t * 1000).toISOString().slice(0, 16).replace("T", " ");

const speedLabel = (s: number) => (s >= 60 ? `${s / 60} h/s` : `${s} min/s`);

/**
 * The replay controls over the chart. While picking: drag the line on the chart to where the replay
 * starts, then Start here. While replaying: the clock, step back or forward a candle (or a minute),
 * play at 1 minute to 4 hours a second, move the start line, and exit. Keys: Space plays or pauses,
 * the arrows step a candle, Shift+arrow a minute.
 */
export function ReplayBar({ replay, tf, clockName }: { replay: Replay; tf: string; clockName: string }) {
  const { mode, at, pickAt, playing, speed, error } = replay;
  const candle = tfMinutes(tf);

  useEffect(() => {
    if (mode !== "on") return;
    const onKey = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement | null;
      if (el && (el.tagName === "INPUT" || el.tagName === "SELECT" || el.tagName === "TEXTAREA" || el.isContentEditable)) return;
      if (e.key === " ") {
        e.preventDefault();
        replay.setPlaying(!playing);
      } else if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
        e.preventDefault();
        const sign = e.key === "ArrowRight" ? 1 : -1;
        replay.step(sign * (e.shiftKey ? 1 : candle));
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [replay, mode, playing, candle]);

  if (mode === "pick") {
    return (
      <div className="replay-bar" role="group" aria-label="Bar replay: pick the start">
        <span className="badge accent">Replay</span>
        <span className="muted replay-note">
          Drag the line on the chart (or click a candle) to where the replay starts. Everything right of it is hidden.
        </span>
        <span className="replay-clock num" title={`On the ${clockName} clock`}>{pickAt === null ? "—" : fmtClock(pickAt)}</span>
        <button type="button" className="button primary" disabled={pickAt === null} onClick={() => pickAt !== null && replay.start(pickAt)}>
          Start here
        </button>
        {error && <span className="text-error replay-note">{error}</span>}
        <button type="button" className="button quiet replay-exit" onClick={at === null ? replay.stop : () => replay.start(at)}>
          {at === null ? "Cancel" : "Back to the replay"}
        </button>
      </div>
    );
  }

  return (
    <div className="replay-bar" role="group" aria-label="Bar replay">
      <span className="badge accent">Replay</span>
      <span className="replay-clock num" aria-live="off" title={`The replay clock, on the ${clockName} clock. Nothing after it is shown.`}>
        {at === null ? "Loading…" : fmtClock(at)}
      </span>
      <div className="replay-controls">
        <button type="button" className="icon-button" onClick={() => replay.step(-candle)} disabled={playing}
          title={`Back one ${tf} candle (←)`} aria-label={`Back one ${tf} candle`}>‹</button>
        <button type="button" className="button secondary replay-play" onClick={() => replay.setPlaying(!playing)}
          aria-pressed={playing} title="Play or pause (Space)">
          {playing ? "Pause" : "Play"}
        </button>
        <button type="button" className="icon-button" onClick={() => replay.step(1)} disabled={playing}
          title="Forward one minute (Shift+→)" aria-label="Forward one minute">+1m</button>
        <button type="button" className="icon-button" onClick={() => replay.step(candle)} disabled={playing}
          title={`Forward one ${tf} candle (→)`} aria-label={`Forward one ${tf} candle`}>›</button>
        <label className="replay-speed">
          <span className="sr-only">Speed</span>
          <select value={speed} onChange={(e) => replay.setSpeed(Number(e.target.value))}>
            {SPEEDS.map((s) => <option key={s} value={s}>{speedLabel(s)}</option>)}
          </select>
        </label>
        <button type="button" className="button quiet" onClick={() => replay.pick(at)}
          title="Show the start line again, to start the replay somewhere else">Move start</button>
      </div>
      {error ? <span className="text-error replay-note">{error}</span>
        : <span className="muted replay-note">Quarters, sessions and news lines are off in replay.</span>}
      <button type="button" className="button quiet replay-exit" onClick={replay.stop}>Exit replay</button>
    </div>
  );
}
