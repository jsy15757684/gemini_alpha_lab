#!/usr/bin/env python3
"""이번 사이클 끝나면 멈춤 · 장부 자동 백업 · 봇 생성 때 나무증권 시세 필수."""

import os
import sys
import tempfile
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

_SANDBOX = tempfile.mkdtemp(prefix="cycle-stop-test-")
from services import botstore, tradelog              # noqa: E402
botstore.STORE_FILE = os.path.join(_SANDBOX, "bots.json")
botstore._DATA_DIR = _SANDBOX
tradelog.LOG_FILE = os.path.join(_SANDBOX, "trades.json")
tradelog._rows.clear()
tradelog._loaded = True

from services import trader, strategy, market_schedule, ledger_backup   # noqa: E402

PASS, FAIL = [], []


def check(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    print(f"  {'✅' if ok else '❌'} {len(PASS) + len(FAIL):2d}. {name}  — {detail}")


WIN = {"in": True, "sessionDate": "2026-12-14", "pastClose": False, "past": False, "cancellable": True}
market_schedule.loc_window = lambda *a, **k: dict(WIN)


def bot(units=6.0):
    d = {"strategyType": "raoer_infinite", "raoerVersion": "v1", "locMode": "half_half",
         "targetProfitPct": 10.0, "feePct": 0.0, "useMacroGear": False}
    b = trader.TradingBot(bot_id="cs", coin="TQQQ", interval="24h", mode="LIVE", capital_krw=4000.0,
                          params=strategy.StrategyParams.from_dict(d), namuh_account=None, broker="namuh")
    b._persist = lambda: None
    if units:
        b.pos.units, b.pos.entryPrice, b.pos.turn, b.pos.totalInvested, b.cash = units, 50.0, 4, 300.0, 3700.0
    return b


print("\n── 이번 사이클 끝나면 멈춤 ──")
b = bot()
r = b.set_stop_after_cycle(True)
check("포지션 있을 때 예약만 (매수는 계속)", r["stopAfterCycle"] and not b.buy_paused and not r["immediate"], r)
check("상태 · 스냅샷에 실린다", b.status()["stopAfterCycle"] and b.snapshot()["stopAfterCycle"])
b2 = trader.TradingBot.restore(b.snapshot())
check("복원해도 예약이 남는다", b2.stop_after_cycle and b2.pos.units == 6.0)

b._book_partial_sell(2.0, 55.0, "부분 체결")
check("일부만 팔리면 사이클이 안 끝났다 → 예약 유지", b.stop_after_cycle and not b.buy_paused)
b._book_exit(b.pos.units, 55.0, "익절")
check("전량 매도 → 매수 멈춤으로 바뀜", b.buy_paused and not b.stop_after_cycle and not b.pos.open)
check("로그에 사이클 종료 알림", any("사이클 종료" in l["message"] for l in b.logs))

b = bot()
b.set_stop_after_cycle(True)
b.set_stop_after_cycle(False)
b._book_exit(b.pos.units, 55.0, "익절")
check("예약 취소하면 평소처럼 (멈추지 않음)", not b.buy_paused and not b.stop_after_cycle)

b = bot()
b.set_stop_after_cycle(True)
b._book_partial_sell(6.0, 55.0, "남은 물량 전부")
check("부분 매도로 0주가 돼도 사이클 끝 → 매수 멈춤", b.buy_paused and not b.pos.open)

b = bot(units=0)
r = b.set_stop_after_cycle(True)
check("포지션 없을 때 → 바로 매수 멈춤", b.buy_paused and not b.stop_after_cycle and r["immediate"], r)

print("\n── 장부 자동 백업 ──")
root = os.path.join(_SANDBOX, "backups")
f1, f2 = os.path.join(_SANDBOX, "bots_namuh.json"), os.path.join(_SANDBOX, "trades_namuh.json")
open(f1, "w").write('{"bots": [1]}')
open(f2, "w").write('{"trades": [2]}')
d = ledger_backup.backup_now([f1, f2], root, today=date(2026, 12, 12))
check("오늘 폴더에 두 파일 복사", d and sorted(os.listdir(d)) == ["bots_namuh.json", "trades_namuh.json"])
check("복사본은 0600", oct(os.stat(os.path.join(d, "bots_namuh.json")).st_mode & 0o777) == "0o600")
check("내용이 같다", open(os.path.join(d, "bots_namuh.json")).read() == '{"bots": [1]}')
open(f1, "w").write('{"bots": [9]}')
check("같은 날 두 번째는 건너뜀 (그날 첫 모습 유지)",
      ledger_backup.backup_now([f1, f2], root, today=date(2026, 12, 12)) is None
      and open(os.path.join(d, "bots_namuh.json")).read() == '{"bots": [1]}')
ledger_backup.backup_now([f1, f2], root, today=date(2026, 11, 1))
ledger_backup.backup_now([f1, f2], root, today=date(2026, 11, 12))
os.makedirs(os.path.join(root, "keep-me"))
gone = ledger_backup.prune(root, keep_days=30, today=date(2026, 12, 12))
check("30일 지난 날짜 폴더만 정리", gone == ["2026-11-01"], gone)
check("30일째 · 다른 이름 폴더는 남김",
      sorted(os.listdir(root)) == ["2026-11-12", "2026-12-12", "keep-me"], sorted(os.listdir(root)))
st = ledger_backup.status(root)
check("상태 요약", st["count"] == 2 and st["latest"] == "2026-12-12", st)

print("\n── 봇 생성 — 나무증권 시세 필수 ──")
import server  # noqa: E402
from fastapi import HTTPException  # noqa: E402


class NoQuote:
    configured = True

    def quote(self, sym):
        from services.namuh import NamuhError
        raise NamuhError("나무증권 시세 조회 거부 (IGW40404): 없는 종목")


server.namuh_keystore.account = NoQuote()
server.namuh.get_price = lambda c: 50.0     # 공개 시세는 된다고 해도
try:
    server.deploy_bot(server.DeployRequest(coin="TQQQ", capitalKrw=1000, mode="LIVE",
                                           params={"strategyType": "raoer_infinite"}))
    check("나무증권 시세 실패면 봇을 만들지 않는다", False, "만들어짐")
except HTTPException as e:
    check("나무증권 시세 실패면 봇을 만들지 않는다", e.status_code == 503 and "나무증권에서 TQQQ" in e.detail, e.detail)

print(f"\n통과 {len(PASS)} · 실패 {len(FAIL)}")
sys.exit(1 if FAIL else 0)
