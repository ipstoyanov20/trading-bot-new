"""Learns from real gold history which Bollinger signals are worth taking. It NEVER opens, changes or closes trades.
Once a day it downloads M5 candles from MT5, trains on the past and tests on later months the model has not seen.
A model is saved only if its trades in those unseen months made money after costs.
  python gold_ml_trainer.py           run 24/7
  python gold_ml_trainer.py --once    one round, then exit
Files in ml_data/: candles.csv, report.txt (last result), history.csv (one line per round), model.joblib (only if approved),
prob_model.joblib (only if signals it gives 85%+ really hit take profit 85%+ of the time on unseen months; crossover_bot_5k.py
uses it to trade a DEMO account by itself)
Phone report: set NTFY_TOPIC to your ntfy topic name. Without it nothing is sent.
"""
import os, sys, time, logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier, HistGradientBoostingRegressor

log = logging.getLogger("trainer")

SYMBOL = os.environ.get("TRAIN_SYMBOL", "XAUUSD")       # some brokers use another name, for example XAUUSDm or GOLD
START = datetime(2018, 1, 1, tzinfo=timezone.utc)
EVERY_HOURS = 24            # new candles of one day are enough for a new round; more often adds nothing
DATA = Path(__file__).resolve().parent / "ml_data"
COLS = ["time", "open", "high", "low", "close", "tick_volume", "spread"]

# One trade: enter at the next candle, stop and target at the same distance, close after MAX_HOLD candles
STOP_ATR, MAX_HOLD = 2.0, 48
MIN_SPREAD, SLIPPAGE, COMMISSION = 0.25, 0.05, 0.07     # in $ of gold price (commission $7 per lot = 0.07)
RISK_USD = 50.0                                         # only for showing results in $: what one full stop costs

# Training and the exam
MIN_TRAIN_MONTHS, MIN_TRAIN_SIGNALS = 12, 1000
MIN_EDGE = 0.05             # take a signal when the model expects at least +5% of the risk
PASS_TRADES, PASS_T = 300, 2.5      # enough unseen trades, and a profit too large to be luck

# The 85% exam: chance that take profit is hit before stop loss
MIN_PROB = 0.85             # take a signal only when the model says 85% or more
PROB_PASS_TRADES = 50       # and on unseen months at least this many such trades really won 85% or more


# ---------- data ----------
def load_candles():
    f = DATA / "candles.csv"
    return pd.read_csv(f) if f.exists() else pd.DataFrame(columns=COLS)


def download(mt5):
    """Adds new closed candles to candles.csv. Old ones stay, even if the broker no longer has them."""
    old, new, t = load_candles(), [], START
    end = datetime.now(timezone.utc) + timedelta(days=1)        # server time can be ahead of UTC
    while t < end:
        stop = min(t + timedelta(days=30), end)
        for attempt in range(3):
            r = mt5.copy_rates_range(SYMBOL, mt5.TIMEFRAME_M5, t, stop)
            if r is not None and len(r):
                new.append(pd.DataFrame(r)[COLS])
                break
            if r is not None:
                break
            time.sleep(1)           # MT5 may still be loading this month from the broker
        t = stop
    if not new:
        log.warning(f"MT5 gave no candles for {SYMBOL}: {mt5.last_error()}. Using the saved ones.")
        return old
    new = pd.concat(new).drop_duplicates("time", keep="last").sort_values("time").iloc[:-1]     # the last one is still forming
    new["spread"] = new["spread"] * mt5.symbol_info(SYMBOL).point       # from points to $: brokers use 2 or 3 decimals
    df = pd.concat([old, new]) if len(old) else new
    df = df.drop_duplicates("time", keep="last").sort_values("time").reset_index(drop=True)
    DATA.mkdir(exist_ok=True)
    tmp = DATA / "candles.tmp"
    df.to_csv(tmp, index=False)
    os.replace(tmp, DATA / "candles.csv")
    log.info(f"{len(df):,} candles, {len(df) - len(old):,} new")
    return df


# ---------- signals, features and results ----------
DIRECTIONAL = ["to_middle", "slope", "ret3", "ret12", "ret48", "trend1h", "trend4h", "body"]
FEATURES = DIRECTIONAL + ["rsi", "width", "volatility", "wick_for", "wick_against", "volume", "hour_sin", "hour_cos", "weekday", "cost"]


def add_features(c):
    """Every value uses only this candle and older ones. Prices are divided by ATR, so 2018 and today are comparable."""
    d, close = pd.DataFrame(index=c.index), c["close"]
    prev = close.shift()
    tr = pd.concat([c["high"] - c["low"], (c["high"] - prev).abs(), (c["low"] - prev).abs()], axis=1).max(axis=1)
    atr = tr.rolling(14).mean().clip(lower=0.05)
    mid, std = close.rolling(20).mean(), close.rolling(20).std(ddof=0)
    d["atr"], d["upper"], d["lower"] = atr, mid + 2 * std, mid - 2 * std
    d["to_middle"], d["slope"] = (mid - close) / atr, (mid - mid.shift(10)) / atr
    for n in (3, 12, 48):
        d[f"ret{n}"] = (close - close.shift(n)) / atr
    for name, n in (("trend1h", 12), ("trend4h", 48)):
        d[name] = (close.rolling(n).mean() - close.rolling(n * 4).mean()) / atr
    d["body"] = (close - c["open"]) / atr
    diff = close.diff()
    up, dn = diff.clip(lower=0).rolling(14).mean(), (-diff.clip(upper=0)).rolling(14).mean()
    d["rsi"] = 100 * up / (up + dn).clip(lower=1e-9)
    d["width"] = 4 * std / (4 * std).rolling(100).mean().clip(lower=1e-9)
    d["volatility"] = atr / atr.rolling(500).mean()
    d["wick_up"] = (c["high"] - c[["open", "close"]].max(axis=1)) / atr
    d["wick_dn"] = (c[["open", "close"]].min(axis=1) - c["low"]) / atr
    d["volume"] = c["tick_volume"] / c["tick_volume"].rolling(100).mean().clip(lower=1)
    t = pd.to_datetime(c["time"], unit="s")
    d["hour_sin"], d["hour_cos"] = np.sin(2 * np.pi * t.dt.hour / 24), np.cos(2 * np.pi * t.dt.hour / 24)
    d["weekday"] = t.dt.weekday
    d["cost"] = np.maximum(c["spread"], MIN_SPREAD) / atr
    return d


def find_signals(c):
    """Same idea as the 5K bot: price touched an outer band and the candle closed back inside. +1 buy, -1 sell."""
    d = add_features(c)
    lo, hi = (c["low"] <= d["lower"]) & (c["close"] > d["lower"]), (c["high"] >= d["upper"]) & (c["close"] < d["upper"])
    d["side"] = np.where(lo & ~hi, 1, np.where(hi & ~lo, -1, 0))
    s = d[(d["side"] != 0) & d["volatility"].notna()].copy()
    s[DIRECTIONAL] = s[DIRECTIONAL].mul(s["side"], axis=0)      # "towards my trade" instead of "up", so buys and sells teach each other
    s["rsi"] = np.where(s["side"] > 0, s["rsi"], 100 - s["rsi"])
    s["wick_for"] = np.where(s["side"] > 0, s["wick_dn"], s["wick_up"])
    s["wick_against"] = np.where(s["side"] > 0, s["wick_up"], s["wick_dn"])
    return s


def add_results(c, s):
    """Plays every signal on the real candles. result = profit after costs, as a part of the risk (-1 = full stop)."""
    t, o, h, l, cl = (c[k].to_numpy(float) for k in ("time", "open", "high", "low", "close"))
    spread = np.maximum(c["spread"].to_numpy(float), MIN_SPREAD)
    res, start, end, hit = [], [], [], []
    for i, side, atr in zip(s.index, s["side"], s["atr"]):
        a, b = i + 1, i + 1 + MAX_HOLD
        if b > len(c) or t[a] - t[i] > 900:         # not finished yet, or the market was closed
            res.append(np.nan), start.append(np.nan), end.append(np.nan), hit.append(np.nan)
            continue
        risk = STOP_ATR * atr
        ask = spread[a:b] if side < 0 else 0.0      # candles are bid prices: a sell closes at the ask
        entry = o[a] + (spread[a] if side > 0 else 0.0)
        worst, best, opened = (l[a:b], h[a:b], o[a:b]) if side > 0 else (h[a:b] + ask, l[a:b] + ask, o[a:b] + ask)
        stop = side * (worst - (entry - side * risk)) <= 0
        goal = side * (best - (entry + side * risk)) >= 0
        k_stop, k_goal = (int(x.argmax()) if x.any() else MAX_HOLD for x in (stop, goal))
        if k_stop <= k_goal and k_stop < MAX_HOLD:          # both in one candle counts as a stop
            k, gain, won = k_stop, min(-risk, side * (opened[k_stop] - entry)) if k_stop else -risk, 0      # a gap fills worse than the stop
        elif k_goal < MAX_HOLD:
            k, gain, won = k_goal, risk, 1
        else:
            k, gain, won = MAX_HOLD - 1, side * (cl[b - 1] + (spread[b - 1] if side < 0 else 0.0) - entry), 0
        hit.append(won)
        res.append((gain - 2 * SLIPPAGE - COMMISSION) / risk), start.append(t[a]), end.append(t[a + k] + 300)
    s = s.assign(result=res, start=start, end=end, hit=hit).dropna(subset=["result"])
    s["month"] = pd.to_datetime(s["start"], unit="s").dt.to_period("M")
    return s


# ---------- training and the exam ----------
def fit(s):
    m = HistGradientBoostingRegressor(max_iter=150, learning_rate=0.05, max_depth=3, min_samples_leaf=200, l2_regularization=1.0, random_state=0)
    return m.fit(s[FEATURES], s["result"])


def fit_prob(s):
    m = HistGradientBoostingClassifier(max_iter=150, learning_rate=0.05, max_depth=3, min_samples_leaf=200, l2_regularization=1.0, random_state=0)
    return m.fit(s[FEATURES], s["hit"].astype(int))


def walk_forward(s):
    """For each month: train only on trades that were closed before it, then predict it. Every prediction is on unseen data."""
    out = []
    for m in pd.period_range(s["month"].min() + MIN_TRAIN_MONTHS, s["month"].max(), freq="M"):
        past, now = s[s["end"] < m.start_time.timestamp()], s[s["month"] == m]
        if len(past) >= MIN_TRAIN_SIGNALS and len(now):
            prob = fit_prob(past).predict_proba(now[FEATURES])[:, 1] if past["hit"].nunique() > 1 else np.zeros(len(now))
            out.append(now.assign(pred=fit(past).predict(now[FEATURES]), prob=prob))
    return pd.concat(out) if out else s.iloc[:0].assign(pred=[], prob=[])


def one_at_a_time(s):
    keep, free = [], 0
    for a, b in zip(s["start"], s["end"]):
        keep.append(a >= free)
        free = b if keep[-1] else free
    return s[np.array(keep, dtype=bool)]


def stats(s):
    r, n = s["result"], len(s)
    if n < 2:
        return dict(trades=n, wins=0.0, avg=0.0, t=0.0, total=0.0, drop=0.0, months=0.0)
    total = np.concatenate([[0.0], r.cumsum()])
    return dict(trades=n, wins=100 * (r > 0).mean(), avg=r.mean() * RISK_USD, t=r.mean() / (r.std() / n ** 0.5 + 1e-12), total=r.sum() * RISK_USD,
                drop=(np.maximum.accumulate(total) - total).max() * RISK_USD, months=100 * (s.groupby("month")["result"].sum() > 0).mean())


def examine(seen):
    """Returns (passed, reasons, results with the model, results when every signal is taken)."""
    taken, every = one_at_a_time(seen[seen["pred"] > MIN_EDGE]), one_at_a_time(seen)
    a, b = stats(taken), stats(every)
    recent = taken[taken["month"] > seen["month"].max() - 6]["result"].mean() if len(taken) else 0.0
    why = []
    if a["trades"] < PASS_TRADES:
        why.append(f"само {a['trades']} сделки, трябват {PASS_TRADES}")
    if a["t"] < PASS_T:
        why.append(f"печалбата може да е късмет (t {a['t']:.1f}, трябва {PASS_T})")
    if a["avg"] <= b["avg"]:
        why.append("не е по-добре от това да взимаш всички сигнали")
    if not recent > 0:
        why.append("последните 6 месеца не са на печалба")
    return not why, why, a, b


def examine_prob(seen):
    """The 85% exam on unseen months. Returns (passed, reasons, trades, real take-profit rate %, average $ per trade)."""
    taken = one_at_a_time(seen[seen["prob"] >= MIN_PROB])
    n = len(taken)
    rate = 100 * taken["hit"].mean() if n else 0.0
    avg = taken["result"].mean() * RISK_USD if n else 0.0
    why = []
    if n < PROB_PASS_TRADES:
        why.append(f"само {n} сделки с {MIN_PROB:.0%}+, трябват {PROB_PASS_TRADES}")
    if n and rate < 100 * MIN_PROB:
        why.append(f"в действителност TP е ударен само в {rate:.0f}% от тях")
    if n and avg <= 0:
        why.append("не печелят след разходи")
    return not why, why, n, rate, avg


def report_text(c, s, seen, passed, why, a, b):
    day = lambda x: f"{pd.to_datetime(x, unit='s'):%d.%m.%Y}"
    row = lambda n, x: (f"{n}: {x['trades']} сделки, {x['wins']:.0f}% печеливши, средно ${x['avg']:+.2f}, общо ${x['total']:+,.0f}, "
                        f"най-голям спад ${x['drop']:,.0f}, месеци на плюс {x['months']:.0f}%")
    return "\n".join([
        "✅ ОДОБРЕН: моделът печели на непознати месеци" if passed else "⛔ НЕ Е ОДОБРЕН: не търгувай по този модел",
        f"Данни: {len(c):,} свещи от {day(c['time'].iloc[0])} до {day(c['time'].iloc[-1])}, {len(s):,} сигнала",
        f"Изпит на {seen['month'].nunique()} непознати месеца (риск ${RISK_USD:.0f} на сделка, след разходи):",
        row("С модела", a), row("Всички сигнали", b)] + (["Защо не: " + "; ".join(why)] if why else []) +
        ["Минали резултати не гарантират бъдещи. Този скрипт не отваря сделки."])


def train_round(c):
    if len(c) < 5000:
        return False, f"⛔ Само {len(c)} свещи. В MT5: Tools > Options > Charts > Max bars in chart = Unlimited, после рестартирай MT5."
    s = add_results(c, find_signals(c))
    seen = walk_forward(s) if len(s) else s
    if not len(seen):
        return False, f"⛔ Малко история: {len(c):,} свещи, {len(s):,} сигнала. Трябват поне {MIN_TRAIN_MONTHS + 1} месеца."
    passed, why, a, b = examine(seen)
    ok85, why85, n85, rate85, avg85 = examine_prob(seen)
    text = report_text(c, s, seen, passed, why, a, b) + "\n" + "\n".join(
        [("✅ 85% ИЗПИТ МИНАТ: демо ботът може да търгува сам" if ok85 else "⛔ 85% ИЗПИТ НЕ Е МИНАТ: демо ботът няма да отваря сделки"),
         f"Сигнали с {MIN_PROB:.0%}+ на непознати месеци: {n85}, TP ударен в {rate85:.0f}%, средно ${avg85:+.2f}"] +
        (["Защо не: " + "; ".join(why85)] if why85 else []))
    DATA.mkdir(exist_ok=True)
    model = DATA / "model.joblib"
    if passed:
        joblib.dump({"model": fit(s), "features": FEATURES, "min_edge": MIN_EDGE, "trained_to": float(s["end"].max())}, DATA / "model.tmp")
        os.replace(DATA / "model.tmp", model)
    elif model.exists():
        os.replace(model, DATA / "model_rejected.joblib")       # a model that stopped passing must not be used
    prob_model = DATA / "prob_model.joblib"
    if ok85:
        joblib.dump({"model": fit_prob(s), "features": FEATURES, "min_prob": MIN_PROB, "stop_atr": STOP_ATR, "max_hold": MAX_HOLD,
                     "trained_to": float(s["end"].max()), "made": time.time(), "exam_trades": n85, "exam_rate": rate85}, DATA / "prob.tmp")
        os.replace(DATA / "prob.tmp", prob_model)
    elif prob_model.exists():
        os.replace(prob_model, DATA / "prob_model_rejected.joblib")     # failed the exam again: the bot must stop using it
    line = pd.DataFrame([{"utc": f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M}", "approved": passed, "candles": len(c), "signals": len(s), "exam85": ok85, "exam85_trades": n85, "exam85_rate": round(rate85, 1),
                          **{f"model_{k}": round(float(v), 2) for k, v in a.items()}, **{f"all_{k}": round(float(v), 2) for k, v in b.items()}}])
    line.to_csv(DATA / "history.csv", mode="a", header=not (DATA / "history.csv").exists(), index=False)
    return passed, text


# ---------- 24/7 ----------
def tell(text):
    log.info("\n" + text)
    DATA.mkdir(exist_ok=True)
    (DATA / "report.txt").write_text(f"{datetime.now():%d.%m.%Y %H:%M}\n{text}\n", encoding="utf-8")
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        try:
            import requests
            requests.post("https://ntfy.sh/", json={"topic": topic, "title": "Gold ML", "message": text}, timeout=10).raise_for_status()
        except Exception as e:
            log.error(f"Phone report failed: {e}")


def one_round():
    import MetaTrader5 as mt5
    if not mt5.initialize():
        raise RuntimeError(f"MT5 did not start: {mt5.last_error()}. Open MT5 and log in first.")
    try:
        if not mt5.symbol_select(SYMBOL, True):
            raise RuntimeError(f"{SYMBOL} does not exist at this broker. Set TRAIN_SYMBOL to its name in Market Watch.")
        c = download(mt5)
    finally:
        mt5.shutdown()
    began = time.time()
    tell(train_round(c)[1])
    log.info(f"Training took {time.time() - began:.0f} s")


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")      # Cyrillic in the Windows console
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if "--once" in sys.argv:
        return one_round()
    while True:
        try:
            one_round()
            wait = EVERY_HOURS * 3600
        except Exception as e:
            log.error(f"Round failed, next try in 10 minutes: {e}", exc_info=True)
            wait = 600
        log.info(f"Next round: {datetime.now() + timedelta(seconds=wait):%d.%m.%Y %H:%M}")
        time.sleep(wait)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
