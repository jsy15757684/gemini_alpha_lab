"""무한매수(반반 LOC) 과거 시뮬레이션 — 설정을 바꾸기 전에 '지금 설정' 과 '바꿀 설정' 을 같은 과거로 비교한다.

실제 봇(services.trader)의 반반 LOC 규칙을 일봉으로 흉내 낸다.
  · 익절: 장 시작 때 평단 × (1+목표%) 지정가 매도를 건다 — 그날 고가가 닿으면 체결 (시가가 위면 시가)
          익절한 날은 새 첫 매수를 내지 않는다
  · 매수: 시가 기준으로 LOC 다리(1회차 시가×1.05 / 전반전 평단 · 평단+5% / 후반전 평단)를 계산하고
          종가가 상한 이하인 다리만 종가에 체결. 하나라도 붙으면 회차 +1
  · 이월: 산 날 1주 단위로 사고 남은 잔돈만, 1주 값까지 넘긴다. 못 산 날의 회차 몫은 넘기지 않는다
  · 매수금: V1 = 운용자본 ÷ 분할 · V4 = (현금 − 이월) ÷ 남은 회차, 매크로 기어 배수 · 1회 상한 · V4 최소 몫 보존
  · 매크로 기어: 그 전날 QQQ 200일선 · VIX 로 국면 판정 (목표 · 배수)
  · 40회 소진: 종가에 쿼터 매도, 회차를 분할×쿼터% 만큼 되돌림
  · 복리(V1): 익절로 사이클이 끝나면 운용자본 = 그때 현금

시작일을 바꿔 가며 같은 기간(기본 1년)씩 여러 번 돌려 평균 · 최악을 낸다. 슬리피지 · 세금은 없다 —
과거 성적은 앞으로를 보장하지 않는다.
"""

import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests

from services.macro_regime import evaluate_regime
from services.strategy import StrategyParams

logger = logging.getLogger(__name__)

_CACHE: Dict[str, Any] = {}
_CACHE_LOCK = threading.Lock()
_TTL = 6 * 3600.0
WINDOW_DAYS = 252          # 한 번 돌리는 기간 (거래일 1년)
STEP_DAYS = 10             # 시작일 간격


class SimError(Exception):
    pass


def _fetch_daily(symbol: str, rng: str = "10y") -> List[Dict[str, Any]]:
    """야후 일봉 [{date, open, high, low, close}] — 6시간 캐시."""
    key = f"{symbol}:{rng}"
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and time.time() - hit[0] < _TTL:
            return hit[1]
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range={rng}&interval=1d"
    res = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
    if res.status_code != 200:
        raise SimError(f"{symbol} 과거 시세를 받지 못했습니다 (HTTP {res.status_code})")
    r = res.json()["chart"]["result"][0]
    q = r["indicators"]["quote"][0]
    rows = []
    for i, ts in enumerate(r.get("timestamp") or []):
        o, h, l, c = (q.get(k, [None])[i] for k in ("open", "high", "low", "close"))
        if None in (o, h, l, c) or c <= 0:
            continue
        d = datetime.fromtimestamp(ts, timezone.utc).date().isoformat()
        rows.append({"date": d, "open": float(o), "high": float(h), "low": float(l), "close": float(c)})
    with _CACHE_LOCK:
        _CACHE[key] = (time.time(), rows)
    return rows


def regimes(qqq: List[Dict[str, Any]], vix: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """날짜 → 그날 마감 기준 국면 (다음 날 판단에 쓴다)."""
    vmap = {r["date"]: r["close"] for r in vix}
    out, closes, last_v = {}, [], None
    for r in qqq:
        closes.append(r["close"])
        last_v = vmap.get(r["date"], last_v)
        if len(closes) >= 200 and last_v is not None:
            out[r["date"]] = evaluate_regime(r["close"], sum(closes[-200:]) / 200.0, last_v)
    return out


def simulate(bars: List[Dict[str, Any]], params: Dict[str, Any], capital: float,
             regime_by_date: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """한 구간을 돌린다. 반환 {returnPct, maxDrawdownPct, cycles, quarters, endTurn}."""
    p = StrategyParams.from_dict(params)
    fee = p.feePct / 100.0
    cash, seed = float(capital), float(capital)
    units, avg, turn, carry = 0, 0.0, 0, 0.0
    cycles = quarters = 0
    peak, mdd = capital, 0.0
    prev_date = None
    for b in bars:
        reg = regime_by_date.get(prev_date) if (p.useMacroGear and regime_by_date and prev_date) else None
        prev_date = b["date"]
        tp = float(reg["recommendedTargetProfitPct"]) if reg else p.targetProfitPct
        mult = float(reg["sizingMultiplier"]) if reg else 1.0
        done = False
        # 1) 걸어 둔 익절 매도
        if units > 0:
            limit = round(avg * (1 + tp / 100.0), 2)
            if b["high"] >= limit:
                px = max(limit, b["open"])
                cash += units * px * (1 - fee)
                units, avg, turn, carry = 0, 0.0, 0, 0.0
                cycles += 1
                if p.compoundProfit and p.raoerVersion == "v1" and cash > 0:
                    seed = cash
                done = True
        # 2) 40회 소진 — 쿼터 매도
        if not done and units > 0 and turn >= p.splitCount:
            cut = p.quarterCutPct / 100.0
            n = min(units, max(1, int(round(units * cut))))
            cash += n * b["close"] * (1 - fee)
            units -= n
            turn = max(1, turn - max(1, int(p.splitCount * cut)))
            quarters += 1
            if units <= 0:
                units, avg, turn = 0, 0.0, 0
            done = True
        # 3) 매수 LOC
        if not done:
            if p.raoerVersion == "v4":
                chunk = max(0.0, cash - carry) / max(1, p.splitCount - turn)
            else:
                chunk = seed / p.splitCount
            chunk *= mult
            chunk = min(chunk, p.raoer_chunk_cap(seed))
            if p.raoerVersion == "v4":
                chunk, _ = StrategyParams.raoer_reserve(chunk, max(0.0, cash - carry),
                                                        max(1, p.splitCount - turn), 10.0)
            budget = min(cash, min(cash, chunk) + carry)
            ref = b["open"]
            cps = ref * (1 + fee)
            legs = []
            if units <= 0:
                q = int(budget // cps)
                if q >= 1:
                    legs = [(q, round(ref * 1.05, 2))]
            elif turn <= p.splitCount // 2:
                a = int((budget / 2) // cps)
                if a == 0 and budget >= cps:
                    legs = [(1, round(avg, 2))]
                elif a > 0:
                    legs = [(a, round(avg, 2)), (a, round(avg * 1.05, 2))]
            else:
                q = int(budget // cps)
                if q >= 1:
                    legs = [(q, round(avg, 2))]
            got = sum(q for q, lim in legs if b["close"] <= lim)
            spent = got * b["close"] * (1 + fee)
            if got >= 1 and spent <= cash + 1e-9:
                avg = (units * avg + got * b["close"]) / (units + got)
                units += got
                turn += 1
                carry = max(0.0, min(min(cash, chunk) + carry - spent, b["close"]))
                cash -= spent
            elif not legs:
                carry = min(cash, min(cash, chunk) + carry)      # 1주 값에 못 미치면 모일 때까지 넘긴다
        eq = cash + units * b["close"]
        peak = max(peak, eq)
        mdd = max(mdd, (peak - eq) / peak * 100.0 if peak > 0 else 0.0)
    eq = cash + units * (bars[-1]["close"] if bars else 0.0)
    return {"returnPct": round((eq - capital) / capital * 100.0, 2), "maxDrawdownPct": round(mdd, 2),
            "cycles": cycles, "quarters": quarters, "endTurn": turn}


def _summary(runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    rets = sorted(r["returnPct"] for r in runs)
    n = len(rets)
    return {
        "runs": n,
        "avgReturnPct": round(sum(rets) / n, 2),
        "medianReturnPct": round(rets[n // 2], 2),
        "worstReturnPct": rets[0],
        "bestReturnPct": rets[-1],
        "winRatePct": round(sum(1 for x in rets if x > 0) / n * 100.0, 1),
        "avgMaxDrawdownPct": round(sum(r["maxDrawdownPct"] for r in runs) / n, 2),
        "worstMaxDrawdownPct": max(r["maxDrawdownPct"] for r in runs),
        "avgCycles": round(sum(r["cycles"] for r in runs) / n, 2),
        "quarterRunsPct": round(sum(1 for r in runs if r["quarters"]) / n * 100.0, 1),
    }


def compare(coin: str, configs: Dict[str, Dict[str, Any]], capital: float,
            years: int = 5, bars: Optional[List[Dict[str, Any]]] = None,
            regime_by_date: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """설정 여러 개를 같은 과거 구간들(시작일을 STEP_DAYS 씩 옮긴 1년짜리)로 돌려 요약한다."""
    if bars is None:
        bars = _fetch_daily(coin.upper())
    if regime_by_date is None and any(StrategyParams.from_dict(c).useMacroGear for c in configs.values()):
        regime_by_date = regimes(_fetch_daily("QQQ"), _fetch_daily("^VIX"))
    years = max(1, min(10, int(years)))
    span = years * 252
    hist = bars[-(span + WINDOW_DAYS):] if len(bars) > span + WINDOW_DAYS else bars
    if len(hist) < WINDOW_DAYS + STEP_DAYS:
        raise SimError(f"{coin} 과거 시세가 부족합니다 ({len(hist)}거래일)")
    starts = list(range(0, len(hist) - WINDOW_DAYS + 1, STEP_DAYS))
    out = {"coin": coin.upper(), "capital": capital, "windowDays": WINDOW_DAYS, "stepDays": STEP_DAYS,
           "from": hist[0]["date"], "to": hist[-1]["date"], "results": {}}
    for name, cfg in configs.items():
        runs = [simulate(hist[s:s + WINDOW_DAYS], cfg, capital, regime_by_date) for s in starts]
        out["results"][name] = _summary(runs)
    return out
