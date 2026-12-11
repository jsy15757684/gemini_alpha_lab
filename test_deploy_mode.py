"""봇 생성 — 실주문(LIVE)은 요청에 명시됐을 때만. mode 가 빠지거나 PAPER 면 거부."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import server
from fastapi import HTTPException

ok = fail = 0


def expect_400(name, must, **kw):
    global ok, fail
    try:
        server.deploy_bot(server.DeployRequest(coin="TQQQ", capitalKrw=1000,
                                                 params={"strategyType": "raoer_infinite"}, **kw))
        fail += 1; print("FAIL", name, "— 거부되지 않음")
    except HTTPException as e:
        # 앞 단계(전략 · 종목 · 자본)가 아니라 mode 검사에서 막혀야 한다
        good = e.status_code == 400 and must in str(e.detail)
        ok += good; fail += not good
        print("ok  " if good else "FAIL", name, "·", e.detail)


expect_400("mode 없음 → 거부", "LIVE 를 명시")
expect_400("mode 빈칸 → 거부", "LIVE 를 명시", mode="  ")
expect_400("PAPER → 거부", "PAPER", mode="PAPER")
expect_400("엉뚱한 값 → 거부", "LIVE 를 명시", mode="REAL")
print(f"통과 {ok} · 실패 {fail}")
sys.exit(1 if fail else 0)
