#!/usr/bin/env python3
"""돌고 있는 봇의 설정(V1/V4 · 매크로 기어 · 익절 목표 · 복리)을 장부를 그대로 둔 채 바꾸는가 · V1 복리."""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

_SANDBOX = tempfile.mkdtemp(prefix="bot-settings-test-")
from services import botstore, tradelog              # noqa: E402
botstore.STORE_FILE = os.path.join(_SANDBOX, "bots.json")
botstore._DATA_DIR = _SANDBOX
tradelog.LOG_FILE = os.path.join(_SANDBOX, "trades.json")
tradelog._rows.clear()
tradelog._loaded = True

from services import namuh, trader, strategy, market_schedule   # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✅' if ok else '❌'} {len(PASS) + len(FAIL):2d}. {name}  — {detail}")


market_schedule.loc_window = lambda *a, **k: {"in": True, "sessionDate": "2026-12-04", "pastClose": False}


class FakeAcct:
    configured = True

    def __init__(self):
        self.calls, self.fill = [], {"qty": 0.0, "price": 0.0, "unfilled": 6.0, "canceled": 0.0}

    def cancel_order(self, oid, sym, qty=0.0):
        self.calls.append(("cancel", str(oid)))
        self.fill = {"qty": 0.0, "price": 0.0, "unfilled": 0.0, "canceled": 6.0}
        return {}

    def order_fill(self, oid):
        return self.fill


def bot(extra=None, fa=None):
    d = {"strategyType": "raoer_infinite", "raoerVersion": "v4", "locMode": "half_half",
         "targetProfitPct": 10.0, "feePct": 0.0, "useMacroGear": True}
    d.update(extra or {})
    b = trader.TradingBot(bot_id="st", coin="TQQQ", interval="24h", mode="LIVE", capital_krw=4000.0,
                          params=strategy.StrategyParams.from_dict(d), namuh_account=fa, broker="namuh")
    b._persist = lambda: None
    b.pos.units, b.pos.entryPrice, b.pos.turn, b.pos.totalInvested, b.cash = 6.0, 50.0, 4, 300.0, 3700.0
    b.realized_pnl = 71.03
    return b


print("── 설정 바꾸기 ──")
b = bot()
r = b.update_settings({"raoerVersion": "v1", "useMacroGear": False, "targetProfitPct": 7.0})
check("버전 · 기어 · 목표가 바뀐다", b.params.raoerVersion == "v1" and not b.params.useMacroGear
      and b.params.targetProfitPct == 7.0 and len(r["changed"]) == 3, f"{r.get('desc')}")
check("장부(수량 · 평단 · 회차 · 현금 · 실현손익)는 그대로", b.pos.units == 6.0 and b.pos.entryPrice == 50.0
      and b.pos.turn == 4 and b.cash == 3700.0 and b.realized_pnl == 71.03, "")
check("다른 설정(분할 · LOC 방식)은 건드리지 않는다", b.params.splitCount == 40 and b.params.locMode == "half_half", "")
check("바뀐 게 없으면 빈 결과", b.update_settings({"targetProfitPct": 7.0})["changed"] == [], "")
check("재시작해도 새 설정이 남는다",
      trader.TradingBot.restore(b.snapshot(), None, None).params.targetProfitPct == 7.0, "")
b2 = bot({"locMode": "excel"})
b2.update_settings({"useMacroGear": True})
check("엑셀 방식은 기어를 켤 수 없다 (목표 고정)", not b2.params.useMacroGear, "")
b3 = bot()
b3.update_settings({"targetProfitPct": 1000})
check("목표는 0.5~100% 로 묶인다", b3.params.targetProfitPct == 100.0, f"{b3.params.targetProfitPct}")

print("── 바꾸면 안 될 때 ──")
b = bot()
b.pending_orders = [{"orderId": "1", "session": "2026-12-04"}]
try:
    b.update_settings({"targetProfitPct": 7.0}); ok = False
except ValueError as e:
    ok = "LOC" in str(e)
check("오늘 LOC 가 걸려 있으면 거부 (그 주문은 옛 설정으로 계산됐다)", ok and b.params.targetProfitPct == 10.0, "")
b = bot()
b.order_hold = {"side": "buy"}
try:
    b.update_settings({"raoerVersion": "v1"}); ok = False
except ValueError:
    ok = True
check("결과를 모르는 주문이 있으면 거부", ok and b.params.raoerVersion == "v4", "")
b = bot({"strategyType": "quant_ai"})
try:
    b.update_settings({"targetProfitPct": 7.0}); ok = False
except ValueError:
    ok = True
check("무한매수 봇이 아니면 거부", ok, "")

print("── 익절 목표를 바꾸면 걸린 매도를 다시 건다 ──")
fa = FakeAcct()
b = bot(fa=fa)
b.sell_order = {"orderId": "S9", "units": 6.0, "limit": 55.0, "session": "2026-12-04", "booked": 0.0}
b.sell_session = "2026-12-04"
b.update_settings({"targetProfitPct": 7.0})
check("옛 목표 매도를 취소하고, 새 목표로 다시 걸 수 있게 비운다",
      ("cancel", "S9") in fa.calls and b.sell_order is None and b.sell_session is None, f"{fa.calls}")
fa = FakeAcct()
b = bot(fa=fa)
b.sell_order = {"orderId": "S9", "units": 6.0, "limit": 55.0, "session": "2026-12-04", "booked": 0.0}
b.update_settings({"raoerVersion": "v1"})
check("목표와 상관없는 변경은 매도를 건드리지 않는다", not fa.calls and b.sell_order, "")

print("── V1 복리 ──")
b = bot({"raoerVersion": "v1", "compoundProfit": True})
b._book_exit(6.0, 60.0, "test")
check("전량 익절 뒤 운용자본을 그때 현금으로 맞춘다", b.seed_krw == round(3700.0 + 360.0, 2) and b._seed() == 4060.0, f"{b.seed_krw}")
check("수익률 기준(처음 넣은 돈)은 그대로", b.initial_krw == 4000.0 and b.status()["seedKrw"] == 4060.0, "")
check("재시작해도 남는다", trader.TradingBot.restore(b.snapshot(), None, None)._seed() == 4060.0, "")
b = bot({"raoerVersion": "v1"})
b._book_exit(6.0, 60.0, "test")
check("끄면 운용자본은 처음 그대로", b._seed() == 4000.0 and b.seed_krw is None, "")
b = bot({"raoerVersion": "v4", "compoundProfit": True})
b._book_exit(6.0, 60.0, "test")
check("V4 는 원래 잔금비례라 운용자본을 바꾸지 않는다", b._seed() == 4000.0, "")
b = bot({"raoerVersion": "v1", "compoundProfit": True})
b.update_settings({"compoundProfit": False})
check("복리도 돌고 있는 봇에서 끌 수 있다", not b.params.compoundProfit, "")

print("── 화면 연결 ──")
here = os.path.dirname(os.path.abspath(__file__))
js = open(os.path.join(here, "static/js/app.js"), encoding="utf-8").read()
html = open(os.path.join(here, "static/index.html"), encoding="utf-8").read()
srv = open(os.path.join(here, "server.py"), encoding="utf-8").read()
check("설정 변경 API", '@app.post("/api/bot/settings")' in srv and "/api/bot/settings" in js, "")
check("새 봇 폼에 복리 체크", 'id="compoundProfit"' in html and "compoundProfit" in js, "")

print()
print(f"통과 {len(PASS)} · 실패 {len(FAIL)}")
sys.exit(1 if FAIL else 0)
