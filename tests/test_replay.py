"""Bar replay (#23): nothing past the replay clock, and the scan matches a cut-off live scan."""

import pandas as pd
from fastapi.testclient import TestClient

from wednesday.detectors import DetectorParams
from wednesday.engine import Engine
from wednesday.feeds import SyntheticFeed
from wednesday.replay import cut, view
from wednesday.scanner import ScanConfig, scan
from wednesday.server import create_app
from wednesday.timeframes import TIMEFRAMES_BY_NAME

CFG = ScanConfig(lookback=60, params=DetectorParams(swing_length=3))
H4 = TIMEFRAMES_BY_NAME["4H"]


def history():
    return SyntheticFeed(seed=11, history=CFG.required_m1_bars() * 2, end=pd.Timestamp("2026-03-06 12:00"))._bars


def test_replay_never_shows_past_the_clock():
    m1 = history()
    at = int((m1.index[-1] - pd.Timedelta(hours=30, minutes=17)).timestamp())  # mid 4H candle
    v = view(m1, CFG, at, H4, 50)
    clock = pd.Timestamp(at, unit="s")
    known = cut(m1, at)
    assert known.index[-1] + pd.Timedelta(minutes=1) <= clock
    assert v["bar_time"] == int(known.index[-1].timestamp())
    last = v["candles"].iloc[-1]  # the 4H candle still forming at the clock, from its minutes so far
    so_far = known[known.index >= v["candles"].index[-1]]
    assert last["high"] == so_far["high"].max() and last["close"] == so_far["close"].iloc[-1]
    assert (v["candles"].index <= clock).all()
    assert all(lv["time"] <= clock.isoformat() for lv in v["levels"])


def test_replay_scan_matches_a_scan_cut_at_that_time():
    m1 = history()
    at = int((m1.index[-1] - pd.Timedelta(days=1, minutes=3)).timestamp())
    expected = scan(cut(m1, at).tail(CFG.required_m1_bars()), CFG).to_dict(None)
    assert view(m1, CFG, at, H4, 50)["scan"] == expected


def test_replay_endpoint(tmp_path):
    feed = SyntheticFeed(seed=11, history=CFG.required_m1_bars() * 2, end=pd.Timestamp("2026-03-06 12:00"))
    engine = Engine(feed, CFG, "XAUUSD")
    engine.step()
    client = TestClient(create_app(engine, source="synthetic", ui_dir=tmp_path))
    rng = client.get("/api/replay/range").json()
    assert rng["first"] < rng["last"]
    at = rng["last"] - 6 * 3600 + 25  # not on a whole minute: rounded down
    body = client.get(f"/api/replay?at={at}&tf=1H&limit=30").json()
    assert body["at"] == at - 25 and body["timeframe"] == "1H"
    assert body["candles"][-1]["time"] <= body["at"] and len(body["candles"]) == 30
    assert body["scan"]["timeframes"] and body["bar_time"] < body["at"]
    assert client.get(f"/api/replay?at={rng['first'] - 10 * 86400}&tf=1H").status_code == 422
    assert client.get(f"/api/replay?at={at}&tf=2H").status_code == 404


def native_of(m1: pd.DataFrame, minutes: int, offset: str) -> pd.DataFrame:
    """Closed candles of ``minutes`` on a grid shifted by ``offset`` (TradingView's 4H open at
    sessions, not midnight)."""
    out = m1.resample(f"{minutes}min", offset=offset, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
    return out.iloc[:-1]


def test_native_replay_follows_the_sources_own_candles():
    from wednesday.replay import native_view

    m1 = history()
    native = {"4H": native_of(m1, 240, "1h"), "1H": native_of(m1, 60, "0min"), "5M": native_of(m1, 5, "0min")}
    at = int((m1.index[-1] - pd.Timedelta(hours=30, minutes=17)).timestamp())
    clock = pd.Timestamp(at, unit="s")
    closed = native["4H"][native["4H"].index + pd.Timedelta(hours=4) <= clock]
    opens = closed.index[-1] + pd.Timedelta(hours=4)
    short = m1[m1.index >= opens + pd.Timedelta(minutes=20)]  # M1 doesn't reach the forming candle's open: 5M fills in
    v = native_view(short, native, None, None, CFG, at, H4, 50)
    c = v["candles"]
    assert (c.index <= clock).all() and len(c) == 50
    assert all(t.hour % 4 == 1 for t in c.index)  # the source's grid, the forming candle included
    assert c.index[-2] == closed.index[-1] and c.index[-1] == closed.index[-1] + pd.Timedelta(hours=4)
    so_far = m1[(m1.index >= c.index[-1]) & (m1.index + pd.Timedelta(minutes=1) <= clock)]
    assert c.iloc[-1]["high"] == so_far["high"].max() and c.iloc[-1]["close"] == so_far["close"].iloc[-1]
    assert v["scan"]["timeframes"] and all(lv["time"] <= clock.isoformat() for lv in v["levels"])


def test_quarters_at_the_replay_clock_show_nothing_after_it(tmp_path):
    feed = SyntheticFeed(seed=11, history=CFG.required_m1_bars() * 2, end=pd.Timestamp("2026-03-06 12:00"))
    engine = Engine(feed, CFG, "XAUUSD")
    engine.step()
    client = TestClient(create_app(engine, source="synthetic", ui_dir=tmp_path))
    m1 = feed._bars
    at = int((m1.index[-1] - pd.Timedelta(hours=30, minutes=17)).timestamp())
    body = client.get(f"/api/quarters?at={at}").json()
    blocks = [b for rows in body["rows"].values() for b in rows]
    assert blocks and all(b["start_unix"] < at and b["end_unix"] <= at for b in blocks)
    known = cut(m1, at)
    current = [b for b in blocks if b["end_unix"] == at]  # the blocks still running end at the clock
    assert current and all(b["close"] == known["close"].iloc[-1] for b in current)
    assert client.get("/api/quarters?at=soon").status_code == 422


def test_session_levels_at_the_replay_clock_show_nothing_after_it(tmp_path):
    feed = SyntheticFeed(seed=11, history=CFG.required_m1_bars() * 2, end=pd.Timestamp("2026-03-06 12:00"))
    engine = Engine(feed, CFG, "XAUUSD")
    engine.step()
    client = TestClient(create_app(engine, source="synthetic", ui_dir=tmp_path))
    m1 = feed._bars
    at = int((m1.index[-1] - pd.Timedelta(hours=30, minutes=17)).timestamp())
    body = client.get(f"/api/sessions?at={at}").json()
    assert body["lines"] and any(ln["kind"] == "asia_high" for ln in body["lines"])
    assert all(ln["start_unix"] < at and (ln["swept_unix"] or 0) < at for ln in body["lines"])
    # Killzones are the session schedule: drawn ahead for the day the clock is in, as live, never a later day.
    assert all(k["start_unix"] < at + 86400 for k in body["killzones"])
    # The same as the live levels built on the minutes closed by then.
    from wednesday.sessions import reference_levels
    buffer = cut(engine.snapshot()[2], at)
    assert body == reference_levels(buffer[buffer.index >= pd.Timestamp(at - 70 * 86400, unit="s")], "UTC")
    assert client.get("/api/sessions?at=soon").status_code == 422
