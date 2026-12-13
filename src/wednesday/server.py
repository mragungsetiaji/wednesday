"""HTTP API + static React dashboard.

The scan engine runs on a background thread; request handlers only read its
snapshots, so they never touch the data feed directly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path

import pandas as pd
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles

from . import __version__
from .auth import Auth, viewer_of
from .auth import install as install_auth
from .same_site import install as install_same_site
from .alerts import ALERTS_KEY, AlertSettings, TelegramError, telegram_client
from .bias import TradeBias
from .journal.market import freeze
from .markets import MarketError, Markets, clean_market, clean_symbol
from .replay import ReplayCache, has_native, native_range, native_view, history_upto, QUARTER_DAYS, view as replay_view
from .workspaces import WorkspaceError, Workspaces
from .prefs import PrefsError, get_prefs, import_settings, put_prefs
from .news import CalendarSettings
from .news_stats import CalendarImportError, NewsReactions, event_key, history_summary, parse_csv
from .drawings import clean_drawing, drawing_payload
from .drawing_alerts import clean_alert
from .drawing_templates import DrawingTemplates, TemplateError
from .engine import RECONNECT_ATTEMPTS, Engine, Runtime
from .journal.api import journal_router
from .features import catalog as feature_catalog
from .history import older_candles, older_native
from .ingest import forming
from . import plugin_install
from .plugins import PLUGIN_API, features, load_new_plugins, load_plugins
from .quarters import NEW_YORK, quarter_blocks, quarters_payload, utc_to_feed
from .sessions import reference_levels
from .snapshots import Snapshots, SnapshotError
from .distribution import distribution as move_distribution, tables as distribution_tables_of
from .secret_store import get_secret, update_secrets
from .journal.stats import pip_size
from .settings import SETTINGS_KEY, DataSettings, catalog, source_availability
from .terms import Terms
from .timeframes import TIMEFRAMES_BY_NAME, resample_ohlcv

DEFAULT_UI_DIR = Path(__file__).resolve().parents[2] / "web" / "dist"


def _unix(ts: pd.Timestamp) -> int:
    # Feed times are naive (broker server time); the chart shows them as-is by treating them as UTC.
    return int(ts.timestamp())


def _candle_rows(candles: pd.DataFrame) -> list[dict]:
    return [
        {"time": _unix(t), "open": r.open, "high": r.high, "low": r.low, "close": r.close}
        for t, r in zip(candles.index, candles.itertuples(index=False))
    ]


def _iso(dt) -> str | None:
    return dt.isoformat() if dt is not None else None


log = logging.getLogger(__name__)
STREAM_POLL = 0.05  # seconds between looks at the engine's state for /api/stream (a dict read under a short lock)
STREAM_SECONDS = 600  # a stream's lifetime; EventSource reconnects by itself

MAX_IMPORT_DRAWINGS = 2000  # at most this many drawings come in with one import
DIST_TTL = 6 * 3600  # seconds the stored history's periods are kept; the live buffer's are fresh
DIST_BARS = 2_000_000  # stored M1 bars read for the distribution: about five years
DIST_DAYS = 3000  # daily bars asked of the feed, for lookbacks past the M1 history
LEVELS_TTL = 6 * 3600  # seconds the stored bars before the live buffer are kept for the reference levels
LEVELS_DAYS = 70  # calendar days of M1 the reference levels need: the whole previous month


def clock_offset(clock: str) -> int:
    """Seconds the feed clock is ahead of UTC right now (the chart's times are feed-clock unix)."""
    now = pd.Timestamp.now(tz="UTC")
    return round((utc_to_feed(now, clock) - now.tz_localize(None)).total_seconds() / 60) * 60


def create_app(target: Engine | Runtime, source: str = "", ui_dir: str | Path | None = None,
               clock: str = "UTC", snapshots: Snapshots | None = None, auth: Auth | None = None) -> FastAPI:
    """Serve a fixed :class:`Engine`, or a :class:`Runtime` whose data source the dashboard can change.
    ``auth`` is the login (on for a network host, ``auth.py``); without it there is none, as on
    127.0.0.1. Cross-site writes are refused either way."""
    app = FastAPI(title="Wednesday", docs_url="/api/docs", openapi_url="/api/openapi.json")
    runtime = target if isinstance(target, Runtime) else None
    cfg = target.cfg

    @app.middleware("http")
    async def journal_owner(request: Request, call_next):
        """A journal route (``/api/journals/{id}/...``) for a journal of another account answers 404.
        Added before the login's middleware, so it runs after it and knows who asks."""
        path = request.url.path
        if path.startswith("/api/journals/"):
            user = viewer_of(request).scope()
            journal_id = path[len("/api/journals/"):].split("/")[0]
            journals = runtime.journals if runtime else None
            if user is not None and journal_id and journals is not None:
                if not await run_in_threadpool(journals.owned, journal_id, user):
                    return JSONResponse({"detail": "No such journal"}, status_code=404)
        return await call_next(request)

    install_auth(app, auth or Auth(target.store if runtime is None else runtime.store, enabled=False))
    install_same_site(app)  # added last, so it runs first

    @app.get("/api/health")
    def health() -> dict:
        """Liveness, for the desktop shell and monitors."""
        return {"ok": True, "version": __version__}

    def current() -> Engine:
        # Looked up per request: applying new settings swaps the engine.
        return runtime.engine if runtime else target

    def current_source() -> str:
        return runtime.settings.source if runtime else source

    def current_clock() -> str:
        return runtime.settings.resolved_clock if runtime else clock

    quarters_cache: dict = {}

    def trade_bias() -> TradeBias | None:
        return runtime.active_bias() if runtime else None

    def bias_payload() -> dict | None:
        return runtime.bias.to_dict() if runtime and runtime.bias else None

    def status() -> dict:
        engine = current()
        st = engine.state
        with st.lock:
            return {
                "symbol": engine.symbol,
                "source": current_source(),
                "clock": current_clock(),
                "trade_bias": bias_payload(),
                "version": st.version,
                "scanned_at": _iso(st.scanned_at),
                "error": st.error,
                "error_at": _iso(st.error_at),
                "conn": st.conn,
                "tick_seconds": engine.tick_seconds if 0 < engine.tick_seconds < 60 else 0,
                "pip": pip_size(engine.symbol, st.result.price if st.result else 0.0),
                "clock_offset": clock_offset(current_clock()),
                "poll": engine.poll,  # False with --no-poll: one scan, then nothing new
                "app_version": __version__,
                "config": cfg.to_dict(),
            }

    terms = Terms(runtime.store if runtime else target.store)

    @app.get("/api/terms")
    def get_terms(request: Request) -> dict:
        """The disclaimer and risk agreement, and whether this account accepted it."""
        return terms.status(viewer_of(request).scope())

    @app.post("/api/terms/accept")
    def accept_terms(request: Request) -> dict:
        who = viewer_of(request).scope()
        terms.accept(who)
        return terms.status(who)

    @app.get("/api/status")
    def get_status() -> dict:
        return status()

    @app.get("/api/scan")
    def get_scan() -> dict:
        _, result, _ = current().snapshot()
        return {**status(), "scan": result.to_dict(trade_bias()) if result else None}

    @app.get("/api/tick")
    def get_tick() -> dict:
        """The live price between scans and the forming M1 candle, small enough to poll every second."""
        st = current().state
        with st.lock:
            live, version, tick = st.live, st.version, st.tick
        bar = live["bar"] if live else None
        return {
            "version": version,  # a new scan: refetch /api/scan
            "tick": tick,
            "price": live["price"] if live else None,
            "time": _unix(live["time"]) if live else None,
            "bar": {"time": _unix(bar["time"]), **{k: bar[k] for k in ("open", "high", "low", "close")}} if bar else None,
        }

    @app.get("/api/stream")
    async def stream(request: Request, limit: int = Query(0, ge=0)) -> StreamingResponse:
        """Server-sent events: ``tick`` (the /api/tick body) whenever the price or the scan changes,
        so the dashboard doesn't poll. A comment every 15 s keeps proxies from closing it. The stream
        ends after 10 minutes (the browser reconnects on its own) or after ``limit`` events (scripts, tests)."""

        async def events():
            yield "retry: 2000\n\n"
            last, sent, quiet = None, 0, 0.0
            ends = time.monotonic() + STREAM_SECONDS
            while time.monotonic() < ends and not await request.is_disconnected():
                body = get_tick()
                key = (body["tick"], body["version"])
                if key != last:
                    last, quiet = key, 0.0
                    yield f"event: tick\ndata: {json.dumps(body)}\n\n"
                    sent += 1
                    if limit and sent >= limit:
                        return
                elif quiet >= 15:
                    quiet = 0.0
                    yield ": ping\n\n"
                await asyncio.sleep(STREAM_POLL)
                quiet += STREAM_POLL

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ---- drawings: per source and symbol, so they follow a data source switch ----
    def drawing_store():
        store = runtime.store if runtime else target.store
        if store is None:
            raise HTTPException(409, "Drawings need a database")
        return store

    def drawings_changed() -> None:
        if runtime and runtime.drawing_alerts:
            runtime.drawing_alerts.invalidate()

    def drawing_symbol(symbol: str | None) -> str:
        """The market a drawings request is about: ``?symbol=`` (a full-screen pane on another
        market, such as FX:XAGUSD beside gold) or the scanned one."""
        if symbol is None or not symbol.strip():
            return current().symbol
        try:
            return clean_symbol(symbol.strip())
        except MarketError as exc:
            raise HTTPException(exc.status, str(exc)) from exc

    def alert_payload(row: dict) -> dict:
        return {k: v for k, v in row.items() if k not in ("source", "symbol")}

    def alerts_of(store, symbol: str, user: str | None) -> list[dict]:
        """The alerts of ``user``'s drawings (everyone's without a login)."""
        alerts = store.drawing_alerts(current_source(), symbol)
        if user is None:
            return alerts
        mine = {d["id"] for d in store.drawings(current_source(), symbol, user)}
        return [a for a in alerts if a["drawing_id"] in mine]

    def check_owner(store, drawing_id: str, user: str | None) -> None:
        """Refuse a drawing id that is another account's (or nobody's, with the login on)."""
        if user is None:
            return
        exists, owner = store.drawing_owner(drawing_id)
        if exists and owner != user:
            raise HTTPException(404, "No such drawing")

    def save_drawing(store, symbol: str, user: str | None, drawing_id: str, body: dict) -> dict:
        try:
            row = clean_drawing(drawing_id, body)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        check_owner(store, drawing_id, user)
        stored = {**row, "source": current_source(), "symbol": symbol}
        if user is not None:
            stored["user_id"] = user
        store.drawing_put(stored)
        drawings_changed()  # a moved drawing moves its alert
        return row

    @app.get("/api/drawings")
    def get_drawings(request: Request, symbol: str | None = Query(None)) -> dict:
        """The drawings and their alerts, this account's when the login is on."""
        store = drawing_store()
        symbol = drawing_symbol(symbol)
        user = viewer_of(request).scope()
        rows = store.drawings(current_source(), symbol, user)
        alerts = alerts_of(store, symbol, user)
        return {"source": current_source(), "symbol": symbol, "drawings": [drawing_payload(r) for r in rows],
                "alerts": [alert_payload(a) for a in alerts]}

    @app.get("/api/drawings/alerts")
    def get_drawing_alerts(request: Request) -> dict:
        """Just the alerts, polled after each scan so a fired one greys out on the chart."""
        alerts = alerts_of(drawing_store(), current().symbol, viewer_of(request).scope())
        return {"alerts": [alert_payload(a) for a in alerts]}

    @app.put("/api/drawings/{drawing_id}/alert")
    def put_drawing_alert(drawing_id: str, request: Request, body: dict = Body(...)) -> dict:
        """Set (or re-arm) a drawing's alert: only closed bars from now on count."""
        store = drawing_store()
        mine = store.drawings(current_source(), current().symbol, viewer_of(request).scope())
        drawing = next((d for d in mine if d["id"] == drawing_id), None)
        if drawing is None:
            raise HTTPException(404, "No such drawing: save it first")
        _, _, m1 = current().snapshot()
        armed_bar = int(m1.index[-1].timestamp()) if m1 is not None and len(m1) else None
        try:
            row = clean_alert(drawing["kind"], body, armed_bar)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        row = {"drawing_id": drawing_id, "source": current_source(), "symbol": current().symbol, **row}
        store.drawing_alert_put(row)
        drawings_changed()
        return alert_payload(row)

    @app.delete("/api/drawings/{drawing_id}/alert")
    def delete_drawing_alert(drawing_id: str, request: Request) -> dict:
        store = drawing_store()
        check_owner(store, drawing_id, viewer_of(request).scope())
        if not store.drawing_alert_delete(drawing_id, current_source(), current().symbol):
            raise HTTPException(404, "That drawing has no alert")
        drawings_changed()
        return {"deleted": drawing_id}

    @app.put("/api/drawings/{drawing_id}")
    def put_drawing(drawing_id: str, request: Request, body: dict = Body(...),
                    symbol: str | None = Query(None)) -> dict:
        symbol = drawing_symbol(symbol)
        return save_drawing(drawing_store(), symbol, viewer_of(request).scope(), drawing_id, body)

    @app.delete("/api/drawings/{drawing_id}")
    def delete_drawing(drawing_id: str, request: Request, symbol: str | None = Query(None)) -> dict:
        store = drawing_store()
        check_owner(store, drawing_id, viewer_of(request).scope())
        if not store.drawing_delete(drawing_id, current_source(), drawing_symbol(symbol)):
            raise HTTPException(404, "No such drawing")
        drawings_changed()
        return {"deleted": drawing_id}

    @app.get("/api/candles")
    def get_candles(tf: str = Query("1H"), limit: int = Query(200, ge=10, le=2000),
                    before: int | None = Query(None)) -> dict:
        """The latest candles with their levels; with ``before`` (unix), older candles only, for scrolling back."""
        timeframe = TIMEFRAMES_BY_NAME.get(tf.upper())
        if timeframe is None:
            raise HTTPException(404, f"unknown timeframe {tf!r}")
        engine = current()
        native = engine.state.native.get(timeframe.name)
        if native is not None and native.empty:
            native = None
        if before is not None:
            try:
                if native is not None:
                    older, more = older_native(engine, native, timeframe, before, limit)
                else:
                    older, more = older_candles(engine, timeframe, before, limit)
            except RuntimeError as exc:  # the feed is down
                raise HTTPException(503, str(exc)) from exc
            return {"timeframe": timeframe.name, "candles": _candle_rows(older), "has_more": more}
        _, result, m1 = engine.snapshot()
        if result is None or m1 is None:
            raise HTTPException(503, "no data yet")
        # Include the still-forming candle so the chart matches the live price: built from M1 on
        # the grid of the source's own candles when it has them.
        if native is not None:
            live = forming(native, m1, timeframe.minutes)
            candles = (pd.concat([native, live]) if len(live) else native).tail(limit)
        else:
            candles = resample_ohlcv(m1, timeframe, drop_incomplete=False).tail(limit)
        tf_result = next((r for r in result.results if r.timeframe.name == timeframe.name), None)
        levels = [lv.to_dict() for s in tf_result.sets.values() for lv in s.active] if tf_result else []
        swings = [sw.to_dict() for sw in tf_result.swings] if tf_result else []
        return {
            "timeframe": timeframe.name,
            "price": result.price,
            "candles": _candle_rows(candles),
            "levels": levels,
            "swings": swings,  # confirmed swing points labelled HH / LH / HL / LL
        }

    # ---- another symbol in a full-screen pane: candles and live price only (markets.py) ----
    markets = Markets()

    def market_call(fn):
        try:
            return fn()
        except MarketError as exc:
            raise HTTPException(exc.status, str(exc)) from exc

    @app.get("/api/markets/candles")
    def market_candles(symbol: str = Query(...), tf: str = Query("1H"), limit: int = Query(300, ge=10, le=2000),
                       before: int | None = Query(None)) -> dict:
        """A pane's own symbol (e.g. FX:XAGUSD), from TradingView. No levels: only the source's symbol is scanned."""
        timeframe = TIMEFRAMES_BY_NAME.get(tf.upper())
        if timeframe is None:
            raise HTTPException(404, f"unknown timeframe {tf!r}")
        sym = market_call(lambda: clean_symbol(symbol))
        candles = market_call(lambda: markets.candles(sym, timeframe, limit, current_clock(), before))
        precision = market_call(lambda: markets.precision(sym))
        return {"symbol": sym, "timeframe": timeframe.name, "precision": precision,
                "price": float(candles["close"].iloc[-1]) if len(candles) else None,
                "candles": _candle_rows(candles), "has_more": len(candles) > 0, "levels": [], "swings": []}

    @app.get("/api/markets/tick")
    def market_tick(symbol: str = Query(...)) -> dict:
        """The live price of a pane's own symbol (unix time on the feed's clock)."""
        sym = market_call(lambda: clean_symbol(symbol))
        return market_call(lambda: markets.tick(sym, current_clock()))

    # ---- markets: the symbol dropdown's list (Settings > Markets, storage.markets) ----
    def market_store():
        store = runtime.store if runtime else target.store
        if store is None:
            raise HTTPException(409, "The markets list needs a database")
        return store

    def markets_payload(store) -> dict:
        return {"markets": store.markets()}

    @app.get("/api/markets")
    def get_markets() -> dict:
        return markets_payload(market_store())

    @app.post("/api/markets")
    def add_market(body: dict = Body(...)) -> dict:
        """Add a TradingView symbol to the dropdown; it is checked with TradingView first."""
        store = market_store()
        sym = market_call(lambda: clean_symbol(str(body.get("symbol") or "")))
        if any(m["symbol"] == sym for m in store.markets()):
            raise HTTPException(409, f"{sym} is already in the list")
        info = market_call(lambda: markets.info(sym))
        try:
            row = clean_market({"label": sym.split(":", 1)[1], "name": info.get("description"),
                                "venue": info.get("exchange"), **{k: v for k, v in body.items() if v is not None},
                                "symbol": sym})
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        store.add_market(row)
        return markets_payload(store)

    @app.put("/api/markets")
    def put_markets(body: dict = Body(...)) -> dict:
        """Reorder, rename and set keep_live: the same symbols as listed, in their new order."""
        store = market_store()
        given = body.get("markets")
        if not isinstance(given, list):
            raise HTTPException(422, "markets must be a list")
        try:
            rows = [clean_market(m if isinstance(m, dict) else {}) for m in given]
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if sorted(r["symbol"] for r in rows) != sorted(m["symbol"] for m in store.markets()):
            raise HTTPException(422, "List every market once: add or delete one with POST or DELETE")
        store.save_markets(rows)
        return markets_payload(store)

    @app.delete("/api/markets")
    def delete_market(symbol: str = Query(...)) -> dict:
        store = market_store()
        sym = market_call(lambda: clean_symbol(symbol))
        listed = store.markets()
        if not any(m["symbol"] == sym for m in listed):
            raise HTTPException(404, f"{sym} isn't in the list")
        if sym == current().symbol:
            raise HTTPException(409, f"{sym} is being scanned: pick another symbol in Settings first")
        if len(listed) == 1:
            raise HTTPException(409, "Keep at least one market in the list")
        store.delete_market(sym)
        return markets_payload(store)

    # ---- bar replay: the market as it stood at a past minute (replay.py) ----
    replay_cache = ReplayCache()

    def replay_bars(at: int) -> pd.DataFrame:
        """M1 history reaching back far enough for one scan before ``at``: stored bars plus the live buffer."""
        engine = current()
        _, _, m1 = engine.snapshot()
        store = runtime.store if runtime else target.store
        parts = []
        if store and engine.feed.persist:
            span = int(engine.buffer.max_bars * 60 * 1.6) + 3 * 86400  # weekends and holidays have no bars
            parts.append(store.load_bar_range(current_source(), engine.symbol, at - span, at))
        if m1 is not None:
            parts.append(m1)
        parts = [p for p in parts if p is not None and len(p)]
        if not parts:
            raise HTTPException(503, "no data yet")
        bars = pd.concat(parts)
        return bars[~bars.index.duplicated(keep="last")].sort_index()

    @app.get("/api/replay/range")
    def replay_range() -> dict:
        """The earliest and latest minute a replay can start at (unix, feed clock)."""
        engine = current()
        _, _, m1 = engine.snapshot()
        if has_native(engine.state.native):
            span = native_range(m1, engine.state.native, engine.buffer.store, engine.buffer.key)
            if span is None:
                raise HTTPException(503, "no data yet")
            return span
        store = runtime.store if runtime else target.store
        first = last = None
        if store and engine.feed.persist:
            _, first, last = store.bar_bounds(current_source(), engine.symbol)
        if m1 is not None and len(m1):
            first = min(first or 10**12, int(m1.index[0].timestamp()))
            last = max(last or 0, int(m1.index[-1].timestamp()))
        if first is None:
            raise HTTPException(503, "no data yet")
        # A scan needs its lookback of history before the clock.
        return {"first": first + engine.buffer.max_bars // 2 * 60, "last": last + 60}

    @app.get("/api/replay")
    def get_replay(at: int = Query(...), tf: str = Query("1H"), limit: int = Query(200, ge=10, le=2000)) -> dict:
        """The scan and ``tf`` candles at the replay clock ``at`` (unix, feed clock). Nothing after it."""
        timeframe = TIMEFRAMES_BY_NAME.get(tf.upper())
        if timeframe is None:
            raise HTTPException(404, f"unknown timeframe {tf!r}")
        at = at - at % 60  # whole minutes
        engine = current()
        key = (id(engine), current_source(), at, timeframe.name, limit)
        try:
            if has_native(engine.state.native):
                def make():
                    try:
                        m1 = replay_bars(at)
                    except HTTPException:
                        m1 = None
                    return native_view(m1, engine.state.native, engine.buffer.store, engine.buffer.key, cfg, at,
                                       timeframe, limit)
                out = replay_cache.get(key, make)
            else:
                out = replay_cache.get(key, lambda: replay_view(replay_bars(at), cfg, at, timeframe, limit))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {**out, "candles": _candle_rows(out["candles"])}

    @app.get("/api/quarters")
    def get_quarters(at: int | None = Query(None)) -> dict:
        """Quarterly theory blocks (week, session, 90 minutes) over the loaded M1 history; with
        ``at`` (unix, feed clock), at that replay clock, from the bars closed by then only."""
        engine = current()
        version, _, m1 = engine.snapshot()
        if m1 is None:
            raise HTTPException(503, "no data yet")
        if at is not None:
            at = at - at % 60
            bars = history_upto(m1, engine.buffer.store, engine.buffer.key, at, QUARTER_DAYS)
            return quarters_payload(bars, current_clock())
        key = (id(engine), version, current_clock())
        if quarters_cache.get("key") != key:
            quarters_cache.update(key=key, value=quarters_payload(m1, current_clock()))
        return quarters_cache["value"]

    # ---- session shading and reference levels: the live buffer, reaching back into the stored
    # bars far enough to cover the previous month ----
    levels_cache: dict = {}

    @app.get("/api/sessions")
    def get_sessions(at: int | None = Query(None)) -> dict:
        """Killzones and reference levels (previous day / week / month, Asia range, opens) for the chart;
        with ``at`` (unix, feed clock), at that replay clock, from the bars closed by then only."""
        engine = current()
        version, _, m1 = engine.snapshot()
        if m1 is None or m1.empty:
            raise HTTPException(503, "no data yet")
        if at is not None:
            at = at - at % 60
            return reference_levels(history_upto(m1, engine.buffer.store, engine.buffer.key, at, LEVELS_DAYS),
                                    current_clock())
        clock, key = current_clock(), (current_source(), engine.symbol, current_clock())
        if levels_cache.get("key") == (key, version):
            return levels_cache["value"]
        base = levels_cache.get("base")
        if base is None or base["key"] != key or time.monotonic() - base["at"] > LEVELS_TTL:
            store = runtime.store if runtime else target.store
            older = None
            if store and engine.feed.persist:
                start = int((m1.index[-1] - pd.Timedelta(days=LEVELS_DAYS)).timestamp())
                older = store.load_bar_range(current_source(), engine.symbol, start, int(m1.index[0].timestamp()) - 60)
            base = {"key": key, "at": time.monotonic(), "older": older}
        older = base["older"]
        bars = pd.concat([older[older.index < m1.index[0]], m1]) if older is not None and len(older) else m1
        value = reference_levels(bars, clock)
        levels_cache.update(base=base, key=(key, version), value=value)
        return value

    # ---- move distribution: stored history's periods (slow to read, kept a while) + the live buffer's ----
    dist_cache: dict = {}

    def distribution_tables():
        engine = current()
        _, _, m1 = engine.snapshot()
        if m1 is None or m1.empty:
            raise HTTPException(503, "no data yet")
        clock, key = current_clock(), (current_source(), engine.symbol, current_clock())
        base = dist_cache.get(key)
        if base is None or time.monotonic() - base["at"] > DIST_TTL:
            store = runtime.store if runtime else target.store
            stored = store.load_bars(current_source(), engine.symbol, DIST_BARS) if store and engine.feed.persist else None
            union = pd.concat([stored[stored.index < m1.index[0]], m1]) if stored is not None and len(stored) else m1
            try:
                d1 = engine.call(lambda feed: feed.daily_history(clock, DIST_DAYS), timeout=60)
            except Exception:  # noqa: BLE001 - the M1 history alone still works
                log.debug("no daily history", exc_info=True)
                d1 = None
            base = {"at": time.monotonic(), "blocks": quarter_blocks(union, clock), "d1": d1}
            dist_cache.clear()
            dist_cache[key] = base
        # Closed history from the cache, the recent days (from the second one the buffer holds whole) fresh.
        fresh = quarter_blocks(m1, clock)
        days = fresh["week"]
        cutoff = days[1].day if len(days) > 1 else (days[0].day if days else None)
        merged = {row: [b for b in base["blocks"][row] if cutoff is None or b.day < cutoff] +
                  [b for b in fresh[row] if cutoff is not None and b.day >= cutoff] for row in fresh}
        return distribution_tables_of(merged, base["d1"])

    @app.get("/api/distribution")
    def get_distribution(period: str = Query("day"), measure: str = Query("change"), lookback: str = Query("1y"),
                         weekday: bool = Query(False), session: bool = Query(False),
                         bins: int = Query(40, ge=10, le=80)) -> dict:
        """How unusual the current period's move is against past closed periods (see distribution.py)."""
        try:
            return move_distribution(distribution_tables(), period, measure, lookback, weekday, session, bins)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/clock/feed")
    def ny_to_feed(ny: str = Query(..., description="New York wall time, e.g. 2026-09-24T09:30")) -> dict:
        """A New York wall time as the chart's feed-clock unix seconds (for go to date)."""
        try:
            wall = pd.Timestamp(ny)
        except ValueError as exc:
            raise HTTPException(422, "ny is a date and time like 2026-09-24T09:30") from exc
        if wall.tzinfo is not None:
            raise HTTPException(422, "ny is a New York wall time, without an offset")
        # A time the spring change skips moves on to 03:00; one the autumn change repeats takes the first.
        aware = wall.tz_localize(NEW_YORK, ambiguous=True, nonexistent="shift_forward")
        feed = utc_to_feed(aware, current_clock())
        return {"ny": wall.isoformat(), "feed": feed.isoformat(), "feed_unix": int(feed.timestamp())}

    @app.get("/api/bias")
    def get_bias() -> dict:
        return {"bias": bias_payload()}

    @app.put("/api/bias")
    def put_bias(body: dict = Body(...)) -> dict:
        """Set the trade bias ({direction, note, expiry}); a null direction clears it."""
        if runtime is None:
            raise HTTPException(409, "The bias can only be set when the server runs with --serve")
        if not body.get("direction"):
            runtime.set_bias(None)
            return {"bias": None}
        new = TradeBias(str(body["direction"]), str(body.get("note") or ""), str(body.get("expiry") or "day"))
        if errors := new.validate():
            raise HTTPException(422, "; ".join(errors))
        runtime.set_bias(new.stamped())
        return {"bias": bias_payload()}

    # ---- news reactions: how gold moved after past releases of each event type ----
    reactions = NewsReactions(runtime.store) if runtime and runtime.store else None

    def news_bars(start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
        """M1 bars (feed clock) from the live buffer, and from the stored history before it."""
        engine = current()
        _, _, m1 = engine.snapshot()
        part = m1[(m1.index >= start) & (m1.index <= end)] if m1 is not None and len(m1) else None
        if (part is None or part.empty or part.index[0] > start) and runtime and runtime.store and engine.feed.persist:
            stored = runtime.store.load_bar_range(current_source(), engine.symbol, _unix(start), _unix(end))
            if len(stored):
                part = stored if part is None or part.empty else pd.concat([stored[stored.index < part.index[0]], part])
        return part if part is not None else pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

    def news_stats() -> dict[str, dict]:
        if reactions is None or runtime.calendar is None:
            return {}
        s = runtime.calendar.settings
        return reactions.stats(news_bars, current_clock(), s.currencies, s.impacts,
                               key=(current_source(), current().symbol))

    def with_chart_times(snap: dict) -> dict:
        """Add each event's time on the chart's (feed clock) axis, so news lines up with the candles,
        and how gold moved after past releases of it."""
        clock = current_clock()
        stats = news_stats() if snap["events"] or snap["week"] else {}
        for key in ("events", "week"):
            snap[key] = [{**e, "chart_time_unix": _unix(utc_to_feed(pd.Timestamp(e["time"]), clock)),
                          "reaction": stats.get(event_key(e["currency"], e["title"]))} for e in snap[key]]
        if runtime and runtime.store:
            snap["history"] = history_summary(runtime.store)
        return snap

    @app.get("/api/calendar/reactions")
    def calendar_reactions() -> dict:
        """Per event type: gold's move after past releases, from the stored calendar and M1 bars."""
        if reactions is None or runtime.calendar is None:
            return {"available": False, "types": [], "history": None}
        types = sorted(news_stats().values(), key=lambda s: (-s["count"], s["currency"], s["title"]))
        return {"available": True, "types": types, "history": history_summary(runtime.store)}

    @app.post("/api/calendar/import")
    async def calendar_import(request: Request, zone: str = "UTC") -> dict:
        """Add a past calendar (CSV, raw body) to the history."""
        if not runtime or not runtime.store:
            raise HTTPException(409, "Importing a calendar needs the server running with --serve and a database")
        try:
            rows = parse_csv(await request.body(), zone)
        except CalendarImportError as exc:
            raise HTTPException(422, str(exc)) from exc
        runtime.store.calendar_put(rows)
        if reactions:
            reactions.invalidate()
        return {"imported": len(rows), "history": history_summary(runtime.store)}

    @app.get("/api/calendar")
    def get_calendar() -> dict:
        """Upcoming news matching the calendar settings (fetched in the background, at most hourly)."""
        if not runtime or runtime.calendar is None:
            return {"editable": False, "events": [], "week": []}
        return {"editable": True, **with_chart_times(runtime.calendar.snapshot())}

    @app.put("/api/calendar")
    def put_calendar(body: dict = Body(...)) -> dict:
        if not runtime or runtime.calendar is None:
            raise HTTPException(409, "The calendar is only available when the server runs with --serve")
        try:
            new = CalendarSettings.from_dict(body)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if errors := new.validate():
            raise HTTPException(422, "; ".join(errors))
        runtime.calendar.settings = new  # saved in the store too
        return {"editable": True, **with_chart_times(runtime.calendar.snapshot())}

    def settings_payload() -> dict:
        engine = current()
        _, _, m1 = engine.snapshot()
        with engine.state.lock:
            running = {
                "source": current_source(),
                "symbol": engine.symbol,
                "version": engine.state.version,
                "scanned_at": _iso(engine.state.scanned_at),
                "error": engine.state.error,
                "conn": engine.state.conn,
                "attempt": engine.state.attempt,
                "max_attempts": None if engine.feed.retry_connect else RECONNECT_ATTEMPTS,
                "bars_loaded": 0 if m1 is None else len(m1),
                "bars_needed": engine.buffer.max_bars,
                "first_bar": _iso(m1.index[0]) if m1 is not None and len(m1) else None,
                "last_bar": _iso(m1.index[-1]) if m1 is not None and len(m1) else None,
            }
        store = runtime.store if runtime else engine.store
        return {
            "editable": runtime is not None,
            "settings": runtime.settings.to_dict() if runtime else None,
            "sources": catalog(),
            "running": running,
            "storage": {**store.describe(), "series": store.bar_stats()} if store else None,
        }

    @app.get("/api/settings")
    def get_settings() -> dict:
        return settings_payload()

    @app.get("/api/series")
    def get_series() -> dict:
        """The stored series and how their ingest is going (Settings > Data source)."""
        store = runtime.store if runtime else engine.store
        return {"series": store.series_status() if store else []}

    @app.put("/api/settings")
    def put_settings(body: dict = Body(...)) -> dict:
        if runtime is None:
            raise HTTPException(409, "Settings can only be changed when the server runs with --serve")
        try:
            new = DataSettings.from_dict({**DataSettings().to_dict(), **body})
        except (TypeError, ValueError) as exc:
            raise HTTPException(422, f"Invalid settings: {exc}") from exc
        errors = new.validate()
        ok, reason = source_availability(new.source) if not errors else (True, None)
        if not ok:
            errors.append(reason)
        if errors:
            raise HTTPException(422, "; ".join(errors))
        if runtime.store:
            runtime.store.set_setting(SETTINGS_KEY, new.to_dict())
        runtime.apply(new)
        return settings_payload()

    @app.post("/api/settings/reconnect")
    def reconnect() -> dict:
        if runtime is None:
            raise HTTPException(409, "The feed can only be restarted when the server runs with --serve")
        runtime.reconnect()
        return settings_payload()

    def alerts_payload() -> dict:
        alerts = runtime.alerts if runtime else None
        client = alerts.client if alerts else None
        store = runtime.store if runtime else None
        return {
            "editable": alerts is not None,
            "token_set": bool(client and client.token),
            # Where the token comes from ("saved", "session" or "env"); never the token itself.
            "token_source": get_secret("telegram_bot_token")[1],
            "chat_id_set": bool(client and client.chat_id),
            "configured": bool(alerts and alerts.configured),
            "settings": alerts.settings.to_dict() if alerts else None,
            "last_error": (alerts.last_error if alerts else None) or (runtime.drawing_alerts.last_error
                                                                  if runtime and runtime.drawing_alerts else None),
            "recent": store.recent_alerts(20) if store else [],
        }

    @app.get("/api/alerts")
    def get_alerts() -> dict:
        return alerts_payload()

    @app.put("/api/alerts")
    def put_alerts(body: dict = Body(...)) -> dict:
        if not runtime or runtime.alerts is None:
            raise HTTPException(409, "Alerts can only be changed when the server runs with --serve")
        new = AlertSettings.from_dict(body)
        if errors := new.validate():
            raise HTTPException(422, "; ".join(errors))
        token_changed = update_secrets(body, ["telegram_bot_token"])
        chat_changed = new.resolved_chat_id != runtime.alerts.settings.resolved_chat_id
        if runtime.store:
            runtime.store.set_setting(ALERTS_KEY, new.to_dict())
        runtime.alerts.settings = new
        if token_changed or chat_changed:
            runtime.alerts.client = telegram_client(new)
        return alerts_payload()

    @app.get("/api/alerts/chats")
    def alert_chats() -> dict:
        """Chats that messaged the bot recently, to pick the chat id without a terminal."""
        if not runtime or runtime.alerts is None:
            raise HTTPException(409, "Alerts are only available when the server runs with --serve")
        client = runtime.alerts.client
        if client is None:
            raise HTTPException(409, "Save the bot token first")
        try:
            return {"chats": client.chats()}
        except TelegramError as exc:
            raise HTTPException(502, str(exc)) from exc

    @app.post("/api/alerts/test")
    def test_alert() -> dict:
        if not runtime or runtime.alerts is None:
            raise HTTPException(409, "Alerts are only available when the server runs with --serve")
        try:
            runtime.alerts.send_test(current().symbol)
        except TelegramError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {"ok": True}

    # ---- chart snapshots (PNG), for the journal ----
    shots = snapshots or Snapshots()

    @app.post("/api/snapshots")
    async def upload_snapshot(request: Request) -> dict:
        """A chart snapshot made by the dashboard (raw PNG body), kept under data/snapshots."""
        try:
            sid = shots.save(await request.body())
        except SnapshotError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"id": sid, "url": f"/api/snapshots/{sid}.png"}

    @app.get("/api/snapshots/{snapshot_id}.png")
    def get_snapshot(snapshot_id: str):
        path = shots.path(snapshot_id)
        if path is None:
            raise HTTPException(404, "No such snapshot")
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=31536000, immutable"})

    def market_now() -> dict:
        """The market as it is, for a journal entry to keep (journal/market.py)."""
        _, result, _ = current().snapshot()
        bias = trade_bias()
        news = runtime.calendar.upcoming() if runtime and runtime.calendar else []
        with current().state.lock:
            live = current().state.live
        return freeze(result.to_dict(bias) if result else None, bias.to_dict() if bias else None, news,
                      current().symbol, current_source(), live["price"] if live else None)

    # ---- workspaces: named window sets and chart layouts (workspaces.py) ----
    def workspaces(request: Request) -> Workspaces:
        store = runtime.store if runtime else target.store
        if store is None:
            raise HTTPException(409, "Workspaces need a database")
        return Workspaces(store, viewer_of(request).scope())

    @app.get("/api/workspaces")
    def list_workspaces(request: Request) -> dict:
        return {"workspaces": workspaces(request).list()}

    @app.get("/api/workspaces/{name}")
    def get_workspace(name: str, request: Request) -> dict:
        try:
            return workspaces(request).get(name)
        except KeyError:
            raise HTTPException(404, "No such workspace") from None

    @app.put("/api/workspaces/{name}")
    def put_workspace(name: str, request: Request, body: dict = Body(...)) -> dict:
        try:
            return workspaces(request).save(name, body.get("layout") or {}, body.get("windows") or [])
        except WorkspaceError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.delete("/api/workspaces/{name}")
    def delete_workspace(name: str, request: Request) -> dict:
        return {"deleted": workspaces(request).delete(name)}

    # ---- drawing templates: named drawing styles (drawing_templates.py) ----
    def drawing_templates(request: Request) -> DrawingTemplates:
        store = runtime.store if runtime else target.store
        if store is None:
            raise HTTPException(409, "Drawing templates need a database")
        return DrawingTemplates(store, viewer_of(request).scope())

    @app.get("/api/drawing-templates")
    def list_drawing_templates(request: Request) -> dict:
        return {"templates": drawing_templates(request).list()}

    @app.put("/api/drawing-templates/{family}/{name}")
    def put_drawing_template(family: str, name: str, request: Request, body: dict = Body(...)) -> dict:
        try:
            return drawing_templates(request).save(family, name, body)
        except TemplateError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.delete("/api/drawing-templates/{family}/{name}")
    def delete_drawing_template(family: str, name: str, request: Request) -> dict:
        if not drawing_templates(request).delete(family, name):
            raise HTTPException(404, "No such template")
        return {"deleted": name}

    # ---- an account's preferences, and the preview's local data into it (prefs.py) ----
    def settings_store():
        store = runtime.store if runtime else target.store
        if store is None:
            raise HTTPException(503, "No database. Remove XAU_DB_URL=none (or fix it) in .env, then restart Wednesday.")
        return store

    @app.get("/api/prefs")
    def get_preferences(request: Request) -> dict:
        """This account's dashboard preferences (layout, chart type...)."""
        return {"prefs": get_prefs(settings_store(), viewer_of(request).scope())}

    @app.put("/api/prefs")
    def put_preferences(request: Request, body: dict = Body(...)) -> dict:
        """Merge ``{key: value}`` into the preferences; null removes a key."""
        try:
            return {"prefs": put_prefs(settings_store(), viewer_of(request).scope(), body)}
        except PrefsError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/me/import")
    def import_mine(request: Request, body: dict = Body(...)) -> dict:
        """What the browser kept during the preview (drawings, templates, workspaces, preferences),
        into the logged-in account; what it already has stays."""
        store, who = settings_store(), viewer_of(request).scope()
        try:
            templates, spaces, prefs = import_settings(store, who, body)
        except PrefsError as exc:
            raise HTTPException(422, str(exc)) from exc
        drawn = 0
        sent = body.get("drawings")
        for item in (sent if isinstance(sent, list) else [])[:MAX_IMPORT_DRAWINGS]:
            drawing = item.get("drawing") if isinstance(item, dict) else None
            if not isinstance(drawing, dict) or not isinstance(drawing.get("id"), str):
                continue
            symbol = item.get("symbol") if isinstance(item.get("symbol"), str) else None
            try:
                symbol = drawing_symbol(symbol)
                if store.drawing_owner(drawing["id"])[0]:
                    continue  # there already
                save_drawing(store, symbol, who, drawing["id"], drawing)
            except HTTPException:
                continue
            drawn += 1
        return {"drawings": drawn, "templates": templates, "workspaces": spaces, "prefs": prefs}

    app.include_router(journal_router(lambda: runtime.journals if runtime else None, current,
                                      lambda: features(app.state.plugins), shots, market_now))

    # Plugins mount their routes before the dashboard's catch-all static mount below.
    plugins = load_plugins(app, runtime) if runtime else []
    app.state.plugins = plugins
    app.state.store = runtime.store if runtime else target.store  # the desktop app keeps its windows there

    @app.get("/api/plugins")
    def get_plugins() -> dict:
        """Installed plugins and the features they provide (the dashboard unlocks screens from this)."""
        enabled = features(plugins)
        return {"api": PLUGIN_API, "plugins": [p.to_dict() for p in plugins], "features": enabled,
                "catalog": feature_catalog(enabled)}

    def licence_provider():
        return runtime.hooks.licence if runtime else None

    @app.get("/api/licence")
    def get_licence() -> dict:
        """The licence, when a plugin handles licences; otherwise just that none does."""
        provider = licence_provider()
        return {"available": False} if provider is None else {"available": True, **provider.status()}

    def download_plugin(key: str):
        """No plugin handles licences yet: a licence key from the licence server fetches Wednesday EE."""
        if runtime is None:
            raise HTTPException(409, "The licence needs the server running with --serve")
        if not key.upper().startswith("WEDK-"):
            raise HTTPException(409, "Wednesday EE isn't installed. Enter a licence key (WEDK-...) "
                                     "and Wednesday downloads it.")
        try:
            manifest = plugin_install.install(key, runtime.store)
        except plugin_install.InstallError as exc:
            raise HTTPException(422, str(exc)) from exc
        for info in load_new_plugins(app, runtime, plugins):
            if not info.loaded:
                raise HTTPException(500, f"Wednesday EE {manifest['version']} was downloaded but didn't load: "
                                         f"{info.error}")
        provider = licence_provider()
        if provider is None:
            raise HTTPException(500, "Wednesday EE was downloaded; restart Wednesday to finish")
        return provider

    @app.put("/api/licence")
    def put_licence(body: dict = Body(...)) -> dict:
        key = str(body.get("key") or "").strip()
        if not key:
            raise HTTPException(422, "Paste a licence key")
        provider = licence_provider() or download_plugin(key)
        try:
            return {"available": True, **provider.activate(key)}
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.delete("/api/licence")
    def delete_licence() -> dict:
        provider = licence_provider()
        if provider is None:
            raise HTTPException(409, "No plugin handles licences")
        return {"available": True, **provider.clear()}

    ui = Path(ui_dir or os.environ.get("XAU_UI_DIR") or DEFAULT_UI_DIR)
    if (ui / "index.html").is_file():
        app.mount("/", StaticFiles(directory=ui, html=True), name="ui")
    else:
        @app.get("/", response_class=HTMLResponse)
        def no_ui() -> str:
            return (
                "<h1>XAU screener API is running</h1>"
                f"<p>Dashboard not built yet (looked in <code>{ui}</code>). "
                "Run <code>npm install && npm run build</code> in <code>web/</code>, "
                "or use the dev server: <code>npm run dev</code>.</p>"
                '<p>API docs: <a href="/api/docs">/api/docs</a></p>'
            )

    return app
