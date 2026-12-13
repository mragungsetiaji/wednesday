import { startTransition, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import { fetchQuarters, fetchScan, fetchSessions, fetchSettings, saveSettings, type QuartersResponse, type ScanResponse, type SessionsResponse } from "./api";
import { useCalendar } from "./calendarData";
import { buildEvents, buildZones, quarterRowsFor, useCandles, type LayerOptions } from "./chartData";
import { TimeframeMenu } from "./components/TimeframeMenu";
import { AccountMenu } from "./components/AccountMenu";
import { ChartFocus, LayoutMenu } from "./components/ChartFocus";
import { MainGrid } from "./components/MainGrid";
import type { LayoutId } from "./focusLayouts";
import { ChartPopOut } from "./components/ChartPopOut";
import { PerfOverlay } from "./components/PerfOverlay";
import { LinkMenu, useChartLink } from "./components/LinkMenu";
import { WorkspaceMenu } from "./components/WorkspaceMenu";
import { openChartWindow, useDesktopApi } from "./desktop";
import type { LinkGroup } from "./windowLink";
import { DistributionPanel } from "./components/DistributionPanel";
import { Dock } from "./components/Dock";
import { DrawingStyleBar } from "./components/DrawingStyleBar";
import { DrawingToolbar } from "./components/DrawingToolbar";
import { EventsPanel } from "./components/EventsPanel";
import { JournalPage } from "./components/JournalPage";
import { NewsAlert } from "./components/NewsAlert";
import { ChartKeys } from "./components/ChartKeys";
import { LevelsMenu } from "./components/LevelsMenu";
import { toast, Toasts } from "./components/Toasts";
import { ChartMarket, PriceChart, SHOW_SHORTCUTS, type ChartNav } from "./components/PriceChart";
import { QuartersPanel } from "./components/QuartersPanel";
import { Rail } from "./components/Rail";
import { SettingsPage } from "./components/SettingsPage";
import { SOURCES, StatusBar } from "./components/StatusBar";
import { StructurePanel } from "./components/StructurePanel";
import { TimeframeTable } from "./components/TimeframeTable";
import { BookIcon, ChartIcon, PopOutIcon, SidePanelIcon, SlidersIcon } from "./icons";
import { TcIcon } from "./tcIcons";
import { LayersMenu } from "./components/LayersMenu";
import { ChartSettingsMenu, ChartTypeMenu, IndicatorsMenu, MoreMenu, SymbolMenu, ThemeButton } from "./components/ChartTopMenus";
import { SnapshotMenu, type SnapshotSource } from "./components/SnapshotMenu";
import { usePref } from "./prefs";
import { newsMarks } from "./newsPrimitive";
import { buildRail } from "./rail";
import { levelGroups, levelView, DEFAULT_LEVELS, type LevelGroup } from "./refLevels";
import { useDrawings } from "./drawingsData";
import { useReplay, useReplayQuarters, useReplaySessions, useReplayView } from "./replayData";
import { ReplayBar } from "./components/ReplayBar";
import { TabTitle } from "./components/TabTitle";
import { useLiveFeed } from "./liveData";
import { useChartPalette } from "./theme";

const MAC = typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform);
const MOD = MAC ? "⌘" : "Ctrl+";

const POLL_MS = 5000;
const STALE_MS = 150_000; // no successful scan for 2.5 minutes

/** Whether `since` (ms) is more than `ms` ago. Flips once when it gets that old, so nothing re-renders every second. */
function useOlderThan(since: number | null, ms: number): boolean {
  const [old, setOld] = useState(false);
  useEffect(() => {
    const left = since === null ? Infinity : since + ms - Date.now();
    setOld(left <= 0);
    if (left <= 0 || left === Infinity) return;
    const id = setTimeout(() => setOld(true), left);
    return () => clearTimeout(id);
  }, [since, ms]);
  return old;
}

type View = "chart" | "journal" | "settings" | "popout";
const viewFromHash = (): View => {
  const h = window.location.hash;
  if (h === "#settings" || h.startsWith("#settings/")) return "settings";
  if (h === "#journal") return "journal";
  if (h.startsWith("#popout")) return "popout";
  return "chart";
};

function useView(): [View, (v: View) => void] {
  const [view, setView] = useState<View>(viewFromHash);
  useEffect(() => {
    const onHash = () => setView(viewFromHash());
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);
  const go = useCallback((v: View) => {
    window.location.hash = v === "chart" ? "" : v;
    setView(v);
  }, []);
  return [view, go];
}

const CLOCK_NAMES: Record<string, string> = { UTC: "UTC", "NY+7": "broker server time (New York +7)" };

export default function App() {
  const palette = useChartPalette();
  const [data, setData] = useState<ScanResponse | null>(null);
  const [fetchError, setFetchError] = useState<string | null>(null);
  const [tf, setTf] = usePref("xau.tf", "1H");
  const [showHigherTf, setShowHigherTf] = usePref("xau.otherTf", true);
  const [showMidOb, setShowMidOb] = usePref("xau.midOb", true);
  const [hidden, setHidden] = usePref<string[]>("xau.hiddenLayers", []);
  // The quarterly pane is an indicator (QT): on the chart or not, and shown or hidden.
  const [quartersAdded, setQuartersAdded] = usePref("xau.quarters", true);
  const [quartersHidden, setQuartersHidden] = usePref("wed.quartersHidden", false);
  const showQuarters = quartersAdded && !quartersHidden;
  const quartersCtl = useMemo(() => ({ added: quartersAdded, hidden: quartersHidden, setAdded: setQuartersAdded,
    setHidden: setQuartersHidden }), [quartersAdded, quartersHidden, setQuartersAdded, setQuartersHidden]);
  const [showSwings, setShowSwings] = usePref("wed.swings", true);
  const [showNews, setShowNews] = usePref("wed.newsLines", true);
  const [savedLevels, setLevelGroups] = usePref<LevelGroup[]>("wed.refLevels", DEFAULT_LEVELS);
  const levelGroupsOn = useMemo(() => levelGroups(savedLevels), [savedLevels]);
  const [sessions, setSessions] = useState<SessionsResponse | null>(null);
  const calendar = useCalendar();
  const upcomingNews = useMemo(() => calendar?.events ?? [], [calendar]);
  const allNews = useMemo(() => newsMarks(calendar?.week ?? []), [calendar]);
  const news = useMemo(() => (showNews ? allNews : []), [allNews, showNews]);
  const [showRail, setShowRail] = usePref("wed.rail", true);
  const [focus, setFocus] = useState(false);
  const [quarters, setQuarters] = useState<QuartersResponse | null>(null);
  const [highlight, setHighlight] = useState<string | null>(null);
  const [view, setView] = useView();

  // Poll the scan; the server rescans once a minute and bumps `version`.
  useEffect(() => {
    let alive = true;
    const tick = async () => {
      try {
        const res = await fetchScan();
        if (!alive) return;
        const biasKey = (d: ScanResponse | null) => JSON.stringify(d?.trade_bias ?? null);
        // A new scan redraws the zones, the ladder and every chart: not urgent, so a drag or zoom
        // in progress stays smooth while it renders.
        startTransition(() => setData((prev) =>
          prev && prev.version === res.version && prev.error === res.error && biasKey(prev) === biasKey(res) ? prev : res));
        setFetchError(null);
      } catch (e) {
        if (alive) setFetchError(e instanceof Error ? e.message : String(e));
      }
    };
    tick();
    const id = setInterval(tick, POLL_MS);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, []);

  // After the bias changes, reload at once: the setups' risk labels come from the server.
  const refreshScan = useCallback(() => {
    fetchScan().then((res) => startTransition(() => setData(res))).catch((e) => setFetchError(e instanceof Error ? e.message : String(e)));
  }, []);

  const version = data?.version ?? 0;
  const tradeBias = data?.trade_bias ?? null;
  const config = data?.config;
  const lookback = config?.lookback ?? 200;
  const timeframes = useMemo(() => config?.timeframes ?? [], [config]);
  const allDetectors = useMemo(() => config?.detectors ?? [], [config]);
  const detectors = useMemo(() => allDetectors.filter((d) => !hidden.includes(d.name)), [allDetectors, hidden]);
  const replay = useReplay();
  const replaying = replay.mode === "on" && view === "chart";
  const picking = replay.mode === "pick" && view === "chart";
  const mainReplay = useReplayView(replaying ? replay.at : null, tf, lookback, replay.setError);
  const liveScan = data?.scan ?? null;
  // In replay everything on the chart page shows the market at the replay clock, never later.
  const scan = replaying ? mainReplay.data?.scan ?? null : liveScan;
  // The live price stays out of this component's state: a tick re-renders only what shows it.
  const liveFeed = useLiveFeed(data?.tick_seconds ?? 0, data?.version ?? 0, refreshScan);
  const live = replaying ? null : liveFeed;
  // The chart page's layout (the layout button): the main chart first, more charts beside it.
  const [mainLayout, setMainLayout] = usePref<LayoutId>("wed.mainLayout", "1");
  // The main drawings' keys (Delete, undo) step aside while a full screen pane on another market has focus.
  const [mainKeys, setMainKeys] = useState(true);
  const drawings = useDrawings(data?.source, data?.symbol, data?.version ?? 0, { keys: mainKeys });

  useEffect(() => {
    if (timeframes.length && !timeframes.includes(tf)) setTf(timeframes[0]);
  }, [timeframes, tf, setTf]);

  const [liveChart, loadOlder] = useCandles(tf, version, lookback, setFetchError);
  const chart = replaying ? mainReplay.chart : liveChart;
  const replayQuarters = useReplayQuarters(replaying ? replay.at : null);
  const replaySessions = useReplaySessions(replaying ? replay.at : null);
  const replayPick = useMemo(() => (picking
    ? { at: replay.pickAt, onMove: replay.setPickAt, onStart: replay.start }
    : null), [picking, replay.pickAt, replay.setPickAt, replay.start]);

  useEffect(() => {
    if (!version) {
      setQuarters(null);
      return;
    }
    let alive = true;
    fetchQuarters()
      .then((res) => alive && setQuarters(res))
      .catch(() => alive && setQuarters(null)); // the pane just stays empty; the scan banner covers feed errors
    return () => {
      alive = false;
    };
  }, [version]);

  // Killzones and reference levels: recomputed by the server once per scan.
  useEffect(() => {
    if (!version) {
      setSessions(null);
      return;
    }
    let alive = true;
    fetchSessions()
      .then((res) => alive && setSessions(res))
      .catch(() => alive && setSessions(null));
    return () => {
      alive = false;
    };
  }, [version]);
  // In replay, sessions and quarters are built at the replay clock. News stays off: its lines come
  // from the calendar, with today's outcomes.
  const shownSessions = replaying ? replaySessions : sessions;
  const levels = useMemo(() => levelView(shownSessions, levelGroupsOn), [shownSessions, levelGroupsOn]);
  const shownQuarters = replaying ? replayQuarters : quarters;

  const quarterRows = useMemo(() => (showQuarters ? quarterRowsFor(tf) : []), [showQuarters, tf]);

  const rail = useMemo(() => (scan ? buildRail(scan, detectors) : []), [scan, detectors]);

  const layers = useMemo<LayerOptions>(() => ({ detectors, showHigherTf, showMidOb, showSwings }),
    [detectors, showHigherTf, showMidOb, showSwings]);
  const zones = useMemo(() => (scan && chart ? buildZones(scan, chart, tf, rail, layers) : []), [scan, chart, tf, rail, layers]);
  const events = useMemo(() => (scan ? buildEvents(scan, tf, detectors) : []), [scan, tf, detectors]);
  const closeFocus = useCallback(() => setFocus(false), []);

  const lastOk = data?.scanned_at ? Date.parse(data.scanned_at) : null;
  const stale = useOlderThan(lastOk, STALE_MS);
  const status = fetchError
    ? { cls: "error", text: "Offline" }
    : !data
      ? { cls: "idle", text: "Connecting" }
      : data.conn === "failed"
        ? { cls: "error", text: "Not connected" }
        : data.conn === "reconnecting"
          ? { cls: "warn", text: "Reconnecting" }
          : data.error
            ? { cls: "error", text: "Feed error" }
            : data.conn === "connecting"
              ? { cls: "idle", text: "Connecting" }
              : !lastOk
                ? { cls: "idle", text: "Loading" }
                : data.poll === false
                  ? { cls: "idle", text: "Paused" } // --no-poll: old on purpose, not stale
                  : stale
                    ? { cls: "warn", text: "Stale" }
                    : { cls: "ok", text: "Live" };

  // In replay the chart shows the past: never call it live.
  const chartStatus = replaying ? { cls: "idle", text: "Replay" } : status;
  const toggleLayer = (name: string) => setHidden(hidden.includes(name) ? hidden.filter((n) => n !== name) : [...hidden, name]);
  const hasOb = detectors.some((d) => d.name === "ob");
  const [dockTab, setDockTab] = usePref<string | null>("wed.dockTab", null);
  const eventCount = scan ? scan.timeframes.reduce((n, t) => n + detectors.reduce((m, d) => m + (t.detectors[d.name]?.recent?.length ?? 0), 0), 0) : 0;
  const showBanner = view !== "journal" && !!(fetchError || data?.error);

  // The chart workspace fills the window below the top bar (and banner); the details sit below the fold.
  const appRef = useRef<HTMLDivElement>(null);
  const topbarRef = useRef<HTMLElement>(null);
  const bannerRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const els = [topbarRef.current, bannerRef.current].filter((el): el is HTMLElement => !!el);
    const measure = () => {
      const h = els.reduce((sum, el) => sum + el.getBoundingClientRect().height, 0);
      appRef.current?.style.setProperty("--chrome-h", `${h}px`);
    };
    const resize = new ResizeObserver(measure);
    els.forEach((el) => resize.observe(el));
    measure();
    return () => resize.disconnect();
  }, [showBanner, view]);

  const mainNav = useRef<ChartNav | null>(null);
  // The top bar's camera takes the main chart's picture.
  const mainShot = useMemo<SnapshotSource>(() => ({
    make: () => mainNav.current?.snapshotSource().make() ?? null,
    name: () => mainNav.current?.snapshotSource().name() ?? "chart.png",
  }), []);
  const desktop = useDesktopApi();
  // The main chart's link group: crosshair, scroll and zoom, and timeframe with charts in other windows.
  const [mainGroup, setMainGroup] = usePref<LinkGroup | null>("wed.linkMain", null);
  const tfFromLink = useRef(false);
  const mainLink = useChartLink(view === "chart" && !focus ? mainGroup : null, (t) => {
    tfFromLink.current = true;
    setTf(t);
  });
  const tfShared = useRef(tf);
  useEffect(() => {
    if (tfShared.current === tf) return; // only changes, not the first render
    tfShared.current = tf;
    if (tfFromLink.current) tfFromLink.current = false;
    else mainLink.shareTf(tf);
  }, [tf]); // eslint-disable-line react-hooks/exhaustive-deps
  // The chart's symbol menu moves the whole engine to another market, as Settings > Data source does.
  const [switching, setSwitching] = useState(false);
  const pickSymbol = useCallback(async (symbol: string) => {
    setSwitching(true);
    try {
      const s = await fetchSettings();
      if (!s.editable) {
        toast("The market can't be changed here: this server's data source is fixed where it was started.");
        return;
      }
      const base = s.settings ?? { source: s.running.source, symbol: null, clock: null, tick_seconds: null };
      await saveSettings({ ...base, symbol });
      toast(`Loading ${symbol}: the chart follows after the first scan.`);
      refreshScan();
    } catch (err) {
      toast(`Couldn't switch to ${symbol}: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSwitching(false);
    }
  }, [refreshScan]);

  const viewNav = (compact: boolean) => (
    <nav className={`nav${compact ? " nav-compact" : ""}`} aria-label="Views">
      {/* In the chart's toolbar the chart is where you are: only the way out. */}
      {!compact && (
        <a href="#" className="nav-item" aria-current={view === "chart" ? "page" : undefined}
          onClick={(e) => { e.preventDefault(); setView("chart"); }}>
          <ChartIcon /> Chart
        </a>
      )}
      <a href="#journal" className="nav-item" aria-current={view === "journal" ? "page" : undefined} title="Journal" aria-label={compact ? "Journal" : undefined}
        onClick={(e) => { e.preventDefault(); setView("journal"); }}>
        <BookIcon />{!compact && " Journal"}
      </a>
      <a href="#settings" className="nav-item" aria-current={view === "settings" ? "page" : undefined} title="Settings" aria-label={compact ? "Settings" : undefined}
        onClick={(e) => { e.preventDefault(); setView("settings"); }}>
        <SlidersIcon />{!compact && " Settings"}
      </a>
    </nav>
  );

  const market = useMemo(() => ({ pip: data?.pip ?? 0.1, clockOffset: data?.clock_offset ?? 0, symbol: data?.symbol ?? "",
    clockName: data?.clock ?? "UTC" }), [data?.pip, data?.clock_offset, data?.symbol, data?.clock]);

  if (view === "popout") {
    return (
      <ChartMarket.Provider value={market}>
        <div className="app app-popout">
          <ChartPopOut symbol={data?.symbol ?? ""} scan={scan} timeframes={timeframes} version={version} lookback={lookback}
            rail={rail} layers={layers} palette={palette} quarters={quarters} showQuarters={showQuarters} showNews={showNews}
            allDetectors={allDetectors} sessions={sessions} levelGroups={levelGroupsOn} news={news} live={live}
            drawings={drawings} bias={tradeBias} status={status} clockOffset={market.clockOffset} />
          <StatusBar version={data?.app_version} status={status} source={data?.source}
            scannedAt={data?.scanned_at ?? null} barTime={scan?.time ?? null} />
          <NewsAlert events={upcomingNews} />
          <Toasts />
          <PerfOverlay />
        </div>
      </ChartMarket.Provider>
    );
  }

  return (
    <ChartMarket.Provider value={market}>
    <div ref={appRef} className="app">
      {/* The tab follows the live market, replay or not. */}
      <TabTitle symbol={data?.symbol ?? ""} live={liveFeed} fallback={liveScan?.price ?? null} sessions={sessions} />
      {/* The chart has no top bar: its toolbar carries the market and the views. Journal and
          Settings keep a slim one to come back. */}
      {view !== "chart" && (
        <header ref={topbarRef} className="topbar">
          <div className="ticker">
            <span className="brand">Wednesday</span>
            <h1 className="ticker-title">{view === "journal" ? "Journal" : "Settings"}</h1>
          </div>
          {viewNav(false)}
          <AccountMenu />
        </header>
      )}

      {showBanner && (
        <div ref={bannerRef} className="banner" role="alert">
          {fetchError ? (
            `Can't reach the screener API (${fetchError}). Start it with: uv run wednesday --serve`
          ) : (
            <>
              {scan ? "The last scan failed" : "No data yet"}: {data?.error?.replace(/[.\s]+$/, "")}.{" "}
              {scan ? "Showing the previous scan; retrying every minute. " : "Retrying every minute. "}
              <a href="#settings" onClick={(e) => { e.preventDefault(); setView("settings"); }}>Change the data source</a>
            </>
          )}
        </div>
      )}

      {view === "settings" ? (
        <SettingsPage />
      ) : view === "journal" ? (
        <JournalPage palette={palette} />
      ) : (
        <>
          <main className={`workspace${showRail ? "" : " is-rail-hidden"}`}>
            <section className="chart-area" aria-label="Chart">
              <div className="chart-toolbar" role="toolbar" aria-label="Chart">
                <SymbolMenu symbol={data?.symbol ?? "FX:XAUUSD"} onPick={pickSymbol} busy={switching} rows={[
                  ["Source", data?.source ? SOURCES[data.source] ?? data.source : "—"],
                  ["Bar times", CLOCK_NAMES[data?.clock ?? ""] ?? data?.clock ?? "feed time"],
                  ["Timeframe", tf],
                  ["Candles", String(chart?.candles.length ?? 0)],
                  ["Last scan", data?.scanned_at ? new Date(data.scanned_at).toLocaleString() : "—"],
                ]} />
                <span className="tb-sep" aria-hidden="true" />
                <TimeframeMenu value={tf} options={timeframes.length ? timeframes : ["4H", "1H", "30M", "15M", "5M"]} onChange={setTf}
                  bias={(name) => scan?.timeframes.find((t) => t.timeframe === name)?.bias ?? undefined} />
                <span className="tb-sep" aria-hidden="true" />
                <ChartTypeMenu />
                <IndicatorsMenu quarters={quartersCtl} />
                <span className="tb-sep" aria-hidden="true" />
                <LayersMenu detectors={allDetectors} hidden={hidden} onToggle={toggleLayer} overlays={[
                  { key: "mid", label: "Mid OBs", on: showMidOb, set: setShowMidOb },
                  { key: "htf", label: "HTF", title: "Higher timeframes", on: showHigherTf, set: setShowHigherTf },
                  { key: "swings", label: "Swings", on: showSwings, set: setShowSwings },
                  { key: "news", label: "News", on: showNews, set: setShowNews },
                ]} />
                <LevelsMenu value={levelGroupsOn} onChange={setLevelGroups} />
                <span className="tb-sep" aria-hidden="true" />
                <button type="button" className="tb-btn tb-icon" disabled={!drawings.canUndo} title={`Undo (${MOD}Z)`} aria-label="Undo" onClick={drawings.undo}>
                  <TcIcon name="undo" />
                </button>
                <button type="button" className="tb-btn tb-icon" disabled={!drawings.canRedo} title={`Redo (${MOD}${MAC ? "⇧Z" : "Y"})`} aria-label="Redo" onClick={drawings.redo}>
                  <TcIcon name="redo" />
                </button>
                <span className="tb-sep" aria-hidden="true" />
                <WorkspaceMenu />
                <span className="tb-sep" aria-hidden="true" />
                <button type="button" className={`tb-btn tb-icon${replaying || picking ? " is-on" : ""}`} disabled={!liveScan}
                  aria-pressed={replaying || picking} onClick={() => (replaying || picking ? replay.stop() : replay.pick())}
                  title={replaying || picking ? "Stop the replay" : "Bar replay: drag a line to where it starts, then play the history forward candle by candle, without seeing what came next"}
                  aria-label={replaying || picking ? "Stop the replay" : "Bar replay"}>
                  <TcIcon name={replaying || picking ? "stop" : "play"} />
                </button>
                <LinkMenu value={mainGroup} onChange={setMainGroup} />
                <span className="tb-spacer" />
                <LayoutMenu value={mainLayout} onChange={setMainLayout} icon />
                <SnapshotMenu source={mainShot} className="tb-btn tb-icon" iconSize={16} />
                <ChartSettingsMenu palette={palette} />
                <ThemeButton mode={palette.mode} />
                <button type="button" className="tb-btn tb-icon" onClick={() => openChartWindow(desktop, tf, mainGroup)} disabled={!scan || replaying}
                  title={`Open ${tf} in its own window, for another monitor`} aria-label="Open the chart in its own window">
                  <PopOutIcon size={16} />
                </button>
                <button type="button" className="tb-btn tb-icon" onClick={() => setFocus(true)} disabled={!scan || replaying}
                  title="Full screen: up to six charts (F)" aria-label="Full screen charts">
                  <TcIcon name="maximize" />
                </button>
                <button type="button" className="tb-btn tb-icon" onClick={() => setShowRail(!showRail)} aria-pressed={showRail}
                  title={showRail ? "Hide the levels pane" : "Show the levels pane"} aria-label={showRail ? "Hide the levels pane" : "Show the levels pane"}>
                  <SidePanelIcon size={16} open={showRail} />
                </button>
                <MoreMenu onShortcuts={() => window.dispatchEvent(new Event(SHOW_SHORTCUTS))} />
                <span className="tb-sep" aria-hidden="true" />
                {viewNav(true)}
                <AccountMenu />
              </div>
              {(replaying || picking) && <ReplayBar replay={replay} tf={tf} clockName={CLOCK_NAMES[data?.clock ?? ""] ?? data?.clock ?? "feed"} />}
              <div className="chart-body">
              <DrawingToolbar ctl={drawings} history={false} />
              <DrawingStyleBar ctl={drawings} />
              {(() => {
                const main = (
                  <PriceChart
                    candles={chart?.candles ?? []}
                    zones={zones}
                    events={events}
                    highlight={highlight}
                    palette={palette}
                    resetKey={`${data?.symbol ?? ""}|${tf}${replaying ? `|replay${replay.started}` : ""}`}
                    timeframe={tf}
                    loading={!chart}
                    onNeedOlder={replaying ? mainReplay.loadOlder : loadOlder}
                    replayPick={replayPick}
                    quarters={shownQuarters}
                    quarterRows={quarterRows}
                    swings={showSwings ? chart?.swings : undefined}
                    news={replaying ? undefined : news}
                    levels={levels}
                    live={live}
                    drawings={drawings}
                    nav={mainNav}
                    sync={mainLink.sync}
                    rangeLink={mainLink.rangeLink}
                    snapshotButton={false}
                    viewKey={replaying ? undefined : `main:${data?.symbol ?? ""}`}
                  />
                );
                // In replay every chart reads the replay clock, on its own timeframe; panes on another
                // market go back to the scanned one (they'd show its future).
                return mainLayout === "1" || focus || !scan || !data ? main : (
                  <MainGrid layout={mainLayout} main={main} symbol={data.symbol} scan={scan} timeframes={timeframes}
                    version={version} lookback={lookback} rail={rail} layers={layers} palette={palette} quarters={shownQuarters}
                    showQuarters={showQuarters} showNews={showNews && !replaying} allDetectors={allDetectors}
                    sessions={shownSessions} levelGroups={levelGroupsOn} news={allNews} live={live} drawings={drawings}
                    source={data.source} replay={replaying ? { at: replay.at, started: replay.started, onError: replay.setError } : null} />
                );
              })()}
              </div>
              {scan && config && (
                <Dock open={dockTab} onOpen={setDockTab} tabs={[
                  {
                    id: "timeframes",
                    label: "All timeframes",
                    content: (
                      <>
                        <TimeframeTable rows={scan.timeframes} detectors={detectors} price={scan.price} selected={tf} onSelect={setTf} />
                        <p className="settings">
                          Lookback {config.lookback} candles, swing {config.swing_length}. OB {config.zone},{" "}
                          {config.mitigation === "wick" ? "taken by a wick through the body" : "taken by a close beyond the body"}, max stop{" "}
                          {config.max_sl}. Equal levels within {config.eq_tolerance}×ATR. IDM swing {config.idm_length}.
                        </p>
                      </>
                    ),
                  },
                  ...(shownQuarters ? [{ id: "quarters", label: "Quarters", content: <QuartersPanel quarters={shownQuarters} /> }] : []),
                  { id: "distribution", label: "Distribution", content: <DistributionPanel version={version} /> },
                ]} />
              )}
            </section>

            {!showRail ? null : scan ? (
              <Rail items={rail} price={scan.price} live={live} status={chartStatus} hasOb={hasOb} highlight={highlight} onHighlight={setHighlight} onOpen={setTf}
                bias={tradeBias} onBiasChanged={refreshScan}
                panels={config ? [
                  { id: "structure", label: "Structure", content: <StructurePanel scan={scan} selected={tf} onSelect={setTf} /> },
                  {
                    id: "events",
                    label: "Events",
                    badge: eventCount,
                    content: <EventsPanel scan={scan} detectors={detectors} recentBars={config.recent_bars} onSelect={setTf} />,
                  },
                ] : []} />
            ) : (
              <aside className="rail" aria-busy="true">
                <div className="rail-head">
                  <h2>Levels</h2>
                  <p>
                {fetchError
                  ? "Waiting for the screener API."
                  : data?.error
                    ? "The data feed isn't delivering bars yet. See the message above."
                    : "Loading M1 history and running the first scan."}
              </p>
                </div>
                <div className="skeleton-rows" aria-hidden="true">
                  {Array.from({ length: 6 }, (_, i) => <span key={i} />)}
                </div>
              </aside>
            )}
          </main>
        </>
      )}

      <StatusBar version={data?.app_version} status={status} source={data?.source}
        scannedAt={data?.scanned_at ?? null} barTime={scan?.time ?? null} />

      <ChartKeys active={view === "chart" && !focus} timeframes={timeframes} setTf={setTf} nav={() => mainNav.current}
        setTool={drawings.available ? drawings.setTool : null} toggleFullScreen={() => scan && !replaying && setFocus(true)}
        clockOffset={market.clockOffset} />

      {/* Full screen renders its own copy: the browser only shows the full screen element. */}
      {!(focus && scan && data) && <NewsAlert events={upcomingNews} />}
      {!focus && <Toasts />}
      <PerfOverlay />

      {focus && scan && data && (
        <ChartFocus
          symbol={data.symbol}
          scan={scan}
          timeframes={timeframes}
          version={version}
          lookback={lookback}
          rail={rail}
          layers={layers}
          palette={palette}
          quarters={quarters}
          showQuarters={showQuarters}
          showNews={showNews}
          allDetectors={allDetectors}
          sessions={sessions}
          levelGroups={levelGroupsOn}
          onLevelGroups={setLevelGroups}
          toggles={[
            { label: "Mid OBs", checked: showMidOb, onChange: setShowMidOb },
            { label: "HTF", title: "Higher timeframes", checked: showHigherTf, onChange: setShowHigherTf },
            { label: "Swings", checked: showSwings, onChange: setShowSwings },
            { label: "News", checked: showNews, onChange: setShowNews },
          ]}
          tf={tf}
          onTf={setTf}
          news={allNews}
          live={live}
          drawings={drawings}
          source={data.source}
          onMainKeys={setMainKeys}
          quartersCtl={quartersCtl}
          upcomingNews={upcomingNews}
          onClose={closeFocus}
        />
      )}
    </div>
    </ChartMarket.Provider>
  );
}
