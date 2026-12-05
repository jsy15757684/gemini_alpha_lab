#!/usr/bin/env python3
"""앱에서 직접 매매하느라 취소된 봇 주문(매수 LOC · 지정가 매도)을 잠시 뒤 다시 내는가.

같은 종목을 앱에서 직접 사고팔려면 봇 주문을 먼저 취소해야 한다 (나무증권 24174).
예전에는 그날 봇 매수 · 매도가 그대로 사라졌다. 가짜 계좌와 가짜 시계로 본다.
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

_SANDBOX = tempfile.mkdtemp(prefix="cancel-replace-test-")
from services import botstore, tradelog              # noqa: E402
botstore.STORE_FILE = os.path.join(_SANDBOX, "bots.json")
botstore._DATA_DIR = _SANDBOX
tradelog.LOG_FILE = os.path.join(_SANDBOX, "trades.json")
tradelog._rows.clear()
tradelog._loaded = True

from services import namuh, trader, strategy, market_schedule   # noqa: E402
from services.namuh import NamuhError, NamuhAccount              # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✅' if ok else '❌'} {len(PASS) + len(FAIL):2d}. {name}  — {detail}")


WIN = {"in": True, "sessionDate": "2026-12-04", "pastClose": False}
market_schedule.loc_window = lambda *a, **k: dict(WIN)
NOW = [1_000_000.0]
trader.time.time = lambda: NOW[0]


class FakeAcct:
    configured = True

    def __init__(self):
        self.st, self.calls, self.buy_err, self.queries = {}, [], None, 0
        self.n = 0

    def order_statuses(self, ids):
        self.queries += 1
        return {int(i): self.st[int(i)] for i in ids if int(i) in self.st}

    def order_fill(self, oid):
        return self.st.get(int(str(oid)))

    def market_buy(self, sym, units=0, order_type="", limit_price=0.0, await_fill=True, **k):
        self.calls.append(("buy", units, order_type, limit_price))
        if self.buy_err:
            raise self.buy_err
        self.n += 1
        return {"orderId": str(900 + self.n), "units": 0.0}

    def market_sell(self, sym, units, order_type="", limit_price=0.0, await_fill=True, **k):
        self.calls.append(("sell", int(units), order_type, limit_price))
        self.n += 1
        return {"orderId": str(800 + self.n), "units": 0.0, "requestedUnits": float(int(units))}

    def cancel_order(self, oid, sym, qty=0.0):
        self.calls.append(("cancel", str(oid)))
        return {}

    def get_balance(self, fresh=False):
        return {"qtyByTicker": {"TQQQ": 6.0}, "holdings": {"TQQQ": {"avgPrice": 50.0}}}


def bot(fa):
    p = strategy.StrategyParams.from_dict({"strategyType": "raoer_infinite", "locMode": "excel",
                                           "targetProfitPct": 10.0, "feePct": 0.0})
    b = trader.TradingBot(bot_id="cr", coin="TQQQ", interval="24h", mode="LIVE",
                          capital_krw=4000.0, params=p, namuh_account=fa, broker="namuh")
    b._persist = lambda: None
    b.pos.units, b.pos.entryPrice, b.pos.turn, b.pos.totalInvested, b.cash = 6.0, 50.0, 4, 300.0, 3700.0
    b.last_price = 49.0
    b.pending_orders = [
        {"orderId": "101", "leg": "평단 LOC", "units": 1, "limit": 50.0, "session": "2026-12-04",
         "qtyBefore": 6.0, "avgBefore": 50.0, "budget": 100.0, "reason": "r", "mode": "excel", "split": False},
        {"orderId": "102", "leg": "큰수 LOC", "units": 1, "limit": 54.0, "session": "2026-12-04",
         "qtyBefore": 6.0, "avgBefore": 50.0, "budget": 100.0, "reason": "r", "mode": "excel", "split": False},
    ]
    return b


LIVE = {"qty": 0.0, "price": 0.0, "unfilled": 1.0, "canceled": 0.0}
CXL = {"qty": 0.0, "price": 0.0, "unfilled": 0.0, "canceled": 1.0, "canceledBy": "555"}

print("── 취소 판단 ──")
check("앱 취소 줄(canceledBy)이면 취소", NamuhAccount.is_canceled(CXL, 1), "")
check("미체결로 살아 있으면 취소 아님", not NamuhAccount.is_canceled(LIVE, 1), "")
check("다 체결됐으면 취소 아님", not NamuhAccount.is_canceled({"qty": 1.0, "unfilled": 0, "canceled": 0}, 1), "")
check("못 찾으면 취소로 보지 않는다", not NamuhAccount.is_canceled(None, 1), "")

print("── 매수 LOC ──")
fa = FakeAcct()
b = bot(fa)
fa.st = {101: dict(LIVE), 102: dict(CXL)}
b._watch_cancels()
check("두 주문을 한 번의 조회로 본다", fa.queries == 1, f"{fa.queries}")
check("취소를 보고 바로 다시 내지는 않는다 (직접 매매할 시간)", not fa.calls and b.pending_orders[1].get("retryAt"), f"{fa.calls}")
NOW[0] += 60
b._watch_cancels()
check("확인 간격 안에는 다시 조회하지 않는다", fa.queries == 1, "")
NOW[0] += trader.CANCEL_GRACE_SEC
fa.buy_err = NamuhError("반대 주문이 있습니다 (24174)")
b._watch_cancels()
check("직접 낸 주문이 아직 걸려 거부되면 나중에 다시 해 본다",
      fa.calls == [("buy", 1, namuh.ORD_LOC, 54.0)] and b.pending_orders[1]["orderId"] == "102"
      and b.pending_orders[1]["retryAt"] > NOW[0], f"{fa.calls}")
fa.buy_err = None
NOW[0] += trader.CANCEL_WATCH_SEC
b.sell_order = {"orderId": "700", "units": 6.0, "limit": 53.0, "session": "2026-12-04", "booked": 0.0}
b._watch_cancels()
o = b.pending_orders[1]
check("같은 다리를 LOC 로 다시 낸다 · 걸린 매도보다 1센트 아래로",
      fa.calls[-1] == ("buy", 1, namuh.ORD_LOC, 52.99) and o["orderId"] == "901" and o["limit"] == 52.99, f"{fa.calls[-1]} {o}")
check("정산에 쓸 원래 기록(세션 · 기준 수량 · 사유)은 그대로", o["session"] == "2026-12-04" and o["qtyBefore"] == 6.0
      and o["mode"] == "excel" and o["replaced"] == 1 and "retryAt" not in o, f"{o}")
check("살아 있는 주문은 건드리지 않는다", b.pending_orders[0]["orderId"] == "101", "")

print("── 횟수 제한 · 마감 ──")
fa.st[901] = dict(CXL)
NOW[0] += trader.CANCEL_WATCH_SEC
b._watch_cancels()
NOW[0] += trader.CANCEL_GRACE_SEC
b._watch_cancels()
check("두 번째 취소도 다시 낸다", b.pending_orders[1]["replaced"] == 2, f"{b.pending_orders[1]}")
fa.st[902] = dict(CXL)
n = len(fa.calls)
NOW[0] += trader.CANCEL_WATCH_SEC
b._watch_cancels()
NOW[0] += trader.CANCEL_GRACE_SEC
b._watch_cancels()
check("세션당 2번을 넘으면 더 내지 않는다", len(fa.calls) == n and b.pending_orders[1].get("gaveUp"), f"{b.pending_orders[1]}")

fa2 = FakeAcct()
b2 = bot(fa2)
fa2.st = {101: dict(CXL), 102: dict(CXL)}
b2._watch_cancels()
WIN["in"] = False
NOW[0] += trader.CANCEL_GRACE_SEC
b2._watch_cancels()
check("LOC 접수 마감 뒤에는 다시 내지 않는다", not fa2.calls, f"{fa2.calls}")
WIN["in"] = True
b2.order_hold = {"side": "buy"}
b2._watch_cancels()
check("결과를 모르는 주문이 있으면 다시 내지 않는다", not fa2.calls, "")
b2.order_hold = None
b2.pending_orders[0]["session"] = b2.pending_orders[1]["session"] = "2026-12-03"
b2._cancel_check_at = 0
b2._watch_cancels()
check("지난 세션 주문은 건드리지 않는다 (정산 몫)", not fa2.calls, "")

print("── 지정가 매도 ──")
fs = FakeAcct()
b3 = bot(fs)
b3.pending_orders = []
b3._sell_check_at = 0.0
b3._excel_sell_tick()
sid = b3.sell_order["orderId"]
fs.st[int(sid)] = {"qty": 0.0, "price": 0.0, "unfilled": 0.0, "canceled": 6.0, "canceledBy": "556"}
b3._sell_check_at = 0.0
b3._excel_sell_tick()
check("취소된 매도를 비우고 바로 다시 걸지는 않는다", b3.sell_order is None
      and [c[0] for c in fs.calls].count("sell") == 1, f"{fs.calls}")
b3._excel_sell_tick()
check("기다리는 동안은 걸지 않는다", [c[0] for c in fs.calls].count("sell") == 1, "")
NOW[0] += trader.CANCEL_GRACE_SEC + 1
b3._excel_sell_tick()
check("잠시 뒤 같은 지정가로 다시 건다", [c for c in fs.calls if c[0] == "sell"][-1] == ("sell", 6, namuh.ORD_LIMIT, 55.0)
      and b3.sell_order and b3.sell_order["orderId"] != sid, f"{fs.calls}")
fs.st[int(b3.sell_order["orderId"])] = {"qty": 2.0, "price": 55.0, "unfilled": 0.0, "canceled": 4.0}
b3._sell_check_at = 0.0
b3._excel_sell_tick()
check("일부 체결 뒤 취소면 판 만큼 적고 남은 수량으로 다시 걸 준비", b3.pos.units == 4.0 and b3.sell_order is None, f"{b3.pos.units}")
NOW[0] += trader.CANCEL_GRACE_SEC + 1
b3._excel_sell_tick()
check("남은 4주로 다시 건다", [c for c in fs.calls if c[0] == "sell"][-1][1] == 4, f"{fs.calls}")
fs.st[int(b3.sell_order["orderId"])] = {"qty": 0.0, "price": 0.0, "unfilled": 0.0, "canceled": 4.0, "canceledBy": "557"}
b3._sell_check_at = 0.0
b3._excel_sell_tick()
NOW[0] += trader.CANCEL_GRACE_SEC + 1
n = [c[0] for c in fs.calls].count("sell")
b3._excel_sell_tick()
check("세션당 2번을 넘으면 오늘은 더 걸지 않는다", [c[0] for c in fs.calls].count("sell") == n and b3.sell_session == "2026-12-04", "")

print()
print(f"통과 {len(PASS)} · 실패 {len(FAIL)}")
sys.exit(1 if FAIL else 0)
