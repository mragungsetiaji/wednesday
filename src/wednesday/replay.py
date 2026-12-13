"""Bar replay (#23): the market as it stood at a past minute, for practice and honest labels.

A replay clock ``at`` (unix seconds, feed clock) cuts the M1 history: only bars that had
closed by then (open time + 1 minute <= at) are used. The scan runs on that cut exactly as
it ran live, and the chart's candles are built from it, including the candle still forming
at ``at`` from the minutes it had so far. Nothing after the clock is ever returned.
"""

from __future__ import annotations

from collections import OrderedDict
from threading import Lock

import pandas as pd

from .ingest import NATIVE, NativeTf, forming, native_tf
from .scanner import ScanConfig, scan
from .timeframes import M1, Timeframe, resample_ohlcv

CACHE_SIZE = 64  # replay views kept, so stepping back and forth doesn't rescan


def cut(m1: pd.DataFrame, at: int) -> pd.DataFrame:
    """The M1 bars closed by ``at``: open time + 1 minute <= at."""
    return m1[m1.index + M1 <= pd.Timestamp(int(at), unit="s")]


def view(m1: pd.DataFrame, cfg: ScanConfig, at: int, tf: Timeframe, limit: int) -> dict:
    """The scan and ``tf`` candles at the replay clock ``at`` (``m1``: any history covering it)."""
    bars = cut(m1, at).tail(cfg.required_m1_bars())
    if bars.empty:
        raise ValueError("No stored bars before that time: pick a later start")
    result = scan(bars, cfg)
    candles = resample_ohlcv(bars, tf, drop_incomplete=False).tail(limit)
    tf_result = next((r for r in result.results if r.timeframe.name == tf.name), None)
    return {
        "at": int(at),
        "bar_time": int(bars.index[-1].timestamp()),  # the last closed minute
        "timeframe": tf.name,
        "price": result.price,
        "candles": candles,
        "levels": [lv.to_dict() for s in tf_result.sets.values() for lv in s.active] if tf_result else [],
        "swings": [sw.to_dict() for sw in tf_result.swings] if tf_result else [],
        "scan": result.to_dict(None),  # today's bias isn't applied to the past
    }


def has_native(native: dict | None) -> bool:
    """Whether the source builds its own timeframes: replay then reads them instead of M1."""
    return any(len(v) for v in (native or {}).values())


def native_upto(mem: pd.DataFrame | None, store, key, n: NativeTf, at: int, count: int) -> pd.DataFrame:
    """The source's own candles of ``n`` closed by ``at`` (open + its length <= at), the latest
    ``count``: those in memory, then the stored ones."""
    edge = at - n.minutes * 60 + 1  # opens before this: closed by ``at``
    out = mem[mem.index < pd.Timestamp(edge, unit="s")].tail(count) if mem is not None else None
    if out is None:
        out = _empty()
    rest = count - len(out)
    if rest > 0 and store is not None and key is not None:
        e = int(out.index[0].timestamp()) if len(out) else edge
        older = store.load_bars(*key, rest, before=e, tf=n.tf)
        if len(older):
            out = pd.concat([older, out]) if len(out) else older
    return out


def fine_bars(m1: pd.DataFrame, native: dict, store, key, minutes: int, anchor: int, at: int) -> pd.DataFrame:
    """The bars the forming ``minutes`` candle opening at ``anchor`` is built from, up to ``at``:
    closed M1, with the finest of the source's own timeframes filling in where the stored M1
    doesn't reach back that far."""
    start = pd.Timestamp(anchor, unit="s")
    after = m1[m1.index >= start]
    if len(m1) and m1.index[0] <= start:
        return after
    until = after.index[0] if len(after) else pd.Timestamp(at, unit="s")
    for n in reversed(NATIVE):
        if n.minutes >= minutes:
            continue
        got = native_upto(native.get(n.scan), store, key, n, at, minutes // n.minutes + 1)
        fill = got[(got.index >= start) & (got.index < until)]
        if len(fill):
            return pd.concat([fill, after]) if len(after) else fill
    return after


def native_view(m1: pd.DataFrame | None, native: dict, store, key, cfg: ScanConfig, at: int, tf: Timeframe,
                limit: int) -> dict:
    """:func:`view` for a source with its own timeframes (``m1``: M1 history covering ``at``, if any)."""
    closed = cut(m1, at) if m1 is not None and len(m1) else _empty()
    scan_native = {}
    for t in cfg.timeframes:
        n = native_tf(t.name)
        if n is not None:
            got = native_upto(native.get(n.scan), store, key, n, at, cfg.lookback)
            if len(got):
                scan_native[t.name] = got
    n = native_tf(tf.name)
    if n is not None:
        done = native_upto(native.get(n.scan), store, key, n, at, limit)
        if len(done):
            anchor = int(done.index[-1].timestamp()) + n.minutes * 60
            live = forming(done, fine_bars(closed, native, store, key, n.minutes, anchor, at), n.minutes)
            if len(live):
                done = pd.concat([done, live])
        candles = done.tail(limit)
    else:
        candles = resample_ohlcv(closed, tf, drop_incomplete=False).tail(limit)
    if len(closed):
        bars = closed.tail(cfg.required_m1_bars())
    else:  # the scan's clock and price from the finest candle the source built
        finest = min((t for t in cfg.timeframes if t.name in scan_native), key=lambda t: t.minutes, default=None)
        bars = scan_native[finest.name] if finest else _empty()
    if bars.empty:
        raise ValueError("No stored bars before that time: pick a later start")
    result = scan(bars, cfg, native=scan_native)
    tf_result = next((r for r in result.results if r.timeframe.name == tf.name), None)
    return {
        "at": int(at),
        "bar_time": int(bars.index[-1].timestamp()),
        "timeframe": tf.name,
        "price": result.price,
        "candles": candles,
        "levels": [lv.to_dict() for s in tf_result.sets.values() for lv in s.active] if tf_result else [],
        "swings": [sw.to_dict() for sw in tf_result.swings] if tf_result else [],
        "scan": result.to_dict(None),
    }


def native_range(m1: pd.DataFrame | None, native: dict, store, key) -> dict | None:
    """The replay range for a source with its own timeframes: from a day after the oldest stored
    candle of any intraday series to the latest minute; None without any."""
    spans = []
    if store is not None and key is not None:
        for n in (*NATIVE, None):
            if n is not None and n.scan == "1D":
                continue
            _, first, last = store.bar_bounds(*key, tf=n.tf if n else "1m")
            if first is not None and last is not None:
                spans.append((int(first), int(last)))
    for name, bars in native.items():
        if name != "1D" and len(bars):
            spans.append((int(bars.index[0].timestamp()), int(bars.index[-1].timestamp())))
    if m1 is not None and len(m1):
        spans.append((int(m1.index[0].timestamp()), int(m1.index[-1].timestamp())))
    if not spans:
        return None
    first, last = min(a for a, _ in spans), max(b for _, b in spans)
    first = min(first + 86400, last)
    return {"first": first - first % 60, "last": last + 60}


QUARTER_DAYS = 8  # days of bars the quarterly blocks get at a replay clock: the whole week it is in


_windows: OrderedDict = OrderedDict()  # (source, symbol, tf) -> (lo, hi, bars): stored series kept while replaying
_windows_lock = Lock()


def stored_window(store, key, tf: str, start: int, at: int) -> pd.DataFrame:
    """Stored bars of ``tf`` covering [start, at]: a window read once and kept while the clock moves
    on inside it (it reaches a few days past ``at``, so the callers cut it at the clock)."""
    k = (*key, tf)
    with _windows_lock:
        hit = _windows.get(k)
        if hit and hit[0] <= start and at <= hit[1]:
            return hit[2]
    lo, hi = start - 86400, at + 3 * 86400
    bars = store.load_bar_range(*key, lo, hi, tf=tf)
    with _windows_lock:
        _windows[k] = (lo, hi, bars)
        while len(_windows) > 4:
            _windows.popitem(last=False)
    return bars


def history_upto(m1: pd.DataFrame | None, store, key, at: int, days: int) -> pd.DataFrame:
    """The minutes of the last ``days`` before the replay clock ``at``, closed by then: stored M1
    and the live buffer (whose bar wins where both have one), with the source's stored 5M filling
    in before the M1 starts. What the quarterly blocks and the session levels are built from in
    replay."""
    start = pd.Timestamp(at - days * 86400, unit="s")
    clock = pd.Timestamp(at, unit="s")

    def keep(bars: pd.DataFrame | None, minutes: int) -> pd.DataFrame:
        if bars is None or bars.empty:
            return _empty()
        return bars[(bars.index >= start) & (bars.index + pd.Timedelta(minutes=minutes) <= clock)]

    stored = keep(stored_window(store, key, "1m", int(start.timestamp()), at), 1) if store is not None and key else _empty()
    parts = [p for p in (stored, keep(m1, 1)) if len(p)]
    out = pd.concat(parts) if parts else _empty()
    out = out[~out.index.duplicated(keep="last")].sort_index()
    first = out.index[0] if len(out) else clock
    if store is not None and key and first > start + pd.Timedelta(hours=1):
        m5 = keep(stored_window(store, key, "5m", int(start.timestamp()), at), 5)
        fill = m5[m5.index < first]
        if len(fill):
            out = pd.concat([fill, out]) if len(out) else fill
    return out


def _empty() -> pd.DataFrame:
    return pd.DataFrame(columns=["open", "high", "low", "close", "volume"], index=pd.DatetimeIndex([]), dtype=float)


class ReplayCache:
    """The last few replay views by (stream, at, timeframe, limit)."""

    def __init__(self, size: int = CACHE_SIZE):
        self.size = size
        self._items: OrderedDict = OrderedDict()
        self._lock = Lock()

    def get(self, key, make):
        with self._lock:
            if key in self._items:
                self._items.move_to_end(key)
                return self._items[key]
        value = make()
        with self._lock:
            self._items[key] = value
            while len(self._items) > self.size:
                self._items.popitem(last=False)
        return value
