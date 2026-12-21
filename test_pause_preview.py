#!/usr/bin/env python3
"""매수만 멈춤 · 계좌 수량 < 장부 경고 · 오늘 밤 주문 미리 보기 · 과거 비교 시뮬레이션."""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

_SANDBOX = tempfile.mkdtemp(prefix="pause-preview-test-")
from services import botstore, tradelog              # noqa: E402
botstore.STORE_FILE = os.path.join(_SANDBOX, "bots.json")
botstore._DATA_DIR = _SANDBOX
tradelog.LOG_FILE = os.path.join(_SANDBOX, "trades.json")
tradelog._rows.clear()
tradelog._loaded = True

from services import namuh, trader, strategy, market_schedule, raoer_sim   # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✅' if ok else '❌'} {len(PASS) + len(FAIL):2d}. {name}  — {detail}")


WIN = {"in": True, "sessionDate": "2026-12-07", "pastClose": False, "past": False, "cancellable": True}
market_schedule.loc_window = lambda *a, **k: dict(WIN)


class FakeAcct:
    configured = True

    def __init__(self, qty=6.0):
        self.qty, self.calls = qty, []

    def held_qty(self, sym):
        return self.qty

    def market_sell(self, sym, units, order_type="", limit_price=0.0, await_fill=True, **k):
        self.calls.append(("sell", int(units), limit_price))
        return {"orderId": "S1", "units": 0.0, "requestedUnits": float(int(units))}

    def cancel_order(self, oid, sym, qty=0.0):
        self.calls.append(("cancel", str(oid)))
        return {}

    def order_fill(self, oid):
        return None


def bot(fa=None, **extra):
    d = {"strategyType": "raoer_infinite", "raoerVersion": "v1", "locMode": "half_half",
         "targetProfitPct": 10.0, "feePct": 0.0, "useMacroGear": False}
    d.update(extra)
    b = trader.TradingBot(bot_id="pp", coin="TQQQ", interval="24h", mode="LIVE", capital_krw=4000.0,
                          params=strategy.StrategyParams.from_dict(d), namuh_account=fa, broker="namuh")
    b._persist = lambda: None
    b.pos.units, b.pos.entryPrice, b.pos.turn, b.pos.totalInvested, b.cash = 6.0, 50.0, 4, 300.0, 3700.0
    b.last_price = 49.0
    return b


print("── 매수만 멈춤 ──")
fa = FakeAcct()
b = bot(fa)
b.pending_orders = [{"orderId": "L1", "leg": "평단", "units": 1, "limit": 50.0, "session": "2026-12-07"}]
r = b.set_buy_paused(True)
check("멈추면 아직 취소할 수 있는 오늘 매수 LOC 를 거둬들인다", b.buy_paused and r["canceled"] == 1
      and ("cancel", "L1") in fa.calls and not b.pending_orders, f"{r}")
check("재시작해도 멈춤이 남는다", trader.TradingBot.restore(b.snapshot(), None, None).buy_paused, "")
check("상태에 멈춤 표시", b.status()["buyPaused"] is True, "")
b.pending_orders = [{"orderId": "W1", "session": "2026-12-07", "units": 1, "limit": 50.0, "retryAt": 1}]
b._cancel_check_at = 0
b._watch_cancels()
check("멈춘 동안은 취소된 LOC 도 다시 내지 않는다", not any(c[0] == "buy" for c in fa.calls), "")
b.pending_orders = []
check("다시 시작", b.set_buy_paused(False)["buyPaused"] is False and not b.buy_paused, "")
fa2 = FakeAcct()
b2 = bot(fa2)
b2.pending_orders = [{"orderId": "L2", "leg": "평단", "units": 1, "limit": 50.0, "session": "2026-12-07"}]
WIN["cancellable"] = False
b2.set_buy_paused(True)
check("마감이 가까워 취소할 수 없으면 걸린 LOC 는 그대로 둔다", b2.pending_orders and not fa2.calls, "")
WIN["cancellable"] = True
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "services/trader.py"), encoding="utf-8").read()
check("루프: 멈춤이면 오늘 몫을 쓴 것으로 치고 넘어간다 (40회 소진 쿼터는 예외)",
      "if buy_now and self.buy_paused and not (self.pos.open and self.pos.turn >= self.params.splitCount):" in src, "")

print("── 계좌 수량 < 장부 ──")
fa = FakeAcct(qty=4.0)
b = bot(fa)
b._sell_check_at = 0.0
b._excel_sell_tick()
check("계좌에 있는 4주만 익절 매도를 건다", fa.calls == [("sell", 4, 55.0)], f"{fa.calls}")
check("경고를 상태에 남긴다", b.ledger_gap and b.ledger_gap["account"] == 4 and b.status()["ledgerGap"]["ledger"] == 6.0, f"{b.ledger_gap}")
fa = FakeAcct(qty=0.0)
b = bot(fa)
b._excel_sell_tick()
b._excel_sell_tick()
check("계좌에 하나도 없으면 걸지 않고 오늘은 다시 두드리지 않는다", not fa.calls and b.sell_session == "2026-12-07", "")
fa = FakeAcct(qty=10.0)
b = bot(fa)
b.ledger_gap = {"account": 4, "ledger": 6.0}
b._excel_sell_tick()
check("직접 산 몫으로 계좌가 더 많으면 정상 — 장부 수량대로 걸고 경고를 거둔다",
      fa.calls == [("sell", 6, 55.0)] and b.ledger_gap is None, f"{fa.calls}")

print("── 오늘 밤 주문 미리 보기 ──")
b = bot(FakeAcct())
b.last_decision = "판단 줄"
o = b._order_preview(49.0)
check("익절 매도: 평단×1.10 × 보유", o["sell"] == {"units": 6.0, "tp": 10.0, "live": False, "limit": 55.0}, f"{o['sell']}")
check("매수: V1 1회분 $100 를 평단 · 평단+5% 두 다리로",
      [(x["leg"], x["units"], x["limit"]) for x in o["buys"]] == [("평단", 1, 50.0), ("평단+5%", 1, 52.5)], f"{o['buys']}")
check("미리 보기는 판단 줄을 바꾸지 않는다", b.last_decision == "판단 줄", b.last_decision)
b.loc_session = "2026-12-07"
b.pending_orders = [{"orderId": "1", "leg": "평단", "units": 1, "limit": 50.0, "session": "2026-12-07"}]
o = b._order_preview(49.0)
check("이미 접수했으면 실제 걸린 주문을 보여 준다", o["placed"] and o["buys"][0]["live"], f"{o}")
b = bot(FakeAcct())
b.buy_paused = True
check("멈춤이면 매수 없이 사유", bot and b._order_preview(49.0)["buys"] == [] and b._order_preview(49.0)["note"] == "매수 멈춤", "")
b = bot(FakeAcct(), locMode="single")
check("LOC 방식이 아니면 미리 보기 없음", b._order_preview(49.0) is None, "")

print("── 과거 비교 시뮬레이션 ──")
def day(i, o, h, l, c):
    return {"date": f"2020-01-{i:02d}", "open": o, "high": h, "low": l, "close": c}
bars = [day(1, 100, 100, 99, 100), day(2, 100, 100, 95, 96), day(3, 96, 112, 96, 110)]
cfg = {"strategyType": "raoer_infinite", "raoerVersion": "v1", "targetProfitPct": 10, "feePct": 0, "useMacroGear": False}
r = raoer_sim.simulate(bars, cfg, 4000.0)
check("1회차 종가 매수 → 평단 매수 → 평단+10% 고가 도달로 익절 1번", r["cycles"] == 1 and r["returnPct"] > 0, f"{r}")
r2 = raoer_sim.simulate(bars[:2], {**cfg, "targetProfitPct": 50}, 4000.0)
check("익절 전이면 사이클 0 · 회차 2", r2["cycles"] == 0 and r2["endTurn"] == 2, f"{r2}")
fall = [day(i, 100 - i, 100 - i, 99 - i, 99.5 - i) for i in range(1, 29)]
r3 = raoer_sim.simulate(fall, {**cfg, "splitCount": 5}, 4000.0)
check("5분할을 다 쓰면 쿼터 매도", r3["quarters"] >= 1 and r3["maxDrawdownPct"] > 0, f"{r3}")
miss = [day(1, 50, 50, 50, 50)] + [day(i, 60, 60, 60, 60) for i in range(2, 12)] + [day(12, 50, 50, 50, 50)]
r4 = raoer_sim.simulate(miss, {**cfg, "targetProfitPct": 90}, 2400.0)     # 1회분 $60 · 못 산 날 10일
r5 = raoer_sim.simulate([miss[0], miss[-1]], {**cfg, "targetProfitPct": 90}, 2400.0)
check("시뮬레이션도 못 산 날의 회차 몫을 쌓지 않는다 (실제 봇과 같게)", r4["endTurn"] == r5["endTurn"] == 2
      and r4["returnPct"] == r5["returnPct"], f"{r4} / {r5}")
fallmiss = miss + [day(13, 25, 25, 25, 25)]
a5 = raoer_sim.simulate([miss[0], miss[-1], fallmiss[-1]], {**cfg, "targetProfitPct": 90}, 2400.0)
a4 = raoer_sim.simulate(fallmiss, {**cfg, "targetProfitPct": 90}, 2400.0)
check("… 못 산 날이 있어도 같은 수량이라 하락 때 손실도 같다", a4["returnPct"] == a5["returnPct"], f"{a4} / {a5}")
long = [day(1 + (i % 28), 100, 101, 99, 100) for i in range(300)]
c = raoer_sim.compare("TQQQ", {"base": cfg, "alt": {**cfg, "raoerVersion": "v4"}}, 4000.0, years=1, bars=long)
check("시작일을 옮긴 1년 구간들로 두 설정을 요약", set(c["results"]) == {"base", "alt"}
      and c["results"]["base"]["runs"] == len(range(0, 300 - 252 + 1, 10)), f"{c['results']['base']}")

print("── 장부를 계좌에 맞추기 ──")
fa = FakeAcct(qty=4.0)
b = bot(fa)
b.ledger_gap = {"account": 4, "ledger": 6.0}
r = b.reconcile_to_account()
check("빠진 2주를 시세로 판 것으로 적고 장부 4주 · 회차 그대로", r["changed"] and b.pos.units == 4.0 and b.pos.turn == 4
      and abs(b.cash - (3700.0 + 2 * 49.0)) < 1e-6 and b.ledger_gap is None, f"{r} cash {b.cash}")
check("평단은 그대로 · 원가는 판 비율만큼 덜어낸다", b.pos.entryPrice == 50.0 and abs(b.pos.totalInvested - 200.0) < 1e-6, f"{b.pos.totalInvested}")
fa = FakeAcct(qty=0.0)
b = bot(fa)
b.reconcile_to_account()
check("계좌에 하나도 없으면 사이클을 닫는다", not b.pos.open and b.cash == 3700.0 + 6 * 49.0, f"{b.cash}")
fa = FakeAcct(qty=106.0)
b = bot(fa)
b.ledger_gap = {"account": 4, "ledger": 6.0}
r = b.reconcile_to_account()
check("계좌가 장부 이상이면 고치지 않고 경고만 거둔다", not r["changed"] and b.pos.units == 6.0 and b.ledger_gap is None, f"{r}")
b = bot(FakeAcct(qty=4.0))
b.sell_order = {"orderId": "S", "units": 4.0, "limit": 55.0, "session": "2026-12-07", "booked": 0.0}
try:
    b.reconcile_to_account(); ok = False
except ValueError:
    ok = True
check("걸린 주문이 있으면 하지 않는다 (체결과 겹치면 두 번 뺀다)", ok and b.pos.units == 6.0, "")

print("── 화면 연결 ──")
here = os.path.dirname(os.path.abspath(__file__))
js = open(os.path.join(here, "static/js/app.js"), encoding="utf-8").read()
srv = open(os.path.join(here, "server.py"), encoding="utf-8").read()
check("API 연결", all(x in srv and x in js for x in ("/api/bot/pause_buy", "/api/backtest/compare")), "")
check("카드: 멈춤 버튼 · 수량 경고 · 미리 보기 · 장부 맞추기", all(x in js for x in ("data-pause", "ledgerGapLine(b)", "previewLine(b)", "data-reconcile")), "")
check("새 봇 폼: 과거 성적 보기", "deploySim" in js and 'id="deploySimBtn"' in open(os.path.join(here, "static/index.html"), encoding="utf-8").read(), "")
check("점검 카드", "/api/health/check" in js and '@app.get("/api/health/check")' in srv and "/api/bot/reconcile" in srv, "")

print()
print(f"통과 {len(PASS)} · 실패 {len(FAIL)}")
sys.exit(1 if FAIL else 0)
