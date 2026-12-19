"""python test_hedge_advisor.py   (works without MetaTrader; nothing is sent anywhere)"""
import sys, time, types
from concurrent.futures import Future
from types import SimpleNamespace as NS
import numpy as np

m = types.ModuleType("MetaTrader5")
for i, k in enumerate(["M5", "M15", "M30", "H1", "H4"]):
    setattr(m, "TIMEFRAME_" + k, i)
m.POSITION_TYPE_BUY, m.DEAL_TYPE_BUY, m.DEAL_TYPE_SELL, m.DEAL_ENTRY_IN = 0, 0, 1, 0
sys.modules["MetaTrader5"] = m
import crossover_bot_5k_hedge as h

T = h.Ticket
def mk(side=1, lots=.01, op=4000., bid=3980., spr=.3, **k):
    px = bid if side > 0 else bid + spr
    return T(1, side, lots, op, side * (px - op) * lots * 100, 1, **k)

# 1. Hedge maths: at both exit prices every ticket closes and the total is exactly +5 / -40, for BUY and SELL
for side in (1, -1):
    bid, ask = (3980., 3980.3) if side > 0 else (4020., 4020.3)
    after = h.with_hedge([mk(side, bid=bid)], bid, ask, 100)
    assert h.net_lots(after) == -side * .01 and after[-1].lots == .02
    lv = h.exit_levels(after, bid, ask, 100, 5, 40)
    for want, pick in ((5, "win"), (-40, "loss")):
        total = 0
        for t in after:
            sl, tp = lv["tickets"][t.ticket]
            same = t.side == -side
            px = (tp if same else sl) if pick == "win" else (sl if same else tp)
            total += t.side * (px - t.open) * t.lots * 100
        assert abs(total - want) < 1e-6, (side, pick, total)
    for t in after:     # MT5 only accepts SL/TP on the correct side of the price
        sl, tp = lv["tickets"][t.ticket]; px = bid if t.side > 0 else ask
        assert t.side * (px - sl) > 0 and t.side * (tp - px) > 0

# 2. Rules
o = lambda ts, bid=3980., atr=10, trend=-3, news=False, spr=.3: h.options(ts, bid, bid + spr, 100, atr, trend, news)
assert o([mk()])[1] == "HEDGE"
assert o([mk(bid=3990.)], 3990.)[0] == ["HOLD"]
assert "HEDGE" not in o([mk()], news=True)[0]
assert "HEDGE" not in o([mk()], trend=3)[0]
assert "HEDGE" not in o([mk()], spr=2)[0]
assert "HEDGE" not in o([mk(lots=.015)])[0]
assert o([mk(bid=3959.)], 3959.)[0] == ["CLOSE"]
assert o([mk(), T(2, -1, .01, 3985, 5, 2)])[0] == ["CLOSE"]                                   # locked
assert "HEDGE" not in o([mk(op=3990), T(2, -1, .02, 3960., -20.3*2+.0, 2)])[0]                # second hedge refused
assert o([mk(op=4000), T(2, -1, .02, 3993., 26, 2)])[0] == ["CLOSE"]                          # pair in profit

# 3. AI cannot go outside the rules
assert h.merge_ai(["HOLD", "CLOSE"], "CLOSE", {"action": "HEDGE", "confidence": 5})[0] == "CLOSE"
assert h.merge_ai(["HEDGE", "HOLD", "CLOSE"], "HEDGE", {"action": "HOLD", "confidence": 4})[0] == "HOLD"
assert h.merge_ai(["HEDGE", "HOLD"], "HEDGE", {"action": "HOLD", "confidence": 1})[0] == "HEDGE"
for bad in (None, [], {"action": "HOLD"}, {"action": None, "confidence": "x"}):
    assert h.merge_ai(["HOLD"], "HOLD", bad)[0] == "HOLD"

# 4. Whole flow through a fake MT5: losing trade -> hedge advice -> pair open -> one leg closes -> day stop
px = {"bid": 3980.}
pos, deals = [NS(ticket=1, type=0, volume=.01, price_open=4000., profit=-20., swap=0., time=1000, sl=0., tp=0.)], []
t0 = 1_766_000_000
def cr(sym, tf, start, n):
    c = np.linspace(4100, px["bid"], n)
    return np.array([(t0 + i * 300, x + 1, x + 5, x - 5, x) for i, x in enumerate(c)],
                    dtype=[(k, float) for k in ("time", "open", "high", "low", "close")])
m.copy_rates_from_pos = cr
m.positions_get = lambda symbol: list(pos)
m.history_deals_get = lambda *a, **k: [] if k else deals
m.symbol_info_tick = lambda s: NS(bid=px["bid"], ask=px["bid"] + .3, time=t0)
m.symbol_info = lambda s: NS(trade_tick_value=1., trade_tick_size=.01)
eq = {"v": 4980.}
m.account_info = lambda: NS(equity=eq["v"], balance=5000. , currency="USD")
h.base.calendar = lambda: []
h.base.API_KEY = "x"
class Pool:
    def submit(self, f, p):
        assert "M15 candles" in p; r = Future(); r.set_result({"action": "HEDGE", "confidence": 4, "reason_bg": "тест"}); return r
out = []
adv = h.Advisor(lambda a, b: out.append((a, b)), Pool())
adv.step(h.snapshot())
assert [a[0] for a in out] == ["🔧 Сложи SL и TP", "🛡 ОТВОРИ ХЕДЖ"], out
example = out[-1]
adv.step(h.snapshot()); assert len(out) == 2                                                  # no spam
pos.append(NS(ticket=2, type=1, volume=.02, price_open=3980., profit=-.6, swap=0., time=2000, sl=0., tp=0.))
adv.step(h.snapshot()); assert len(out) == 3 and "SL" in out[-1][0]                           # pair needs SL/TP
pos.pop(0); adv.step(h.snapshot()); assert "хеджа" in out[-1][0]
eq["v"] = 4915.; adv.step(h.snapshot()); assert "СТОП" in out[-1][0]
eq["v"] = 5401.; adv.step(h.snapshot()); assert "🏆" in out[-1][0]
h.base.calendar = lambda: None; assert h.snapshot()["news_near"]                              # no calendar = no hedge
m.positions_get = lambda symbol: None; assert h.snapshot() is None                            # MT5 silent = no advice

src = open(h.__file__, encoding="utf8").read()
assert "order_send" not in src and "TRADE_ACTION" not in src
print("All tests passed. Example alert:\n\n" + "\n".join(example))
