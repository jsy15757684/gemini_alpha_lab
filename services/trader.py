"""빗썸 원화 자동매매 봇.

백테스트와 같은 strategy.decide() 를 호출한다. 판단 로직이 한 곳에만 있으므로
백테스트 결과가 실제 봇 행동을 예측한다.

지켜야 할 규칙 3가지
  1) 시세를 못 받으면 추정치를 만들지 않고 그 틱의 판단을 보류한다.
  2) LIVE 모드에서 실주문이 거부되면 내부 포지션도 바꾸지 않는다.
     (내부 장부와 거래소 실제 보유량이 어긋나는 것이 가장 위험하다)
  3) 모든 판단에는 근거가 로그로 남는다.
"""

import functools
import math
import os
import time
import uuid
import logging
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from services import jsonfile, botstore, tradelog
from services import namuh, macro_regime, muma_sheet, outlook
from services.namuh import NamuhAccount, NAMUH_STOCKS
from services.strategy import Decision, Position, StrategyParams, compute_indicators, decide
from services.envconf import env_float, env_int

logger = logging.getLogger(__name__)


def _trend_of(bars: List[Dict[str, Any]], i: int, p: Any) -> str:
    """상승/하락/중립 판정 (종가와 장기 이동평균선)."""
    if i < 1:
        return "flat"
    ma = bars[i].get("smaSlow")
    ma_prev = bars[i - 1].get("smaSlow")
    if ma is None or ma_prev is None:
        return "flat"
    close = bars[i]["close"]
    if close > ma and ma > ma_prev:
        return "up"
    if close < ma and ma < ma_prev:
        return "down"
    return "flat"

MAX_ACTIVE_BOTS = env_int("APP_MAX_ACTIVE_BOTS", 10)

# 가격 확인 주기와 캔들 갱신 주기는 분리해야 한다.
#
#   · 지표(RSI/MA)는 캔들이 닫혀야 바뀌므로 자주 받을 필요가 없다.
#   · 그러나 손절·익절·트레일링은 '현재가' 로 판단한다. 캔들 간격이 길다고
#     가격 확인까지 느리게 하면 24h 봇은 손절을 5분에 한 번만 검사하게 되어
#     급락 시 손실이 크게 밀린다. (실제로 그렇게 만들어 놨었다)
#
# 따라서 가격은 캔들 간격과 무관하게 항상 같은 주기로 확인한다.
PRICE_POLL_SEC = env_float("APP_PRICE_POLL_SEC", 10.0)
# 정지 · 삭제가 진행 중인 주문을 기다리는 최대 시간. 결과 모름 확인(60초) + 체결 확인 · 취소를 덮는다.
ORDER_LOCK_WAIT_SEC = env_float("APP_ORDER_LOCK_WAIT_SEC", 150.0)


def _order_locked(buy: bool):
    """주문을 내고 장부에 적는 한 덩어리를 봇별 잠금으로 묶는다.

    잠금이 없을 때: 첫 매수의 체결 확인(7~13초) 중 사용자가 삭제하면 봇이 지워진 뒤에
    체결이 지워진 객체에 적혀 주식이 어느 장부에도 없게 됐다. 매수 중 정지(청산)하면
    청산이 장부를 비운 뒤 매수가 그 위에 체결을 더했다. 정지 · 삭제는 이 잠금을 잡고
    진행 중인 주문이 끝나기를 기다린다. 정지된 뒤에는 새 매수를 시작하지 않는다.
    """
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(self, *a, **k):
            with self._order_lock:
                if buy and self._stop_requested:
                    return None
                return fn(self, *a, **k)
        return wrapper
    return deco

CANDLE_REFRESH_SECONDS = {
    "1m": 30, "3m": 60, "5m": 90, "10m": 150,
    "30m": 300, "1h": 600, "6h": 1800, "12h": 3600, "24h": 3600,
}


class TooManyBots(Exception):
    pass


# LOC 접수 전 잔고 조회가 실패했을 때 다시 시도하기까지 기다리는 시간(초).
# 매 틱(10초) 두드리면 호출 한도를 더 빨리 태운다.
LOC_RETRY_SEC = env_float("APP_LOC_RETRY_SEC", 60.0)
# 마감 뒤 LOC 정산에서 주문 체결내역을 못 읽으면 이만큼 다시 조회한 뒤에야 추정으로 적는다
SETTLE_RETRY_SEC = env_float("APP_SETTLE_RETRY_SEC", 1800.0)
# 무매법 엑셀 방식: 걸어 둔 평단×(1+목표%) 지정가 매도의 체결을 몇 초마다 주문번호로 확인하나.
# 시세가 지정가 근처면 SELL_CHECK_NEAR_SEC, 멀면 SELL_CHECK_FAR_SEC (조회 건수를 아낀다).
SELL_CHECK_NEAR_SEC = env_float("APP_SELL_CHECK_NEAR_SEC", 60.0)
SELL_CHECK_FAR_SEC = env_float("APP_SELL_CHECK_FAR_SEC", 900.0)
# 앱에서 직접 매매하느라 취소된 봇 주문을 다시 낸다 (나무증권 24174: 반대 주문이 걸려 있으면 새 주문 거부).
# CANCEL_WATCH_SEC 마다 오늘 LOC 가 살아 있는지 한 번에 조회하고, 취소를 보면 CANCEL_GRACE_SEC
# (직접 매매를 마칠 시간) 뒤에 같은 주문을 다시 낸다. 한 주문은 세션당 CANCEL_REPLACE_MAX 번까지만.
CANCEL_WATCH_SEC = env_float("APP_CANCEL_WATCH_SEC", 300.0)
CANCEL_GRACE_SEC = env_float("APP_CANCEL_GRACE_SEC", 600.0)
CANCEL_REPLACE_MAX = int(env_float("APP_CANCEL_REPLACE_MAX", 2))


class LiquidationFailed(Exception):
    """청산하지 못한 봇은 지우지 않는다.

    지우면 계좌에 주인 없는 물량이 남는다 — 익절·손절 감시도 없고, 거래소
    대조에도 안 잡힌다. 실제로 미국장이 닫힌 시각에 삭제했더니 매도가
    거부됐는데 봇만 사라져 TQQQ 1주가 고아가 됐다.
    """
    pass


# 못 산 날의 회차 몫은 넘기지 않는 규칙 (2026-12-19~). 산 날 1주 단위로 사고 남은 잔돈만 최대 1주 값까지
# 넘긴다 (2026-12-22~ — 안 그러면 1회분 $100 으로 $54 짜리 1주만 사고 나머지를 영영 안 쓴다). 이 표시가 없는 옛 스냅샷의
# 반반 LOC 봇은 복원 때 쌓인 이월을 한 번 정리한다. 1주 값에 못 미치는 소액 예산의 이월은 그대로 둔다.
CARRY_RULE = "no_unfilled_carry"


class TradingBot:
    def __init__(self, bot_id: str, coin: str, interval: str, mode: str,
                 capital_krw: float, params: StrategyParams,
                 namuh_account: Optional[namuh.NamuhAccount] = None,
                 broker: str = "namuh"):
        # 이 시스템은 나무증권(미국 주식) 전용이다. broker 인자는 옛 호출부 호환용으로만 받는다.
        self.bot_id = bot_id
        self.coin = coin.upper().strip()
        self.interval = interval
        self.mode = mode                     # "PAPER" | "LIVE"
        self.broker = "namuh"
        self.market = "US_STOCK"
        self.currency = "USD"
        self.curr_symbol = "$"
        self.coin_name = NAMUH_STOCKS.get(self.coin, {}).get("name", self.coin)

        self.initial_krw = float(capital_krw)
        # 복리(compoundProfit)로 바뀐 운용자본. None 이면 처음 넣은 돈(initial_krw) — 수익률 기준은 그대로 둔다.
        self.seed_krw: Optional[float] = None
        self.params = params
        self.namuh_account = namuh_account

        self.cash = float(capital_krw)
        self.pos = Position()
        self.realized_pnl = 0.0
        self.total_trades = 0
        self.winning_trades = 0
        self.trade_history: List[Dict[str, Any]] = []

        self.last_price = 0.0
        self.last_price_at = 0.0
        self.last_rsi: Optional[float] = None
        self.last_decision = "가동 대기"
        self.last_macro_regime: Optional[Dict[str, Any]] = None
        self.price_failures = 0

        self.is_running = False
        self.created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.logs: List[Dict[str, Any]] = []
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._last_bar_time: Optional[int] = None
        # 나무증권 일봉 봇이 마지막으로 산(또는 익절한) 미국 거래일 (뉴욕 날짜). 하루 한 번을 보장한다.
        self.buy_session: Optional[str] = None
        # 복원 직후 첫 봉을 '이미 소비한 것' 으로 볼지 (아래 restore 참고)
        self._adopt_bar_on_start = False
        # 미국 주식 정수 1주 매수 후 남은 잔돈 이월금 (USD)
        self.budget_carryover = 0.0
        # 원전 LOC: 접수했지만 아직 정산 안 한 주문들. 취소 API 가 없어서
        # 한번 낸 주문은 거둬들일 수 없다. 봇이 꺼져도 주문은 거래소에
        # 살아 있으므로 반드시 디스크에 남기고 다음 세션에 정산해야 한다.
        self.pending_orders: List[Dict[str, Any]] = []
        # 그날 이미 주문을 냈는지 (미국 동부 날짜). 하루 한 번을 보장한다.
        self.loc_session: Optional[str] = None
        # 잔고 조회 실패 뒤 이 시각 전에는 LOC 접수를 다시 시도하지 않는다.
        self._loc_retry_after = 0.0
        # 결과를 모르는 주문(namuh.OrderUnknown) — 있으면 새 주문을 내지 않는다.
        # 계좌 수량 = 장부이고 그 주문이 살아 있을 수 없게 된 뒤(정규장 마감)에 풀린다.
        self.order_hold: Optional[Dict[str, Any]] = None
        self._order_lock = threading.RLock()
        self._stop_requested = False          # 정지 뒤에는 잠금을 기다리던 매수도 시작하지 않는다
        # 보내는 중인 나무증권 주문. 주문 직전에 저장하고 끝나면 지운다 — 재시작 때 남아 있으면
        # 그 주문의 결과를 모르는 것이라 order_hold 로 이어 받는다.
        self._inflight: Optional[Dict[str, Any]] = None
        # 이번 판단에서 체결된 나무증권 주문들 [(수량, 실제 체결가 또는 None)] — 장부 가격을 정한다
        self._fills: List[Tuple[float, Optional[float]]] = []
        self._hold_checked_at = 0.0
        self._hold_warned_at = 0.0
        # 무매법 엑셀 방식: 오늘 걸어 둔 평단×(1+목표%) 지정가 매도
        # {orderId, units, limit, session, booked} — 체결은 주문번호로 확인해 장부에 적는다.
        self.sell_order: Optional[Dict[str, Any]] = None
        self.sell_session: Optional[str] = None        # 그 매도를 건 미국 세션 (하루 한 번)
        self._sell_check_at = 0.0
        self._sell_retry_after = 0.0
        self._sell_replaced: Dict[str, int] = {}       # {세션: 취소된 지정가 매도를 다시 건 횟수}
        self._cancel_check_at = 0.0                    # 다음 LOC 취소 확인 시각
        # 매수만 멈춤 — 새 회차(첫 매수 포함)를 내지 않는다. 익절 매도 · 쿼터 대응은 계속한다.
        self.buy_paused = False
        # 이번 사이클 끝나면 멈춤 — 전량 매도로 사이클이 끝나는 순간 매수 멈춤으로 바뀐다
        self.stop_after_cycle = False
        # 계좌 수량이 봇 장부보다 적다 (봇이 산 주식을 앱에서 판 듯) — {account, ledger, at}
        self.ledger_gap: Optional[Dict[str, Any]] = None
        self.quarter_session: Optional[str] = None     # 쿼터손절 · 소진 스플릿을 한 미국 세션 (하루 한 번)
        self._settle_wait: Dict[str, float] = {}       # {세션: 체결내역을 처음 못 읽은 시각}
        self._settle_wait_logged = False
        # 소진 스플릿: 오늘 판 돈 {session, amount, placed} — 그날 종가 LOC 재매수 예산
        self.split_budget: Optional[Dict[str, Any]] = None
        self._quarter_checked: Optional[str] = None    # 쿼터손절 판단을 마친 세션 — 그 전에는 매수 LOC 를 내지 않는다

    def _fetch_price(self) -> float:
        acc = self.namuh_account or namuh.NamuhAccount()
        return acc.get_price(self.coin)

    def _fetch_candles(self, limit: int = 200) -> List[Dict[str, Any]]:
        acc = self.namuh_account or namuh.NamuhAccount()
        return acc.get_candles(self.coin, self.interval, limit=limit)

    def _record_trade(self, action: str, price: float, units: float, amount_krw: float,
                      pnl: float = 0.0, return_pct: float = 0.0, reason: str = ""):
        """체결된 매매 기록을 보관한다."""
        with self._lock:
            trade_item = {
                "id": f"t-{int(time.time()*1000)}-{uuid.uuid4().hex[:4]}",
                "botId": self.bot_id,
                "coin": self.coin,
                "coinName": self.coin_name,
                "broker": self.broker,
                "currency": self.currency,
                "mode": self.mode,
                "action": action,
                "turn": self.pos.turn,
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "price": round(price, 2 if self.currency == "USD" else 0),
                "units": round(units, 4 if self.currency == "USD" else 8),
                "amountKrw": round(amount_krw, 2 if self.currency == "USD" else 0),
                "pnlKrw": round(pnl, 2 if self.currency == "USD" else 0),
                "returnPct": round(return_pct, 2),
                "reason": reason,
            }
            self.trade_history.insert(0, trade_item)
            del self.trade_history[500:]
        # 봇과 분리된 장부에도 남긴다. 봇을 지워도 체결 기록과 실현 손익은
        # 남아야 한다 — 화면이 '누적 정산' 이라고 부르는 근거가 이것이다.
        # 락 밖에서 호출한다(디스크 쓰기를 봇 락 안에서 하지 않는다).
        try:
            tradelog.append(trade_item)
        except Exception as e:
            logger.error(f"[{self.bot_id}] 체결 일지 기록 실패: {e}")

    def _persist(self):
        """상태가 바뀌면 전체 스냅샷을 다시 쓴다. 봇 수가 적어 비용이 미미하다."""
        try:
            bot_manager.persist()
        except Exception as e:
            logger.error(f"[{self.bot_id}] 상태 저장 실패: {e}")

    # ── 로그 ──
    def log(self, level: str, message: str):
        with self._lock:
            self.logs.insert(0, {"time": datetime.now().strftime("%H:%M:%S"),
                                 "level": level, "message": message})
            del self.logs[200:]
        logger.info(f"[{self.bot_id}] {level}: {message}")

    # ── 수명주기 ──
    def start(self):
        self.is_running = True
        self._stop_requested = False
        # 루프 첫 틱 전에 상태를 조회하면 현재가가 0 으로 보였다. 시작 시점에 채운다.
        try:
            self.last_price = self._fetch_price()
            self.last_price_at = time.time()
        except Exception as e:
            self.log("WARNING", f"시작 시점 시세 조회 실패: {e}")
        mode_label = "실전(LIVE)" if self.mode == "LIVE" else "모의투자(PAPER)"
        broker_label = "나무증권(미국주식)"
        curr_lbl = "$" if self.currency == "USD" else "원"
        self.log("INFO", f"{mode_label} [{broker_label}] 봇 시작 · {self.coin_name}({self.coin}) · {self.interval} 캔들 · "
                         f"운용자본 {self.initial_krw:,.2f}{curr_lbl}")
        
        if self.params.strategyType == "raoer_infinite":
            v_title = "라오어 V4.0" if self.params.raoerVersion == "v4" else "라오어 V1.0"
            formula_desc = "잔금비례: 잔여현금 ÷ 잔여회차" if self.params.raoerVersion == "v4" else f"고정 1회 {self._seed() / self.params.splitCount:,.2f}{curr_lbl}"
            if self._excel():
                self.log("INFO", f"🔄 [무매법 엑셀 방식] {self.params.splitCount}분할 · 1회분할금 "
                                 f"${self._seed() / self.params.splitCount:,.2f} 고정 · 1.15 LOC + 평단 LOC · "
                                 f"평단 +{self.params.targetProfitPct}% 전량 매도 · 40회/현금 소진 때 "
                                 + ("매일 1회분 스플릿(장중 매도 → 종가 재매수)" if self.params.exhaustMode == "split"
                                    else f"쿼터손절 {self.params.quarterCutPct:.0f}%") + " (기어 없음)")
            else:
                self.log("INFO", f"🔄 [{v_title} 무한매수법] {self.params.splitCount}분할 매수 ({formula_desc}) · "
                                 f"목표 익절 +{self.params.targetProfitPct}% · 리버스 쿼터방어 {self.params.quarterCutPct:.0f}%")
        else:
            from services.strategy import ENTRY_RULES
            labels = [ENTRY_RULES[r]["label"] for r in self.params.entryRules if r in ENTRY_RULES]
            joiner = " AND " if self.params.entryMode == "all" else " 또는 "
            self.log("INFO", f"진입: {joiner.join(labels) or '없음'}"
                             + (f" (RSI 기준선 {self.params.rsiBuy:.0f})" if "rsiCrossUp" in self.params.entryRules else ""))
            self.log("INFO", f"청산: 익절 +{self.params.takeProfitPct}% · 손절 -{self.params.stopLossPct}%"
                             + f" · RSI {self.params.rsiSell:.0f} 과매수"
                             + (f" · 트레일링 {self.params.trailingStopPct}%" if self.params.trailingStopPct > 0 else "")
                             + (f" · {self.params.slowMa}봉 추세필터" if self.params.useTrendFilter else ""))
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        self._persist()

    def can_liquidate(self) -> Tuple[bool, str]:
        """지금 청산 주문을 낼 수 있는 상태인지. (가능여부, 이유)"""
        if not self.pos.open or self.mode != "LIVE":
            return True, ""
        if not (self.namuh_account and self.namuh_account.configured):
            return False, "나무증권 API 키가 등록되지 않았습니다."
        ses = namuh.market_session()
        if not ses.get("open"):
            return False, (f"미국 정규장이 닫혀 있어 매도할 수 없습니다 — {ses.get('reason')}")
        return True, ""

    def stop(self, liquidate: bool = True) -> bool:
        """정지. 청산까지 깔끔히 끝났으면 True.

        False 면 계좌에 물량이나 미체결 주문이 남아 있다는 뜻이다.
        호출부(삭제)는 이 값을 보고 지울지 말지 정해야 한다.
        """
        if not self._order_lock.acquire(timeout=ORDER_LOCK_WAIT_SEC):
            raise LiquidationFailed(f"{self.coin} 봇이 주문을 처리하는 중이라 정지하지 않았습니다 — "
                                    f"잠시 뒤 다시 시도하세요.")
        try:
            return self._stop_locked(liquidate)
        finally:
            self._order_lock.release()

    def _stop_locked(self, liquidate: bool) -> bool:
        self.is_running = False
        self._stop_requested = True
        if liquidate and self.pos.open:
            try:
                price = self._fetch_price()
                self._exit(price, "사용자 정지 명령 (시장가 청산)")
            except Exception as e:
                self.log("ERROR", f"청산 실패 — 포지션이 남아 있습니다: {e}")
        # 걸어 둔 지정가 매도도 거둬들인다 — 정지된 봇 몰래 팔리면 장부와 계좌가 어긋난다.
        if self.mode == "LIVE" and self.sell_order:
            try:
                self._withdraw_sell_order("봇 정지")
            except Exception as e:
                self.log("ERROR", f"지정가 매도 취소 실패 — 거래소에 주문이 남아 있습니다: {e}")
        # 봇을 세워도 거래소의 LOC 는 살아 있다. 정지했는데 마감에 주식이
        # 생기는 일이 없도록 미체결 주문을 거둬들인다.
        if self.mode == "LIVE" and self.pending_orders:
            try:
                self._cancel_pending_loc("봇 정지")
            except Exception as e:
                self.log("ERROR", f"미체결 LOC 취소 실패 — 거래소에 주문이 남아 있습니다: {e}")
        if self.pending_orders:
            self.log("WARNING",
                     f"취소되지 않은 LOC {len(self.pending_orders)}건이 남아 있습니다. "
                     f"마감에 체결될 수 있으니 나무증권 앱에서 확인하세요.")
        self.log("WARNING", "봇이 정지되었습니다.")
        self._persist()
        # 팔려고 했는데 아직 들고 있거나, 거둬들이지 못한 주문이 남았는가.
        return not (liquidate and self.pos.open) and not self.pending_orders and not self.sell_order

    # ── 메인 루프 ──
    def _loop(self):
        poll = PRICE_POLL_SEC
        candle_ttl = CANDLE_REFRESH_SECONDS.get(self.interval, 600)
        bars: List[Dict[str, Any]] = []
        bars_at = 0.0

        while self.is_running:
            try:
                now = time.time()

                if not bars or (now - bars_at) >= candle_ttl:
                    try:
                        candles = self._fetch_candles(limit=200)
                        bars = compute_indicators(candles, self.params)
                        bars_at = now
                    except Exception as e:
                        if not bars:
                            self.log("WARNING", f"캔들을 받지 못해 판단을 보류합니다: {e}")
                            time.sleep(poll)
                            continue
                        self.log("WARNING", f"캔들 갱신 실패, 직전 값 사용: {e}")

                try:
                    price = self._fetch_price()
                except Exception as e:
                    self.price_failures += 1
                    if self.price_failures in (1, 5, 20) or self.price_failures % 60 == 0:
                        self.log("WARNING", f"시세 수신 실패 {self.price_failures}회 — "
                                            f"추정치로 매매하지 않고 보류합니다: {e}")
                    time.sleep(poll)
                    continue

                if self.price_failures:
                    self.log("INFO", f"시세 수신 재개 ({self.price_failures}회 실패 후)")
                    self.price_failures = 0

                self.last_price = price
                self.last_price_at = time.time()
                if self.pos.open and price > self.pos.peakPrice:
                    self.pos.peakPrice = price

                i = len(bars) - 1
                self.last_rsi = bars[i].get("rsi")

                # ── 미국 주식 운영 시간 및 휴장일 스케줄러 점검 ──
                if self.broker == "namuh":
                    # LOC 정산은 장이 닫힌 뒤에 해야 한다. 휴장 게이트보다
                    # 먼저 돌지 않으면 영영 정산되지 않는다.
                    # 걸어 둔 지정가 매도 — 체결 확인 · 마감 뒤 정리 · 장 시작 때 걸기.
                    # LOC 정산보다 먼저 (마감 동시호가에 둘 다 붙었으면 매도를 먼저 적는다).
                    if self._resting_sell():
                        try:
                            self._excel_sell_tick()
                        except Exception as e:
                            logger.warning(f"[{self.bot_id}] 지정가 매도 처리 실패: {e}")
                    if self.mode == "LIVE" and self.pending_orders:
                        try:
                            self._settle_pending_loc()
                        except Exception as e:
                            logger.warning(f"[{self.bot_id}] LOC 정산 실패: {e}")
                    if self.mode == "LIVE" and self.pending_orders:
                        try:
                            self._watch_cancels()
                        except Exception as e:
                            logger.warning(f"[{self.bot_id}] 취소 주문 확인 실패: {e}")
                    # 결과를 모르는 주문이 있으면 아무 주문도 내지 않는다 (두 번 사지 않게)
                    if self.mode == "LIVE" and self.order_hold and self._order_hold_active():
                        time.sleep(poll)
                        continue
                    try:
                        from services.market_schedule import get_us_market_status
                        m_stat = get_us_market_status()
                        if not m_stat["isOpen"]:
                            status_desc = f"미국 증시 휴장 ({m_stat['statusText']} · 다음 개장: {m_stat.get('nextOpenKst', '-')})"
                            # 실전(LIVE) 모드에서는 장외 시간 주문 에러를 방지하기 위해 대기
                            if self.mode == "LIVE":
                                self.last_decision = status_desc
                                time.sleep(poll)
                                continue
                    except Exception as e:
                        logger.warning(f"[{self.bot_id}] 증시 스케줄 확인 실패: {e}")

                # 재시작 직후 중복 매수 방지 (lastBarTime 이 없던 옛 봇용).
                if self._adopt_bar_on_start:
                    self._adopt_bar_on_start = False
                    bt = bars[-1].get("time") if bars else None
                    if bt:
                        self._last_bar_time = bt
                        self.log("INFO", "재시작 시점의 봉을 이미 소비한 것으로 잡았습니다 "
                                         "(중복 매수 방지). 다음 봉부터 회차가 진행됩니다.")

                # ── 전략 판단 실행 ──
                if self.params.strategyType == "raoer_infinite":
                    cur_bar_time = bars[-1].get("time") if bars else None

                    # 매크로 국면 감지 적응형 변속 기어 점검 (나스닥 200일선 & VIX)
                    if (self.currency == "USD" or self.broker == "namuh") and self.params.useMacroGear and not self._excel():
                        try:
                            self.last_macro_regime = macro_regime.get_macro_regime()
                        except Exception as e:
                            logger.warning(f"[{self.bot_id}] 매크로 국면 조회 실패: {e}")

                    target_tp = self._target_tp()       # 엑셀은 고정 · 그 외는 매크로 기어 국면 목표

                    # 1) 목표 익절선 도달 시 즉시 전량 익절
                    #    (실계좌 LOC 방식은 지정가 매도가 걸려 있으면 그 주문이 판다 — 두 번 팔지 않는다)
                    if self.pos.open and not (self._resting_sell() and self.sell_order):
                        pnl_pct = (price - self.pos.entryPrice) / self.pos.entryPrice * 100.0
                        if pnl_pct >= target_tp:
                            ai_note = f" (가변목표 +{target_tp:.1f}%)" if self.params.useMacroGear else ""
                            self.last_decision = f"무한매수 목표 익절 (+{pnl_pct:.2f}% ≥ +{target_tp:.1f}%){ai_note}"
                            self._exit(price, self.last_decision)
                            # 이 봉은 소비했다고 기록한다. 안 그러면 다음 틱(수초 뒤)에
                            # cur_bar_time != _last_bar_time 이 여전히 참이라, **막 익절한
                            # 그 봉에서 새 회차를 곧바로 매수한다.** 방금 +10% 를 찍은
                            # 가격, 즉 그 봉의 고점에서 새 사이클을 시작하는 셈이다.
                            # 백테스트는 다음 봉을 기다리므로 실전과 백테스트가 어긋났다.
                            self._last_bar_time = cur_bar_time
                            if self._us_daily():
                                self.buy_session = self._ny_date()   # 익절한 날은 새 회차를 시작하지 않는다
                                self._persist()
                            if self._loc_mode():
                                # LOC 방식은 buy_session 이 아니라 loc_session 을 본다 — 익절한 날 첫 매수 LOC 를 다시 걸지 않게.
                                # 반반 LOC 에는 빠져 있어 2026-12-01 TQQQ 가 익절 18초 뒤 같은 날 새 1회차 LOC 를 걸었다
                                from services import market_schedule as _ms
                                self.loc_session = _ms.loc_window()["sessionDate"]
                                self._persist()
                            time.sleep(poll)
                            continue

                    # 2) 매수 시점 판단.
                    #
                    # 원전 LOC 는 캔들이 아니라 **거래일** 단위다 (40분할 =
                    # 40거래일). 마감 20분 전 창에서 하루 한 번만 낸다.
                    # 그 외 모드는 종전대로 캔들 갱신마다 판단한다.
                    loc_native = (self.broker == "namuh"
                                  and self.params.locMode in ("half_half", "excel"))
                    if loc_native:
                        from services import market_schedule as _ms
                        _win = _ms.loc_window()
                        buy_now = bool(_win["in"] and self.loc_session != _win["sessionDate"]
                                       and time.time() >= self._loc_retry_after)
                        if not buy_now and self.pos.open:
                            self.last_decision = (
                                f"원전 LOC — 오늘 접수 완료, 마감 체결 대기 "
                                f"(T={self.pos.turn}/{self.params.splitCount})"
                                if self.loc_session == _win["sessionDate"] else
                                f"원전 LOC 대기 — 미국장 개장 후 접수합니다 "
                                f"(T={self.pos.turn}/{self.params.splitCount})")
                    else:
                        buy_now = self._bar_gate(cur_bar_time)

                    if buy_now and self.buy_paused and not (self.pos.open and self.pos.turn >= self.params.splitCount):
                        # (40회 소진 쿼터 대응은 매도라 멈추지 않는다)
                        # 매수만 멈춤 — 오늘 몫은 쓴 것으로 치고(다시 두드리지 않게) 회차는 그대로 둔다
                        self._last_bar_time = cur_bar_time
                        if self._us_daily():
                            self.buy_session = self._ny_date()
                        if loc_native:
                            self.loc_session = _win["sessionDate"]
                        self.last_decision = (f"⏸ 매수 멈춤 — 오늘 매수를 내지 않습니다 · 회차 그대로 "
                                              f"{self.pos.turn}/{self.params.splitCount}"
                                              + (" · 익절 매도는 계속" if self.pos.open else ""))
                        self._persist()
                        time.sleep(poll)
                        continue

                    if buy_now:
                        self._last_bar_time = cur_bar_time
                        if self._us_daily():
                            self.buy_session = self._ny_date()
                        if self._excel():
                            if self.mode != "LIVE" and self.quarter_session != _win["sessionDate"]:
                                self._excel_quarter(_win["sessionDate"])   # 실계좌는 지정가 매도를 걸기 전에 한다
                            elif (self.mode == "LIVE" and self.pos.open
                                  and self._quarter_checked != _win["sessionDate"]):
                                time.sleep(poll)                           # 쿼터손절 판단이 먼저 (다음 틱에)
                                continue
                            self._place_excel_orders(price, _win["sessionDate"])
                            time.sleep(poll)
                            continue
                        ck = self._raoer_chunk(bars, i)
                        if ck is None:
                            self._persist()
                            time.sleep(poll)
                            continue
                        chunk_krw, ai_reason, cap_note = ck

                        version_tag = " [V4]" if self.params.raoerVersion == "v4" else ""
                        # 코인: 회차가 남았어도 현금이 최소 주문(5,000원)보다 적으면 더 살 수 없다 — 40회 소진과
                        # 같다. 예전에는 '매수 보류' 만 되풀이해 쿼터매도도 일어나지 않고 멈춰 있었다
                        # (2026-10 SOL 39/40 · 현금 615원, XRP 38/40 · 4,623원).
                        cash_out = (self.pos.open and self.currency != "USD"
                                    and self.pos.turn < self.params.splitCount and self.cash < 5000.0)
                        if not self.pos.open:
                            self.last_decision = f"무한매수{version_tag} 1/{self.params.splitCount}회차 첫 매수{ai_reason}{cap_note}"
                            if loc_native:
                                self._place_loc_orders(price, chunk_krw, _win["sessionDate"],
                                                       self.last_decision)
                            else:
                                self._enter_chunk(price, chunk_krw, self.last_decision)
                        elif self.pos.turn < self.params.splitCount and not cash_out:
                            pnl_pct = (price - self.pos.entryPrice) / self.pos.entryPrice * 100.0
                            self.last_decision = f"무한매수{version_tag} {self.pos.turn + 1}/{self.params.splitCount}회차 매수 (평단 대비 {pnl_pct:+.2f}%){ai_reason}{cap_note}"
                            if loc_native:
                                self._place_loc_orders(price, chunk_krw, _win["sessionDate"],
                                                       self.last_decision)
                            else:
                                self._enter_chunk(price, chunk_krw, self.last_decision)
                        else:
                            pnl_pct = (price - self.pos.entryPrice) / self.pos.entryPrice * 100.0
                            rev_note = " (V4 리버스 모드: 쿼터 매도 후 롤백)" if self.params.raoerVersion == "v4" else ""
                            self.last_decision = f"무한매수 {self.params.splitCount}회 소진 쿼터매도 방어{rev_note} ({pnl_pct:+.2f}%)"
                            if cash_out:
                                self.last_decision = (f"현금 소진 ({self.cash:,.0f}원 < 최소 주문 5,000원 · "
                                                      f"{self.pos.turn}/{self.params.splitCount}회차) — 40회 소진으로 보고 "
                                                      f"쿼터매도 방어{rev_note} ({pnl_pct:+.2f}%)")
                            self._exit_quarter(price, self.last_decision)
                    elif self._excel():
                        if self.pos.open:
                            pnl_pct = (price - self.pos.entryPrice) / self.pos.entryPrice * 100.0
                            self.last_decision = (
                                f"무매법(엑셀) {self.pos.turn}회차 · 평단 ${self.pos.entryPrice:,.2f} · 손익 {pnl_pct:+.2f}% · "
                                f"매도 목표 ${self.pos.entryPrice * (1 + target_tp / 100.0):,.2f}"
                                + (" (지정가 걸림)" if self.sell_order else "")
                                + (" · 오늘 LOC 접수 완료" if self.loc_session == _win["sessionDate"] else " · LOC 접수 대기"))
                        elif self.loc_session != _win["sessionDate"]:
                            self.last_decision = "무매법(엑셀) 첫 매수 LOC 대기 — 미국장 개장 후 접수합니다"
                        # 오늘 주문 없음(운용자본 부족 등) 사유는 지우지 않고 둔다
                    else:
                        if self.pos.open:
                            pnl_pct = (price - self.pos.entryPrice) / self.pos.entryPrice * 100.0
                            ver_label = "V4 " if self.params.raoerVersion == "v4" else ""
                            self.last_decision = f"{ver_label}무한매수 진행 중 (T={self.pos.turn}/{self.params.splitCount}, 평단 {self.pos.entryPrice:,.0f}원, 손익 {pnl_pct:+.2f}%)"
                        else:
                            self.last_decision = "무한매수 다음 캔들 1회차 대기 중"

                else:
                    # 기본 기술적 지표 전략
                    d: Decision = decide(bars, i, price, self.pos, self.params)
                    self.last_decision = d.reason

                    if d.action == "BUY" and not self.pos.open:
                        self._enter(price, d.reason)
                    elif d.action == "SELL" and self.pos.open:
                        self._exit(price, d.reason)

            except Exception as e:
                logger.exception(f"[{self.bot_id}] 루프 오류")
                self.log("ERROR", f"내부 오류: {e}")

            time.sleep(poll)

    # ── 체결 ──
    def _us_daily(self) -> bool:
        """나무증권 일봉 봇 — '새 봉' 이 아니라 '새 미국 거래일' 에 한 번 산다.

        일봉은 1시간마다 받는다. 개장 직후 받아 둔 봉은 아직 **전날** 봉이라 그걸로 한 번
        사고, 다음 갱신에서 **오늘** 봉이 생기면 그것도 '새 봉' 이라 같은 날 또 샀다.
        (2026-09-25 모의 TQQQ: 13:30 1회차 · 13:49 2회차 — UTC.) 장중에만 판단하므로
        뉴욕 날짜가 곧 거래일이다.
        """
        return self.broker == "namuh" and self.interval in ("12h", "24h")

    def _bar_gate(self, cur_bar_time: Optional[int]) -> bool:
        """LOC 가 아닌 모드의 매수 시점. 나무증권 일봉은 미국 거래일마다 한 번, 그 밖은 새 봉마다."""
        if not cur_bar_time:
            return False
        if self._us_daily():
            return self.buy_session != self._ny_date()
        return cur_bar_time != self._last_bar_time

    @staticmethod
    def _ny_date() -> str:
        return datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")

    # ── 나무증권 주문 통로 — 결과를 모르는 주문은 봇을 멈춰 세운다 ──
    def _mark_inflight(self, side: str, k: Dict[str, Any]) -> None:
        self._inflight = {"side": side, "ticker": self.coin, "qty": k.get("units"),
                          "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "etDate": self._ny_date(),
                          "qtyBefore": self.pos.units}
        self._persist()

    def _nh_buy(self, *a, **k) -> Dict[str, Any]:
        self._mark_inflight("buy", k)
        try:
            res = self.namuh_account.market_buy(*a, **k)
        except namuh.OrderUnknown as e:
            self._hold_unknown(e.to_dict())
            raise                                   # 호출부는 NamuhError 로 받아 '이번엔 실패' 로 끝낸다
        finally:
            self._inflight = None                   # 다음 저장에 반영된다 (장부를 적은 뒤)
        self._fills.append((float(res.get("units") or 0), res.get("fillPrice")))
        if res.get("remainderUnknown"):
            self._hold_unknown({"side": "buy", "ticker": self.coin, "qty": res.get("requestedUnits"),
                                "filled": res.get("units"), "orderId": res.get("orderId"),
                                "message": f"일부만 체결({res.get('units'):g}/{res.get('requestedUnits'):g}주)됐는데 "
                                           f"남은 주문을 취소하지 못했습니다 — 나중에 붙을 수 있습니다."})
        return res

    def _nh_sell(self, *a, **k) -> Dict[str, Any]:
        self._mark_inflight("sell", {"units": a[1] if len(a) > 1 else k.get("units")})
        try:
            res = self.namuh_account.market_sell(*a, **k)
        except namuh.OrderUnknown as e:
            self._hold_unknown(e.to_dict())
            raise
        finally:
            self._inflight = None
        self._fills.append((float(res.get("units") or 0), res.get("fillPrice")))
        if res.get("remainderUnknown"):
            self._hold_unknown({"side": "sell", "ticker": self.coin, "qty": res.get("requestedUnits"),
                                "filled": res.get("units"), "orderId": res.get("orderId"),
                                "message": f"일부만 체결({res.get('units'):g}/{res.get('requestedUnits'):g}주)됐는데 "
                                           f"남은 주문을 취소하지 못했습니다 — 나중에 붙을 수 있습니다."})
        return res

    def _hold_unknown(self, info: Dict[str, Any]) -> None:
        et_now = datetime.now(ZoneInfo("America/New_York"))
        self.order_hold = {**info, "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                           "etDate": et_now.strftime("%Y-%m-%d")}
        self.log("ERROR", f"🛑 결과를 모르는 주문 — 이 봇은 새 주문을 멈춥니다. {info.get('message', '')}")
        self._persist()

    def _fill_avg(self, default: float) -> float:
        """이번 판단에서 체결된 주문들의 실제 체결가 평균. 모르는 것은 판단 시점 시세(default)로 친다.

        장부 · 손익 · 양도세 기록은 실제 체결가여야 한다. 지정가는 한도보다 싸게(매도는 비싸게)
        붙는다 — 2026-10-01 TQQQ 한도 $82.22 → 체결 $77.68.
        """
        fills, self._fills = self._fills, []
        q = sum(u for u, _ in fills)
        if q <= 0:
            return default
        px = sum(u * (p if p and p > 0 else default) for u, p in fills) / q
        if any(p for _, p in fills):
            known = sum(u for u, p in fills if p)
            self.log("INFO", f"실제 체결가 ${px:,.4f} 로 장부에 적습니다 (판단 시세 ${default:,.2f} · "
                             f"체결내역 확인 {known:g}/{q:g}주)")
        return px

    def _order_hold_active(self) -> bool:
        """보류 중이면 True. 1분에 한 번 계좌를 보고 풀 수 있으면 푼다.

        풀리는 조건 (둘 다):
          · 계좌 보유 수량 = 봇 장부 수량  (결과를 모르던 주문이 실제로 붙지 않았거나,
            붙은 것이 장부와 맞는다)
          · 그 주문이 더 살아 있을 수 없다 — 보류가 걸린 정규장이 끝났다(데이 주문 소멸)
        맞지 않으면 계속 멈춰 있다. 장부를 지어내 맞추지 않는다 — 사람이 확인한다.
        """
        h = self.order_hold
        if not h:
            return False
        if time.time() - self._hold_checked_at < 60:
            return True
        self._hold_checked_at = time.time()
        try:
            from services.market_schedule import get_us_market_status
            is_open = bool(get_us_market_status()["isOpen"])
            actual = float(self.namuh_account.held_qty(self.coin))
        except Exception as e:
            self.last_decision = f"🛑 결과를 모르는 주문 확인 중 — 잔고를 읽지 못했습니다 ({e})"
            return True
        et_today = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
        session_over = (not is_open) or et_today > str(h.get("etDate") or "")
        match = abs(actual - float(self.pos.units)) < 1e-6
        if match and session_over:
            self.log("INFO", f"✅ 결과를 모르던 주문 정리됨 — 계좌 {actual:g}주 = 장부 {self.pos.units:g}주 · "
                             f"그 정규장이 끝나 주문이 남아 있을 수 없습니다. 다시 움직입니다.")
            self.order_hold = None
            self._persist()
            return False
        why = ("그 주문이 아직 살아 있을 수 있어 정규장이 끝날 때까지 기다립니다" if match else
               f"계좌 {actual:g}주 ≠ 장부 {self.pos.units:g}주 — 나무증권 앱에서 체결 내역을 확인하세요")
        self.last_decision = f"🛑 결과를 모르는 주문으로 멈춤 ({h.get('at')}) · {why}"
        if not match and time.time() - self._hold_warned_at > 3600:
            self._hold_warned_at = time.time()
            self.log("WARNING", self.last_decision)
        return True

    @_order_locked(buy=True)
    def _enter(self, price: float, reason: str):
        invest = self.cash
        min_invest = 10.0 if self.currency == "USD" else 5000.0
        if invest < min_invest:
            return
        fee = self.params.feePct / 100.0
        if self.currency == "USD":
            cost_per_unit = price * (1 + fee)
            units = float(int(invest // cost_per_unit))
            if units < 1:
                self.log("WARNING", f"자본 부족으로 1주 미만 매수 불가 (${invest:,.2f} < ${cost_per_unit:,.2f})")
                return
            invest = units * price
        else:
            units = invest * (1 - fee) / price

        if self.mode == "LIVE":
            if not (self.namuh_account and self.namuh_account.configured):
                self.log("WARNING", "나무증권 실주문 보류 — 나무증권 API 키가 등록되지 않았습니다.")
                return
            self._fills = []
            try:
                res = self._nh_buy(self.coin, amount_usd=invest, units=units)
                units = float(res.get("units") or units)
                self.log("ORDER", f"나무증권 실주문 매수 접수 (주문번호 {res.get('orderId')})")
            except namuh.NamuhError as e:
                self.log("ERROR", f"나무증권 실주문 매수 실패: {e.message}")
                return
            price = self._fill_avg(price)
            invest = units * price

        self.pos = Position(units=units, entryPrice=price, peakPrice=price, turn=1, totalInvested=invest)
        self.cash = max(0.0, self.cash - (invest * (1 + fee) if self.currency == "USD" else invest))
        self.budget_carryover = 0.0
        self._record_trade("BUY", price, units, invest, pnl=0.0, return_pct=0.0, reason=reason)
        p_str = f"{price:,.2f}$" if self.currency == "USD" else f"{price:,.0f}원"
        inv_str = f"{invest:,.2f}$" if self.currency == "USD" else f"{invest:,.0f}원"
        self.log("BUY", f"매수 {units:.4f} {self.coin} @ {p_str} ({inv_str}) | 사유: {reason}")
        self._persist()

    # ── 라오어 원전 LOC (장마감 지정가) ──────────────────────────
    #
    # LOC 는 마감 동시호가에서만 체결된다. 그래서 '주문' 과 '체결' 이
    # 분리된다. 주문은 마감 20분 전에 내고, 체결은 그 세션이 끝난 뒤
    # 잔고 변화로 정산한다. 그 사이 봇이 꺼져도 주문은 거래소에 살아
    # 있으므로 pending_orders 를 디스크에 남긴다 (취소 API 가 없다).

    def _raoer_chunk(self, bars: Optional[List[Dict[str, Any]]] = None, i: int = -1
                     ) -> Optional[Tuple[float, str, str]]:
        """이번 회차 매수금 (금액, 기어 메모, 상한 메모). 하락추세 쉬기면 None — 그 사유는 last_decision 에 적는다.

        루프와 '오늘 밤 주문 미리 보기' 가 같은 계산을 쓰게 따로 뺐다.
        """
        price = float(self.last_price or 0.0)
        if self.params.raoerVersion == "v4":
            # V4.0 공식: 잔여 현금 / (N - T)
            # 미국 주식(USD)인 경우 이전 회차의 미체결 잔돈(budget_carryover)을 제외한 미배정 순수 현금 기준으로 분할
            rem_turns = max(1, self.params.splitCount - self.pos.turn)
            if self.currency == "USD":
                unalloc_cash = max(0.0, self.cash - self.budget_carryover)
                base_chunk_krw = unalloc_cash / rem_turns
            else:
                base_chunk_krw = self.cash / rem_turns
        else:
            base_chunk_krw = self._seed() / self.params.splitCount
        sizing_mult = 1.0
        ai_reason = ""
        if self.params.useMacroGear and self.last_macro_regime:
            gear_mult = float(self.last_macro_regime.get("sizingMultiplier", 1.0))
            sizing_mult *= gear_mult
            gear_name = self.last_macro_regime.get("gearName", "")
            ai_reason += f" [{gear_name} {gear_mult}x]"

        # 추세 조절. 판정 기준은 strategy.py 에 적어둔 대로 고정이고,
        # 백테스트(backtest._trend_of)와 같은 정의를 쓴다.
        #
        # 실측(검증 구간 288조합 · 국면 112구간): boost_up 은 급등장에서
        # +2.07%p 벌고 급락장에서 -2.39%p 잃는다. 낙폭도 급락장에서
        # 14.78% → 17.74% 로 커진다. 공짜 개선이 아니라 국면에 건 방향
        # 베팅이라, 기본값은 off 다.
        trend = ""
        if self.params.raoerTrendMode != "off":
            trend = _trend_of(bars, i, self.params)
            if self.params.raoerTrendMode == "pause_down" and trend == "down":
                self.last_decision = (
                    f"하락추세라 {self.pos.turn + 1}회차 매수를 쉽니다 "
                    f"(종가 {price:,.0f} < {self.params.slowMa}봉 평균, 평균선 하락){ai_reason}")
                return None
            if self.params.raoerTrendMode == "boost_up" and trend == "up":
                sizing_mult *= self.params.raoerMaxMultiplier
                ai_reason += f" [상승추세 {self.params.raoerMaxMultiplier}x]"

        chunk_krw = base_chunk_krw * sizing_mult

        # 1회 매수금 상한. V4 잔금비례가 후반에 눈덩이처럼 커지는
        # 것을 막는다 (실측: 0.5x 지속 시 마지막 회차가 기본
        # 분할금의 3.6배). 상한은 AI 배수 상한과 같은 값이다.
        cap = self.params.raoer_chunk_cap(self._seed())
        cap_note = ""
        if chunk_krw > cap:
            cap_note = (f" [1회 상한 {cap:,.0f}원 적용 · "
                        f"산출 {chunk_krw:,.0f}원]")
            chunk_krw = cap
        if self.params.raoerVersion == "v4":
            # 배수가 마지막 회차 몫까지 당겨 쓰지 않게 (SOL 39/40 · 현금 615원)
            min_order = 10.0 if self.currency == "USD" else 5000.0
            avail = (max(0.0, self.cash - self.budget_carryover)
                     if self.currency == "USD" else self.cash)
            chunk_krw, keep_note = StrategyParams.raoer_reserve(
                chunk_krw, avail, max(1, self.params.splitCount - self.pos.turn), min_order)
            cap_note += keep_note

        return chunk_krw, ai_reason, cap_note

    def _loc_targets(self, price: float, chunk_budget: float) -> List[Dict[str, Any]]:
        """이번 세션에 낼 LOC 주문들을 계산한다. 주문은 내지 않는다."""
        fee = self.params.feePct / 100.0
        cost_per_share = price * (1 + fee)
        # 이월금도 봇 현금의 일부다 — 합이 현금을 넘으면 봇 몫이 아닌 계좌 돈으로 사게 된다
        total_budget = min(self.cash, min(self.cash, chunk_budget) + self.budget_carryover)
        if cost_per_share <= 0:
            return []

        if not self.pos.open:
            # 1회차는 기준 평단이 없다. 그날 종가에 사도록 상한을 넉넉히 둔다.
            qty = int(total_budget // cost_per_share)
            if qty < 1:
                return []
            return [{"leg": "1회차", "units": qty, "limit": round(price * 1.05, 2)}]

        avg = self.pos.entryPrice
        if self.pos.turn <= self.params.splitCount // 2:
            # 전반전: 예산 반씩 나눠 평단 / 평단+5% 두 다리
            half = total_budget / 2.0
            a = int(half // cost_per_share)
            b = int(half // cost_per_share)
            if a == 0 and b == 0 and total_budget >= cost_per_share:
                a = 1                       # 소액 자본 단주 방어
            out = []
            if a > 0:
                out.append({"leg": "평단", "units": a, "limit": round(avg, 2)})
            if b > 0:
                out.append({"leg": "평단+5%", "units": b, "limit": round(avg * 1.05, 2)})
            return out

        # 후반전: 전액 평단 한 다리
        qty = int(total_budget // cost_per_share)
        if qty < 1:
            return []
        return [{"leg": "평단", "units": qty, "limit": round(avg, 2)}]

    def _excel(self) -> bool:
        """무매법 엑셀 방식 (locMode='excel') — 나무증권 미국 ETF 전용."""
        return self.broker == "namuh" and self.params.locMode == "excel"

    def _loc_mode(self) -> bool:
        """하루 한 번 LOC 로 사는 방식 (원전 반반 · 엑셀) — 거래일 단위로 움직인다."""
        return self.broker == "namuh" and self.params.locMode in ("half_half", "excel")

    def _seed(self) -> float:
        """1회분할금의 기준 운용자본 — 복리로 바뀌었으면 그 값, 아니면 처음 넣은 돈."""
        return float(self.seed_krw) if self.seed_krw and self.seed_krw > 0 else self.initial_krw

    def set_buy_paused(self, paused: bool) -> Dict[str, Any]:
        """매수만 멈춤 / 다시 시작. 멈추면 아직 취소할 수 있는 오늘 매수 LOC 를 거둬들인다."""
        with self._order_lock:
            paused = bool(paused)
            if paused == self.buy_paused:
                return {"buyPaused": paused, "canceled": 0}
            self.buy_paused = paused
            canceled = 0
            if paused:
                from services import market_schedule as ms
                win = ms.loc_window()
                today = [o for o in self.pending_orders if o.get("session") == win["sessionDate"]]
                if today and win.get("cancellable") and not win.get("past") and self.mode == "LIVE":
                    before = len(self.pending_orders)
                    self._cancel_pending_loc("매수 멈춤")
                    canceled = before - len(self.pending_orders)
                self.log("INFO", "⏸ 매수 멈춤 — 새 매수를 내지 않습니다 (익절 매도 · 쿼터 대응은 계속)"
                                 + (f" · 오늘 매수 LOC {canceled}건 취소" if canceled else
                                    (" · 오늘 걸린 LOC 는 마감이 가까워 그대로 둡니다" if today else "")))
            else:
                self.log("INFO", f"▶ 매수 다시 시작 — 다음 장부터 {self.pos.turn + 1}회차를 냅니다")
            self._persist()
            return {"buyPaused": paused, "canceled": canceled}

    def _cycle_ended(self) -> None:
        """포지션이 비었다 = 사이클 끝. '이번 사이클 끝나면 멈춤' 이 걸려 있으면 매수 멈춤으로 바꾼다.

        주문 잠금 안(체결 처리 중)에서 불리므로 set_buy_paused 를 부르지 않고 값만 바꾼다.
        막 사이클이 끝난 참이라 걸린 매수 LOC 가 없다 (익절한 날은 새 회차를 내지 않는다).
        """
        if not self.stop_after_cycle:
            return
        self.stop_after_cycle = False
        self.buy_paused = True
        self.log("INFO", "🏁 사이클 종료 — 예약대로 새 사이클을 시작하지 않습니다 (매수 멈춤). "
                         "다시 돌리려면 '매수 재개', 끝내려면 봇을 정지하세요.")

    def set_stop_after_cycle(self, on: bool) -> Dict[str, Any]:
        """이번 사이클 끝나면 멈춤 예약 / 취소. 지금 포지션이 없으면 바로 매수 멈춤."""
        on = bool(on)
        with self._order_lock:
            if on and not self.pos.open:
                already = self.buy_paused
                self.stop_after_cycle = False
            else:
                already = None
                changed = on != self.stop_after_cycle
                self.stop_after_cycle = on
                if changed:
                    self.log("INFO", f"🏁 이번 사이클 끝나면 멈춤 — 예약 (지금 {self.pos.turn}/{self.params.splitCount}회차 · "
                                     "매수 · 익절은 평소대로, 전량 매도로 끝나면 새 사이클을 시작하지 않습니다)"
                             if on else "🏁 '사이클 끝나면 멈춤' 예약 취소 — 사이클이 끝나면 평소처럼 새 사이클을 시작합니다")
                    self._persist()
        if already is not None:
            # 들고 있는 게 없으면 '이번 사이클' 이 이미 끝난 셈 — 바로 매수 멈춤 (오늘 걸린 첫 매수 LOC 는 거둬들인다)
            r = {"stopAfterCycle": False, "buyPaused": True, "immediate": True}
            if not already:
                r.update(self.set_buy_paused(True))
                self.log("INFO", "🏁 지금 포지션이 없어 새 사이클을 바로 멈췄습니다 (매수 멈춤)")
            return r
        return {"stopAfterCycle": self.stop_after_cycle, "buyPaused": self.buy_paused, "immediate": False}

    def reconcile_to_account(self) -> Dict[str, Any]:
        """계좌 수량이 장부보다 적을 때 장부를 계좌에 맞춘다 — 빠진 주식은 앱에서 직접 판 것으로 적는다.

        체결가는 알 수 없어 지금 시세로 적는다 (실현손익은 추정치). 회차는 그대로 둔다.
        걸린 주문이 있으면 하지 않는다 — 체결과 겹치면 두 번 빼게 된다.
        """
        with self._order_lock:
            if not (self.namuh_account and self.namuh_account.configured):
                raise ValueError("나무증권 계좌가 연결되지 않았습니다.")
            if self.order_hold or self._inflight:
                raise ValueError("결과를 모르는 주문이 있어 지금은 맞출 수 없습니다.")
            if self.pending_orders or self.sell_order:
                raise ValueError("걸린 주문(LOC · 익절 매도)이 있어 지금은 맞출 수 없습니다 — "
                                 "장 마감 정산 뒤(마감 5분 뒤부터 다음 장 시작 전까지) 하세요.")
            held = float(int(float(self.namuh_account.held_qty(self.coin))))
            ledger = float(self.pos.units)
            if held >= ledger - 1e-9:
                self.ledger_gap = None
                self._persist()
                return {"changed": False, "held": held, "ledger": ledger}
            sold = ledger - held
            px = float(self.last_price or 0.0) or self.pos.entryPrice
            reason = f"장부 맞춤 — 계좌에 없는 {sold:g}주를 앱에서 직접 판 것으로 적음 (체결가를 몰라 시세 ${px:,.2f} 로 추정)"
            if held <= 0:
                self._book_exit(ledger, px, reason)
            else:
                self._book_partial_sell(sold, px, reason, note=f"{reason} · 남은 장부 {held:g}주 · 회차 {self.pos.turn} 그대로")
            self.ledger_gap = None
            self.sell_session = None                     # 바뀐 수량으로 다음 장에 익절 매도를 건다
            self.log("WARNING", f"장부를 계좌에 맞췄습니다: {ledger:g}주 → {held:g}주 (@${px:,.2f} 추정)")
            self._persist()
            return {"changed": True, "held": held, "ledger": ledger, "sold": sold, "price": round(px, 2)}

    def _order_preview(self, price: float) -> Optional[Dict[str, Any]]:
        """오늘 밤(다음 미국 세션) 낼 주문 미리 보기 — 지금 시세 기준. 실제 주문은 개장 때 그 시세로 다시 계산한다."""
        if self.params.strategyType != "raoer_infinite" or not self._loc_mode() or price <= 0:
            return None
        try:
            from services import market_schedule as ms
            win = ms.loc_window()
            out: Dict[str, Any] = {"sessionDate": win["sessionDate"], "basis": round(price, 2), "sell": None,
                                   "buys": [], "placed": self.loc_session == win["sessionDate"] and not win.get("pastClose"),
                                   "paused": self.buy_paused, "note": ""}
            if self.pos.open and int(self.pos.units) >= 1:
                if self.sell_order:
                    out["sell"] = {"units": float(self.sell_order["units"]), "limit": float(self.sell_order["limit"]),
                                   "live": True}
                else:
                    tp = self._target_tp()
                    out["sell"] = {"units": float(int(self.pos.units)), "tp": tp, "live": False,
                                   "limit": round(self.pos.entryPrice * (1 + tp / 100.0), 2)}
            if out["placed"]:
                out["buys"] = [{"leg": o.get("leg"), "units": o.get("units"), "limit": o.get("limit"), "live": True}
                               for o in self.pending_orders if o.get("session") == win["sessionDate"]]
                return out
            if self.buy_paused:
                out["note"] = "매수 멈춤"
                return out
            if self.pos.open and self.pos.turn >= self.params.splitCount:
                out["note"] = "40회 소진 — 쿼터 대응"
                return out
            if self._excel():
                legs = self._excel_targets(price)["legs"]
            else:
                saved = self.last_decision
                ck = self._raoer_chunk()
                self.last_decision = saved               # 미리 보기는 판단 줄을 바꾸지 않는다
                if ck is None:
                    out["note"] = "하락추세 쉬기"
                    return out
                legs = self._loc_targets(price, ck[0])
            out["buys"] = [{"leg": x["leg"], "units": x["units"], "limit": x["limit"], "live": False} for x in legs]
            if not legs:
                out["note"] = "살 돈이 1주 값에 못 미침"
            return out
        except Exception as e:                           # 미리 보기 때문에 상태 조회가 깨지면 안 된다
            logger.warning(f"[{self.bot_id}] 주문 미리 보기 실패: {e}")
            return None

    SETTING_KEYS = ("raoerVersion", "useMacroGear", "targetProfitPct", "compoundProfit")
    SETTING_LABELS = {"raoerVersion": "버전", "useMacroGear": "매크로 기어", "targetProfitPct": "익절 목표",
                      "compoundProfit": "복리"}

    def update_settings(self, changes: Dict[str, Any]) -> Dict[str, Any]:
        """돌고 있는 봇의 버전(V1/V4) · 매크로 기어 · 익절 목표 · 복리를 장부를 그대로 둔 채 바꾼다.

        예전에는 봇을 지우고 새로 만들어야 했다 — 회차 · 평단 · 실현손익 장부가 끊겼다.
        오늘 LOC 가 걸려 있으면 바꾸지 않는다 (그 주문은 옛 설정으로 계산됐고, 정산도 그 기준이다).
        """
        with self._order_lock:
            if self.params.strategyType != "raoer_infinite":
                raise ValueError("무한매수 봇만 설정을 바꿀 수 있습니다.")
            if self.order_hold or self._inflight:
                raise ValueError("결과를 모르는 주문이 있어 지금은 바꿀 수 없습니다 — 확인된 뒤에 다시 하세요.")
            if self.pending_orders:
                raise ValueError("오늘 LOC 주문이 걸려 있어 지금은 바꿀 수 없습니다 — 장 마감 정산 뒤"
                                 "(마감 5분 뒤부터 다음 장 시작 전까지) 바꿀 수 있습니다.")
            d = self.params.to_dict()
            for k in self.SETTING_KEYS:
                if changes.get(k) is not None:
                    d[k] = changes[k]
            new = StrategyParams.from_dict(d)
            diff = [(k, getattr(self.params, k), getattr(new, k)) for k in self.SETTING_KEYS
                    if getattr(self.params, k) != getattr(new, k)]
            if not diff:
                return {"changed": []}
            tp_changed = any(k in ("targetProfitPct", "useMacroGear") for k, _, _ in diff)
            if tp_changed and self.sell_order and self.namuh_account:
                if not self._withdraw_sell_order("설정 변경 — 새 익절 목표로 다시 겁니다"):
                    raise ValueError("걸어 둔 지정가 매도를 취소하지 못해 바꾸지 않았습니다 — 잠시 뒤 다시 하세요.")
            self.params = new
            if tp_changed:
                self.sell_session = None              # 새 목표로 다시 건다 (장 중이면 다음 확인 때)
                self._sell_retry_after = 0.0

            def show(k, v):
                if k == "raoerVersion":
                    return str(v).upper()
                if k == "targetProfitPct":
                    return f"{float(v):g}%"
                return "켬" if v else "끔"
            desc = " · ".join(f"{self.SETTING_LABELS[k]} {show(k, a)} → {show(k, b)}" for k, a, b in diff)
            self.log("INFO", f"설정 변경: {desc} (장부 · 회차 {self.pos.turn} · 평단 그대로)")
            self._persist()
            return {"changed": [{"key": k, "from": a, "to": b} for k, a, b in diff], "desc": desc}

    def _resting_sell(self) -> bool:
        """익절 지정가 매도를 장 시작 때 걸어 둔다 — 실계좌 LOC 방식 (2026-12-02 반반 LOC 로 넓혔다)."""
        return self.mode == "LIVE" and self._loc_mode()

    def _target_tp(self) -> float:
        """지금 익절 목표(%). 엑셀은 고정, 그 외는 매크로 기어가 켜져 있으면 국면 목표."""
        if self._excel():
            return self.params.targetProfitPct
        if self.params.useMacroGear and self.last_macro_regime:
            rec = self.last_macro_regime.get("recommendedTargetProfitPct")
            if rec:
                return float(rec)
        return self.params.targetProfitPct

    def _excel_targets(self, price: float) -> Dict[str, Any]:
        """오늘 낼 LOC 들 — services.muma_sheet.order_plan(엑셀 수식 그대로)을 쓴다.

          1회분할금 = SEED(운용자본) ÷ 분할수 (고정 · V4 잔금비례 아님)
          보유 없음  1회분할금으로 살 수 있는 만큼 · 현재가 × 1.05 LOC
          보유 있음  0.5회분 현재가 × 1.15 LOC(큰수) + 0.5회분 평단 LOC (사다리는 2026-11-04 에 뺐다)
          수량은 엑셀처럼 ROUND (0.5회분이 1주 값의 절반 이상이면 1주)

        봇 현금으로 '전부 체결될 때' 의 금액을 낼 수 있어야 한다. 모자라면 평단 LOC,
        1.15 LOC 순으로 덜어낸다 (엑셀은 현금 검사가 없다 — 사람이 봤다).
        """
        plan = muma_sheet.order_plan(self._seed(), self.pos.units, self.pos.entryPrice, price,
                                     self.params.splitCount, self.params.targetProfitPct)
        legs = [{"leg": b["leg"], "units": int(b["units"]), "limit": round(float(b["price"]), 2)}
                for b in plan["buys"] if int(b["units"]) > 0]
        # 사다리(1주씩 현재가의 50% 이하 LOC)는 내지 않는다 — 하루 매수 주문이 5~7건으로 늘지만
        # 하루에 반토막 나지 않는 한 붙지 않는다 (사용자 결정 2026-11-04). 무매법 표에는 그대로 보인다.
        sb = self.split_budget
        if sb and not sb.get("placed") and sb.get("units", 0) >= 1 and sb.get("limit", 0) > 0:
            # 소진 스플릿 재매수 — 판 수량을 판 가격(수수료 뺀 몫) 이하 종가에만 다시 산다 ('더 낮아진 가격으로').
            # 판 돈 안에서 끝나게 상한을 판 돈 ÷ 수량으로 둔다. 맨 앞에 둬서 현금이 모자랄 때 가장 늦게 덜어낸다
            legs.insert(0, {"leg": "스플릿 재매수", "units": int(sb["units"]), "limit": sb["limit"], "split": True})
        if self.pos.open:
            # 나무증권은 같은 종목에 걸린 내 매도보다 비싼 매수를 받지 않는다
            # (24174 '동일 종목 반대포지션 존재시 신규주문이 불가' — 2026-10-13 TQQQ 1.15 LOC $92.67 가
            # 지정가 매도 $88.89 에 막혔다). 매수 상한을 매도가 바로 아래로 내린다.
            # 종가가 그 위면 장중에 매도가가 찍혔다는 뜻이라 그날은 익절하는 날이다 — 엑셀과 결과가 같다.
            sell_px = round(self.pos.entryPrice * (1 + self.params.targetProfitPct / 100.0), 2)
            for x in legs:
                if x["limit"] >= sell_px:
                    x["limit"] = round(sell_px - 0.01, 2)
        fee = self.params.feePct / 100.0
        cost = lambda ls: sum(x["units"] * x["limit"] * (1 + fee) for x in ls)
        dropped = []
        order = sorted(range(len(legs)), key=lambda i: (not legs[i]["leg"].startswith("사다리"), -i))
        keep = list(legs)
        for i in order:
            if cost(keep) <= self.cash + 1e-9:
                break
            dropped.append(legs[i]["leg"])
            keep.remove(legs[i])
        return {"legs": keep, "dropped": dropped, "plan": plan}

    @_order_locked(buy=True)
    def _place_excel_orders(self, price: float, session: str) -> None:
        """무매법 엑셀 방식의 하루 주문 — LOC 를 접수하고 장부는 마감 뒤 정산한다."""
        t = self._excel_targets(price)
        legs, plan = t["legs"], t["plan"]
        count = self.pos.turn + 1
        reason = f"무매법(엑셀) {count}회차 · 1회분할금 ${plan['unitBudget']:,.2f}"
        if t["dropped"]:
            self.log("WARNING", f"현금 ${self.cash:,.2f} 이 모자라 {', '.join(t['dropped'])} 은(는) 내지 않습니다.")
        if not legs:
            self.loc_session = session
            z = plan.get("zeroLegs")
            min_seed = z["minSeed"] if z else math.ceil(price * self.params.splitCount)
            why = (f"1회분할금 ${plan['unitBudget']:,.2f} 로는 1주(${price:,.2f})를 못 삽니다"
                   f" — 엑셀 기준 운용자본(SEED) ${min_seed:,} 이상이 필요합니다"
                   if self.cash >= price else f"현금 ${self.cash:,.2f} 이 1주 값보다 적습니다")
            self.last_decision = f"무매법(엑셀) 오늘 주문 없음 — {why}"
            self.log("INFO", self.last_decision)
            self._persist()
            return
        desc = " + ".join(f"{x['leg']} {x['units']}주@${x['limit']:,.2f}" for x in legs)
        if self.mode != "LIVE":
            # 모의투자: 종가를 모르니 현재가로, 상한이 현재가 이상인 다리만 체결시킨다
            got = [x for x in legs if x["limit"] >= price]
            self.loc_session = session
            if self.split_budget and any(x.get("split") for x in legs):
                self.split_budget["placed"] = True
            if got:
                q = sum(x["units"] for x in got)
                self._book_buy(q, price, reason + f" · {desc}", carry=False,
                               count_turn=any(not x.get("split") for x in got))
            else:
                self.last_decision = f"무매법(엑셀) 모의: 상한이 모두 현재가 아래 — 오늘 체결 없음 ({desc})"
                self._persist()
            return
        if not (self.namuh_account and self.namuh_account.configured):
            self.log("WARNING", "나무증권 실주문 보류 — API 키가 등록되지 않았습니다.")
            return
        try:
            bal = self.namuh_account.get_balance()
            qty_before = float(bal.get("qtyByTicker", {}).get(self.coin, 0.0))
            avg_before = float(((bal.get("holdings") or {}).get(self.coin) or {}).get("avgPrice") or 0.0)
        except Exception as e:
            self._loc_retry_after = time.time() + LOC_RETRY_SEC
            self.log("ERROR", f"LOC 접수 전 잔고 조회 실패 — {LOC_RETRY_SEC:.0f}초 뒤 다시 시도합니다: {e}")
            return
        placed, rejected = [], []
        for x in legs:
            if self.order_hold:
                break                       # 앞 주문의 결과를 모른다 — 더 내지 않는다
            try:
                res = self._nh_buy(self.coin, units=x["units"], order_type=namuh.ORD_LOC,
                                   limit_price=x["limit"], await_fill=False)
                placed.append({"orderId": res.get("orderId"), "leg": x["leg"], "units": x["units"],
                               "limit": x["limit"], "session": session, "qtyBefore": qty_before,
                               "avgBefore": avg_before, "budget": plan["unitBudget"], "reason": reason,
                               "mode": "excel", "split": bool(x.get("split"))})
                if x.get("split") and self.split_budget:
                    self.split_budget["placed"] = True
                self.log("ORDER", f"LOC 접수 {x['leg']} ${x['limit']:,.2f} × {x['units']}주 (주문번호 {res.get('orderId')})")
            except namuh.NamuhError as e:
                rejected.append(e.message)
                self.log("ERROR", f"LOC 접수 실패 ({x['leg']}): {e.message}")
        self._fills = []                    # LOC 는 접수만 — 체결은 마감 뒤 정산에서 읽는다
        self.loc_session = session          # 한 번이라도 보냈으면 오늘은 여기까지 (두 번 걸지 않는다)
        if placed:
            self.pending_orders.extend(placed)
            self.last_decision = f"무매법(엑셀) LOC 접수 ({desc}) · 마감 체결 대기"
        else:
            self.last_decision = f"무매법(엑셀) LOC 접수 실패 — {rejected[0] if rejected else '알 수 없음'}"
        self._persist()

    # ── 무매법 엑셀 방식: 걸어 두는 지정가 매도 ──
    @_order_locked(buy=False)
    def _excel_sell_tick(self) -> None:
        """평단×(1+목표%) 지정가 매도를 장 시작 때 걸고, 체결을 주문번호로 확인해 장부에 적는다.

        엑셀처럼 주문을 거래소에 걸어 두므로, 장중에 잠깐 목표가를 찍고 내려와도 체결된다
        (예전: 봇이 시세를 보다가 목표가에 닿으면 그때 매도 — 놓치거나 슬리피지만큼 낮게 팔렸다).
        미국 주문은 그날만 유효하다. 다음 세션에는 그날 평단(마감 LOC 정산 뒤)으로 다시 건다.
        """
        if not (self.namuh_account and self.namuh_account.configured):
            return
        from services import market_schedule as ms
        win = ms.loc_window()
        now = time.time()
        so = self.sell_order
        if so:
            over = so.get("session") != win["sessionDate"] or bool(win.get("pastClose"))
            so["high"] = max(float(so.get("high") or 0.0), float(self.last_price or 0.0))
            if (not over or so.get("failAt")) and now < self._sell_check_at:
                return
            near = (self.last_price or 0.0) >= float(so.get("limit") or 0.0) * 0.995
            self._sell_check_at = now + (SELL_CHECK_NEAR_SEC if near else SELL_CHECK_FAR_SEC)
            self._check_sell_fill(final=over)
            return
        # 지난 세션 LOC 가 아직 정산 전이면 장부(수량 · 현금 · 회차)가 옛것이다 — 정산을 기다린다
        stale = any(o.get("session") != win["sessionDate"] for o in self.pending_orders)
        if (self._excel() and self.pos.open and win.get("in") and not stale
                and self._quarter_checked != win["sessionDate"] and not self.order_hold and not self._stop_requested):
            # 쿼터손절은 지정가 매도 · 매수 LOC 보다 먼저 — 매도를 걸면 주식이 묶이고,
            # 매수 LOC 가 걸려 있으면 그보다 싼 매도는 거부된다 (24174)
            if self.quarter_session != win["sessionDate"]:
                self._excel_quarter(win["sessionDate"])
            self._quarter_checked = win["sessionDate"]
        if (self.pos.open and win.get("in") and not stale and self.sell_session != win["sessionDate"]
                and not self.order_hold and not self._stop_requested and now >= self._sell_retry_after
                and int(self.pos.units) >= 1):
            tp = self._target_tp()
            limit = round(self.pos.entryPrice * (1 + tp / 100.0), 2)
            units = int(self.pos.units)
            # 계좌에 장부만큼 주식이 있는가 — 봇이 산 주식을 앱에서 팔았으면 매도가 수량 부족으로 거부되고
            # 1분마다 다시 두드린다. 계좌에 있는 만큼만 걸고 화면에 알린다. (계좌가 더 많은 건 직접 산 몫 — 정상)
            try:
                held = int(float(self.namuh_account.held_qty(self.coin)))
            except Exception as e:
                held = None
                logger.warning(f"[{self.bot_id}] 매도 전 계좌 수량 확인 실패 (장부대로 겁니다): {e}")
            if held is not None:
                if held < units:
                    first = not self.ledger_gap or self.ledger_gap.get("account") != held
                    self.ledger_gap = {"account": held, "ledger": float(self.pos.units),
                                       "at": time.strftime("%Y-%m-%d %H:%M")}
                    if first:
                        self.log("WARNING", f"계좌 {self.coin} {held}주 < 봇 장부 {units}주 — 봇이 산 주식을 앱에서 판 것으로 "
                                            f"보입니다. 익절 매도는 계좌에 있는 {held}주만 겁니다. 장부를 맞추려면 확인이 필요합니다.")
                    units = held
                elif self.ledger_gap:
                    self.log("INFO", f"계좌 수량이 다시 장부 이상입니다 ({held}주 ≥ {units}주) — 수량 경고를 거둡니다.")
                    self.ledger_gap = None
            if units < 1:
                self.sell_session = win["sessionDate"]   # 팔 주식이 없다 — 오늘은 다시 두드리지 않는다
                self.last_decision = f"계좌에 {self.coin} 이 없어 익절 매도를 걸지 못했습니다 (장부 {self.pos.units:g}주)"
                self._persist()
                return
            self.sell_session = win["sessionDate"]
            try:
                res = self._nh_sell(self.coin, units, order_type=namuh.ORD_LIMIT,
                                    limit_price=limit, await_fill=False)
            except namuh.OrderUnknown:
                self._persist()                 # _nh_sell 이 order_hold 를 걸었다 — 다시 내지 않는다
                return
            except namuh.NamuhError as e:
                self.sell_session = None
                self._sell_retry_after = now + LOC_RETRY_SEC
                self.log("ERROR", f"지정가 매도 접수 실패 — {LOC_RETRY_SEC:.0f}초 뒤 다시 겁니다 "
                                  f"(그동안은 시세로 목표가를 지켜봅니다): {e.message}")
                return
            finally:
                self._fills = []
            # acctBefore · ledgerAt: 체결내역을 못 읽을 때 계좌 수량이 얼마나 줄었는지로 확인하는 기준
            self.sell_order = {"orderId": res.get("orderId"), "units": float(units), "limit": limit,
                               "session": win["sessionDate"], "booked": 0.0,
                               "acctBefore": held, "ledgerAt": float(self.pos.units)}
            self._sell_check_at = now + SELL_CHECK_NEAR_SEC
            self.log("ORDER", f"지정가 매도 접수 평단 ${self.pos.entryPrice:,.2f} × {1 + tp / 100.0:g} "
                              f"= ${limit:,.2f} × {units}주 (주문번호 {res.get('orderId')}) — 오늘 장 동안 유효")
            self._persist()

    def _excel_exhausted(self, price: float) -> str:
        """라오어 쿼터손절 조건 — 40회를 다 썼거나, 현금이 모자라 오늘 낼 매수가 하나도 없다. 아니면 빈 문자열."""
        if not self.pos.open:
            return ""
        if self.pos.turn >= self.params.splitCount:
            return f"{self.pos.turn}/{self.params.splitCount}회 소진"
        if price > 0:
            t = self._excel_targets(price)
            if not t["legs"] and t["dropped"]:
                return f"현금 소진 (${self.cash:,.2f} — 오늘 낼 매수가 없음 · {self.pos.turn}/{self.params.splitCount}회차)"
        return ""

    def _excel_quarter(self, session: str) -> None:
        """무매법 엑셀 방식의 소진 대응 (하루 한 번) — exhaustMode 에 따라 소진 스플릿 또는 쿼터손절."""
        if self.split_budget and self.split_budget.get("session") != session:
            self.split_budget = None            # 지난 세션 것 (재매수를 못 냈다) — 넘기지 않는다
        price = self.last_price or 0.0
        why = self._excel_exhausted(price)
        if not why:
            return
        self.quarter_session = session
        if self.params.exhaustMode == "split":
            self._excel_split(session, price, why)
            return
        before = self.pos.units
        pnl_pct = (price - self.pos.entryPrice) / self.pos.entryPrice * 100.0 if self.pos.entryPrice > 0 else 0.0
        self.last_decision = f"무매법(엑셀) 쿼터손절 — {why} ({pnl_pct:+.2f}%)"
        self.log("WARNING", f"{self.last_decision} · 보유 {before:g}주의 {self.params.quarterCutPct:.0f}% 를 팝니다")
        self._exit_quarter(price, self.last_decision)
        self._persist()

    def _excel_split(self, session: str, price: float, why: str) -> None:
        """소진 스플릿 — 1회분할금만큼(반올림 주수 · 최소 1주)을 지금 팔고, 판 돈을 그날 종가 LOC 재매수 예산으로 둔다.

        평균단가 장부에서 판 주식의 손실은 실현손익으로 빠지고 평단은 그대로다. 종가에 더 싸게 다시 사면
        평단이 그만큼 내려가, 조금만 반등해도 평단 × (1+목표%) 익절선에 닿는다. 회차는 세지 않는다.
        """
        if price <= 0 or self.pos.units < 2:
            return                              # 1주뿐이면 나눠 팔 수 없다 (소수점 매도 불가)
        unit = self._seed() / max(1, self.params.splitCount)
        n = max(1, int(muma_sheet.xround(unit / price)))
        n = min(n, int(self.pos.units) - 1)
        pnl_pct = (price - self.pos.entryPrice) / self.pos.entryPrice * 100.0 if self.pos.entryPrice > 0 else 0.0
        reason = f"무매법(엑셀) 소진 스플릿 매도 — {why} ({pnl_pct:+.2f}%)"
        fee = self.params.feePct / 100.0
        if self.mode == "LIVE":
            if not (self.namuh_account and self.namuh_account.configured):
                return
            self._fills = []
            try:
                res = self._nh_sell(self.coin, n)
            except namuh.NamuhError as e:
                self.log("ERROR", f"소진 스플릿 매도 실패: {e.message}")
                return
            sold = min(float(n), float(res.get("units") or n))
            px = self._fill_avg(price)
            self.log("ORDER", f"소진 스플릿 매도 접수 (주문번호 {res.get('orderId')})")
        else:
            sold, px = float(n), price
        if sold < 1:
            return
        self._book_partial_sell(sold, px, reason, note=(
            f"[소진 스플릿] {sold:g}주 @ ${px:,.2f} 매도 · 종가가 이 가격 이하면 {sold:g}주 LOC 재매수 | {why}"))
        amount = round(sold * px * (1 - fee), 2)
        self.split_budget = {"session": session, "amount": amount, "units": int(sold),
                             "limit": math.floor(amount / sold * 100) / 100, "placed": False}
        self.last_decision = reason
        self._persist()

    def _check_sell_fill(self, final: bool = False) -> None:
        """걸어 둔 지정가 매도의 체결을 장부에 적는다. final=True 면 (장 마감 뒤) 주문을 정리한다."""
        so = self.sell_order
        if not so:
            return
        try:
            f = self.namuh_account.order_fill(so["orderId"])
        except Exception as e:
            first = not so.get("failAt")
            so.setdefault("failAt", time.time())
            if first:
                self.log("WARNING", f"지정가 매도 체결 조회 실패 (주문번호 {so['orderId']}) — "
                                    f"읽힐 때까지 계좌 수량으로 지켜봅니다: {e}")
            f = self._sell_fill_by_account(so, final)
            if f is None:
                return
        else:
            so.pop("failAt", None)
        if f is None:
            if not final:
                return
            # 날이 바뀌어 체결내역에서 못 찾는다 (서비스가 오래 꺼져 있었다) — 계좌 수량으로 본다
            try:
                held = float(self.namuh_account.held_qty(self.coin))
            except Exception as e:
                self.log("WARNING", f"지정가 매도 정리 보류 — 체결내역도 잔고도 읽지 못했습니다: {e}")
                return
            gap = self._sold_by_account(so, held)
            f = {"qty": so["booked"] + gap, "price": so["limit"]}
            if gap >= 1:
                self.log("WARNING", f"지정가 매도 {so['orderId']} 를 체결내역에서 찾지 못해 계좌 수량으로 정산합니다 "
                                    f"({gap:g}주 · 지정가 ${so['limit']:,.2f} 로 적음).")
        new = float(f["qty"]) - float(so.get("booked") or 0.0)
        px = float(f.get("price") or 0.0) or float(so["limit"])
        if new >= 1:
            so["booked"] = float(f["qty"])
            reason = f"무매법(엑셀) 목표 익절 · 지정가 ${so['limit']:,.2f}"
            if new >= self.pos.units - 1e-9:
                if self.pending_orders:
                    self._cancel_pending_loc(f"익절: {reason}")
                self._book_exit(self.pos.units, px, reason)
                # 익절한 날은 새 첫 매수 LOC 를 걸지 않는다 (엑셀: 다음 거래일에 새로 시작)
                from services import market_schedule as ms
                self.loc_session = ms.loc_window()["sessionDate"]
                if self._us_daily():
                    self.buy_session = self._ny_date()
                self.last_decision = f"무매법(엑셀) 지정가 익절 {new:g}주 @ ${px:,.2f}"
            else:
                self._book_partial_sell(new, px, reason, note=(
                    f"지정가 매도 일부 체결 {new:g}주 @ ${px:,.2f} — 남은 {self.pos.units - new:g}주는 "
                    f"주문이 그대로 걸려 있습니다 | 사유: {reason}"))
        done = float(f["qty"]) >= so["units"] - 1e-9 or not self.pos.open
        if not done and not final and namuh.NamuhAccount.is_canceled(f, so["units"]):
            # 앱에서 직접 매매하느라 취소했다 — 잠시 뒤 (남은 수량으로) 다시 건다. 세션당 횟수 제한.
            sess = so.get("session") or ""
            n = self._sell_replaced.get(sess, 0)
            self.sell_order = None
            if n < CANCEL_REPLACE_MAX:
                self._sell_replaced = {sess: n + 1}
                self.sell_session = None
                self._sell_retry_after = time.time() + CANCEL_GRACE_SEC
                self.log("WARNING", f"지정가 매도 {so['orderId']} 가 취소됐습니다 (앱에서 직접 매매한 것으로 보입니다) — "
                                    f"{CANCEL_GRACE_SEC / 60:.0f}분 뒤 다시 겁니다 ({n + 1}/{CANCEL_REPLACE_MAX}).")
            else:
                self.log("WARNING", f"지정가 매도 {so['orderId']} 가 또 취소됐습니다 — 오늘은 더 걸지 않습니다 "
                                    f"(다시 건 횟수 {n}/{CANCEL_REPLACE_MAX}). 다음 세션에 새로 겁니다.")
            self._persist()
            return
        if done or final:
            if not done:
                try:                             # 그날만 유효한 주문이라 이미 없을 수 있다 — 실패해도 된다
                    self.namuh_account.cancel_order(so["orderId"], self.coin)
                except Exception:
                    pass
            self.sell_order = None
        self._persist()

    def _sold_by_account(self, so: Dict[str, Any], held: float) -> float:
        """체결내역 없이 계좌 수량으로 본, 이 매도 주문이 (아직 안 적은 만큼) 더 판 주수.

        계좌에 직접 산 주식이 섞여 있으면 '장부 − 계좌' 로는 안 보인다. 그때는 주문을 낼 때의 계좌 수량에서
        줄어든 만큼으로 보되, 시세가 지정가에 닿은 적이 있을 때만 믿는다 (직접 산 몫을 판 것일 수 있다).
        """
        gap = self.pos.units - held
        before = so.get("acctBefore")
        if before is not None and float(so.get("high") or 0.0) >= float(so["limit"]):
            gap = max(gap, float(before) + self.pos.units - float(so.get("ledgerAt") or 0.0) - held)
        return max(0.0, min(float(so["units"]) - float(so.get("booked") or 0.0), gap))

    def _sell_fill_by_account(self, so: Dict[str, Any], final: bool) -> Optional[Dict[str, Any]]:
        """체결내역 조회가 실패할 때의 대체 확인. 아직 단정할 수 없으면 None.

        장중: 시세가 지정가에 닿았고 남은 수량이 계좌에서 모두 사라졌을 때만 익절로 적는다.
        마감 뒤: SETTLE_RETRY_SEC 동안 다시 조회해 보고, 매수 LOC 정산까지 끝난 뒤 계좌 수량으로 정리한다.
        """
        if final:
            if time.time() - float(so["failAt"]) < SETTLE_RETRY_SEC or self._ripe_loc():
                return None
        elif float(so.get("high") or 0.0) < float(so["limit"]):
            return None
        try:
            held = float(self.namuh_account.held_qty(self.coin))
        except Exception as e:
            self.log("WARNING", f"지정가 매도 확인 보류 — 체결내역도 잔고도 읽지 못했습니다: {e}")
            return None
        booked = float(so.get("booked") or 0.0)
        gap = self._sold_by_account(so, held)
        if not final and gap < float(so["units"]) - booked - 1e-9:
            return None
        if gap >= 1:
            self.log("WARNING", f"지정가 매도 {so['orderId']} 의 체결내역을 읽지 못해 계좌 수량으로 적습니다 "
                                f"({gap:g}주 · 지정가 ${so['limit']:,.2f}). 나무증권 체결내역과 맞는지 확인하세요.")
        return {"qty": booked + gap, "price": so["limit"]}

    def _ripe_loc(self) -> bool:
        """마감이 지났는데 아직 정산하지 않은 매수 LOC 가 있는가."""
        from services import market_schedule as ms
        win = ms.loc_window()
        return any(o.get("session") != win["sessionDate"] or win.get("pastClose") for o in self.pending_orders)

    def _withdraw_sell_order(self, why: str) -> bool:
        """걸어 둔 지정가 매도를 취소하고, 그 사이 체결된 것은 장부에 적는다. 주문이 사라졌으면 True."""
        so = self.sell_order
        if not so:
            return True
        cancel_err = None
        try:
            self.namuh_account.cancel_order(so["orderId"], self.coin)
            self.log("ORDER", f"지정가 매도 취소 ({so['units']:g}주 @ ${so['limit']:,.2f}) — {why}")
        except Exception as e:
            cancel_err = e
        try:
            f = self.namuh_account.order_fill(so["orderId"])
        except Exception:
            f = None
        if f is not None:
            self._check_sell_fill(final=False)          # 그 사이 체결분을 적는다 (다 팔렸으면 주문도 정리된다)
            so = self.sell_order
            if so is None:
                return True
            if cancel_err is None or float(f.get("canceled") or 0) + float(f["qty"]) >= so["units"] - 1e-9:
                self.sell_order = None
                self._persist()
                return True
        elif cancel_err is None:
            self.sell_order = None
            self._persist()
            return True
        self.log("ERROR", f"지정가 매도({so['orderId']}) 취소 실패 — 주문이 살아 있을 수 있어 새 매도를 내지 않습니다: "
                          f"{cancel_err}")
        return False

    def _book_buy(self, qty: float, px: float, reason: str, carry: bool = True, count_turn: bool = True) -> None:
        """체결된 매수를 장부에 적는다 (평단 · 회차 · 현금)."""
        fee = self.params.feePct / 100.0
        invest = qty * px
        u0, p0 = self.pos.units, self.pos.entryPrice
        u_total = u0 + qty
        self.pos.units = u_total
        self.pos.entryPrice = ((u0 * p0) + invest) / u_total if u_total > 0 else px
        self.pos.peakPrice = max(self.pos.peakPrice, px)
        if count_turn:                          # 소진 스플릿 재매수만 붙은 날은 회차를 세지 않는다
            self.pos.turn += 1
        self.pos.totalInvested += invest
        self.cash = max(0.0, self.cash - invest * (1 + fee))
        if not carry:
            self.budget_carryover = 0.0
        self._record_trade("BUY_CHUNK", px, qty, invest, pnl=0.0, return_pct=0.0, reason=reason)
        self.log("BUY", f"[{self.pos.turn}회차 체결] {qty:g}주 @ ${px:,.2f} (${invest:,.2f}) | "
                        f"평단 ${self.pos.entryPrice:,.2f} (총 {u_total:g}주) | {reason}")
        self.last_decision = f"체결 {qty:g}주 @ ${px:,.2f} · 평단 ${self.pos.entryPrice:,.2f}"
        self._persist()

    @_order_locked(buy=True)
    def _place_loc_orders(self, price: float, chunk_budget: float,
                          session: str, reason: str) -> None:
        """마감 전 LOC 접수. 장부는 건드리지 않는다 (체결 전이다)."""
        # 세션 소진 표시는 '판단이 끝났을 때' 만 찍는다.
        #
        # 예전에는 이 함수에 들어오자마자 찍었다. 그래서 잔고 조회가
        # HTTP 429 로 한 번 튕기자 그날 주문을 영영 못 냈다 — 접수 창이
        # 8분이나 남아 있었는데도. 통신 오류처럼 다시 해보면 되는 실패는
        # 세션을 소진하지 않고, 다음 틱에 재시도한다.
        targets = self._loc_targets(price, chunk_budget)

        if not targets:
            self.loc_session = session      # 살 돈이 없다 — 이건 판단이 끝난 것
            self.last_decision = (
                f"LOC 보류 — 가용 예산이 1주 값(${price:,.2f})에 못 미칩니다 "
                f"· 회차 유지 {self.pos.turn}/{self.params.splitCount}")
            self.budget_carryover = min(self.cash, chunk_budget) + self.budget_carryover
            self.log("INFO", self.last_decision)
            self._persist()
            return

        if self.mode != "LIVE":
            # 모의투자는 접수/정산을 흉내 내지 않는다. 종가를 알 수 없으니
            # 현재가로 즉시 체결시킨다 (화면 확인용).
            self._enter_chunk(price, chunk_budget, reason)
            return

        if not (self.namuh_account and self.namuh_account.configured):
            self.log("WARNING", "나무증권 실주문 보류 — API 키가 등록되지 않았습니다.")
            return

        try:
            bal = self.namuh_account.get_balance()
            qty_before = float(bal.get("qtyByTicker", {}).get(self.coin, 0.0))
            hold = (bal.get("holdings") or {}).get(self.coin) or {}
            avg_before = float(hold.get("avgPrice") or 0.0)
        except Exception as e:
            # 아직 아무 주문도 보내지 않았으므로 다시 해도 안전하다. 세션을
            # 소진하지 않되, 매 틱(10초) 두드리지 않도록 간격을 둔다.
            self._loc_retry_after = time.time() + LOC_RETRY_SEC
            self.log("ERROR", f"LOC 접수 전 잔고 조회 실패 — {LOC_RETRY_SEC:.0f}초 뒤 다시 시도합니다: {e}")
            return

        placed = []
        rejected = []
        if self.sell_order and float(self.sell_order.get("limit") or 0) > 0:
            # 나무증권은 같은 종목에 걸린 내 매도보다 비싼 매수를 받지 않는다 (24174) — 매도가 바로 아래로
            cap = round(float(self.sell_order["limit"]) - 0.01, 2)
            for t in targets:
                t["limit"] = min(t["limit"], cap)
        for t in targets:
            try:
                res = self._nh_buy(
                    self.coin, units=t["units"], order_type=namuh.ORD_LOC,
                    limit_price=t["limit"], await_fill=False)
                placed.append({
                    "orderId": res.get("orderId"), "leg": t["leg"],
                    "units": t["units"], "limit": t["limit"],
                    "session": session, "qtyBefore": qty_before,
                    "avgBefore": avg_before, "budget": chunk_budget,
                    "reason": reason,
                })
                self.log("ORDER", f"LOC 접수 {t['leg']} ${t['limit']:,.2f} × {t['units']}주 "
                                  f"(주문번호 {res.get('orderId')})")
            except namuh.NamuhError as e:
                rejected.append(e.message)
                self.log("ERROR", f"LOC 접수 실패 ({t['leg']}): {e.message}")

        # 주문 단계까지 갔으면 성공이든 거부든 **오늘은 여기까지다.**
        #
        # 예전에는 한 다리도 못 내면 창 안에서 다시 시도했다. 그랬더니 모의
        # 계좌가 LOC 자체를 받지 않는 영구 거부(14050 "모의투자 매매유형을
        # 확인하세요")를 6시간 동안 1,647번 두드렸다 — 잔고 조회까지 합쳐
        # 약 3,300번의 호출이다.
        #
        # 게다가 통신 오류로 실패한 경우는 주문이 실제로 나갔는데 응답만 못
        # 받았을 수 있다. 그때 다시 내면 같은 LOC 가 두 번 걸린다. 그래서
        # 주문을 한 번이라도 보냈으면 재시도하지 않는다.
        self.loc_session = session
        if placed:
            self.pending_orders.extend(placed)
            legs = " + ".join(f"{p['leg']} {p['units']}주@${p['limit']:,.2f}" for p in placed)
            self.last_decision = f"LOC 접수 완료 ({legs}) · 마감 동시호가 체결 대기"
        else:
            why = rejected[0] if rejected else "알 수 없는 이유"
            hint = ""
            if namuh.use_mock() and ("14050" in why or "매매유형" in why):
                hint = (" — 모의계좌는 LOC(장마감 지정가)를 받지 않습니다. 원전 LOC 는 "
                        "실계좌에서만 동작합니다. 모의 검증은 '반반 지정가' 모드로 하세요.")
            self.last_decision = f"LOC 접수 거부 · 오늘은 다시 시도하지 않습니다{hint}"
            self.log("WARNING", f"LOC 접수가 거부돼 오늘 세션을 종료합니다: {why}{hint}")
        self._persist()

    @_order_locked(buy=True)
    def _watch_cancels(self) -> None:
        """오늘 걸어 둔 매수 LOC 가 앱에서 취소됐으면, 잠시 뒤 LOC 접수 마감 전까지 같은 주문을 다시 낸다.

        같은 종목을 앱에서 직접 매매하려면 봇 주문을 먼저 취소해야 한다 (나무증권 24174).
        예전에는 그날 봇 매수가 그대로 사라졌다 — 회차가 하루 밀리고, 정산 때야 알았다.
        """
        if not (self.namuh_account and self.namuh_account.configured):
            return
        if self.order_hold or self._stop_requested or self.buy_paused:
            return
        from services import market_schedule as ms
        win = ms.loc_window()
        if not win.get("in"):
            return
        now = time.time()
        cur = [o for o in self.pending_orders if o.get("session") == win["sessionDate"]]
        if not cur:
            return
        due = [o for o in cur if o.get("retryAt") and now >= float(o["retryAt"])]
        if now < self._cancel_check_at and not due:
            return
        if now >= self._cancel_check_at:
            self._cancel_check_at = now + CANCEL_WATCH_SEC
            live = [o for o in cur if not o.get("retryAt") and not o.get("gaveUp")]
            if live:
                try:
                    st = self.namuh_account.order_statuses([o.get("orderId") for o in live])
                except Exception as e:
                    self.log("WARNING", f"봇 LOC 취소 여부 확인 실패 — {CANCEL_WATCH_SEC / 60:.0f}분 뒤 다시 봅니다: {e}")
                    st = {}
                changed = False
                for o in live:
                    try:
                        oid = int(str(o.get("orderId")))
                    except (TypeError, ValueError):
                        continue
                    if not namuh.NamuhAccount.is_canceled(st.get(oid), o.get("units") or 0):
                        continue
                    changed = True
                    n = int(o.get("replaced") or 0)
                    if n >= CANCEL_REPLACE_MAX:
                        o["gaveUp"] = True
                        self.log("WARNING", f"LOC {o.get('leg')} {o.get('units')}주 @${o.get('limit')} (주문번호 {oid}) 가 "
                                            f"또 취소됐습니다 — 오늘은 더 내지 않습니다 ({n}/{CANCEL_REPLACE_MAX}).")
                    else:
                        o["retryAt"] = now + CANCEL_GRACE_SEC
                        self.log("WARNING", f"LOC {o.get('leg')} {o.get('units')}주 @${o.get('limit')} (주문번호 {oid}) 가 "
                                            f"취소됐습니다 (앱에서 직접 매매한 것으로 보입니다) — {CANCEL_GRACE_SEC / 60:.0f}분 뒤 "
                                            f"LOC 접수 마감 전까지 다시 냅니다.")
                if changed:
                    self._persist()
            due = [o for o in cur if o.get("retryAt") and now >= float(o["retryAt"])]
        if not due:
            return
        cap = None
        if self.sell_order and float(self.sell_order.get("limit") or 0) > 0:
            cap = round(float(self.sell_order["limit"]) - 0.01, 2)   # 걸린 매도보다 비싼 매수는 거부된다 (24174)
        for o in due:
            if self.order_hold:
                break                                   # 앞 주문의 결과를 모른다 — 더 내지 않는다
            limit = float(o.get("limit") or 0)
            if cap is not None:
                limit = min(limit, cap)
            try:
                res = self._nh_buy(self.coin, units=o["units"], order_type=namuh.ORD_LOC,
                                   limit_price=limit, await_fill=False)
            except namuh.OrderUnknown:
                break                                   # _nh_buy 가 order_hold 를 걸었다
            except namuh.NamuhError as e:
                o["retryAt"] = now + CANCEL_WATCH_SEC
                self.log("WARNING", f"LOC {o.get('leg')} 다시 내기 실패 — {CANCEL_WATCH_SEC / 60:.0f}분 뒤 다시 해 봅니다 "
                                    f"(앱에 반대 주문이 걸려 있으면 거부됩니다): {e.message}")
                continue
            finally:
                self._fills = []
            old_id = o.get("orderId")
            o["orderId"] = res.get("orderId")
            o["limit"] = limit
            o["replaced"] = int(o.get("replaced") or 0) + 1
            o.pop("retryAt", None)
            self.log("ORDER", f"취소된 LOC 다시 접수 {o.get('leg')} ${limit:,.2f} × {o['units']}주 "
                              f"(주문번호 {old_id} → {o['orderId']} · {o['replaced']}/{CANCEL_REPLACE_MAX})")
        self._persist()

    @_order_locked(buy=False)
    def _cancel_pending_loc(self, why: str) -> None:
        """미체결 LOC 를 거둬들인다.

        이게 없으면 익절로 포지션을 닫은 뒤에도 매수 LOC 가 마감 동시호가에
        체결돼 포지션이 되살아난다. 봇은 다 팔았다고 알고 있는데 계좌에는
        주식이 생긴다 — 거래소 대조가 어긋나고, 아무도 그 주식을 관리하지
        않는다.

        거래소 접수 마감(15:50 ET) 뒤에는 취소가 거부된다. 그때는 취소가
        안 됐다는 사실을 남겨서, 다음 세션 정산이 그 체결을 주워 담게 한다.
        """
        if not self.pending_orders:
            return
        if not (self.namuh_account and self.namuh_account.configured):
            self.pending_orders = []
            return

        left = []
        for o in list(self.pending_orders):
            try:
                self.namuh_account.cancel_order(o.get("orderId"), self.coin)
                self.log("ORDER", f"미체결 LOC 취소 ({o.get('leg')} {o.get('units')}주 "
                                  f"@${o.get('limit')}) — {why}")
            except Exception as e:
                left.append(o)
                self.log("WARNING",
                         f"미체결 LOC 취소 실패 ({o.get('leg')}, 주문번호 {o.get('orderId')}): {e}. "
                         f"거래소 마감 뒤에는 취소되지 않습니다 — 다음 세션에 정산합니다.")
        self.pending_orders = left
        self._persist()

    @_order_locked(buy=False)
    def _settle_pending_loc(self) -> None:
        """지난 세션의 LOC 를 정산한다.

        주문번호마다 체결내역(order_fill)으로 체결 수량 · 체결가를 읽는다. 하나라도 못 읽으면
        예전처럼 잔고 변화로 역산한다 (잔고는 수량과 매입단가를 같이 준다).

            체결가 = (새수량×새평단 − 옛수량×옛평단) ÷ (새수량 − 옛수량)
        """
        if not self.pending_orders:
            return
        from services import market_schedule as ms
        now_session = ms.session_date()
        win = ms.loc_window()
        # 정산은 **장 마감 뒤**다. 접수 창이 닫힌 것(15:48)과 체결된 것
        # (16:00 동시호가)은 다르다. 접수 마감 기준으로 정산하면 12분 일찍
        # 잔고를 보고 '미체결' 로 지운 뒤, 마감에 들어온 물량을 놓친다.
        ripe = [o for o in self.pending_orders
                if o.get("session") != now_session or win.get("pastClose")]
        if not ripe:
            return
        if not (self.namuh_account and self.namuh_account.configured):
            return

        try:
            bal = self.namuh_account.get_balance()
        except Exception as e:
            self.log("WARNING", f"LOC 정산 보류 — 잔고 조회 실패: {e}")
            return

        qty_now = float(bal.get("qtyByTicker", {}).get(self.coin, 0.0))
        hold = (bal.get("holdings") or {}).get(self.coin) or {}
        avg_now = float(hold.get("avgPrice") or 0.0)

        qty_before = float(ripe[0].get("qtyBefore") or 0.0)
        avg_before = float(ripe[0].get("avgBefore") or 0.0)
        budget = float(ripe[0].get("budget") or 0.0)
        excel = any(o.get("mode") == "excel" for o in ripe)
        legs = " + ".join(f"{o['leg']} {o['units']}주@${o['limit']:,.2f}" for o in ripe)
        filled = qty_now - qty_before
        by_order = self._loc_fills(ripe)          # (수량, 체결금액) 또는 None
        if by_order is not None:
            if abs(by_order[0] - filled) > 1e-9:
                self.log("WARNING", f"[LOC 정산] 주문 체결 {by_order[0]:g}주 ≠ 잔고 변화 {filled:g}주 — "
                                    f"주문 체결내역으로 적습니다 (봇 밖의 매매가 있었는지 확인하세요).")
            filled = by_order[0]
        else:
            # 체결내역을 못 읽었다. 잔고 변화를 그대로 믿으면 같은 날 직접 한 매매까지 봇 몫으로 적는다
            # (2026-10-30 SOXL: 봇 LOC 는 앱에서 취소돼 0주였는데, 직접 산 순증 10주를 $55.15 에 산 것으로 적었다
            # — 그날 최저가는 $70.23). 먼저 SETTLE_RETRY_SEC 동안 다시 조회해 보고, 그래도 못 읽으면
            # 종가(LOC 는 종가에 붙는다)에 붙었을 다리 수량을 넘지 않게만 적는다.
            first = self._settle_wait.setdefault(ripe[0].get("session", ""), time.time())
            if time.time() - first < SETTLE_RETRY_SEC:
                if not self._settle_wait_logged:
                    self.log("WARNING", f"[LOC 정산] 주문 체결내역을 읽지 못해 정산을 미룹니다 — "
                                        f"{SETTLE_RETRY_SEC / 60:.0f}분 동안 다시 조회합니다.")
                    self._settle_wait_logged = True
                return
            close_px = float(self.last_price or 0.0)
            could = (sum(int(o.get("units") or 0) for o in ripe if float(o.get("limit") or 0) >= close_px)
                     if close_px > 0 else sum(int(o.get("units") or 0) for o in ripe))
            est = max(0.0, min(filled, float(could)))
            if est < filled and close_px > 0:
                # 잔고가 봇 주문으로 설명되는 것보다 많이 늘었다 — 봇 밖의 매수가 섞였다. 종가로 적는다
                self.log("WARNING", f"[LOC 정산] 체결내역을 끝내 못 읽어 추정합니다 — 잔고 변화 {filled:g}주 중 "
                                    f"종가 ${close_px:,.2f} 에 붙을 수 있던 봇 주문 {could}주까지만 {est:g}주 @ "
                                    f"${close_px:,.2f} 로 적습니다. 나무증권 체결내역과 맞는지 확인하세요.")
                by_order = (est, est * close_px, est)
            else:
                self.log("WARNING", f"[LOC 정산] 체결내역을 끝내 못 읽어 잔고 변화 {est:g}주로 적습니다 "
                                    f"(봇 주문으로 설명되는 수량). 나무증권 체결내역과 맞는지 확인하세요.")
            filled = est
        self._settle_wait.pop(ripe[0].get("session", ""), None)
        self._settle_wait_logged = False

        # 정산했으니 목록에서 뺀다. 실패해도 같은 주문을 두 번 반영하지 않는다.
        self.pending_orders = [o for o in self.pending_orders if o not in ripe]

        if excel and filled < 1:
            if by_order is not None and getattr(self, "_last_canceled", 0):
                # 같은 종목을 앱에서 직접 매매하려면 봇 주문을 먼저 취소해야 한다 (나무증권 24174)
                self.last_decision = f"무매법(엑셀) LOC 가 취소돼 오늘 매수 없음 · 회차 유지 {self.pos.turn}"
                self.log("WARNING", f"[LOC 정산] {legs} — {self._last_canceled}건이 취소됐습니다 (앱에서 직접 "
                                    f"매매하며 취소한 것으로 보입니다). 오늘은 사지 않은 것으로 적습니다.")
            else:
                self.last_decision = f"무매법(엑셀) LOC 미체결 (종가가 모든 상한 위) · 회차 유지 {self.pos.turn}"
                self.log("INFO", f"[LOC 정산] {legs} 미체결 — 종가가 상한을 넘었습니다. 이월 없이 다음 거래일에 다시 냅니다.")
            self._persist()
            return
        if filled < 1:
            # 회차 몫을 이월하지 않는다 (2026-12-19 사용자 결정 · 전에 산 날의 잔돈은 그대로 남는다). 못 산 날은 회차를 세지 않고 넘어가며,
            # 다음 거래일에도 1회분만 낸다 — 엑셀 방식과 같다. 예전에는 회차 몫을 통째로 이월해
            # 미체결이 이어지면 다음 주문이 2배 · 3배로 커졌다 (SOXL 12/17 3주 → 12/18 7주 → 9주 예정).
            self.last_decision = (
                f"LOC 미체결 (종가가 상한 위) · 회차 유지 "
                f"{self.pos.turn}/{self.params.splitCount}")
            self.log("INFO", f"[LOC 정산] {legs} 미체결 — 종가가 상한을 넘었습니다. "
                             f"회차를 소진하지 않고, 이날 몫은 이월 없이 다음 거래일에 1회분을 다시 냅니다.")
            self._persist()
            return

        if by_order is not None and by_order[1] > 0:
            fill_price = by_order[1] / filled
        elif filled > 0 and qty_now > 0:
            fill_price = ((qty_now * avg_now) - (qty_before * avg_before)) / filled
            close_px = float(self.last_price or 0.0)
            if close_px > 0 and not (0.8 * close_px <= fill_price <= 1.2 * close_px):
                # 역산값이 종가와 동떨어졌다 (같은 날 봇 밖의 매매가 평단을 흔들었다) — LOC 는 종가에 붙는다
                self.log("WARNING", f"[LOC 정산] 역산 체결가 ${fill_price:,.2f} 가 종가 ${close_px:,.2f} 와 "
                                    f"동떨어져 종가로 적습니다.")
                fill_price = close_px
        else:
            fill_price = self.last_price or self.pos.entryPrice
        if fill_price <= 0:
            fill_price = self.last_price or self.pos.entryPrice

        fee = self.params.feePct / 100.0
        invest = filled * fill_price
        spent = invest * (1 + fee)

        u0, p0 = self.pos.units, self.pos.entryPrice
        u_total = u0 + filled
        self.pos.units = u_total
        self.pos.entryPrice = ((u0 * p0) + invest) / u_total if u_total > 0 else fill_price
        self.pos.peakPrice = max(self.pos.peakPrice, fill_price)
        # 소진 스플릿 재매수만 붙은 날은 회차를 세지 않는다 (체결내역이 없으면 주문 구성으로 본다)
        split_only = (by_order[2] < 1) if by_order is not None else all(o.get("split") for o in ripe)
        if not (excel and split_only):
            self.pos.turn += 1
        self.pos.totalInvested += invest
        if excel:
            self.budget_carryover = 0.0           # 엑셀은 1회분할금이 고정이라 남은 돈을 넘기지 않는다
        else:
            # 산 날의 잔돈만, 1주 값까지만 넘긴다 (2026-12-22 사용자 결정)
            left = min(self.cash, budget) + self.budget_carryover - spent
            self.budget_carryover = max(0.0, min(left, fill_price))
        self.cash = max(0.0, self.cash - spent)

        reason = ripe[0].get("reason") or "LOC 체결"
        self._record_trade("BUY_CHUNK", fill_price, filled, invest,
                           pnl=0.0, return_pct=0.0, reason=reason)
        self.log("BUY", f"[{self.pos.turn}/{self.params.splitCount}회차 LOC 체결] "
                        f"{legs} → {filled:.0f}주 @ ${fill_price:,.2f} (${invest:,.2f}) | "
                        f"평단 ${self.pos.entryPrice:,.2f} (총 {u_total:.0f}주) | 사유: {reason}")
        self.last_decision = (f"LOC 체결 {filled:.0f}주 @ ${fill_price:,.2f} · "
                              f"평단 ${self.pos.entryPrice:,.2f}")
        self._persist()

    def _loc_fills(self, orders: List[Dict[str, Any]]) -> Optional[Tuple[float, float, float]]:
        """주문들의 체결 (수량 합, 체결금액 합, 소진 스플릿 재매수가 아닌 수량). 하나라도 못 읽으면 None."""
        qty = amt = regular = 0.0
        self._last_canceled = 0
        for o in orders:
            oid = o.get("orderId")
            if not oid or str(oid).startswith(("UNKNOWN", "MOCK")):
                return None
            try:
                f = self.namuh_account.order_fill(oid)
            except Exception as e:
                self.log("WARNING", f"[LOC 정산] 주문 {oid} 체결내역 조회 실패 — 잔고로 정산합니다: {e}")
                return None
            if f is None:
                return None
            qty += f["qty"]
            amt += f["qty"] * f["price"]
            if f.get("canceledBy") or (float(f.get("canceled") or 0) > 0 and f["qty"] <= 0):
                self._last_canceled += 1
            if not o.get("split"):
                regular += f["qty"]
        return qty, amt, regular

    def _skip_turn(self, price: float, total_budget: float, chased: bool,
                   where: str, limit_desc: str, note: str = "") -> None:
        """이번 봉에 못 샀을 때의 처리. **회차(T)는 올리지 않는다.**

        라오어에서 회차는 '몇 번 샀는가' 다. 평단과 분할 소진, 쿼터매도 발동
        시점이 전부 이 값에 걸려 있다. 예전에는 미체결에도 turn 을 올려서,
        평단 +5~12% 구간(익절선엔 못 미치고 상한선은 넘는 구간)에 머물면
        **한 주도 안 사고 40회를 다 태운 뒤 수익 중인 포지션을 쿼터매도**
        했다 (실측: 9회 시도 0주 매수, turn 10/10).

        이월금도 두 경우를 갈라야 한다.

        - chased=True (종가가 상한선 위) : 그냥 안 산 것이다. 배정액은
          현금에서 빠진 적이 없으니 다음 봉에 그대로 다시 배정된다.
          여기서 이월금에 더하면 안 산 돈을 눈덩이처럼 쌓아, 나중에 한 번에
          지르게 된다.
        - chased=False (1주 값에 못 미치는 잔돈) : 이건 진짜 이월이다.
          모아야 언젠가 1주가 된다.
        """
        if chased:
            head = f"{where} 미체결"
            detail = (note or (f"종가 ${price:,.2f} > {limit_desc} — 추격매수 방지"
                               if limit_desc else "미체결"))
            self.last_decision = (
                f"{head} ({detail}) · 회차 유지 {self.pos.turn}/{self.params.splitCount}")
            self.log("INFO", f"[{self.pos.turn}/{self.params.splitCount}회차 {head}] {detail} "
                             f"— 회차를 소진하지 않고 다음 봉에 다시 시도합니다.")
        else:
            self.budget_carryover = total_budget
            self.last_decision = (
                f"1주 미만 예산 이월 (${self.budget_carryover:,.2f} 누적, 주가 ${price:,.2f}) · "
                f"회차 유지 {self.pos.turn}/{self.params.splitCount}")
            self.log("INFO", f"[{self.pos.turn}/{self.params.splitCount}회차 {where} 이월] "
                             f"주가(${price:,.2f}) 대비 가용 예산(${total_budget:,.2f})이 1주 미만 "
                             f"— ${self.budget_carryover:,.2f} 를 다음 봉으로 이월합니다 (회차 유지).")
        self._persist()

    @_order_locked(buy=True)
    def _enter_chunk(self, price: float, invest_krw: float, reason: str):
        """라오어 무한매수 분할 매수 (원조 반반 매수 · 미국주식 정수 1주 · 잔돈 이월).

        라오어 원전은 LOC(장마감 지정가)를 쓰지만, 이 봇은 봉마다 현재가를
        보고 그 자리에서 판단한다. LOC 는 마감 동시호가에만 붙어서 6초
        체결 확인을 통과하지 못하고, 그 사이 주문은 거래소에 살아 있어
        봉마다 주문이 쌓인다. 그래서 **평단(또는 평단+5%)을 상한으로 건
        지정가**를 쓴다. 현재가가 이미 상한 아래일 때만 주문하므로 즉시
        체결되고, '상한 위로는 안 산다' 는 보장은 그대로다.
        """
        fee = self.params.feePct / 100.0

        if self.currency == "USD":
            cost_per_share = price * (1 + fee)
            # 배정액 + 이전 회차 잔돈 이월금
            allocated_budget = min(self.cash, invest_krw)
            total_budget = allocated_budget + self.budget_carryover

            # 반반 매수 모드 판정 (이미 1회차 이상 보유 중)
            if self.pos.open and self.params.locMode in ("half_half", "half_half_now"):
                avg_price = self.pos.entryPrice
                half_count = self.params.splitCount // 2

                if self.pos.turn <= half_count:
                    # ── [전반전 T <= N/2]: 0.5회 평단 상한 + 0.5회 평단*1.05 상한 ──
                    loc_a_price = avg_price
                    loc_b_price = round(avg_price * 1.05, 2)
                    half_budget = total_budget / 2.0

                    units_a = 0
                    units_b = 0
                    spent_a = 0.0
                    spent_b = 0.0

                    # A 주문 판정: 종가 <= 평단가
                    if price <= loc_a_price:
                        units_a = int(half_budget // cost_per_share)
                        spent_a = units_a * cost_per_share

                    # B 주문 판정: 종가 <= 평단가 * 1.05
                    if price <= loc_b_price:
                        units_b = int(half_budget // cost_per_share)
                        spent_b = units_b * cost_per_share

                    # 소액 자본 단주 방어: 50/50 분할로 각각은 0주이나 전체 예산으로는 1주 매수 가능한 경우
                    if units_a == 0 and units_b == 0 and total_budget >= cost_per_share:
                        if price <= loc_a_price:
                            units_a = 1
                            spent_a = cost_per_share
                        elif price <= loc_b_price:
                            units_b = 1
                            spent_b = cost_per_share

                    total_units_to_buy = units_a + units_b
                    actual_spent = spent_a + spent_b

                    if total_units_to_buy < 1:
                        self._skip_turn(
                            price, total_budget,
                            chased=(price > loc_b_price),
                            where="전반전 반반 지정가",
                            limit_desc=f"평단+5%(${loc_b_price:,.2f})")
                        return

                    fill_desc = []
                    if units_a > 0:
                        fill_desc.append(f"평단상한 {units_a}주")
                    if units_b > 0:
                        fill_desc.append(f"평단+5%상한 {units_b}주")
                    fill_summary = " + ".join(fill_desc)

                    if self.mode == "LIVE":
                        if not (self.namuh_account and self.namuh_account.configured):
                            self.log("WARNING", "나무증권 실주문 보류 — 나무증권 API 키가 등록되지 않았습니다.")
                            return
                        # 두 다리는 **상한이 다르다**. 한 건으로 합쳐 보내면
                        # 그 차이가 사라지고, 예전처럼 지정가를 안 실으면
                        # 시장가가 되어 평단 위로도 사버린다. 각자 낸다.
                        filled = 0
                        self._fills = []
                        for _leg_name, _leg_units, _leg_limit in (
                                ("평단", units_a, loc_a_price),
                                ("평단+5%", units_b, loc_b_price)):
                            if _leg_units < 1:
                                continue
                            if self.order_hold:
                                # 앞 다리의 결과를 모른다 — 다음 다리의 체결 확인이 앞 다리의 늦은
                                # 체결을 자기 것으로 셀 수 있어 내지 않는다
                                break
                            try:
                                res = self._nh_buy(
                                    self.coin, amount_usd=_leg_units * cost_per_share,
                                    units=_leg_units, order_type=namuh.ORD_LIMIT,
                                    limit_price=_leg_limit)
                                _ru = res.get("units")
                                _got = int(_ru) if _ru is not None else _leg_units
                                filled += max(0, _got)
                                self.log("ORDER",
                                         f"나무증권 실주문 {_leg_name} 지정가 ${_leg_limit:,.2f} "
                                         f"{_got}주 체결 (주문번호 {res.get('orderId')})")
                            except namuh.NamuhError as e:
                                # 한 다리가 실패해도 다른 다리 체결분은 살린다.
                                self.log("ERROR",
                                         f"나무증권 실주문 {_leg_name} 다리 실패: {e.message}")
                        if filled < 1:
                            self._skip_turn(price, total_budget, chased=True,
                                            where="전반전 반반 지정가", limit_desc="",
                                            note="체결 수량 0주")
                            return
                        # 요청과 체결이 다르면 **체결분으로** 정산한다. 가격은 실제 체결가.
                        total_units_to_buy = filled
                        price = self._fill_avg(price)
                        actual_spent = total_units_to_buy * price * (1 + fee)

                    # 장부는 주문이 확정된 뒤에 움직인다. 이 두 줄이 주문보다
                    # 앞에 있으면, 주문이 거부돼 return 하는 순간 현금만 줄고
                    # 주식은 늘지 않는다 (실측: 한 번에 $294 증발).
                    self.budget_carryover = max(0.0, total_budget - actual_spent)
                    self.cash = max(0.0, self.cash - actual_spent)

                    new_units = float(total_units_to_buy)
                    invest = new_units * price

                else:
                    # ── [후반전 T > N/2]: 1.0회 전액 평단 상한 집중 ──
                    loc_price = avg_price
                    if price > loc_price:
                        self._skip_turn(price, total_budget, chased=True,
                                        where="후반전 평단 상한",
                                        limit_desc=f"평단(${loc_price:,.2f})")
                        return

                    units_to_buy = int(total_budget // cost_per_share)
                    if units_to_buy < 1:
                        self._skip_turn(price, total_budget, chased=False,
                                        where="후반전 평단 상한", limit_desc="")
                        return

                    new_units = float(units_to_buy)

                    if self.mode == "LIVE":
                        if not (self.namuh_account and self.namuh_account.configured):
                            self.log("WARNING", "나무증권 실주문 보류 — 나무증권 API 키가 등록되지 않았습니다.")
                            return
                        self._fills = []
                        try:
                            res = self._nh_buy(
                                self.coin, amount_usd=new_units * cost_per_share,
                                units=units_to_buy, order_type=namuh.ORD_LIMIT,
                                limit_price=loc_price)
                            _ru = res.get("units")
                            new_units = float(_ru) if _ru is not None else new_units
                            self.log("ORDER", f"나무증권 실주문 후반전 평단 지정가 ${loc_price:,.2f} 매수 접수 (주문번호 {res.get('orderId')})")
                        except namuh.NamuhError as e:
                            self.log("ERROR", f"나무증권 실주문 후반전 평단 지정가 매수 실패: {e.message}")
                            return
                        price = self._fill_avg(price)
                        if new_units < 1:
                            self._skip_turn(price, total_budget, chased=True,
                                            where="후반전 평단 상한", limit_desc="",
                                            note="체결 수량 0주")
                            return

                    # 장부는 주문이 확정된 뒤에, 실제 체결 수량으로 움직인다.
                    spent_total = new_units * price * (1 + fee)
                    invest = new_units * price
                    self.budget_carryover = max(0.0, total_budget - spent_total)
                    self.cash = max(0.0, self.cash - spent_total)

            else:
                # 1회차 첫 매수이거나 단일 매수(single) 모드
                units_to_buy = int(total_budget // cost_per_share)
                if units_to_buy < 1:
                    self._skip_turn(price, total_budget, chased=False,
                                    where="분할 매수", limit_desc="")
                    return

                new_units = float(units_to_buy)

                if self.mode == "LIVE":
                    if not (self.namuh_account and self.namuh_account.configured):
                        self.log("WARNING", "나무증권 실주문 보류 — 나무증권 API 키가 등록되지 않았습니다.")
                        return
                    self._fills = []
                    try:
                        res = self._nh_buy(self.coin, amount_usd=new_units * cost_per_share, units=units_to_buy)
                        _ru = res.get("units")
                        new_units = float(_ru) if _ru is not None else new_units
                        self.log("ORDER", f"나무증권 실주문 매수 접수 (주문번호 {res.get('orderId')})")
                    except namuh.NamuhError as e:
                        self.log("ERROR", f"나무증권 실주문 분할 매수 실패: {e.message}")
                        return
                    price = self._fill_avg(price)
                    if new_units < 1:
                        self._skip_turn(price, total_budget, chased=True,
                                        where="분할 매수", limit_desc="",
                                        note="체결 수량 0주")
                        return

                # 장부는 주문이 확정된 뒤에, 실제 체결 수량으로 움직인다.
                spent_total = new_units * price * (1 + fee)
                invest = new_units * price
                self.budget_carryover = max(0.0, total_budget - spent_total)
                self.cash = max(0.0, self.cash - spent_total)

        u0 = self.pos.units
        p0 = self.pos.entryPrice
        u_total = u0 + new_units
        p_avg = (u0 * p0 + new_units * price) / u_total if u_total > 0 else price

        self.pos.units = u_total
        self.pos.entryPrice = p_avg
        self.pos.peakPrice = max(self.pos.peakPrice, price)
        self.pos.turn += 1
        self.pos.totalInvested += invest

        self._record_trade("BUY_CHUNK", price, new_units, invest, pnl=0.0, return_pct=0.0, reason=reason)
        p_str = f"{price:,.2f}$" if self.currency == "USD" else f"{price:,.0f}원"
        inv_str = f"{invest:,.2f}$" if self.currency == "USD" else f"{invest:,.0f}원"
        avg_str = f"{p_avg:,.2f}$" if self.currency == "USD" else f"{p_avg:,.0f}원"
        carry_note = f" (잔돈 이월금 ${self.budget_carryover:,.2f})" if self.currency == "USD" and self.budget_carryover > 0 else ""
        self.log("BUY", f"[{self.pos.turn}/{self.params.splitCount}회차 분할매수] {new_units:.4f} {self.coin} @ {p_str} "
                        f"({inv_str}) | 평단가 {avg_str} (총 {u_total:.4f} {self.coin}){carry_note} | 사유: {reason}")
        self._persist()

    @_order_locked(buy=False)
    def _exit(self, price: float, reason: str):
        # 걸어 둔 지정가 매도가 있으면 먼저 거둬들인다 — 주식이 그 주문에 묶여 있어 새 매도가 거부되고,
        # 둘 다 살아 있으면 두 번 팔린다. 못 거둬들이면 이번에는 팔지 않는다.
        if self.mode == "LIVE" and self.sell_order:
            if not self._withdraw_sell_order(f"청산: {reason}"):
                return
        units = self.pos.units
        if units <= 0:
            return
        # 파는 순간, 살아 있는 매수 LOC 를 먼저 거둬들인다. 안 그러면
        # 마감 동시호가에 체결돼 방금 비운 포지션이 되살아난다.
        if self.mode == "LIVE" and self.pending_orders:
            self._cancel_pending_loc(f"청산: {reason}")
        fee = self.params.feePct / 100.0

        if self.mode == "LIVE":
            if self.broker == "namuh":
                if not (self.namuh_account and self.namuh_account.configured):
                    self.log("WARNING", "나무증권 실주문 보류 — 나무증권 API 키가 등록되지 않았습니다.")
                    return
                self._fills = []
                try:
                    res = self._nh_sell(self.coin, units)
                    self.log("ORDER", f"나무증권 실주문 매도 접수 (주문번호 {res.get('orderId')})")
                except namuh.NamuhError as e:
                    self.log("ERROR", f"나무증권 실주문 매도 실패: {e.message}")
                    return
                price = self._fill_avg(price)
                sold = float(res.get("units") or units)
                if sold < units - 1e-9:
                    # 일부만 팔렸다(계좌가 장부보다 적었거나 부분 체결). 판 만큼만 장부에서 덜고,
                    # 남은 것은 다음 판단에서 다시 판다. 예전에는 전부 판 것으로 적었다.
                    self._book_partial_sell(sold, price, reason)
                    return

        self._book_exit(units, price, reason)

    def _book_exit(self, units: float, price: float, reason: str) -> None:
        """전량 매도 체결을 장부에 적는다 (손익 · 현금 · 포지션 비움)."""
        fee = self.params.feePct / 100.0
        proceeds = units * price * (1 - fee)
        # 원가는 '실제로 쓴 원화'(totalInvested)다. units x entryPrice 로 잡으면
        # 매수 수수료가 빠져 손익이 그만큼 과대 계상된다.
        # 실측: 100만원 매수 후 즉시 매도 → 현금은 -800원인데 손익은 -400원.
        cost = self.pos.totalInvested if self.pos.totalInvested > 0 else units * self.pos.entryPrice
        pnl = proceeds - cost
        pnl_pct = (price - self.pos.entryPrice) / self.pos.entryPrice * 100 if self.pos.entryPrice > 0 else 0.0

        self.cash += proceeds
        self.realized_pnl += pnl
        self.total_trades += 1
        if pnl > 0:
            self.winning_trades += 1
        self._record_trade("SELL", price, units, proceeds, pnl=pnl, return_pct=pnl_pct, reason=reason)
        self.pos = Position()
        self.budget_carryover = 0.0
        self.loc_session = None

        p_str = f"{price:,.2f}$" if self.currency == "USD" else f"{price:,.0f}원"
        pnl_str = f"{pnl:+,.2f}$" if self.currency == "USD" else f"{pnl:+,.0f}원"
        if self.params.compoundProfit and (self.params.raoerVersion == "v1" or self._excel()) and self.cash > 0:
            before = self._seed()
            self.seed_krw = round(self.cash, 2)
            self.log("INFO", f"복리: 운용자본 {before:,.2f} → {self.seed_krw:,.2f} "
                             f"(1회분할금 {before / self.params.splitCount:,.2f} → {self.seed_krw / self.params.splitCount:,.2f})")
        self.log("SELL", f"전량 매도 {units:.4f} {self.coin} @ {p_str} | "
                         f"손익 {pnl_str} ({pnl_pct:+.2f}%) | 사유: {reason}")
        self._cycle_ended()
        self._persist()

    def _book_partial_sell(self, sold: float, price: float, reason: str, note: str = "") -> None:
        """전량 매도가 일부만 체결됐을 때 — 판 만큼만 장부에서 덜어낸다 (회차는 그대로)."""
        fee = self.params.feePct / 100.0
        proceeds = sold * price * (1 - fee)
        ratio = (sold / self.pos.units) if self.pos.units > 0 else 1.0
        cost = (self.pos.totalInvested * ratio) if self.pos.totalInvested > 0 else sold * self.pos.entryPrice
        self.pos.totalInvested = max(0.0, self.pos.totalInvested - cost)
        pnl = proceeds - cost
        pnl_pct = (price - self.pos.entryPrice) / self.pos.entryPrice * 100.0 if self.pos.entryPrice > 0 else 0.0
        self.pos.units = max(0.0, self.pos.units - sold)
        self.cash += proceeds
        self.realized_pnl += pnl
        self.total_trades += 1
        if pnl > 0:
            self.winning_trades += 1
        self._record_trade("SELL_PARTIAL", price, sold, proceeds, pnl=pnl, return_pct=pnl_pct, reason=reason)
        self.log("WARNING", note or (f"전량 매도 중 {sold:g}주만 팔렸습니다 @ ${price:,.2f} · 손익 {pnl:+,.2f}$ — "
                                     f"남은 {self.pos.units:g}주는 다음 판단에서 다시 팝니다 | 사유: {reason}"))
        if self.pos.units <= 1e-9:
            self.pos = Position()
            self.budget_carryover = 0.0
            self.loc_session = None
            self._cycle_ended()
        self._persist()

    @_order_locked(buy=False)
    def _exit_quarter(self, price: float, reason: str):
        """라오어 무한매수 소진 시 25% 쿼터 매도 방어 (미국 주식은 정수 1주 단위)."""
        # 걸어 둔 지정가 매도가 주식을 묶고 있으면 쿼터 매도가 거부된다 — 먼저 거둬들인다
        if self.mode == "LIVE" and self.sell_order:
            if not self._withdraw_sell_order(f"쿼터 매도: {reason}"):
                return
            if not self.pos.open:
                return
        cut_ratio = self.params.quarterCutPct / 100.0
        if self.currency == "USD":
            units_to_sell = float(max(1, int(round(self.pos.units * cut_ratio))))
            if units_to_sell > self.pos.units:
                units_to_sell = self.pos.units
        else:
            units_to_sell = self.pos.units * cut_ratio

        if units_to_sell <= 0:
            return
        fee = self.params.feePct / 100.0

        if self.mode == "LIVE":
            if self.broker == "namuh":
                if not (self.namuh_account and self.namuh_account.configured):
                    self.log("WARNING", "나무증권 실주문 보류 — 나무증권 API 키가 등록되지 않았습니다.")
                    return
                self._fills = []
                try:
                    res = self._nh_sell(self.coin, units_to_sell)
                    self.log("ORDER", f"나무증권 실주문 쿼터 매도 접수 (주문번호 {res.get('orderId')})")
                except namuh.NamuhError as e:
                    self.log("ERROR", f"나무증권 실주문 쿼터 매도 실패: {e.message}")
                    return
                price = self._fill_avg(price)
                units_to_sell = min(units_to_sell, float(res.get("units") or units_to_sell))

        proceeds = units_to_sell * price * (1 - fee)
        # 판 비율만큼 원가도 덜어낸다. 남은 포지션의 원가가 부풀지 않게 한다.
        sold_ratio = (units_to_sell / self.pos.units) if self.pos.units > 0 else 1.0
        cost = (self.pos.totalInvested * sold_ratio) if self.pos.totalInvested > 0 \
               else units_to_sell * self.pos.entryPrice
        self.pos.totalInvested = max(0.0, self.pos.totalInvested - cost)
        pnl = proceeds - cost
        pnl_pct = (price - self.pos.entryPrice) / self.pos.entryPrice * 100.0 if self.pos.entryPrice > 0 else 0.0

        self.pos.units -= units_to_sell
        turns_rolled_back = max(1, int(self.params.splitCount * cut_ratio))
        self.pos.turn = max(1, self.pos.turn - turns_rolled_back)
        if self.pos.units <= 1e-9:
            self.pos = Position()               # 1주를 들고 쿼터손절하면 전부 판 것이다
        self.cash += proceeds
        self.realized_pnl += pnl
        self.total_trades += 1
        if pnl > 0:
            self.winning_trades += 1

        self._record_trade("SELL_QUARTER", price, units_to_sell, proceeds, pnl=pnl, return_pct=pnl_pct, reason=reason)
        ver_tag = "[V4 리버스 모드 방어] " if self.params.raoerVersion == "v4" else "[쿼터매도 방어] "
        p_str = f"{price:,.2f}$" if self.currency == "USD" else f"{price:,.0f}원"
        proc_str = f"{proceeds:,.2f}$" if self.currency == "USD" else f"{proceeds:,.0f}원"
        pnl_str = f"{pnl:+,.2f}$" if self.currency == "USD" else f"{pnl:+,.0f}원"
        self.log("SELL", f"{ver_tag}{units_to_sell:.4f} {self.coin} 매도 ({proc_str} 확보) | "
                         f"손익 {pnl_str} ({pnl_pct:+.2f}%) | 회차 조정: T={self.pos.turn} | 사유: {reason}")
        self._persist()

    def snapshot(self) -> Dict[str, Any]:
        """디스크에 저장할 최소 상태. 로그와 지표는 저장하지 않는다(재계산 가능)."""
        return {
            "botId": self.bot_id, "coin": self.coin, "interval": self.interval,
            "mode": self.mode, "initialKrw": self.initial_krw, "seedKrw": self.seed_krw,
            "broker": self.broker, "market": self.market, "currency": self.currency,
            "params": self.params.to_dict(),
            "cash": self.cash,
            "budgetCarryover": round(self.budget_carryover, 2),
            "carryRule": CARRY_RULE,
            "pendingOrders": list(self.pending_orders),
            "sellOrder": dict(self.sell_order) if self.sell_order else None,
            "sellSession": self.sell_session,
            "buyPaused": self.buy_paused,
            "stopAfterCycle": self.stop_after_cycle,
            "ledgerGap": self.ledger_gap,
            "quarterSession": self.quarter_session,
            "splitBudget": self.split_budget,
            "locSession": self.loc_session,
            "orderHold": self.order_hold,
            "inflightOrder": self._inflight,
            "units": self.pos.units, "entryPrice": self.pos.entryPrice,
            "peakPrice": self.pos.peakPrice,
            "turn": self.pos.turn,
            "totalInvested": self.pos.totalInvested,
            "realizedPnl": self.realized_pnl,
            "totalTrades": self.total_trades, "winningTrades": self.winning_trades,
            "tradeHistory": self.trade_history,
            "createdAt": self.created_at, "wasRunning": self.is_running,
            # 마지막으로 회차를 소비한 봉. 이걸 저장하지 않으면 재시작할 때마다
            # '새 봉' 으로 보여 즉시 한 회차를 더 산다. 실측: 오늘 배포로 12번
            # 재시작했더니 6시간봉 봇이 8시간 만에 T1 → T19 까지 갔다.
            "lastBarTime": self._last_bar_time,
            "buySession": self.buy_session,
        }

    @classmethod
    def restore(cls, d: Dict[str, Any],
                account: Any = None,
                namuh_account: Optional[namuh.NamuhAccount] = None) -> "TradingBot":
        bot = cls(d["botId"], d["coin"], d["interval"], d["mode"],
                  float(d["initialKrw"]), StrategyParams.from_dict(d.get("params")),
                  namuh_account=namuh_account)
        bot.cash = float(d.get("cash", d["initialKrw"]))
        bot.budget_carryover = float(d.get("budgetCarryover", 0.0))
        if (d.get("carryRule") != CARRY_RULE and bot.broker == "namuh"
                and bot.params.locMode == "half_half" and bot.budget_carryover > 0):
            old = bot.budget_carryover
            bot.budget_carryover = 0.0
            bot.log("INFO", f"미체결 이월 규칙이 '미체결 몫은 이월 없음' 으로 바뀌어 쌓인 이월 ${old:,.2f} 를 정리합니다 "
                            f"(돈은 봇 현금에 그대로 있습니다 · 다음 매수는 1회분).")
        bot.seed_krw = float(d["seedKrw"]) if d.get("seedKrw") else None
        # 취소 API 가 없어 봇이 꺼져도 주문은 거래소에 살아 있다.
        # 이 두 줄을 빼먹으면 재시작 뒤 같은 세션에 주문을 또 내고,
        # 이미 체결된 것을 영영 정산하지 못한다.
        bot.pending_orders = list(d.get("pendingOrders") or [])
        bot.sell_order = d.get("sellOrder") or None
        bot.sell_session = d.get("sellSession")
        bot.buy_paused = bool(d.get("buyPaused", False))
        bot.stop_after_cycle = bool(d.get("stopAfterCycle", False))
        bot.ledger_gap = d.get("ledgerGap")
        bot.quarter_session = d.get("quarterSession")
        bot.split_budget = d.get("splitBudget") or None
        bot.loc_session = d.get("locSession")
        bot.order_hold = d.get("orderHold")
        if d.get("inflightOrder") and not bot.order_hold:
            # 주문을 보내던 중에 프로세스가 내려갔다(배포 재시작 · 장애). 체결됐는지 모른다.
            f = d["inflightOrder"]
            bot.order_hold = {**f, "message": "재시작될 때 주문을 처리하던 중이었습니다 — 체결 여부를 계좌로 "
                                             "확인할 때까지 새 주문을 내지 않습니다."}
        lbt = d.get("lastBarTime")
        bot._last_bar_time = int(lbt) if lbt else None
        bot.buy_session = d.get("buySession")
        if not bot.buy_session and lbt and bot._us_daily():
            # 이 필드가 생기기 전의 봇: 마지막으로 소비한 일봉의 뉴욕 날짜로 잡는다
            bot.buy_session = datetime.fromtimestamp(int(lbt) / 1000, ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
        # 이 값이 없던 시절에 저장된 봇: 이미 포지션을 들고 있다면 어느 봉에서
        # 샀는지 알 수 없다. 그 경우 첫 판단에서 현재 봉을 '이미 소비했다' 로
        # 잡아 중복 매수를 막는다. 포지션이 없으면 새로 시작해도 되므로 둔다.
        bot._adopt_bar_on_start = (lbt is None and float(d.get("units", 0.0)) > 0)
        bot.pos = Position(units=float(d.get("units", 0.0)),
                           entryPrice=float(d.get("entryPrice", 0.0)),
                           peakPrice=float(d.get("peakPrice", 0.0)),
                           turn=int(d.get("turn", 0)),
                           totalInvested=float(d.get("totalInvested", 0.0)),
                           )
        bot.realized_pnl = float(d.get("realizedPnl", 0.0))
        bot.total_trades = int(d.get("totalTrades", 0))
        bot.winning_trades = int(d.get("winningTrades", 0))
        bot.trade_history = list(d.get("tradeHistory", []))
        bot.created_at = d.get("createdAt", bot.created_at)
        return bot

    # ── 상태 ──
    def _outlook(self, price: float) -> Optional[Dict[str, Any]]:
        """40회 소진 미리 보기. 기준일은 마지막으로 끝난 미국장 — 오늘 장 정산 전이면 전날 (반일장은 13:05 ET 정산)."""
        try:
            from services import market_schedule as ms
            win = ms.loc_window()
            last_session = date.fromisoformat(win["sessionDate"])
            if not win.get("pastClose"):
                last_session -= timedelta(days=1)
            pnl = (price - self.pos.entryPrice) / self.pos.entryPrice * 100.0 \
                if self.pos.open and self.pos.entryPrice > 0 and price > 0 else None
            hist = list(self.trade_history)          # 락을 잡지 않는다 — 상태 조회가 봇 락을 기다리지 않게
            return outlook.outlook(self.pos.turn, self.params.splitCount, pnl,
                                   outlook.cycle_start(hist), today=last_session)
        except Exception as e:                       # 미리 보기 때문에 상태 조회가 깨지면 안 된다
            logger.warning(f"[{self.bot_id}] 소진 미리 보기 계산 실패: {e}")
            return None

    def status(self) -> Dict[str, Any]:
        price = self.last_price or self.pos.entryPrice
        equity = self.cash + self.pos.units * price
        unreal = (price - self.pos.entryPrice) * self.pos.units if self.pos.open else 0.0

        fx_rate = 1.0
        equity_krw_conv = equity
        cash_krw_conv = self.cash
        inv_krw_conv = self.pos.totalInvested
        unreal_krw_conv = unreal
        realized_krw_conv = self.realized_pnl

        if self.currency == "USD":
            try:
                from services.fx import get_official_fx
                fx_info = get_official_fx()
                fx_rate = float(fx_info.get("rate") or 1380.0)
            except Exception:
                fx_rate = 1380.0
            equity_krw_conv = round(equity * fx_rate, 0)
            cash_krw_conv = round(self.cash * fx_rate, 0)
            inv_krw_conv = round(self.pos.totalInvested * fx_rate, 0)
            unreal_krw_conv = round(unreal * fx_rate, 0)
            realized_krw_conv = round(self.realized_pnl * fx_rate, 0)

        return {
            "botId": self.bot_id,
            "coin": self.coin,
            "coinName": self.coin_name,
            "broker": self.broker,
            "market": self.market,
            "currency": self.currency,
            "currSymbol": self.curr_symbol,
            "interval": self.interval,
            "mode": self.mode,
            "strategyType": self.params.strategyType,
            "raoerVersion": self.params.raoerVersion,
            "turn": self.pos.turn,
            "splitCount": self.params.splitCount,
            "targetProfitPct": self.params.targetProfitPct,
            "isRunning": self.is_running,
            "createdAt": self.created_at,
            "initialKrw": round(self.initial_krw, 2 if self.currency == "USD" else 0),
            "seedKrw": round(self._seed(), 2),
            "buyPaused": self.buy_paused,
            "stopAfterCycle": self.stop_after_cycle,
            "ledgerGap": self.ledger_gap,
            "orderPreview": self._order_preview(price) if self.currency == "USD" else None,
            "equityKrw": round(equity, 2 if self.currency == "USD" else 0),
            "cashKrw": round(self.cash, 2 if self.currency == "USD" else 0),
            "budgetCarryover": round(self.budget_carryover, 2),
            "pendingLocOrders": len(self.pending_orders),
            "outlook": self._outlook(price) if self.currency == "USD" else None,
            # 접수만 되고 아직 정산 전인 LOC 매수 금액. 증권사는 이 돈을 주문가능금액에서 이미 빼 두지만
            # 봇 현금(cash)은 정산 때 줄어든다 — 자금 한도 계산이 두 번 빼지 않게 따로 알린다.
            "pendingBuyUsd": round(sum(float(o.get("units") or 0) * float(o.get("limit") or 0)
                                       for o in self.pending_orders) * (1 + namuh.FEE_PCT / 100.0), 2),
            "locSession": self.loc_session,
            "orderHold": self.order_hold,
            "fxRate": round(fx_rate, 2),
            "equityKrwConverted": equity_krw_conv,
            "cashKrwConverted": cash_krw_conv,
            "investedKrwConverted": inv_krw_conv,
            "unrealizedPnlKrwConverted": unreal_krw_conv,
            "realizedPnlKrwConverted": realized_krw_conv,
            # 실제로 시장에 들어간 원금. 화면이 '무엇 대비 수익률인지' 를
            # 밝히려면 배정자본(initialKrw)과 이 값이 둘 다 필요하다.
            "investedKrw": round(self.pos.totalInvested, 2 if self.currency == "USD" else 0),
            "units": round(self.pos.units, 4 if self.currency == "USD" else 8),
            "entryPrice": round(self.pos.entryPrice, 2 if self.currency == "USD" else 0),
            "currentPrice": round(price, 2 if self.currency == "USD" else 0),
            "unrealizedPnlKrw": round(unreal, 2 if self.currency == "USD" else 0),
            "unrealizedPnlPct": round((price - self.pos.entryPrice) / self.pos.entryPrice * 100, 2)
                                if self.pos.open and self.pos.entryPrice else 0.0,
            "realizedPnlKrw": round(self.realized_pnl, 2 if self.currency == "USD" else 0),
            "totalReturnPct": round((equity - self.initial_krw) / self.initial_krw * 100, 2)
                              if self.initial_krw > 0 else 0.0,
            "totalTrades": self.total_trades,
            "winRatePct": round(self.winning_trades / self.total_trades * 100, 2)
                          if self.total_trades else 0.0,
            "rsi": round(self.last_rsi, 1) if self.last_rsi is not None else None,
            "priceAgeSec": round(time.time() - self.last_price_at, 1) if self.last_price_at else None,
            "pricePollSec": PRICE_POLL_SEC,
            "lastDecision": self.last_decision,
            "macroRegime": self.last_macro_regime,
            "priceFailures": self.price_failures,
            "params": self.params.to_dict(),
            "recentLogs": self.logs[:20],
        }


class BotManager:
    def __init__(self):
        self.bots: Dict[str, TradingBot] = {}
        self._lock = threading.Lock()
        self._persist_lock = threading.RLock()
        # 상태 파일을 읽지 못해 복원을 포기했다면 그 사유. 화면에 계속 띄운다.
        self.restore_error: Optional[str] = None

    def active_count(self) -> int:
        return sum(1 for b in self.bots.values() if b.is_running)

    def _new_id(self, coin: str) -> str:
        with self._lock:
            while True:
                bid = f"{coin}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
                if bid not in self.bots:
                    return bid

    def deploy(self, coin: str, interval: str, mode: str, capital_krw: float,
               params: Dict[str, Any], *args,
               namuh_account: Optional[namuh.NamuhAccount] = None,
               broker: str = "namuh", **kwargs) -> TradingBot:
        if args:
            if len(args) >= 2 and namuh_account is None:
                namuh_account = args[1]
            elif len(args) == 1 and namuh_account is None:
                namuh_account = args[0]
        if self.active_count() >= MAX_ACTIVE_BOTS:
            raise TooManyBots(f"동시 가동 봇 상한({MAX_ACTIVE_BOTS}개)에 도달했습니다. "
                              f"기존 봇을 정지한 뒤 다시 시도하세요.")
        p = StrategyParams.from_dict(params)
        if "feePct" not in (params or {}):
            p.feePct = namuh.FEE_PCT            # 기본값 0.04 는 옛 코인 수수료다
        bot = TradingBot(self._new_id(coin), coin, interval, mode, capital_krw, p,
                         namuh_account=namuh_account)
        self.bots[bot.bot_id] = bot
        bot.start()
        return bot

    def get(self, bot_id: str) -> Optional[TradingBot]:
        return self.bots.get(bot_id)

    def stop(self, bot_id: str) -> bool:
        bot = self.bots.get(bot_id)
        if not bot:
            return False
        # 팔 수 없는 때(장이 닫힘 등) 정지하면 포지션이 감시 없이 남는다. 재시작해도
        # wasRunning=False 라 다시 붙지 않는다. 삭제와 같은 규칙으로 막는다.
        ok, why = bot.can_liquidate()
        if not ok:
            raise LiquidationFailed(
                f"{bot.coin} 봇을 정지하지 않았습니다 — {why} 지금 정지하면 보유 포지션이 "
                f"감시 없이 남습니다. 장이 열린 뒤에 다시 시도하세요.")
        cleared = bot.stop(liquidate=True)
        if not cleared:
            raise LiquidationFailed(
                f"{bot.coin} 봇은 정지됐지만 청산이 끝나지 않았습니다 — 포지션이 남아 있습니다. "
                f"로그를 확인하고 나무증권·빗썸에서 직접 정리하세요.")
        return True

    def stop_all(self) -> Tuple[int, List[str]]:
        """정지할 수 있는 봇을 모두 정지한다. 팔 수 없어 남긴 봇은 사유와 함께 돌려준다."""
        n, skipped = 0, []
        for bot in list(self.bots.values()):
            if not bot.is_running:
                continue
            ok, why = bot.can_liquidate()
            if not ok:
                skipped.append(f"{bot.coin}: {why}")
                continue
            try:
                bot.stop(liquidate=True)
            except LiquidationFailed as e:
                skipped.append(f"{bot.coin}: {e}")
                continue
            n += 1
        return n, skipped

    def delete(self, bot_id: str) -> bool:
        bot = self.bots.get(bot_id)
        if not bot:
            return False
        if getattr(bot, "order_hold", None):
            # 지우면 확인할 기록(결과를 모르는 주문)이 사라진다. 정지는 된다 — 기록은 남는다.
            raise LiquidationFailed(
                f"{bot.coin} 봇은 결과를 모르는 주문 확인 중이라 지우지 않았습니다 — 정지는 할 수 있습니다. "
                f"나무증권 앱에서 체결을 확인한 뒤 다시 시도하거나 알려 주세요.")

        # 지우기 전에 팔 수 있는 상태인지 먼저 본다. 여기서 막으면 돌고 있는
        # 봇을 건드리지 않고 그대로 둘 수 있다.
        ok, why = bot.can_liquidate()
        if not ok:
            raise LiquidationFailed(
                f"{bot.coin} 봇을 지우지 않았습니다 — {why} "
                f"지금 지우면 보유 {bot.pos.units} {bot.coin} 가 계좌에 주인 없이 남습니다. "
                f"장이 열린 뒤에 다시 시도하세요.")

        cleared = bot.stop(liquidate=True)
        if not cleared:
            # 여기까지 왔는데 못 팔았다면 주문이 거부된 것이다. 봇은 정지됐지만
            # 장부는 살아 있으므로, 지우지 않고 남겨 대조가 계속 맞게 한다.
            raise LiquidationFailed(
                f"{bot.coin} 봇을 지우지 않았습니다 — 청산 주문이 체결되지 않았습니다. "
                f"봇은 정지 상태로 남겨 두었습니다(보유 {bot.pos.units} {bot.coin}"
                + (f", 미체결 주문 {len(bot.pending_orders)}건" if bot.pending_orders else "")
                + "). 로그에서 실패 사유를 확인하고 다시 시도하세요.")

        del self.bots[bot_id]
        self.persist()
        return True

    def reconcile(self, bot_id: str) -> Optional[Dict[str, Any]]:
        b = self.get(bot_id)
        return b.reconcile_to_account() if b else None

    def set_buy_paused(self, bot_id: str, paused: bool) -> Optional[Dict[str, Any]]:
        b = self.get(bot_id)
        return b.set_buy_paused(paused) if b else None

    def set_stop_after_cycle(self, bot_id: str, on: bool) -> Optional[Dict[str, Any]]:
        b = self.get(bot_id)
        return b.set_stop_after_cycle(on) if b else None

    def update_settings(self, bot_id: str, changes: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        b = self.get(bot_id)
        if not b:
            return None
        return b.update_settings(changes)

    def all_status(self) -> List[Dict[str, Any]]:
        return [b.status() for b in self.bots.values()]

    def all_trade_history(self, rows: Optional[List[Dict[str, Any]]] = None,
                          ledger_warning: Optional[str] = None) -> Dict[str, Any]:
        """전체 체결 일지와 누적 손익 정산.

        - 암호화폐(KRW)와 미국주식(USD)의 손익을 정확히 통화별로 분리 집계
        - 서울외환시장 공시환율을 적용하여 미국 주식 실현익을 원화로 환산 합산
        - 연간 250만 원 해외주식 양도소득세 비과세 트래커(소진율, 잔여한도, 예상세액) 제공
        """
        # 프로세스를 나눴으면 호출부가 두 일지를 합쳐서 넘긴다.
        rows = tradelog.all_rows() if rows is None else sorted(
            rows, key=lambda r: r.get("time") or "", reverse=True)
        # v6 부터 미국 ETF 전용이다. 예전 빗썸(리플 · 솔라나 등) 체결은 일지 파일에 남겨 두되
        # 화면의 체결 일지 · 종목별 요약 · 합계에서는 뺀다.
        rows = [r for r in rows if tradelog.is_namuh_row(r)]

        fx_rate = 1380.0
        try:
            from services.fx import get_official_fx
            fx_info = get_official_fx()
            fx_rate = float(fx_info.get("rate") or 1380.0)
        except Exception:
            pass

        # 전체 및 통화별 집계
        crypto_pnl_krw = 0.0
        crypto_trades = 0
        crypto_winning = 0
        crypto_buy_krw = 0.0
        crypto_sell_krw = 0.0

        stocks_pnl_usd = 0.0
        stocks_trades = 0
        stocks_winning = 0
        stocks_buy_usd = 0.0
        stocks_sell_usd = 0.0

        current_year = datetime.now().year
        annual_stock_pnl_usd = 0.0

        by_coin: Dict[str, Dict[str, Any]] = {}

        for t in rows:
            act = t.get("action", "") or ""
            try:
                amt = float(t.get("amountKrw", 0.0) or 0.0)
                pnl = float(t.get("pnlKrw", 0.0) or 0.0)
            except (TypeError, ValueError):
                continue
            coin = t.get("coin") or "?"
            currency = t.get("currency", "USD" if coin in NAMUH_STOCKS else "KRW")
            t_time = str(t.get("time", ""))

            c_name = t.get("coinName") or NAMUH_STOCKS.get(coin, {}).get("name", coin)
            stats = by_coin.setdefault(coin, {
                "coin": coin,
                "coinName": c_name,
                "currency": currency,
                "realizedPnl": 0.0,
                "realizedPnlKrw": 0.0,
                "realizedPnlKrwConverted": 0.0,
                "totalTrades": 0,
                "winningTrades": 0,
                "winRatePct": 0.0,
            })

            is_sell = "SELL" in act
            is_buy = "BUY" in act

            if currency == "USD":
                if is_sell:
                    stocks_sell_usd += amt
                    stocks_pnl_usd += pnl
                    stocks_trades += 1
                    stats["realizedPnl"] += pnl
                    stats["totalTrades"] += 1
                    if pnl > 0:
                        stocks_winning += 1
                        stats["winningTrades"] += 1
                    if t_time.startswith(str(current_year)):
                        annual_stock_pnl_usd += pnl
                elif is_buy:
                    stocks_buy_usd += amt
            else:
                if is_sell:
                    crypto_sell_krw += amt
                    crypto_pnl_krw += pnl
                    crypto_trades += 1
                    stats["realizedPnl"] += pnl
                    stats["totalTrades"] += 1
                    if pnl > 0:
                        crypto_winning += 1
                        stats["winningTrades"] += 1
                elif is_buy:
                    crypto_buy_krw += amt

        for stats in by_coin.values():
            tot = stats["totalTrades"]
            stats["winRatePct"] = round(stats["winningTrades"] / tot * 100, 2) if tot > 0 else 0.0
            if stats["currency"] == "USD":
                stats["realizedPnl"] = round(stats["realizedPnl"], 2)
                stats["realizedPnlKrw"] = stats["realizedPnl"]
                stats["realizedPnlKrwConverted"] = round(stats["realizedPnl"] * fx_rate, 0)
            else:
                stats["realizedPnl"] = round(stats["realizedPnl"], 0)
                stats["realizedPnlKrw"] = stats["realizedPnl"]
                stats["realizedPnlKrwConverted"] = stats["realizedPnl"]

        coin_summary = list(by_coin.values())
        coin_summary.sort(key=lambda x: x["realizedPnlKrwConverted"], reverse=True)

        rows.sort(key=lambda x: x.get("time", ""), reverse=True)

        annual_stock_pnl_krw = round(annual_stock_pnl_usd * fx_rate, 0)
        deduction_limit_krw = 2_500_000.0
        used_deduction_krw = max(0.0, min(annual_stock_pnl_krw, deduction_limit_krw))
        remaining_deduction_krw = max(0.0, deduction_limit_krw - annual_stock_pnl_krw)
        usage_pct = round((annual_stock_pnl_krw / deduction_limit_krw * 100.0), 1) if annual_stock_pnl_krw > 0 else 0.0
        taxable_krw = max(0.0, annual_stock_pnl_krw - deduction_limit_krw)
        estimated_tax_krw = round(taxable_krw * 0.22, 0)

        total_trades = crypto_trades + stocks_trades
        winning_trades = crypto_winning + stocks_winning
        total_pnl_krw_combined = round(crypto_pnl_krw + (stocks_pnl_usd * fx_rate), 0)
        win_rate = round(winning_trades / total_trades * 100, 2) if total_trades > 0 else 0.0

        return {
            "summary": {
                "totalRealizedPnlKrw": total_pnl_krw_combined,
                "totalTrades": total_trades,
                "winningTrades": winning_trades,
                "winRatePct": win_rate,
                "totalBuyKrw": round(crypto_buy_krw + (stocks_buy_usd * fx_rate), 0),
                "totalSellKrw": round(crypto_sell_krw + (stocks_sell_usd * fx_rate), 0),
                "crypto": {
                    "realizedPnlKrw": round(crypto_pnl_krw, 0),
                    "totalTrades": crypto_trades,
                    "winningTrades": crypto_winning,
                    "winRatePct": round(crypto_winning / crypto_trades * 100, 2) if crypto_trades > 0 else 0.0,
                    "totalBuyKrw": round(crypto_buy_krw, 0),
                    "totalSellKrw": round(crypto_sell_krw, 0),
                },
                "stocks": {
                    "realizedPnlUsd": round(stocks_pnl_usd, 2),
                    "realizedPnlKrwConverted": round(stocks_pnl_usd * fx_rate, 0),
                    "fxRate": round(fx_rate, 2),
                    "totalTrades": stocks_trades,
                    "winningTrades": stocks_winning,
                    "winRatePct": round(stocks_winning / stocks_trades * 100, 2) if stocks_trades > 0 else 0.0,
                    "totalBuyUsd": round(stocks_buy_usd, 2),
                    "totalSellUsd": round(stocks_sell_usd, 2),
                },
                "taxTracker": {
                    "year": current_year,
                    "fxRate": round(fx_rate, 2),
                    "annualStockPnlUsd": round(annual_stock_pnl_usd, 2),
                    "annualStockPnlKrw": annual_stock_pnl_krw,
                    "deductionLimitKrw": deduction_limit_krw,
                    "usedDeductionKrw": used_deduction_krw,
                    "remainingDeductionKrw": remaining_deduction_krw,
                    "usagePct": usage_pct,
                    "taxableKrw": taxable_krw,
                    "estimatedTaxKrw": estimated_tax_krw,
                },
                "byCoin": coin_summary,
            },
            "trades": rows[:500],
            "ledgerWarning": ledger_warning if ledger_warning is not None else tradelog.warning(),
        }

    # ── 영속화 / 복원 ──

    def persist(self) -> None:
        # 스냅샷을 뜨고 쓰는 것을 한 덩어리로 한다. 여러 봇 스레드가 동시에 저장하면
        # 먼저 뜬(옛) 스냅샷이 나중에 써져, 방금 산 포지션이 장부에서 빠질 수 있다.
        with self._persist_lock:
            botstore.save([b.snapshot() for b in list(self.bots.values())])

    def restore(self, *args, namuh_account: Optional[namuh.NamuhAccount] = None, **kwargs) -> Dict[str, Any]:
        """저장된 봇을 복원한다.

        LIVE 봇이 포지션을 들고 있었다면 거래소 실제 보유량과 대조한다.
        내부 장부가 거래소보다 많다고 주장하면(= 팔 수 없는 수량) 자동으로
        재가동하지 않는다. 그 상태로 매도를 걸면 주문이 거부되거나
        의도하지 않은 수량이 나가기 때문이다. 판단은 사용자에게 맡긴다.
        """
        if args:
            if len(args) >= 2:
                namuh_account = args[1]
            elif len(args) == 1 and namuh_account is None:
                namuh_account = args[0]
        # 봇이 하나도 없어도 장부는 올려둔다. 봇을 전부 지운 뒤에도
        # 매매 일지와 누적 손익은 계속 보여야 한다.
        # 일지를 못 읽어도 봇 복원은 계속한다 — 포지션 감시가 먼저다.
        # 파일 자체는 tradelog 의 빗장이 지켜 주고, 사유는 화면에 뜬다.
        try:
            tradelog.load()
        except jsonfile.StoreReadError as e:
            logger.error(f"체결 일지 복원 실패 (봇 복원은 계속합니다): {e}")

        # 여기서부터가 핵심이다. '봇이 0개' 와 '봇 목록을 못 읽었다' 는
        # 절대 같지 않다. 후자를 0 개로 취급하면 거래소에 포지션을 남긴 채
        # 감시 주체가 사라지고, 다음 저장이 그 기록마저 지운다.
        try:
            records = botstore.load()
        except jsonfile.StoreReadError as e:
            msg = (f"봇 상태 파일을 읽지 못해 복원을 중단했습니다 — {e} "
                   "봇을 하나도 가동하지 않았고, 이 파일에 다시 쓰지도 않습니다. "
                   "포지션이 남아 있다면 지금은 감시되지 않는 상태입니다. "
                   "원인(주로 data/ 권한)을 고친 뒤 서비스를 재시작하세요.")
            logger.error(msg)
            self.restore_error = msg
            return {"restored": 0, "resumed": 0, "held": 0,
                    "notes": [msg], "fatal": True}

        if not records:
            return {"restored": 0, "resumed": 0, "held": 0, "notes": []}

        # 나무증권 잔고 조회
        namuh_exchange: Dict[str, float] = {}
        namuh_balance_known = False
        namuh_balance_error = ""
        need_namuh_check = any((r.get("broker") == "namuh" or r.get("coin") in NAMUH_STOCKS) and
                               float(r.get("units", 0)) > 0 and
                               r.get("mode") == "LIVE" and
                               (r.get("params") or {}).get("strategyType") != "orb"   # 제거된 국내 ORB 기록
                               for r in records)
        if need_namuh_check:
            if not (namuh_account and namuh_account.configured):
                namuh_balance_error = "나무증권 API 키가 등록되지 않았습니다."
            else:
                try:
                    namuh_bal = namuh_account.get_balance()
                    # get_balance() 가 정하는 형식을 그대로 쓴다.
                    # 예전에는 dict 인 holdings 를 list 로 순회해 AttributeError
                    # 가 났고(키 이름도 symbol/quantity 로 달랐다), 거래소 대조가
                    # 통째로 동작하지 않았다. 형식은 namuh.get_balance 한 곳에서
                    # 정하고 여기서는 받아 쓰기만 한다.
                    qty_map = namuh_bal.get("qtyByTicker")
                    if qty_map is None:
                        qty_map = {t: (v or {}).get("qty", 0.0)
                                   for t, v in (namuh_bal.get("holdings") or {}).items()}
                    for tkr, qty in qty_map.items():
                        namuh_exchange[str(tkr).upper()] = float(qty or 0.0)
                    namuh_balance_known = True
                except Exception as e:
                    namuh_balance_error = str(e)
                    logger.error(f"복원 중 나무증권 잔고 조회 실패: {e}")

        notes: List[str] = []
        resumed = held = 0
        allocated_units: Dict[str, float] = {}

        for r in records:
            if r.get("broker", "namuh") != "namuh" and r.get("coin") not in NAMUH_STOCKS:
                # 암호화폐(빗썸) 봇은 2026-11-13 에 기능째 뺐다. 남은 기록은 되살리지 않는다.
                logger.warning(f"암호화폐 봇은 제거된 기능입니다 — 기록 {r.get('botId')} 를 건너뜁니다.")
                notes.append(f"[{r.get('botId')}] 암호화폐 봇은 제거된 기능이라 복원하지 않았습니다.")
                continue
            if (r.get("params") or {}).get("strategyType") == "orb":
                # 국내 ORB 스캐너는 2026-10-06 에 기능째 뺐다. 남은 기록은 되살리지 않는다.
                logger.warning(f"국내 ORB 는 제거된 기능입니다 — 기록 {r.get('botId')} 를 건너뜁니다.")
                notes.append(f"[{r.get('botId')}] 국내 ORB 는 제거된 기능이라 복원하지 않았습니다.")
                continue
            try:
                # 키워드로 넘긴다 — 두 번째 자리는 옛 빗썸 계정(account) 칸이라, 자리로 넘기면 나무증권 계정이
                # 빗썸 칸에 들어가 봇이 계좌 없이 뜬다 (2026-11-23 재시작 뒤 실주문이 '키 미등록' 으로 전부 보류됐다)
                bot = TradingBot.restore(r, namuh_account=namuh_account)
            except Exception as e:
                logger.error(f"봇 복원 실패 {r.get('botId')}: {e}")
                continue
            self.bots[bot.bot_id] = bot

            if bot.coin not in NAMUH_STOCKS:
                msg = f"{bot.coin} 는 지원하지 않는 해외주식 종목이라 재가동하지 않습니다."
                bot.log("ERROR", msg); notes.append(f"[{bot.bot_id}] {msg}")
                bot.is_running = False
                held += 1
                continue

            if bot.mode != "LIVE":
                if r.get("wasRunning"):
                    msg = "모의투자(PAPER) 모드는 제거되어 재가동하지 않습니다."
                    bot.log("WARNING", msg); notes.append(f"[{bot.bot_id}] {msg}")
                    bot.is_running = False
                    held += 1
                else:
                    bot.log("INFO", "이전에 정지된 모의투자 봇입니다. 재가동하지 않습니다.")
                continue

            if not r.get("wasRunning"):
                bot.log("INFO", "이전에 정지된 상태로 복원되었습니다. 재가동하지 않습니다.")
                continue

            # LIVE + 포지션 보유 → 거래소와 대조
            if bot.mode == "LIVE" and bot.pos.open:
                if not namuh_balance_known:
                    msg = (f"{bot.coin} 포지션 {bot.pos.units:.4f} 를 들고 있는데 "
                           f"나무증권 잔고를 조회하지 못해 대조할 수 없습니다. "
                           f"재가동을 보류합니다. (사유: {namuh_balance_error})")
                    bot.log("ERROR", msg); notes.append(f"[{bot.bot_id}] {msg}")
                    held += 1
                    continue
                actual = float(namuh_exchange.get(bot.coin, 0.0))
                req_total = allocated_units.get(f"namuh:{bot.coin}", 0.0) + bot.pos.units
                # 꺼져 있는 동안 걸어 둔 지정가 매도가 체결됐을 수 있다 — 그만큼은 모자라도 된다
                # (재가동 뒤 첫 판단에서 주문번호로 확인해 장부에 적는다)
                so = bot.sell_order or {}
                selling = max(0.0, float(so.get("units") or 0) - float(so.get("booked") or 0))
                if actual + 1e-4 + selling < req_total:
                    msg = (f"내부 장부 누적({req_total:.4f} {bot.coin})이 나무증권 실제 "
                           f"보유량({actual:.4f})보다 많습니다. 재가동을 보류합니다.")
                    bot.log("ERROR", msg); notes.append(f"[{bot.bot_id}] {msg}")
                    held += 1
                    continue
                allocated_units[f"namuh:{bot.coin}"] = req_total
                bot.log("INFO", f"나무증권 대조 통과 (봇 장부 {bot.pos.units:.4f} / 계좌 잔고 {actual:.4f} {bot.coin})")

            if bot.pos.open:
                bot.log("WARNING",
                        f"포지션을 들고 재시작되었습니다 — 진입가 {bot.pos.entryPrice:,.2f}$ · "
                        f"{bot.pos.units:.4f} {bot.coin}. 손절·익절 감시를 재개합니다.")
            bot.start()
            resumed += 1

        self.persist()

        # 장부가 생기기 전에 쌓인 체결은 봇 스냅샷에만 있다. 한 번 끌어온다.
        # id 기준 중복 제외라 여러 번 호출해도 안전하다.
        try:
            merged = tradelog.seed([t for b in self.bots.values() for t in b.trade_history])
            if merged:
                logger.info(f"기존 봇 기록 {merged}건을 체결 일지로 이관했습니다.")
        except Exception as e:
            logger.error(f"체결 일지 이관 실패: {e}")

        summary = {"restored": len(self.bots), "resumed": resumed,
                   "held": held, "notes": notes}
        logger.info(f"봇 복원: 총 {summary['restored']}개 · 재가동 {resumed}개 · 보류 {held}개")
        for n in notes:
            logger.warning(n)
        return summary


bot_manager = BotManager()
