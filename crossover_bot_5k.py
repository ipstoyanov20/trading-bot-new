import os, json, time, logging, subprocess, threading
from datetime import datetime, timedelta, timezone
import MetaTrader5 as mt5
import pandas as pd
import requests

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
log = logging.getLogger(__name__)

SYMBOL, TF, BB_PERIOD, BB_DEV, RSI_PERIOD = "EURGBP", "M5", 20, 2.0, 14
NEWS_CURRENCIES, MARKET_NEWS = ["EUR", "GBP"], "the ECB, the Bank of England, Eurozone and UK inflation, jobs and GDP data, EUR and GBP"
TIMEFRAME, TF_MIN = {"M5": (mt5.TIMEFRAME_M5, 5), "M15": (mt5.TIMEFRAME_M15, 15), "M30": (mt5.TIMEFRAME_M30, 30),
                     "H1": (mt5.TIMEFRAME_H1, 60), "H4": (mt5.TIMEFRAME_H4, 240)}[TF]
WALK_LOOKBACK, WALK_MIN, WALK_ZONE = 10, 4, 0.10
FIXED_LOT, RISK_USD, MAX_LOT, TREND_RR = None, 50.0, 3.0, 2.0
ENTRY_OFFSET_PIPS, SL_BUFFER_PIPS, MIN_SL_PIPS = 1.0, 2.0, 4.0
MIN_PROFIT_USD, MAX_RISK_USD, DAILY_LIMIT_USD = 50.0, 150.0, 200.0
ALERT_EVERY_MIN, EXPIRY_CANDLES = TF_MIN, 2
NTFY_TOPIC, WINDOWS_TOAST = "tradingbot_5k_ivaylo", True
AI_ENABLED, AI_PROVIDER, AI_CANDLES, AI_MAX_TOKENS = True, "gemini", 60, 4000
GEMINI_MODEL, GEMINI_FALLBACK, CLAUDE_MODEL = "gemini-3.5-flash-lite", ["gemini-3.5-flash"], "claude-sonnet-5-5"
AI_RETRY_WAITS = [0, 3, 8]
API_KEY = os.environ.get("GEMINI_API_KEY" if AI_PROVIDER == "gemini" else "ANTHROPIC_API_KEY", "")
CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
NEWS_WINDOW_MIN, NEWS_SEARCH, NEWS_REFRESH_MIN, NEWS_SEARCHES = 30, True, 60, 2

ORDER_BG = {"BUY_STOP": "BUY STOP", "SELL_STOP": "SELL STOP", "WAIT": "ЧАКАЙ"}
state = {"alerts": {}, "wait_log": 0}
cal_cache, news_cache = {"t": 0, "ev": None}, {"t": 0, "text": None}

AI_SYSTEM = (
    "You are a disciplined, rule-based trading analyst for Bollinger Bands (20, 2) on " + SYMBOL + " " + TF + ". Price has "
    "just TOUCHED an outer band and the current candle is NOT closed. The trader only uses STOP orders: SELL STOP "
    "below the price (enters if price turns down and breaks lower) or BUY STOP above the price (enters if price keeps "
    "going up and breaks higher). At the upper band: SELL STOP = reversion to the middle band, BUY STOP = continuation "
    "(band walk). At the lower band: BUY STOP = reversion, SELL STOP = continuation. Decide BUY_STOP, SELL_STOP or WAIT. "
    "Never predict with certainty, never use emotional language. Judge only from the candles, numbers and news given: "
    "trend and band walk, band squeeze or expansion, RSI, wicks, nearby support/resistance, risk:reward, news. Say WAIT "
    "when nothing is clear or a major EUR or GBP event is close. Account: $5,000, $200 daily loss limit, about $50 risk per trade. "
    'Reply with JSON only: {"action": "BUY_STOP" or "SELL_STOP" or "WAIT", "confidence": 1-5, "entry": number or null, '
    '"sl": number or null, "tp": number or null, "summary_bg": "2-3 sentences in Bulgarian: what to do and why", '
    '"invalidation": "in Bulgarian: when to cancel the order"}')


def notify(title, msg, copy=None):
    log.warning(f"📢 {title}\n{msg}")
    def send():
        if WINDOWS_TOAST:
            try:
                t, m = title.replace("'", ""), msg[:200].replace("'", "").replace("\n", " ")
                ps = ("[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
                      "$x=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
                      f"$n=$x.GetElementsByTagName('text');$n.Item(0).InnerText='{t}';$n.Item(1).InnerText='{m}';"
                      "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show([Windows.UI.Notifications.ToastNotification]::new($x))")
                subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, timeout=5)
            except Exception:
                pass
        body = {"topic": NTFY_TOPIC, "title": title, "message": msg}
        if copy:
            body["actions"] = [{"action": "copy", "label": f"📋 {k} {v}", "value": v} for k, v in copy]
        try:
            requests.post("https://ntfy.sh/", json=body, timeout=10)
        except Exception as e:
            log.debug(e)
    threading.Thread(target=send, daemon=True).start()


def get_candles():
    rates = mt5.copy_rates_from_pos(SYMBOL, TIMEFRAME, 0, 200)
    if rates is None or len(rates) < BB_PERIOD + 60:
        return pd.DataFrame()
    df = pd.DataFrame(rates)
    df['time'] = pd.to_datetime(df['time'], unit='s')
    df['middle'] = df['close'].rolling(BB_PERIOD).mean()
    std = df['close'].rolling(BB_PERIOD).std(ddof=0)
    df['upper'], df['lower'] = df['middle'] + BB_DEV * std, df['middle'] - BB_DEV * std
    df['width'] = df['upper'] - df['lower']
    d = df['close'].diff()
    up = d.clip(lower=0).ewm(alpha=1 / RSI_PERIOD, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / RSI_PERIOD, adjust=False).mean()
    df['rsi'] = 100 - 100 / (1 + up / dn.replace(0, 1e-10))
    return df


def band_walk(df):
    p = df.iloc[-(WALK_LOOKBACK + 1):-1]
    slope = df['middle'].iloc[-1] - df['middle'].iloc[-(WALK_LOOKBACK + 1)]
    below = int((p['low'] <= p['lower'] + WALK_ZONE * p['width']).sum())
    above = int((p['high'] >= p['upper'] - WALK_ZONE * p['width']).sum())
    if below >= WALK_MIN and slope < 0 and below > above:
        return 'DOWN', below, slope
    if above >= WALK_MIN and slope > 0 and above > below:
        return 'UP', above, slope
    return None, max(below, above), slope


def sym():
    i = mt5.symbol_info(SYMBOL)
    return i, (i.point * 10 if i.digits in (3, 5) else i.point), i.digits


def money(dist, lot, i):
    return dist / (i.trade_tick_size or i.point) * (i.trade_tick_value or 1.0) * lot


def build_plan(df, band, tick):
    c = df.iloc[-1]
    i, pip, d = sym()
    walk, n, slope = band_walk(df)
    if band == "UPPER":
        kind = "TREND" if walk == "UP" else "REVERSION"
        order = "BUY_STOP" if kind == "TREND" else "SELL_STOP"
    else:
        kind = "TREND" if walk == "DOWN" else "REVERSION"
        order = "SELL_STOP" if kind == "TREND" else "BUY_STOP"
    off, buf, min_sl = ENTRY_OFFSET_PIPS * pip, SL_BUFFER_PIPS * pip, MIN_SL_PIPS * pip
    if order == "SELL_STOP":
        entry = min(c['low'], tick.bid) - off
        sl = max(max(c['high'], tick.ask) + buf, entry + min_sl)
        risk_d = sl - entry
        tp = c['middle'] if kind == "REVERSION" else entry - TREND_RR * risk_d
        tp_d = entry - tp
    else:
        entry = max(c['high'], tick.ask) + off
        sl = min(min(c['low'], tick.bid) - buf, entry - min_sl)
        risk_d = entry - sl
        tp = c['middle'] if kind == "REVERSION" else entry + TREND_RR * risk_d
        tp_d = tp - entry
    step, vmin = i.volume_step or 0.01, i.volume_min or 0.01
    lot = FIXED_LOT or max(min(int(RISK_USD / money(risk_d, 1, i) / step + 1e-9) * step, MAX_LOT), vmin)
    lot = round(lot, 2)
    risk, reward = money(risk_d, lot, i), money(tp_d, lot, i)
    problems = []
    if tp_d <= 0:
        problems.append("целта не е в посоката на сделката")
    elif tp_d <= risk_d:
        problems.append(f"рискът не е по-малък от печалбата (R:R {tp_d / risk_d:.2f})")
    if risk > MAX_RISK_USD:
        problems.append(f"риск ${risk:.0f} е над ${MAX_RISK_USD:.0f}")
    if reward <= MIN_PROFIT_USD:
        problems.append(f"печалба ${reward:.0f} не е над ${MIN_PROFIT_USD:.0f}")
    return dict(order=order, kind=kind, walk=walk, walk_n=n, slope=slope, entry=entry, sl=sl, tp=tp, risk=risk, lot=lot,
                reward=reward, rr=tp_d / risk_d if risk_d > 0 else 0, problems=problems, time=c['time'], d=d,
                sl_pips=risk_d / pip, tp_pips=tp_d / pip,
                expiry=c['time'] + timedelta(minutes=TF_MIN * (1 + EXPIRY_CANDLES)))


def checklist(df, p):
    c, sell = df.iloc[-1], p['order'] == "SELL_STOP"
    body = abs(c['close'] - c['open'])
    up_wick, lo_wick = c['high'] - max(c['open'], c['close']), min(c['open'], c['close']) - c['low']
    avg_w = df['width'].iloc[-51:-1].mean()
    rr_ok = p['rr'] > 1.0 and not p['problems']
    if p['kind'] == "REVERSION":
        p5 = df.iloc[-6:-1]
        out = int((p5['close'] > p5['upper']).sum() if sell else (p5['close'] < p5['lower']).sum())
        checks = {"Рискът е по-малък от печалбата, печалба над $50, риск до $150": rr_ok,
                  "Няма пълзене по лентата (макс. 1 от последните 5 свещи извън нея)": out <= 1,
                  "Лентите не се разширяват рязко (ширина <= 1.5x средната)": c['width'] <= 1.5 * avg_w,
                  f"RSI потвърждава обръщане ({c['rsi']:.0f})": bool(c['rsi'] >= 65 if sell else c['rsi'] <= 35),
                  "Има сянка срещу движението": (up_wick if sell else lo_wick) >= 0.5 * body}
    else:
        checks = {"Рискът е по-малък от печалбата, печалба над $50, риск до $150": rr_ok,
                  f"Силен тренд ({p['walk_n']} от последните {WALK_LOOKBACK} свещи са до лентата)": p['walk_n'] >= WALK_MIN,
                  "Средната линия върви по посоката на сделката": bool(p['slope'] < 0 if sell else p['slope'] > 0),
                  "Лентите се разширяват (импулс)": c['width'] >= avg_w,
                  f"RSI подкрепя посоката ({c['rsi']:.0f})": bool(c['rsi'] <= 45 if sell else c['rsi'] >= 55)}
    score = sum(checks.values())
    verdict = "TAKE" if score >= 4 and rr_ok else "SKIP"
    ev, now, win = usd_events(), datetime.now(timezone.utc), timedelta(minutes=NEWS_WINDOW_MIN)
    near = [e for e in ev if abs(e["time"] - now) <= win] if ev is not None else None
    nxt = [e for e in ev if now - win <= e["time"] <= now + timedelta(hours=24)] if ev is not None else []
    if near:
        verdict = "SKIP"
    facts = dict(calendar_ok=ev is not None, news_now=[fmt_event(e) for e in near or []],
                 news_next_24h=[fmt_event(e) for e in nxt], rsi=round(float(c['rsi']), 1),
                 band_width=round(float(c['width']), 2), avg_band_width_50=round(float(avg_w), 2))
    return checks, score, verdict, facts


def usd_events():
    if cal_cache["ev"] is not None and time.time() - cal_cache["t"] < 3600:
        return cal_cache["ev"]
    try:
        r = requests.get(CALENDAR_URL, timeout=15, headers={"User-Agent": "bb-signal-bot"})
        r.raise_for_status()
        ev = [{"title": e.get("title", ""), "time": datetime.fromisoformat(e["date"]).astimezone(timezone.utc),
               "forecast": e.get("forecast", ""), "previous": e.get("previous", "")}
              for e in r.json() if e.get("country") in NEWS_CURRENCIES and e.get("impact") == "High" and e.get("date")]
        cal_cache.update(t=time.time(), ev=ev)
    except Exception as e:
        log.error(f"Calendar failed: {e}")
    return cal_cache["ev"]


def fmt_event(e):
    extra = f" (прогноза {e['forecast']}, предишно {e['previous']})" if e['forecast'] or e['previous'] else ""
    return f"{e['time'].astimezone():%a %H:%M} {e['title']}{extra}"


def _post_ai(model, system, user, search):
    if AI_PROVIDER == "gemini":
        body = {"contents": [{"role": "user", "parts": [{"text": user}]}], "generationConfig": {"maxOutputTokens": AI_MAX_TOKENS}}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if search:
            body["tools"] = [{"google_search": {}}]
        else:
            body["generationConfig"]["responseMimeType"] = "application/json"
        return requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                             json=body, timeout=60, headers={"x-goog-api-key": API_KEY})
    body = {"model": model, "max_tokens": AI_MAX_TOKENS, "messages": [{"role": "user", "content": user}]}
    if system:
        body["system"] = system
    if search:
        body["tools"] = [{"type": "web_search_20250305", "name": "web_search", "max_uses": NEWS_SEARCHES}]
    return requests.post("https://api.anthropic.com/v1/messages", json=body, timeout=60,
                         headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01"})


def call_ai(system, user, search=False):
    models = [GEMINI_MODEL] + GEMINI_FALLBACK if AI_PROVIDER == "gemini" else [CLAUDE_MODEL]
    err = "no model"
    for model in models:
        for wait in AI_RETRY_WAITS:
            time.sleep(wait)
            try:
                r = _post_ai(model, system, user, search)
            except Exception as e:
                err = str(e)
                continue
            if r.status_code == 200:
                data = r.json()
                if AI_PROVIDER == "gemini":
                    cand = (data.get("candidates") or [{}])[0]
                    text = "".join(p.get("text", "") for p in cand.get("content", {}).get("parts", []) if not p.get("thought"))
                    data["stop_reason"] = cand.get("finishReason")
                else:
                    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
                return data, text.strip()
            err = f"HTTP {r.status_code}"
            log.warning(f"AI {model} HTTP {r.status_code}: {r.text[:200]}")
            if r.status_code not in (500, 502, 503, 504):
                break
    log.error(f"AI failed: {err}")
    return None, err


def news_summary():
    if not (AI_ENABLED and NEWS_SEARCH and API_KEY):
        return None
    if time.time() - news_cache["t"] < NEWS_REFRESH_MIN * 60:
        return news_cache["text"]
    news_cache["t"] = time.time()
    prompt = (f"Search for the most important news of the last 24 hours that moves {SYMBOL}: {MARKET_NEWS}, and major "
              "political events in the UK and the Eurozone. Reply in Bulgarian with at most 5 short bullet points, facts "
              f"only, and end with one line: 'Общ фон за {SYMBOL}: нагоре / надолу / неутрален' with a one-sentence reason. "
              "No price predictions.")
    data, text = call_ai(None, prompt, search=True)
    if data and text:
        news_cache["text"] = text
        log.info(f"📰 News:\n{text}")
    return news_cache["text"]


def ai_review(df, p, checks, facts, news, band, price):
    if not (AI_ENABLED and API_KEY):
        return None
    h = df.iloc[-AI_CANDLES:][['time', 'open', 'high', 'low', 'close', 'upper', 'middle', 'lower', 'rsi']].copy()
    h['time'] = h['time'].dt.strftime('%m-%d %H:%M')
    d = p['d']
    msg = (f"Price {price:.{d}f} touched the {band} band. The last row is the forming candle.\n"
           f"Bot plan: {p['order']} ({p['kind']}), entry {p['entry']:.{d}f}, stop loss {p['sl']:.{d}f}, target {p['tp']:.{d}f}, "
           f"lot {p['lot']}, risk ${p['risk']:.0f}, reward ${p['reward']:.0f}, R:R {p['rr']:.2f}, band walk {p['walk']}, problems {p['problems']}.\n"
           f"Rules: {json.dumps({k: bool(v) for k, v in checks.items()}, ensure_ascii=False)}\n"
           f"Facts: {json.dumps(facts, ensure_ascii=False)}\nNews: {news or 'not available'}\n\n"
           f"Last {AI_CANDLES} {TF} candles:\n{h.round(d + 1).to_csv(index=False)}")
    data, text = call_ai(AI_SYSTEM, msg)
    if not data:
        return {"error": text}
    try:
        return json.loads(text[text.index("{"):text.rindex("}") + 1])
    except Exception:
        log.error(f"AI reply had no valid JSON: {text[:500]!r}")
        return {"error": "no JSON"}


def message(p, checks, score, verdict, ai, f, news, band_bg, price, c):
    walk = {"DOWN": "пълзене по долната лента (низходящ тренд)",
            "UP": "пълзене по горната лента (възходящ тренд)"}.get(p['walk'], "няма тренд по лентата")
    kind = "обръщане към средната линия" if p['kind'] == "REVERSION" else "продължение по тренда"
    d = p['d']
    L = [f"{SYMBOL}: цената {price:.{d}f} докосна {band_bg} лента ({TF})",
         f"Горна {c['upper']:.{d}f} | Средна {c['middle']:.{d}f} | Долна {c['lower']:.{d}f}", f"Пазар: {walk}", "",
         f"План на бота: {ORDER_BG[p['order']]} - {kind}",
         f"Вход (stop цена): {p['entry']:.{d}f}",
         f"SL {p['sl']:.{d}f} ({p['sl_pips']:.1f} пипа)  |  TP {p['tp']:.{d}f} ({p['tp_pips']:.1f} пипа)",
         f"Лот {p['lot']}  |  Риск ${p['risk']:.0f}  |  Печалба ${p['reward']:.0f}  |  R:R {p['rr']:.2f}",
         f"Изтича: {p['expiry']:%H:%M} (време на графиката). Изтрий я и ако цената стигне SL преди входа.",
         "", f"Правила {score}/5 -> {'ВЛИЗАЙ' if verdict == 'TAKE' else 'ПРОПУСНИ'}"]
    L += [f"{'✅' if ok else '❌'} {n}" for n, ok in checks.items()]
    L += [f"⚠️ {x}" for x in p['problems']]
    if not f['calendar_ok']:
        L.append("⚠️ Календарът с новини не се зареди - провери го сам")
    elif f['news_now']:
        L += [f"❌ Важна новина за EUR/GBP до {NEWS_WINDOW_MIN} мин -> ПРОПУСНИ"] + [f"    {e}" for e in f['news_now']]
    else:
        L.append(f"✅ Няма важна новина за EUR/GBP до {NEWS_WINDOW_MIN} мин")
    if f['news_next_24h']:
        L += ["", "Новини за EUR/GBP в следващите 24 ч:"] + [f"  {e}" for e in f['news_next_24h'][:5]]
    if news:
        L += ["", "📰 Новини:", news]
    if ai and "error" not in ai:
        act = ai.get("action", "WAIT")
        L += ["", f"🤖 AI: {ORDER_BG.get(act, act)} (увереност {ai.get('confidence')}/5)", ai.get("summary_bg", "")]
        if act != "WAIT" and ai.get("entry") and ai.get("sl") and ai.get("tp"):
            L.append(f"AI нива: вход {ai['entry']} | SL {ai['sl']} | TP {ai['tp']}")
        if ai.get("invalidation"):
            L.append(f"Отмени, ако: {ai['invalidation']}")
    elif ai:
        L += ["", f"🤖 AI проверката не се получи ({ai['error']}). Виж CMD прозореца."]
    L += ["", f"Дневен лимит ${DAILY_LIMIT_USD:.0f}. Изпратено {datetime.now():%H:%M:%S}"]
    return "\n".join(L)


def check_touch(df):
    tick, c = mt5.symbol_info_tick(SYMBOL), df.iloc[-1]
    if tick is None or pd.isna(c['upper']):
        return
    if tick.bid >= c['upper']:
        band, band_bg, price = "UPPER", "горната", tick.bid
    elif tick.ask <= c['lower']:
        band, band_bg, price = "LOWER", "долната", tick.ask
    else:
        if time.time() - state["wait_log"] >= 60:
            state["wait_log"] = time.time()
            log.info(f"⏳ {SYMBOL} Bid {tick.bid} | Upper {c['upper']:.5f}, Mid {c['middle']:.5f}, Lower {c['lower']:.5f}")
        return
    if time.time() - state["alerts"].get(band, 0) < ALERT_EVERY_MIN * 60:
        return
    state["alerts"][band] = time.time()
    p = build_plan(df, band, tick)
    checks, score, verdict, facts = checklist(df, p)
    news = news_summary()
    ai = ai_review(df, p, checks, facts, news, band, price)
    act = ai.get("action", "WAIT") if ai and "error" not in ai else None
    d = p['d']
    copy = [("Вход", f"{p['entry']:.{d}f}"), ("SL", f"{p['sl']:.{d}f}"), ("TP", f"{p['tp']:.{d}f}")]
    if act in ("BUY_STOP", "SELL_STOP") and ai.get("entry") and ai.get("sl") and ai.get("tp"):
        copy = [("Вход", str(ai['entry'])), ("SL", str(ai['sl'])), ("TP", str(ai['tp']))]
    icon = "🟢" if p['order'] == "BUY_STOP" else "🔴"
    title = (f"{icon} {ORDER_BG[p['order']]} {SYMBOL} - {band_bg} лента | Правила {'ВЛИЗАЙ' if verdict == 'TAKE' else 'ПРОПУСНИ'}"
             f" | AI {ORDER_BG.get(act, act) if act else 'няма'}")
    notify(title, message(p, checks, score, verdict, ai, facts, news, band_bg, price, c), copy=copy)


def run():
    while not mt5.initialize():
        log.error(f"MT5 init failed: {mt5.last_error()}. Retrying in 10s...")
        time.sleep(10)
    mt5.symbol_select(SYMBOL, True)
    log.info(f"🚀 BB touch bot | {SYMBOL} {TF} | BUY STOP / SELL STOP | AI={AI_PROVIDER if AI_ENABLED and API_KEY else 'off'} | news search={NEWS_SEARCH}")
    notify("🚀 Ботът е включен", f"Следя {SYMBOL} на {TF}. Сигнал BUY STOP / SELL STOP при всяко докосване на горната или долната лента.")
    try:
        while True:
            try:
                if mt5.terminal_info() is None:
                    mt5.shutdown()
                    if not mt5.initialize():
                        time.sleep(10)
                        continue
                df = get_candles()
                if not df.empty:
                    check_touch(df)
            except Exception as e:
                log.error(f"Error (bot continues): {e}", exc_info=True)
                time.sleep(5)
            time.sleep(1)
    except KeyboardInterrupt:
        log.info("Stopped by user.")
    finally:
        mt5.shutdown()


if __name__ == "__main__":
    run()
