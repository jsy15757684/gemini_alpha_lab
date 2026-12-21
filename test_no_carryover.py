#!/usr/bin/env python3
"""반반 LOC — 미체결 · 일부 체결 금액을 다음 회차로 넘기지 않는다 (2026-12-19).

SOXL 새 봇 1회차가 12/17 · 12/18 연속 미체결되자 회차 몫이 통째로 이월돼 주문이
3주 → 7주 → 9주(예정)로 커졌다. 이제 못 산 날은 그냥 넘어가고 다음 날도 1회분만 낸다.
12/22 부터는 산 날 1주 단위로 사고 남은 잔돈만 1주 값까지 넘긴다.
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

_SANDBOX = tempfile.mkdtemp(prefix="no-carry-test-")
from services import botstore, tradelog              # noqa: E402
botstore.STORE_FILE = os.path.join(_SANDBOX, "bots.json")
botstore._DATA_DIR = _SANDBOX
tradelog.LOG_FILE = os.path.join(_SANDBOX, "trades.json")
tradelog._rows.clear()
tradelog._loaded = True

from services import trader, strategy, market_schedule   # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✅' if ok else '❌'} {len(PASS) + len(FAIL):2d}. {name}  — {detail}")


WIN = {"in": False, "sessionDate": "2026-12-19", "pastClose": True, "past": True, "cancellable": False}
market_schedule.loc_window = lambda *a, **k: dict(WIN)
market_schedule.session_date = lambda *a, **k: "2026-12-19"


class FakeAcct:
    configured = True

    def __init__(self, qty=0.0, avg=0.0, fills=None):
        self.qty, self.avg, self.fills = qty, avg, fills or {}

    def get_balance(self, fresh=False):
        return {"qtyByTicker": {"SOXL": self.qty},
                "holdings": {"SOXL": {"qty": self.qty, "avgPrice": self.avg}}}

    def order_fill(self, oid):
        q, px = self.fills.get(oid, (0.0, 0.0))
        return {"qty": q, "price": px}

    def order_statuses(self, ids):
        return {}


def bot(acct, units=0.0, avg=0.0, turn=0):
    d = {"strategyType": "raoer_infinite", "raoerVersion": "v1", "locMode": "half_half",
         "targetProfitPct": 10.0, "feePct": 0.0, "useMacroGear": False}
    b = trader.TradingBot(bot_id="nc", coin="SOXL", interval="24h", mode="LIVE", capital_krw=6000.0,
                          params=strategy.StrategyParams.from_dict(d), namuh_account=acct, broker="namuh")
    b._persist = lambda: None
    b.pos.units, b.pos.entryPrice, b.pos.turn = units, avg, turn
    b.pos.totalInvested = units * avg
    return b


def pending(units, limit, budget, qty_before=0.0, avg_before=0.0, leg="1회차", oid="X1"):
    return {"leg": leg, "units": units, "limit": limit, "session": "2026-12-18", "orderId": oid,
            "qtyBefore": qty_before, "avgBefore": avg_before, "budget": budget}


print("\n── 미체결 ──")
b = bot(FakeAcct(qty=0.0))
b.pending_orders = [pending(7, 44.94, 150.0)]
b._settle_pending_loc()
check("미체결 → 이월 0", b.budget_carryover == 0.0, b.budget_carryover)
check("회차 그대로 0", b.pos.turn == 0)
check("로그에 '이월 없이'", any("이월 없이" in l["message"] for l in b.logs))
t = b._loc_targets(45.24, 150.0)
check("다음 주문은 1회분만 (3주)", t and t[0]["units"] == 3, t)

print("\n── 일부 체결 ──")
b = bot(FakeAcct(qty=11.0, avg=40.0, fills={"X1": (1.0, 40.0), "X2": (0.0, 0.0)}), units=10.0, avg=40.0, turn=4)
b.cash = 5700.0
b.pending_orders = [pending(2, 40.0, 150.0, 10.0, 40.0, "평단"),
                    pending(2, 42.0, 150.0, 10.0, 40.0, "평단+5%", "X2")]
b._settle_pending_loc()
check("1주만 체결 → 회차 +1", b.pos.turn == 5 and b.pos.units == 11.0, f"T={b.pos.turn} units={b.pos.units}")
check("남은 $110 중 1주 값 $40 까지만 넘긴다 (현금은 그대로)", b.budget_carryover == 40.0 and abs(b.cash - 5660.0) < 0.01,
      f"carry={b.budget_carryover} cash={b.cash}")

print("\n── 산 날의 잔돈만 이월 (2026-12-22) ──")
b = bot(FakeAcct(qty=1.0, avg=54.0, fills={"X1": (1.0, 54.0)}))
b.cash = 4000.0
b.pending_orders = [pending(1, 57.0, 100.0)]
b._settle_pending_loc()
check("$100 으로 $54 1주 → 잔돈 $46 이월", b.budget_carryover == 46.0, b.budget_carryover)
t = b._loc_targets(54.0, 100.0)
check("다음 주문 $146 → 평단 1주 + 평단+5% 1주", [(x["leg"], x["units"]) for x in t] == [("평단", 1), ("평단+5%", 1)], t)
b.pending_orders = [pending(1, 54.0, 100.0, 1.0, 54.0, "평단", "N1")]
for _ in range(3):
    b.pending_orders = [pending(1, 54.0, 100.0, 1.0, 54.0, "평단", "N1")]
    b._settle_pending_loc()
check("사흘 연속 미체결이어도 잔돈은 $46 그대로 (쌓이지 않는다)", b.budget_carryover == 46.0 and b.pos.turn == 1, b.budget_carryover)
b.cash = 60.0
t = b._loc_targets(30.0, 50.0)
check("이월을 더해도 봇 현금을 넘겨 사지 않는다", sum(x["units"] for x in t) * 30.0 <= 60.0, t)

print("\n── 옛 규칙으로 쌓인 이월 정리 ──")
b = bot(FakeAcct())
b.budget_carryover = 300.0
snap = b.snapshot()
snap.pop("carryRule", None)          # 옛 스냅샷
r = trader.TradingBot.restore(snap)
check("옛 스냅샷의 이월 $300 → 0", r.budget_carryover == 0.0, r.budget_carryover)
check("정리했다는 로그", any("쌓인 이월 $300.00" in l["message"] for l in r.logs))
check("현금은 그대로", r.cash == b.cash, f"{r.cash} vs {b.cash}")

b = bot(FakeAcct())
b.budget_carryover = 20.0            # 새 규칙 뒤의 1주 미만 소액 이월
r = trader.TradingBot.restore(b.snapshot())
check("새 스냅샷의 소액 이월은 그대로", r.budget_carryover == 20.0, r.budget_carryover)

print(f"\n통과 {len(PASS)} · 실패 {len(FAIL)}")
sys.exit(1 if FAIL else 0)
