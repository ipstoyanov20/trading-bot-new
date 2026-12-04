import os, json, time, logging, subprocess, threading
from datetime import datetime, timedelta, timezone
import MetaTrader5 as mt5
import pandas as pd
import requests

try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ = ZoneInfo("Europe/Sofia")
except Exception:
    LOCAL_TZ = timezone(timedelta(hours=2))

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
log = logging.getLogger(__name__)

SYMBOL, TF, BB_PERIOD, BB_DEV, RSI_PERIOD = "XAUUSD", "M5", 20, 2.0, 14
TIMEFRAME, TF_MIN = {"M5": (mt5.TIMEFRAME_M5, 5), "M15": (mt5.TIMEFRAME_M15, 15), "M30": (mt5.TIMEFRAME_M30, 30),
                     "H1": (mt5.TIMEFRAME_H1, 60), "H4": (mt5.TIMEFRAME_H4, 240)}[TF]
NEWS_CURRENCIES = {"XAUUSD": ["USD"], "EURGBP": ["EUR", "GBP"], "EURUSD": ["EUR", "USD"],
                   "GBPUSD": ["GBP", "USD"], "AUDNZD": ["AUD", "NZD"]}.get(SYMBOL, ["USD"])
NEWS_IMPACTS = ["High"]
ALERT_EVERY_MIN, MIDDLE_TOUCH = TF_MIN, 0.03
DIGEST_HOUR, REMIND_MIN, RECENT_HOURS = 8, 30, 2
NTFY_TOPIC, WINDOWS_TOAST = "tradingbot_5k_ivaylo", True
AI_ENABLED, AI_PROVIDER, AI_CANDLES, AI_MAX_TOKENS = True, "gemini", 60, 4000
GEMINI_MODEL, GEMINI_FALLBACK, CLAUDE_MODEL = "gemini-3.5-flash-lite", ["gemini-3.5-flash"], "claude-sonnet-5-5"
AI_RETRY_WAITS = [0, 3, 8]
API_KEY = os.environ.get("GEMINI_API_KEY" if AI_PROVIDER == "gemini" else "ANTHROPIC_API_KEY", "")
CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
NEWS_SEARCH, NEWS_REFRESH_MIN, NEWS_SEARCHES = True, 60, 2

BAND_BG = {"UPPER": "горната лента", "MIDDLE": "средната линия", "LOWER": "долната лента"}
BIAS_BG = {"UP": "по-скоро нагоре", "DOWN": "по-скоро надолу", "NEUTRAL": "неясно"}
state = {"alerts": {}, "wait_log": 0, "digest_day": None, "reminded": set()}
cal_cache, news_cache = {"t": 0, "ev": None}, {"t": 0, "text": None}

AI_SYSTEM = (
    "You are a calm, disciplined market analyst for " + SYMBOL + " on the " + TF + " chart with Bollinger Bands (20, 2). "
    "Price has just touched one of the bands or the middle line. Using ONLY the candles, numbers, economic calendar "
    "(Forex Factory) and news given, explain what is happening now and what is most likely to happen next. Mention "
    "upcoming high-impact events and how they could move the price. Never predict with certainty, never use emotional "
    "language, never promise profit. Give practical advice such as waiting, avoiding new trades before news, protecting "
    "open trades, or which direction the setup favours and what would confirm it. Reply with JSON only: "
    '{"bias": "UP" or "DOWN" or "NEUTRAL", "confidence": 1-5, '
    '"now_bg": "1-2 sentences in Bulgarian: what is happening now", '
    '"expect_bg": "1-2 sentences in Bulgarian: what is most likely next and why, including the news", '
    '"advice_bg": "1-2 sentences in Bulgarian: what to do"}')


def notify(title, msg):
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
        try:
            requests.post("https://ntfy.sh/", json={"topic": NTFY_TOPIC, "title": title, "message": msg}, timeout=10)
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


def market_context(df):
    c, p = df.iloc[-1], df.iloc[-11:-1]
    slope = c['middle'] - df['middle'].iloc[-11]
    near_up = int((p['high'] >= p['upper'] - 0.1 * p['width']).sum())
    near_lo = int((p['low'] <= p['lower'] + 0.1 * p['width']).sum())
    if near_up >= 4 and slope > 0:
        trend = "силен възходящ тренд (цената пълзи по горната лента)"
    elif near_lo >= 4 and slope < 0:
        trend = "силен низходящ тренд (цената пълзи по долната лента)"
    elif slope > 0:
        trend = "лек възходящ наклон"
    elif slope < 0:
        trend = "лек низходящ наклон"
    else:
        trend = "без посока"
    avg_w = df['width'].iloc[-51:-1].mean()
    vol = "лентите се разширяват (движението се ускорява)" if c['width'] > 1.3 * avg_w else \
          "лентите са свити (спокоен пазар, възможен пробив)" if c['width'] < 0.7 * avg_w else "нормална волатилност"
    return trend, vol, float(c['rsi'])


def calendar():
    if cal_cache["ev"] is not None and time.time() - cal_cache["t"] < 3600:
        return cal_cache["ev"]
    try:
        r = requests.get(CALENDAR_URL, timeout=15, headers={"User-Agent": "bb-news-bot"})
        r.raise_for_status()
        ev = [{"title": e.get("title", ""), "country": e.get("country", ""), "impact": e.get("impact", ""),
               "time": datetime.fromisoformat(e["date"]).astimezone(timezone.utc),
               "forecast": e.get("forecast", ""), "previous": e.get("previous", "")}
              for e in r.json() if e.get("country") in NEWS_CURRENCIES and e.get("impact") in NEWS_IMPACTS and e.get("date")]
        cal_cache.update(t=time.time(), ev=sorted(ev, key=lambda e: e["time"]))
        log.info(f"📅 Forex Factory: {len(ev)} important {'/'.join(NEWS_CURRENCIES)} events this week")
    except Exception as e:
        log.error(f"Forex Factory calendar failed: {e}")
    return cal_cache["ev"]


def fmt_event(e, now=None):
    t = e["time"].astimezone(LOCAL_TZ)
    extra = f" (прогноза {e['forecast']}, предишно {e['previous']})" if e['forecast'] or e['previous'] else ""
    rel = ""
    if now:
        mins = int((e["time"] - now).total_seconds() // 60)
        rel = f" - след {mins // 60} ч {mins % 60} мин" if mins >= 0 else f" - преди {-mins // 60} ч {-mins % 60} мин"
    return f"{t:%a %H:%M} {e['country']} {e['title']}{extra}{rel}"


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
    prompt = (f"Search for the most important news of the last 24 hours that moves {SYMBOL}: central banks, inflation, "
              "jobs and growth data, the currencies involved, bond yields and major geopolitical events. Reply in Bulgarian "
              f"with at most 5 short bullet points, facts only, and end with one line: 'Общ фон за {SYMBOL}: нагоре / "
              "надолу / неутрален' with a one-sentence reason. No price predictions.")
    data, text = call_ai(None, prompt, search=True)
    if data and text:
        news_cache["text"] = text
    return news_cache["text"]


def check_touch(df, now):
    tick, c = mt5.symbol_info_tick(SYMBOL), df.iloc[-1]
    if tick is None or pd.isna(c['upper']):
        return
    price, d = tick.bid, mt5.symbol_info(SYMBOL).digits
    if price >= c['upper']:
        band = "UPPER"
    elif price <= c['lower']:
        band = "LOWER"
    elif abs(price - c['middle']) <= MIDDLE_TOUCH * c['width']:
        band = "MIDDLE"
    else:
        if time.time() - state["wait_log"] >= 60:
            state["wait_log"] = time.time()
            log.info(f"⏳ {SYMBOL} {price} | Upper {c['upper']:.{d}f}, Mid {c['middle']:.{d}f}, Lower {c['lower']:.{d}f}")
        return
    if time.time() - state["alerts"].get(band, 0) < ALERT_EVERY_MIN * 60:
        return
    state["alerts"][band] = time.time()

    trend, vol, rsi = market_context(df)
    ev = calendar()
    recent = [e for e in ev or [] if now - timedelta(hours=RECENT_HOURS) <= e["time"] <= now]
    upcoming = [e for e in ev or [] if now < e["time"] <= now + timedelta(hours=24)]
    news = news_summary()

    L = [f"Цена {price:.{d}f} ({TF})",
         f"Горна {c['upper']:.{d}f} | Средна {c['middle']:.{d}f} | Долна {c['lower']:.{d}f}",
         f"Пазар: {trend}; {vol}; RSI {rsi:.0f}", ""]
    if ev is None:
        L.append("⚠️ Календарът на Forex Factory не се зареди - провери forexfactory.com/calendar")
    else:
        L += ["📅 Току-що излезли новини:"] + ([f"  {fmt_event(e, now)}" for e in recent] or ["  няма"])
        L += ["📅 Предстоящи важни новини (24 ч):"] + ([f"  {fmt_event(e, now)}" for e in upcoming[:6]] or ["  няма"])
        soon = [e for e in upcoming if e["time"] - now <= timedelta(minutes=REMIND_MIN)]
        if soon or [e for e in recent if now - e["time"] <= timedelta(minutes=REMIND_MIN)]:
            L.append("⚠️ Важна новина е съвсем близо - цената може да скочи рязко. Не отваряй нови сделки.")
    if news:
        L += ["", "📰 Новини:", news]

    bias = None
    if AI_ENABLED and API_KEY:
        h = df.iloc[-AI_CANDLES:][['time', 'open', 'high', 'low', 'close', 'upper', 'middle', 'lower', 'rsi']].copy()
        h['time'] = h['time'].dt.strftime('%m-%d %H:%M')
        msg = (f"Price {price:.{d}f} touched the {band} band. Now (UTC): {now:%Y-%m-%d %H:%M}.\n"
               f"Market: {trend}; {vol}; RSI {rsi:.0f}.\n"
               f"Forex Factory events released in the last {RECENT_HOURS} h: {[fmt_event(e, now) for e in recent]}\n"
               f"Forex Factory events in the next 24 h: {[fmt_event(e, now) for e in upcoming]}\n"
               f"News summary: {news or 'not available'}\n\n"
               f"Last {AI_CANDLES} {TF} candles (last row is forming):\n{h.round(d + 1).to_csv(index=False)}")
        data, text = call_ai(AI_SYSTEM, msg)
        try:
            ai = json.loads(text[text.index("{"):text.rindex("}") + 1]) if data is not None else None
        except Exception:
            ai = None
        if ai:
            bias = ai.get("bias", "NEUTRAL")
            L += ["", f"🤖 AI: {BIAS_BG.get(bias, bias)} (увереност {ai.get('confidence')}/5)",
                  f"Какво става: {ai.get('now_bg', '')}", f"Какво се очаква: {ai.get('expect_bg', '')}",
                  f"Съвет: {ai.get('advice_bg', '')}"]
        else:
            L += ["", f"🤖 AI анализът не се получи ({text if data is None else 'грешен отговор'}). Виж CMD прозореца."]
    L += ["", f"Изпратено {datetime.now(LOCAL_TZ):%H:%M:%S}"]
    icon = {"UPPER": "🔼", "LOWER": "🔽", "MIDDLE": "⏺"}[band]
    title = f"{icon} {SYMBOL} удари {BAND_BG[band]}" + (f" | AI: {BIAS_BG.get(bias, bias)}" if bias else "")
    notify(title, "\n".join(L))


def calendar_alerts(now):
    ev = calendar()
    if ev is None:
        return
    local = now.astimezone(LOCAL_TZ)
    if local.hour >= DIGEST_HOUR and state["digest_day"] != local.date():
        state["digest_day"] = local.date()
        today = [e for e in ev if e["time"].astimezone(LOCAL_TZ).date() == local.date()]
        notify(f"📅 Важни новини днес за {SYMBOL}",
               "\n".join([fmt_event(e) for e in today] or ["Днес няма важни новини в календара на Forex Factory."]))
    for e in ev:
        key = (e["title"], e["time"])
        if key not in state["reminded"] and timedelta(0) <= e["time"] - now <= timedelta(minutes=REMIND_MIN):
            state["reminded"].add(key)
            notify(f"⚠️ {e['country']} {e['title']} след {int((e['time'] - now).total_seconds() // 60)} мин",
                   f"{fmt_event(e)}\n{SYMBOL} може да се движи рязко. Не отваряй нови сделки и пази отворените.")


def run():
    while not mt5.initialize():
        log.error(f"MT5 init failed: {mt5.last_error()}. Retrying in 10s...")
        time.sleep(10)
    mt5.symbol_select(SYMBOL, True)
    log.info(f"🚀 News bot | {SYMBOL} {TF} | news: {'/'.join(NEWS_CURRENCIES)} {NEWS_IMPACTS} | "
             f"AI={AI_PROVIDER if AI_ENABLED and API_KEY else 'off'}")
    notify("🚀 Новинарският бот е включен",
           f"Следя {SYMBOL} на {TF}. Пиша ти при докосване на горната, средната или долната линия, "
           f"с новините от Forex Factory и съвет от AI.")
    try:
        while True:
            try:
                if mt5.terminal_info() is None:
                    mt5.shutdown()
                    if not mt5.initialize():
                        time.sleep(10)
                        continue
                now = datetime.now(timezone.utc)
                calendar_alerts(now)
                df = get_candles()
                if not df.empty:
                    check_touch(df, now)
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
