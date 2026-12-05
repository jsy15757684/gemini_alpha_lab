#!/usr/bin/env python3
"""전체 자금 한도 — 돌고 있는 실전 봇들이 앞으로 쓸 현금이 계좌 주문가능금액 안에 드는지.

종목이 늘어 봇을 여러 개 띄우면 봇 운용자본 합계가 계좌 달러보다 커질 수 있다. 그러면 회차 후반에
현금이 모자라 매수가 막힌다. 봇을 만들 때 막고, 화면 · 아침 보고에서 경고한다.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))

from services import namuh   # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✅' if ok else '❌'} {len(PASS) + len(FAIL):2d}. {name}  — {detail}")


def bot(coin, cash, mode="LIVE", running=True, pending=0.0, cur="USD"):
    return {"botId": f"{coin}-1", "coin": coin, "currency": cur, "mode": mode, "isRunning": running,
            "cashKrw": cash, "pendingBuyUsd": pending}


print("── 계산 ──")
cc = namuh.capital_check([bot("TQQQ", 3800.0), bot("SOXL", 5900.0)], 12000.0)
check("봇 현금 합계 · 여유", cc["committed"] == 9700.0 and cc["free"] == 2300.0 and cc["ok"], f"{cc}")
cc = namuh.capital_check([bot("TQQQ", 3800.0), bot("SOXL", 5900.0)], 8000.0)
check("모자라면 부족액과 함께 ok=False", not cc["ok"] and cc["shortfall"] == 1700.0, f"{cc}")
cc = namuh.capital_check([bot("TQQQ", 3800.0, pending=200.0)], 3600.0)
check("정산 전 LOC 금액은 증권사가 이미 빼 두었으니 두 번 세지 않는다", cc["committed"] == 3600.0 and cc["ok"], f"{cc}")
cc = namuh.capital_check([bot("TQQQ", 3800.0, mode="PAPER"), bot("SOXL", 5900.0, running=False),
                          bot("XRP", 100000.0, cur="KRW")], 100.0)
check("모의 · 멈춘 봇 · 원화 봇은 세지 않는다", cc["committed"] == 0.0 and cc["ok"], f"{cc}")
cc = namuh.capital_check([bot("TQQQ", 50.0, pending=80.0)], 0.0)
check("봇 현금보다 접수 금액이 커도 음수로 빼지 않는다", cc["committed"] == 0.0, f"{cc}")

print("── 연결 ──")
srv = open("server.py", encoding="utf-8").read()
check("봇 가동(LIVE) 때 다른 봇 몫을 빼고 검사한다",
      'cc = namuh.capital_check(bot_manager.all_status(), bp["total"])' in srv and 'cc["free"] < req.capitalKrw' in srv, "")
check("계좌 상태 응답에 capitalCheck 를 싣는다", '"capitalCheck": namuh.capital_check(' in srv, "")

import daily_report as dr   # noqa: E402
data = {"now": "2026-12-05T09:35:00+09:00", "services": {"bithumb-namuh": "active"}, "errors": [],
        "tokenHours": 20.0, "problems": [], "bots": {"bots": []}, "trades": {"trades": []},
        "account": {"mock": False, "holdings": [], "buyingPower": {"usd": 8000.0},
                    "capitalCheck": namuh.capital_check([bot("TQQQ", 3800.0), bot("SOXL", 5900.0)], 8000.0)}}
r = dr.build(data)
check("아침 보고: 모자라면 첫 줄 경보", "봇 현금 합계가 주문 가능 금액보다 $1,700 많음" in r.splitlines()[0], r.splitlines()[0])
check("아침 보고: 주문 가능 · 봇 몫 · 여유를 적는다", "주문 가능 $8,000 · 봇들이 쓸 현금 $9,700 · 여유 $-1,700" in r, "")
data["account"]["capitalCheck"] = namuh.capital_check([bot("TQQQ", 3800.0)], 8000.0)
check("아침 보고: 여유가 있으면 경보 없음", dr.build(data).splitlines()[0] == "✅ 이상 없음", dr.build(data).splitlines()[0])

print()
print(f"통과 {len(PASS)} · 실패 {len(FAIL)}")
sys.exit(1 if FAIL else 0)
