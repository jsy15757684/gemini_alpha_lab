"""나무증권(NH투자증권) Namuh PLUG REST OpenAPI 클라이언트.

지원: 미국 주식(TQQQ, SOXL 등) 시세 조회, 예수금 잔고 조회, 매수/매도 주문.
엔드포인트: https://api.nhplug.com:8443
인증: OAuth 2.0 (appkey + appsecretkey -> Bearer Access Token, 24시간 유효)
"""

import os
import re
import time
import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
import requests

from services import nh_watch

logger = logging.getLogger(__name__)

# 운영 / 모의투자 도메인.
#
# 실측으로 확인한 규칙이다 (2026-09-20):
#   토큰  운영에서만 발급된다 (문서에도 모의 '미제공'). 발급받은 토큰은
#         모의 도메인에서도 그대로 통한다
#   시세  운영에서만 제공된다 (문서에 모의 '미제공')
#   잔고·주문  계좌 종류를 따라간다. 모의계좌를 운영 도메인으로 조회하면
#         11512 '데이터가 존재하지 않습니다', 반대도 실패한다
#
# 그래서 토큰·시세는 항상 운영으로, 잔고·주문만 갈라 보낸다.
BASE_URL = (os.getenv("NAMUH_BASE_URL") or "https://api.nhplug.com:8443").strip()
MOCK_BASE_URL = (os.getenv("NAMUH_MOCK_BASE_URL") or "https://moapi.nhplug.com:8443").strip()


def use_mock() -> bool:
    """모의투자 계좌를 쓰는가. NAMUH_MOCK=1 로 켠다."""
    return (os.getenv("NAMUH_MOCK") or "").strip().lower() in ("1", "true", "yes", "on")


def trade_base_url() -> str:
    """잔고·주문이 갈 도메인. 매번 읽어 시험에서 바꿔 끼울 수 있게 한다."""
    return MOCK_BASE_URL if use_mock() else BASE_URL

# 발급받은 토큰을 프로세스 밖에 보관한다.
#
# 공식 문서: "발급된 토큰정보는 24시간 유효합니다. 토큰정보 만료 전 재발급
# 받지 않도록 유의해주세요." 그런데 토큰을 메모리에만 두면 서비스를 재시작할
# 때마다 새로 발급받는다. 배포가 잦은 날에는 하루에도 여러 번이 된다
# (2026-09-19 에는 12번 재시작했다). 발급 횟수 제한에 걸리면 그때부터
# 인증이 통째로 막힌다.
#
# 그래서 디스크에 저장해 재시작 후에도 남은 유효기간을 쓴다.
TOKEN_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "namuh_token.json")

# 국가코드 (fc_sec_trd_nat_cd). 지금은 미국만 쓴다.
NAT_US = "200"

# 현물호가유형코드 (ahi_nmn_pr_tp_cd). 공식 문서 기준.
ORD_LIMIT = "00"    # 지정가 — fc_orr_uit_pr 필수. 미체결 가능
ORD_MARKET = "03"   # 시장가 — 단가 불필요. 즉시 체결
ORD_LOC = "12"      # LOC(장마감 지정가) — 라오어 원전이 쓰는 방식. 단가 필수
ORDER_TYPE_NAMES = {"00": "지정가", "03": "시장가", "12": "LOC(장마감 지정가)"}

# 기본 주문 유형. 시장가를 쓴다 — 함수 이름(market_buy/market_sell)과 맞고,
# 지정가로 내면 미체결로 끝나 회차만 소비될 수 있다. 3배 레버리지 ETF 는
# 호가 스프레드가 있으니 슬리피지는 감수하는 선택이다.
# NAMUH_ORDER_TYPE 으로 바꿀 수 있다 (00/03/12).
# 기본을 지정가로 둔다.
#
# 모의투자 계좌는 시장가를 아예 받지 않는다 — 첫 실주문이 그대로 거부됐다
# ("14650 모의투자 지정가만 가능한 상품입니다"). 실계좌에서도 3배 레버리지
# ETF 를 시장가로 던지면 체결가를 통제할 수 없다. 현재가에서 아래 폭만큼
# 여유를 준 지정가면 사실상 즉시 체결되면서 최악의 체결가가 묶인다.
DEFAULT_ORDER_TYPE = (os.getenv("NAMUH_ORDER_TYPE") or ORD_LIMIT).strip()

# ── 매수 증거금 통화 ────────────────────────────────────────
#
# wtm_cur_knd_cd: 1=해당통화(달러) · 2=원화.
# 모의계좌는 달러 증거금만 받는다. 실계좌는 원화로도 살 수 있다(통합증거금).
# 예전에는 모의/실전 구분 없이 늘 1(달러)이었다. 실계좌에 원화만 넣어 두면
# 달러 증거금 부족으로 주문이 거부된다.
#
#   auto (기본) : 달러가 이번 주문을 감당하면 달러, 모자라면 원화
#   usd         : 늘 달러 (환전해 둔 경우)
#   krw         : 늘 원화
MARGIN_PREF = (os.getenv("NAMUH_MARGIN") or "auto").strip().lower()
if MARGIN_PREF not in ("auto", "usd", "krw"):
    MARGIN_PREF = "auto"
MARGIN_USD, MARGIN_KRW = "1", "2"

# 해외주식 매매 수수료(%). 실계좌 잔고(비용 포함 조회)의 sby_fee_rt = 0.0009 —
# 2026-10-09 TQQQ $244.82 매수에 $0.22, SOXL $139.76 에 $0.13. 매도도 같은 율
# (+ 미국 거래소 수수료가 몇 센트 붙는다). 봇의 feePct 기본값(0.04)은 빗썸 것이라
# 나무증권 봇은 이 값을 쓴다. 수수료 이벤트가 바뀌면 .env 의 NAMUH_FEE_PCT 로 고친다.
try:
    FEE_PCT = max(0.0, min(1.0, float(os.getenv("NAMUH_FEE_PCT") or 0.09)))
except ValueError:
    FEE_PCT = 0.09


def margin_code(need_usd: float, balance: Optional[Dict[str, Any]]) -> str:
    """이번 매수에 쓸 증거금 통화 코드."""
    if use_mock():
        return MARGIN_USD                 # 모의계좌는 달러만
    if MARGIN_PREF == "usd":
        return MARGIN_USD
    if MARGIN_PREF == "krw":
        return MARGIN_KRW
    usd = float((balance or {}).get("usdAvailable") or 0.0)
    return MARGIN_USD if usd >= need_usd else MARGIN_KRW


def capital_check(bots: List[Dict[str, Any]], orderable_usd: float) -> Dict[str, Any]:
    """돌고 있는 실전 봇들이 앞으로 쓸 현금 합계가 계좌 주문가능금액 안에 드는지 본다.

    봇 몫 = 봇 장부의 남은 현금(cashKrw) — 아직 정산 전인 LOC 매수(pendingBuyUsd)는 뺀다.
    증권사는 접수된 LOC 금액을 주문가능금액에서 이미 빼 두므로 두 번 세지 않는다.
    사용자가 직접 보유한 주식은 현금이 아니라 계산에 들어가지 않는다.
    """
    live = [b for b in bots if b.get("currency") == "USD" and str(b.get("mode")).upper() == "LIVE"
            and b.get("isRunning")]
    rows = []
    for b in live:
        need = max(0.0, float(b.get("cashKrw") or 0.0) - float(b.get("pendingBuyUsd") or 0.0))
        rows.append({"botId": b.get("botId"), "coin": b.get("coin"), "need": round(need, 2)})
    committed = sum(r["need"] for r in rows)
    free = float(orderable_usd or 0.0) - committed
    return {"orderable": round(float(orderable_usd or 0.0), 2), "committed": round(committed, 2),
            "free": round(free, 2), "shortfall": round(max(0.0, -free), 2), "ok": free >= -0.005,
            "bots": rows}


def buying_power_usd(balance: Dict[str, Any], fx_rate: Optional[float]) -> Dict[str, Any]:
    """달러로 환산한 매수 여력. 배포 가드와 화면이 같은 계산을 쓴다.

    모의계좌와 'usd' 설정은 달러 예수금만 센다. 원화를 쓸 수 있으면 원화
    예수금을 공시환율로 나눠 더한다. 환율을 못 받으면 원화는 세지 않는다 —
    지어낸 환율로 여력을 부풀리지 않는다.
    """
    usd = float(balance.get("usdAvailable") or 0.0)
    krw = float(balance.get("krwDeposit") or 0.0)
    krw_usable = (not use_mock()) and MARGIN_PREF in ("auto", "krw")
    krw_as_usd = (krw / fx_rate) if (krw_usable and fx_rate and fx_rate > 0) else 0.0
    if MARGIN_PREF == "krw" and not use_mock():
        total = krw_as_usd
    elif balance.get("orderableKnown"):
        # 매수가능금액 조회 값이다. 원화 증거금 주문가능금액에는 달러도 원화로 쳐서 들어가
        # 있을 수 있어 둘을 더하면 부풀 수 있다 — 큰 쪽만 센다(모자라게 셀지언정 부풀리지 않는다).
        total = max(usd, krw_as_usd)
    else:
        total = usd + krw_as_usd
    return {
        "usd": round(usd, 2),
        "krw": round(krw, 0),
        "krwAsUsd": round(krw_as_usd, 2),
        "total": round(total, 2),
        "krwCounted": bool(krw_usable and fx_rate),
        "fxRate": fx_rate,
    }


# 지정가에 줄 여유(%). 매수는 현재가보다 이만큼 높게, 매도는 낮게 건다.
LIMIT_SLIP_PCT = float(os.getenv("NAMUH_LIMIT_SLIP_PCT") or "0.5")

# 라오어 무한매수법 대표 지원 미국 주식 ETF 및 메이저 종목
# 이 프로그램은 **미국 3배 레버리지 ETF 만** 다룬다.
#
# 개별주(NVDA·AAPL·TSLA)는 뺐다. 무한매수법은 자금을 쪼개 계속 담는 전략이라
# 대상이 늘어날수록 자본이 분산되고, 1배 종목은 이 전략을 쓸 이유가 약하다.
# 종목을 늘리려면 여기에 추가하면 된다 — 서버가 이 목록으로 배포를 검증한다.
#
# 거래소 코드는 나무증권 종목 마스터(m_gtsstock.mst)와 대조해 확인했다
# (NQQ=나스닥, NYY=뉴욕).
# 2026-12-12 2023~2026 무한매수법 시뮬레이션 V2.2·V3.0 상위 5종 합집합(6종) + 유틸리티·전력(UTSL) 7종 구성
# (V2.2 Top5: DFEN·SOXL·TECL·KORU·TQQQ / V3.0 Top5: DFEN·TQQQ·LABU·SOXL·TECL + UTSL — TQQQ=NASDAQ, 나머지 NYSE Arca).
NAMUH_STOCKS: Dict[str, Dict[str, str]] = {
    "DFEN": {"name": "Direxion Daily Aerospace & Defense Bull 3X (항공우주·방산 3배)", "market": "NYSE", "leverage": "3x", "currency": "USD"},
    "SOXL": {"name": "Direxion Daily Semiconductor Bull 3X (반도체 3배)", "market": "NYSE", "leverage": "3x", "currency": "USD"},
    "TECL": {"name": "Direxion Daily Technology Bull 3X (기술주 3배)", "market": "NYSE", "leverage": "3x", "currency": "USD"},
    "TQQQ": {"name": "ProShares UltraPro QQQ (나스닥 3배)", "market": "NASDAQ", "leverage": "3x", "currency": "USD"},
    "KORU": {"name": "Direxion Daily MSCI South Korea Bull 3X (한국 3배)", "market": "NYSE", "leverage": "3x", "currency": "USD"},
    "LABU": {"name": "Direxion Daily S&P Biotech Bull 3X (바이오테크 3배)", "market": "NYSE", "leverage": "3x", "currency": "USD"},
    "UTSL": {"name": "Direxion Daily Utilities Bull 3X (유틸리티·전력 3배)", "market": "NYSE", "leverage": "3x", "currency": "USD"},
}


def _us_eastern_now(now_utc: Optional[datetime] = None) -> Tuple[datetime, bool]:
    """미국 동부 시각과 서머타임 여부. zoneinfo 없이 규칙으로 계산한다.

    서머타임: 3월 둘째 일요일 02:00 ~ 11월 첫째 일요일 02:00 (현지 기준).
    """
    now_utc = now_utc or datetime.now(timezone.utc)
    y = now_utc.year

    def nth_sunday(month: int, n: int) -> datetime:
        d = datetime(y, month, 1, tzinfo=timezone.utc)
        # 그 달의 첫 일요일
        d += timedelta(days=(6 - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)

    dst_start = nth_sunday(3, 2) + timedelta(hours=7)    # 02:00 EST = 07:00 UTC
    dst_end = nth_sunday(11, 1) + timedelta(hours=6)     # 02:00 EDT = 06:00 UTC
    is_dst = dst_start <= now_utc < dst_end
    return now_utc + timedelta(hours=-4 if is_dst else -5), is_dst


def market_session(now_utc: Optional[datetime] = None) -> Dict[str, Any]:
    """미국 정규장이 열려 있는지. 주문을 낼 수 있는 시간인지 판정한다.
    
    services.market_schedule의 서머타임 및 NYSE 10대 공휴일 스케줄러를 기반으로 정확히 판정한다.
    """
    from services.market_schedule import get_us_market_status
    st = get_us_market_status(now_utc)
    return {
        "open": st["isOpen"],
        "etTime": st.get("easternTime", ""),
        "tz": "EDT" if st.get("isDst") else "EST",
        "reason": "" if st["isOpen"] else f"{st['statusText']} (개장 예정: {st.get('nextOpenKst', '-')})",
        "details": st,
    }


class NamuhError(Exception):
    """나무증권 API 통신 및 주문 오류."""
    def __init__(self, message: str, raw: Any = None):
        super().__init__(message)
        self.message = message
        self.raw = raw


class OrderUnknown(NamuhError):
    """주문을 보냈는데 결과를 모른다 — 다시 내면 두 번 사거나 판다.

    응답이 끊겼거나(2026-09-30 22:19~22:50 서버 → 나무증권 경로 장애처럼),
    접수 뒤 체결을 확인할 잔고를 한 번도 읽지 못했거나, 미체결 주문을 취소하지
    못한 경우다. 이전에는 이것을 '실패' 로 처리해, 봇이 다음 판단에서 같은 회차를
    다시 주문할 수 있었다(실제로 체결됐다면 두 번 산다 · 앞 물량은 장부 밖 고아).

    호출부(봇)는 새 주문을 멈추고, 계좌 수량이 장부와 맞고 그 주문이 살아 있을 수
    없게 된 뒤(정규장 마감 — 데이 주문이 사라진다)에야 다시 움직인다.
    """
    def __init__(self, message: str, *, side: str, ticker: str, qty: float, price: float,
                 qty_before: float, order_id: str = "", filled: float = 0.0, order_type: str = ""):
        super().__init__(message)
        self.side, self.ticker, self.qty, self.price = side, ticker, float(qty), float(price)
        self.qty_before, self.order_id, self.filled, self.order_type = float(qty_before), str(order_id or ""), float(filled), order_type

    def to_dict(self) -> Dict[str, Any]:
        return {"side": self.side, "ticker": self.ticker, "qty": self.qty, "price": self.price,
                "qtyBefore": self.qty_before, "orderId": self.order_id, "filled": self.filled,
                "orderType": self.order_type, "message": self.message}


# 결과를 모르는 주문을 잔고로 확인하는 시간 — 지정가는 현재가 ±0.5% 라 대개 바로 붙는다
UNKNOWN_RESOLVE_SEC = float(os.getenv("NAMUH_UNKNOWN_RESOLVE_SEC") or "60")
UNKNOWN_POLL_SEC = 6.0
# 체결 직후 주문체결내역에 실제 체결가가 오르기까지 기다리는 시간 (조회 3번)
FILL_LOOKUP_TRIES = 3
FILL_LOOKUP_WAIT = 1.0


def maybe_sent(e: Exception) -> bool:
    """주문 POST 중 난 예외가 '보낸 뒤' 일 수 있는가. 확실히 보내기 전인 것만 False.

    연결 자체를 못 맺은 경우(연결 시간 초과 · 주소 풀이 실패 · 연결 거부)만 주문이
    나가지 않았다고 확신할 수 있다. 읽기 시간 초과 · 연결 끊김(RemoteDisconnected)은
    서버가 이미 받았을 수 있다.
    """
    if isinstance(e, requests.exceptions.ConnectTimeout):
        return False
    if isinstance(e, requests.exceptions.ConnectionError):
        s = repr(e)
        if any(k in s for k in ("NewConnectionError", "NameResolutionError", "Failed to resolve",
                                "Name or service not known", "nodename nor servname", "Connection refused")):
            return False
    return True


# ───────────────────────── 시세 캐시 ─────────────────────────
_price_cache: Dict[str, tuple] = {}
# ── NH 호출 통로 ─────────────────────────────────────────────
#
# 나무증권은 호출 건수를 센다. 화면 폴링·거래소 대조·LOC 접수·체결 확인이
# 겹치면 한도를 넘는다 — 실제로 LOC 접수 직전 잔고 조회가 HTTP 429
# (IGW42903 "API 호출 거래건수를 초과하였습니다")로 튕겨 그날 주문을 놓쳤다.
#
# 모든 NH 호출을 여기로 모아 두 가지를 한다.
#   1) 간격 — 호출 시작 사이를 최소 _NH_MIN_INTERVAL 초 띄운다. 스레드가
#      여럿이어도 한 줄로 선다.
#   2) 재시도 — **조회만** 한도 초과 시 2·4·6초 쉬고 다시 한다.
#      주문(매수·매도·취소)은 절대 재시도하지 않는다. 응답을 못 받았다고
#      주문이 안 나간 게 아니다 — 다시 내면 같은 주문이 두 번 나갈 수 있다.
_NH_MIN_INTERVAL = float(os.getenv("NAMUH_MIN_INTERVAL_SEC") or "1.1")
_NH_RETRIES = 3
_NH_BACKOFF_SEC = float(os.getenv("NAMUH_BACKOFF_SEC") or "2")   # 2·4·6초
_NH_LOCK = threading.Lock()
_nh_last_call = 0.0
_RATE_LIMIT_CODES = {"IGW42903"}
_BAD_TOKEN_CODES = {"IGW40043"}


def _is_auth_error(e: "NamuhError") -> bool:
    """토큰이 거부된 실패인가. 이때만 토큰을 새로 받는다."""
    # HTTP 401/403 이 가장 확실하다. 그 밖에는 NH 가 한국어로 돌려주는 토큰·인증
    # 문구만 본다. 영문 'token'·'unauthorized' 처럼 넓게 잡으면 아무 서버 오류
    # 본문에나 걸려, 토큰 문제가 아닌데도 재발급하게 된다.
    msg = str(getattr(e, "message", "") or e)
    return any(k in msg for k in ("HTTP 401", "HTTP 403", "토큰", "인증"))


def _is_rate_limited(res) -> bool:
    if res.status_code == 429:
        return True
    try:
        return str((res.json() or {}).get("rsp_cd", "")) in _RATE_LIMIT_CODES
    except Exception:
        return False


def _is_bad_token(res) -> bool:
    """게이트웨이가 토큰을 무효라고 돌려보냈나 (IGW40043 · HTTP 401)."""
    if res.status_code == 401:
        return True
    try:
        return str((res.json() or {}).get("rsp_cd", "")) in _BAD_TOKEN_CODES
    except Exception:
        return False


def _ep(url: str) -> str:
    return url.rsplit("/", 1)[-1]


def _rsp_note(res) -> str:
    """거부 사유 (코드 · 문구). 배지에 보이므로 긴 숫자(계좌번호 등)는 가린다."""
    try:
        d = res.json() or {}
        return re.sub(r"\d{8,}", "…", f" · {d.get('rsp_cd') or ''} {d.get('rsp_msg') or ''}".rstrip(" ·"))
    except Exception:
        return ""


def _nh_post(url: str, *, read: bool, auth: "Optional[NamuhAccount]" = None, **kwargs):
    """NH 로 가는 모든 POST. read=False(주문)는 한 번만 보낸다.

    auth 를 주면 헤더를 매번 그 계정 토큰으로 만든다. 토큰 무효(IGW40043)면
    토큰을 되살리고 **한 번** 다시 보낸다 — 주문도 마찬가지다. 게이트웨이가
    토큰 검사에서 돌려보낸 요청은 주문 시스템에 닿지 않았으므로 두 번 나갈 일이 없다.
    """
    global _nh_last_call
    tries = (1 + _NH_RETRIES) if read else 1
    res = None
    token_retried = False
    attempt = 0
    while attempt < tries:
        if auth is not None:
            kwargs["headers"] = auth._headers()
        with _NH_LOCK:
            wait = _NH_MIN_INTERVAL - (time.monotonic() - _nh_last_call)
            if wait > 0:
                time.sleep(wait)
            _nh_last_call = time.monotonic()
        try:
            res = requests.post(url, **kwargs)
        except Exception as e:
            if auth is not None:
                nh_watch.mark_fail(f"통신 오류: {type(e).__name__}", ep=_ep(url))
            raise
        if auth is not None and _is_bad_token(res):
            if not token_retried:
                token_retried = True
                bad = (kwargs["headers"].get("Authorization") or "").replace("Bearer ", "", 1)
                if auth.recover_token(bad):
                    continue
            nh_watch.mark_fail("토큰 무효 (IGW40043) — 되살리지 못했습니다", auth=True)
            return res
        if auth is not None:
            if res.status_code == 200 and not _is_rate_limited(res):
                nh_watch.mark_ok(ep=_ep(url))
            elif res.status_code != 200:
                nh_watch.mark_fail(f"HTTP {res.status_code} · {_ep(url)}{_rsp_note(res)}", ep=_ep(url))
        if read and attempt < tries - 1 and _is_rate_limited(res):
            back = _NH_BACKOFF_SEC * (attempt + 1)
            logger.warning(f"나무증권 호출 한도 초과 — {back:.0f}초 뒤 다시 조회합니다 "
                           f"({attempt + 1}/{_NH_RETRIES}) · {url.rsplit('/', 1)[-1]}")
            time.sleep(back)
            attempt += 1
            continue
        return res
    return res


# 잔고 캐시. 나무증권이 호출 건수를 세므로 짧게 재사용한다.
_BALANCE_CACHE: Dict[str, tuple] = {}
_BALANCE_TTL_SEC = float(os.getenv("NAMUH_BALANCE_TTL_SEC") or "8")
_BALANCE_LOCK = threading.Lock()
_ORDERABLE_CACHE: Dict[str, tuple] = {}
_FILL_TL = threading.local()
_ORDERABLE_TTL_SEC = 15.0
_price_lock = threading.Lock()
_PRICE_TTL = 3.0  # 초


class NamuhAccount:
    """나무증권 Namuh PLUG 계정 클라이언트."""

    def __init__(self, app_key: str = "", app_secret: str = "", account_no: str = ""):
        self.app_key = str(app_key or "").strip()
        self.app_secret = str(app_secret or "").strip()
        # 계좌번호: 앞 8자리 또는 8자리-2자리(지점/일련번호)
        self.account_no = str(account_no or "").strip().replace("-", "")
        self._token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._token_lock = threading.RLock()
        self._last_recover = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.app_key and self.app_secret)

    def masked_key(self) -> str:
        k = self.app_key
        return (k[:4] + "******" + k[-4:]) if len(k) > 8 else ("******" if k else "")

    def masked_account(self) -> str:
        acc = self.account_no
        return (acc[:3] + "****" + acc[7:]) if len(acc) >= 8 else (acc or "")

    def _token_cache_key(self) -> str:
        """앱키가 바뀌면 저장된 토큰을 쓰지 않도록 구분자를 둔다 (키 값은 저장하지 않는다)."""
        import hashlib
        return hashlib.sha256(self.app_key.encode()).hexdigest()[:16]

    def _load_token_from_disk(self) -> None:
        try:
            if not os.path.exists(TOKEN_FILE):
                return
            with open(TOKEN_FILE, encoding="utf-8") as f:
                d = json.load(f)
            if d.get("keyId") != self._token_cache_key():
                return
            exp = float(d.get("expiresAt") or 0)
            if time.time() < exp - 300 and d.get("token"):
                self._token = d["token"]
                self._token_expires_at = exp
                left = (exp - time.time()) / 3600.0
                logger.info(f"저장된 나무증권 토큰을 재사용합니다 (남은 유효 {left:.1f}시간).")
        except Exception as e:
            logger.warning(f"저장된 나무증권 토큰을 읽지 못했습니다: {e}")

    def _save_token_to_disk(self) -> None:
        try:
            os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
            tmp = TOKEN_FILE + ".tmp"
            # 처음부터 0600 으로 만든다 (chmod 는 쓰고 난 뒤라 그 사이에 읽힐 수 있다)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"keyId": self._token_cache_key(), "token": self._token,
                           "expiresAt": self._token_expires_at}, f)
            os.replace(tmp, TOKEN_FILE)
        except Exception as e:
            logger.warning(f"나무증권 토큰을 저장하지 못했습니다: {e}")

    def get_token(self, force_refresh: bool = False) -> str:
        """24시간 유효한 OAuth2 Access Token. 만료 전에는 재발급하지 않는다.

        공식 문서가 '만료 전 재발급 금지' 를 명시한다. 메모리에만 두면
        재시작마다 새로 발급받게 되므로 디스크에도 보관한다.
        """
        with self._token_lock:
            now = time.time()
            if not force_refresh and self._token and now < (self._token_expires_at - 300):
                return self._token

            # 메모리 토큰이 없거나 만료면 발급 전에 디스크부터 본다. 다른 프로세스
            # (화면 ↔ 워커)가 이미 새로 받아 뒀을 수 있다. 여기서 또 발급하면 NH 는
            # 앞 토큰을 무효로 만들어, 그 프로세스가 IGW40043 을 받기 시작한다
            # (12/08 실제로 화면 쪽 재발급이 워커 토큰을 죽였다).
            if not force_refresh:
                self._load_token_from_disk()
                if self._token and time.time() < (self._token_expires_at - 300):
                    return self._token

            if not self.configured:
                raise NamuhError("나무증권 APPKEY 또는 Secret Key가 설정되지 않았습니다.")

            url = f"{BASE_URL}/oauth2/token"
            data = {
                "appkey": self.app_key,
                "appsecretkey": self.app_secret,
                "grant_type": "client_credentials",
                "scope": "oob",
            }
            try:
                res = _nh_post(url, read=True, data=data, timeout=10)
                body = res.json()
            except Exception as e:
                raise NamuhError(f"나무증권 토큰 발급 통신 오류: {e}")

            if res.status_code != 200 or "access_token" not in body:
                err_msg = body.get("error_description") or body.get("message") or res.text
                raise NamuhError(f"나무증권 인증 실패: {err_msg}", body)

            self._token = body["access_token"]
            expires_in = float(body.get("expires_in") or 86400)
            self._token_expires_at = now + expires_in
            self._save_token_to_disk()
            logger.info(f"나무증권 OAuth2 토큰 발급/갱신 완료 (유효 {expires_in / 3600:.0f}시간)")
            return self._token

    def recover_token(self, bad_token: str) -> bool:
        """NH 가 토큰을 무효라고 할 때(IGW40043) 한 번 되살린다. 새 토큰이 생겼으면 True.

        1) 다른 스레드가 이미 바꿨으면 그대로 쓴다.
        2) 디스크에 다른 프로세스가 받은 유효 토큰이 있으면 그걸 쓴다 — 재발급하지
           않으므로 상대 프로세스 토큰을 죽이지 않는다.
        3) 그래도 없으면 새로 받는다. 단 60초에 한 번만 (재발급끼리 서로 죽이는
           핑퐁·호출 건수 낭비를 막는다).
        """
        with self._token_lock:
            if self._token and self._token != bad_token and time.time() < self._token_expires_at - 300:
                return True
            self._token, self._token_expires_at = None, 0.0
            self._load_token_from_disk()
            if self._token and self._token != bad_token:
                logger.warning("나무증권 토큰이 무효라 다른 프로세스가 받아 둔 토큰으로 바꿉니다.")
                nh_watch.mark_recover("토큰 무효 → 저장된 토큰으로 교체")
                return True
            if time.time() - self._last_recover < 60:
                self._token, self._token_expires_at = None, 0.0
                return False
            self._last_recover = time.time()
            logger.warning("나무증권 토큰이 무효라 새로 발급합니다.")
            try:
                self.get_token(force_refresh=True)
                nh_watch.mark_recover("토큰 무효 → 새로 발급")
                return True
            except NamuhError as e:
                logger.warning(f"나무증권 토큰 재발급 실패: {e.message}")
                return False

    def _headers(self, tr_id: str = "") -> Dict[str, str]:
        """나무증권은 TR ID 헤더를 쓰지 않는다. Bearer 토큰과 content-type 뿐이다.

        tr_id 인자는 옛 호출부 호환을 위해 남겨두고 무시한다 —
        한국투자증권 규격(tr_id, appkey, appsecret 헤더)을 쓰고 있었는데
        실제 응답은 IGW40401 '제공하지 않는 API URI' 였다.
        """
        return {
            "content-type": "application/json; charset=UTF-8",
            "Authorization": f"Bearer {self.get_token()}",
        }

    # 계좌 종류 코드 (/n2/acctinfo 의 acct_type). 모의계좌에서 실측했다:
    # 모의 계좌는 03, 실전 계좌(CMA 포함)는 01 로 나온다. 02 도 실전이다.
    ACCT_TYPE_MOCK = {"03"}
    ACCT_TYPE_LIVE = {"01", "02"}

    def check_account_type(self) -> Dict[str, Any]:
        """설정된 계좌가 지금 모드(모의/실전)에 맞는 종류인지 확인한다.

        잡는 것 : 모의계좌 번호를 실전 모드에 넣었거나 그 반대. 계좌번호 오타
                  (이 키에 딸린 계좌 목록에 없음).
        못 잡는 것: 실전 계좌인데 해외주식 거래가 개설되지 않은 경우. CMA 도
                  실전(01)으로 나온다 — 그건 잔고·주문 단계에서 드러난다.

        확인 자체가 실패하면(통신 오류·빈 목록) verified=False 로 돌려준다.
        그때는 막지 않는다. 확인하지 못한 것을 틀렸다고 단정하지 않는다.
        """
        want = self.ACCT_TYPE_MOCK if use_mock() else self.ACCT_TYPE_LIVE
        mode = "모의투자" if use_mock() else "실전"
        base = {"verified": False, "ok": True, "mode": mode,
                "expected": sorted(want), "type": None, "message": ""}
        try:
            res = _nh_post(f"{trade_base_url()}/n2/acctinfo", read=True,
                           auth=self, json={"Input_0": {}}, timeout=10)
            data = res.json()
        except Exception as e:
            return {**base, "message": f"계좌 종류를 확인하지 못했습니다(통신 오류): {e}"}

        rows = data.get("Output_0") if isinstance(data, dict) else None
        if res.status_code != 200 or not isinstance(rows, list) or not rows:
            return {**base, "message": f"계좌 종류를 확인하지 못했습니다 "
                                       f"(rsp_cd={data.get('rsp_cd') if isinstance(data, dict) else '-'})"}

        mine = [r for r in rows if str(r.get("acct_no", "")).strip() == self.account_no]
        others = sorted({f"{self._mask(r.get('acct_no'))}({str(r.get('acct_type', '')).strip()})"
                         for r in rows})
        if not mine:
            return {**base, "verified": True, "ok": False, "accounts": others,
                    "message": f"설정된 계좌 {self.masked_account()} 가 이 API 키의 계좌 목록에 "
                               f"없습니다. 계좌번호를 확인하세요 (목록: {', '.join(others)})"}

        kind = str(mine[0].get("acct_type", "")).strip()
        if kind not in want:
            is_mock_acct = kind in self.ACCT_TYPE_MOCK
            return {**base, "verified": True, "ok": False, "type": kind, "accounts": others,
                    "message": f"{mode} 모드인데 설정된 계좌 {self.masked_account()} 는 "
                               f"{'모의투자' if is_mock_acct else '실전'} 계좌(종류 {kind})입니다. "
                               f"NAMUH_MOCK 과 계좌번호를 맞추세요."}
        return {**base, "verified": True, "ok": True, "type": kind, "accounts": others,
                "message": f"{mode} 계좌 확인 (종류 {kind})"}

    @staticmethod
    def _mask(v: Any) -> str:
        v = str(v or "").strip()
        return v[:3] + "*" * max(0, len(v) - 7) + v[-4:] if len(v) > 7 else v

    def test_connection(self) -> Dict[str, Any]:
        """API Key 유효성 및 계좌 연결 테스트."""
        if not self.configured:
            return {"success": False, "message": "APPKEY와 Secret Key를 모두 입력하세요."}
        try:
            # 만료 전 재발급 금지(공식 문서). 예전에는 여기서 force_refresh=True 로
            # 불러, 실전 봇을 만들 때마다·키를 저장할 때마다 새 토큰을 받았다.
            # 규칙 위반이고 호출 건수도 쓴다. 이제 메모리·디스크에 유효한 토큰이
            # 있으면 그걸 쓴다. 디스크 토큰은 앱키 해시에 묶여 있어 키를 바꾸면
            # 옛 토큰을 쓰지 않는다.
            self.get_token()
            try:
                # 연결 확인이므로 캐시가 아닌 실제 응답으로 본다.
                bal = self.get_balance(fresh=True)
            except NamuhError as e:
                # 저장된 토큰이 서버에서 거부됐을 때만(키 폐기·교체) 한 번 새로
                # 받는다. 그 외 실패는 토큰 문제가 아니므로 재발급하지 않는다.
                if not _is_auth_error(e):
                    raise
                logger.warning(f"저장된 나무증권 토큰이 거부돼 한 번 새로 발급합니다: {e.message}")
                self.get_token(force_refresh=True)
                bal = self.get_balance(fresh=True)
            acct = self.check_account_type()
            # 계좌가 모드와 확실히 어긋나면 연결 실패로 본다. 모의 계좌로 실전
            # 주문을 내거나 그 반대면 주문이 전부 거부된다.
            if acct["verified"] and not acct["ok"]:
                return {"success": False, "message": acct["message"],
                        "balance": bal, "accountCheck": acct}
            note = "" if acct["verified"] else f" · ⚠️ {acct['message']}"
            return {
                "success": True,
                "message": f"나무증권 연결 성공 (USD 예수금: ${bal.get('usdAvailable', 0):,.2f}){note}",
                "balance": bal,
                "accountCheck": acct,
            }
        except NamuhError as e:
            return {"success": False, "message": e.message}
        except Exception as e:
            return {"success": False, "message": str(e)}

    def get_balance(self, fresh: bool = False) -> Dict[str, Any]:
        """해외주식 잔고 조회 (POST /gbstock/inquiry/v1/balance).

        공식 문서 기준이다. 예전에는 한국투자증권 규격(GET
        /uapi/overseas-stock/..., TR ID TTTS3012R, 계좌번호 8+2 분할)을
        쓰고 있었고 실제 응답은 IGW40401 '제공하지 않는 API URI' 였다.
        """
        if not self.configured:
            raise NamuhError("나무증권 계정 키가 설정되지 않았습니다.")
        if not self.account_no:
            raise NamuhError("나무증권 계좌번호가 설정되지 않았습니다 (NAMUH_ACCOUNT_NO).")

        # 나무증권은 호출 건수를 센다. 화면 폴링·거래소 대조·LOC 접수·체결
        # 확인이 겹치면 한도를 넘는다 — 실제로 LOC 접수 직전 잔고 조회가
        # HTTP 429(IGW42903)로 튕겨 그날 주문을 못 냈다. 변화를 봐야 하는
        # 호출(_await_fill)만 fresh=True 로 캐시를 건너뛴다.
        ck = self._token_cache_key()
        if not fresh:
            with _BALANCE_LOCK:
                hit = _BALANCE_CACHE.get(ck)
            if hit and (time.time() - hit[0]) < _BALANCE_TTL_SEC:
                return dict(hit[1])

        endpoint = f"{trade_base_url()}/gbstock/inquiry/v1/balance"
        body = {
            "Input_0": {
                "act_no": self.account_no,      # 11자리 그대로 (쪼개지 않는다)
                "qut_iqr_dit_cd": "9",          # 9.전체
                "fc_sec_trd_nat_cd": NAT_US,    # 200.미국
                "cur_cd": "USD",
                "xns_dit_cd": "0",              # 비용 미포함
            }
        }
        try:
            res = _nh_post(endpoint, read=True, auth=self,
                           json=body, timeout=10)
        except Exception as e:
            raise NamuhError(f"나무증권 잔고 조회 통신 오류: {e}")

        if res.status_code != 200:
            raise NamuhError(
                f"나무증권 잔고 조회 실패 (HTTP {res.status_code}): {(res.text or '')[:200]}")
        try:
            b = res.json()
        except Exception:
            raise NamuhError(f"나무증권 잔고 응답을 해석하지 못했습니다: {(res.text or '')[:200]}")

        # 성공 코드는 rt_cd 가 아니라 rsp_cd 다. 조회 성공은 00166.
        rsp_cd = str(b.get("rsp_cd", ""))
        if "Output_0" not in b and rsp_cd not in ("00166", "0"):
            raise NamuhError(
                f"나무증권 잔고 조회 거부 ({rsp_cd}): {b.get('rsp_msg') or str(b)[:160]}")

        o0 = b.get("Output_0") or {}
        usd_avail = float(o0.get("fc_dca") or 0.0)          # 외화예수금
        usd_total = float(o0.get("fc_aet_amt") or usd_avail)  # 외화자산금액

        holdings: Dict[str, Dict[str, Any]] = {}
        for it in (b.get("Output_1") or []):
            # 티커는 tck_iem_cd 를 먼저 본다. 계좌에 따라 iem_cd 에 티커가 아닌
            # 종목 식별코드가 들어올 수 있고, 그러면 티커로 찾는 거래소 대조가
            # 통째로 어긋난다. 모의계좌는 iem_cd 에 티커가 들어온다.
            tkr = str(it.get("tck_iem_cd") or it.get("iem_cd") or "").strip().upper()
            qty = float(it.get("cns_bse_bnc_qty") or 0.0)   # 체결기준잔고수량
            if not tkr or qty <= 0:
                continue
            holdings[tkr] = {
                "qty": qty,
                "sellableQty": float(it.get("sll_pbl_qty1") or qty),
                "avgPrice": float(it.get("fc_phs_uit_pr") or 0.0),   # 외화매입단가
                "lastPrice": float(it.get("fc_sec_end_pr") or 0.0),  # 외화증권종가
                "evalAmountUsd": float(it.get("fc_eal_amt") or 0.0),
                "pnlUsd": float(it.get("fc_eal_pls_amt") or 0.0),
                "name": str(it.get("iem_nm", "")).strip(),
                "currency": str(it.get("cur_cd", "USD")).strip() or "USD",
            }

        result = {
            "success": True,
            "usdAvailable": usd_avail,
            "usdTotal": usd_total,
            "krwDeposit": float(o0.get("krw_dca") or 0.0),
            "totalAssetKrw": float(o0.get("tot_aet_amt") or 0.0),
            "holdings": holdings,
            # 대조에 쓰는 표준 형식. 매도가능 수량 기준이 안전하다.
            "qtyByTicker": {t: v["qty"] for t, v in holdings.items()},
            "sellableByTicker": {t: v["sellableQty"] for t, v in holdings.items()},
            "accountNo": self.masked_account(),
            "rspCd": rsp_cd,
        }
        with _BALANCE_LOCK:
            _BALANCE_CACHE[ck] = (time.time(), dict(result))
        return result

    def quote(self, ticker: str) -> Dict[str, Any]:
        """해외주식 현재가 상세 (POST /gbstock/quote/v1/current).

        현재가뿐 아니라 최우선 호가까지 준다. 실제로 체결될 가격은 호가이므로
        지정가·LOC 주문을 낼 때 이 값을 쓰는 것이 맞다.
        """
        sym = ticker.upper().strip()
        if not self.configured:
            raise NamuhError("나무증권 계정 키가 설정되지 않았습니다.")
        try:
            res = _nh_post(f"{BASE_URL}/gbstock/quote/v1/current", read=True,
                           auth=self,
                                json={"Input_0": {"iem_cd": sym}}, timeout=8)
            b = res.json()
        except Exception as e:
            raise NamuhError(f"나무증권 시세 조회 통신 오류 ({sym}): {e}")

        rsp_cd = str(b.get("rsp_cd", ""))
        o = b.get("Output_0") or {}
        if res.status_code != 200 or not o:
            raise NamuhError(
                f"나무증권 시세 조회 거부 ({rsp_cd}): "
                f"{b.get('rsp_msg') or (res.text or '')[:160]}")

        price = float(o.get("trdprc") or 0.0)
        if price <= 0:
            raise NamuhError(f"{sym} 현재가가 0 입니다 (응답 {rsp_cd}).")
        return {
            "ticker": sym,
            "price": price,
            "bid": float(o.get("best_bid1") or 0.0),
            "ask": float(o.get("best_ask1") or 0.0),
            "prevClose": float(o.get("hst_trdprc") or 0.0),
            "changePct": float(o.get("pctchng") or 0.0),
            "open": float(o.get("open_prc") or 0.0),
            "high": float(o.get("high") or 0.0),
            "low": float(o.get("low") or 0.0),
            "volume": float(o.get("acvol") or 0.0),
            "exchange": str(o.get("exch_id") or "").strip(),
            "name": str(o.get("iem_nm") or "").strip(),
            "currency": str(o.get("currency_unit") or "USD").strip(),
            "marketPeriod": str(o.get("marketperiod_cls") or "").strip(),
            "source": "namuh",
        }

    def get_price(self, ticker: str) -> float:
        """미국 주식 현재가(USD)."""
        sym = ticker.upper().strip()
        with _price_lock:
            now = time.time()
            if sym in _price_cache:
                t, p = _price_cache[sym]
                if now - t < _PRICE_TTL and p > 0:
                    return p

        # 1) 나무증권 현재가 (공식 규격). 이것이 실제 매매하는 시세다.
        if self.configured:
            try:
                p = self.quote(sym)["price"]
                with _price_lock:
                    _price_cache[sym] = (time.time(), p)
                return p
            except NamuhError as e:
                logger.warning(f"나무증권 시세 실패, 공개 시세로 넘어갑니다 ({sym}): {e}")
                nh_watch.mark_fallback(sym, e)

        # 2) 공개 시세 (Yahoo Finance). 출처가 다르다는 것을 숨기지 않는다.
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1m&range=1d"
            res = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=5)
            if res.status_code == 200:
                price = float(res.json()["chart"]["result"][0]["meta"]["regularMarketPrice"])
                if price > 0:
                    with _price_lock:
                        _price_cache[sym] = (time.time(), price)
                    return price
        except Exception as e:
            logger.warning(f"공개 시세 수신 실패 ({sym}): {e}")

        # 받지 못하면 값을 지어내지 않는다.
        raise NamuhError(
            f"{sym} 현재가를 받지 못했습니다 (나무증권·공개시세 모두 실패). "
            f"추정치로 매매하지 않습니다.")

    def get_ticker(self, ticker: str) -> Dict[str, Any]:
        """미국 주식 현재가 및 등락률 요약 (시세 바·목록 표시용)."""
        sym = ticker.upper().strip()
        info = NAMUH_STOCKS.get(sym, {})
        if self.configured:
            try:
                q = self.quote(sym)
                return {
                    "symbol": sym,
                    "coin": sym,
                    "name": info.get("name") or q.get("name") or sym,
                    "price": q["price"],
                    "changePercent": q.get("changePct", 0.0),
                    "prevClose": q.get("prevClose", 0.0),
                    "source": "namuh",
                }
            except NamuhError as e:
                logger.warning(f"나무증권 틱 시세 실패, 공개 시세로 넘어갑니다 ({sym}): {e}")
                nh_watch.mark_fallback(sym, e)
        p = self.get_price(sym)
        return {
            "symbol": sym,
            "coin": sym,
            "name": info.get("name") or sym,
            "price": p,
            "changePercent": None,
            "source": "public",
        }

    def get_candles(self, ticker: str, interval: str = "24h", limit: int = 100) -> List[Dict[str, Any]]:
        """미국 주식 캔들 데이터 수신."""
        sym = ticker.upper().strip()
        # 공개 야후 파이낸스 차트 API로 표준 일봉/시간봉 수신
        range_str = "60d" if interval in ("1h", "6h", "24h") else "5d"
        interval_str = "1d" if interval in ("12h", "24h") else ("60m" if interval in ("1h", "6h") else "15m")
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range={range_str}&interval={interval_str}"
        candles: List[Dict[str, Any]] = []
        try:
            res = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=8)
            if res.status_code == 200:
                result = res.json()["chart"]["result"][0]
                timestamps = result.get("timestamp", [])
                quote = result["indicators"]["quote"][0]
                for idx, t in enumerate(timestamps):
                    o = quote["open"][idx]
                    h = quote["high"][idx]
                    l = quote["low"][idx]
                    c = quote["close"][idx]
                    v = quote["volume"][idx]
                    if None not in (o, h, l, c) and c > 0:
                        candles.append({
                            "time": int(t * 1000),
                            "open": float(o),
                            "high": float(h),
                            "low": float(l),
                            "close": float(c),
                            "volume": float(v or 0.0),
                        })
        except Exception as e:
            logger.warning(f"미국 주식 캔들 수신 예외 ({sym}): {e}")

        if not candles:
            # 합성 캔들을 만들지 않는다.
            #
            # 예전에는 현재가로 limit 개의 가짜 봉(고가 ×1.01, 저가 ×0.99)을
            # 찍어냈다. 그 위에서 RSI·MACD·이동평균이 계산되므로, 지표가
            # 가리키는 것이 시장이 아니라 만들어낸 숫자가 된다. 봇 루프는
            # 캔들 예외를 '판단 보류' 로 처리한다 — 그쪽이 맞다.
            raise NamuhError(
                f"{sym} 캔들을 받지 못했습니다 ({interval}). 합성 데이터로 "
                f"지표를 계산하지 않습니다.")
        return candles[-limit:] if limit else candles

    def orderable(self, ticker: str = "TQQQ") -> Dict[str, Optional[float]]:
        """실제 주문 가능 금액 (POST /gbstock/inquiry/v1/buyableAmount · 처리구분 1 매수가능금액).

        잔고의 외화예수금(fc_dca)에는 결제 전 매도 대금이 없다. 2026-10-06 실계좌: BMNR 10주를
        팔아 예수금 $0 · 주문가능 $269.74 였다. 원화 증거금(통합증거금) 주문가능금액도 따로 온다
        (원화 예수금 0 · 주문가능 2,945,222원). 반환 {usd, krw} — 못 받으면 None. 15초 캐시.
        """
        key = f"{self.account_no}:{ticker}"
        hit = _ORDERABLE_CACHE.get(key)
        if hit and time.time() - hit[0] < _ORDERABLE_TTL_SEC:
            return dict(hit[1])
        out: Dict[str, Optional[float]] = {"usd": None, "krw": None}
        for cur, name in ((MARGIN_USD, "usd"), (MARGIN_KRW, "krw")):
            try:
                res = _nh_post(f"{trade_base_url()}/gbstock/inquiry/v1/buyableAmount", read=True,
                               auth=self, timeout=10,
                               json={"Input_0": {"act_no": self.account_no, "pcs_dit": "1", "fc_sec_trd_nat_cd": NAT_US,
                                                 "iem_cd": ticker, "wtm_cur_knd_cd": cur, "oss_orr_knd_cd": "1",
                                                 "ahi_nmn_pr_tp_cd": ORD_LIMIT}})
                o = (res.json() or {}).get("Output_0") or {}
                if res.status_code == 200 and o.get("orr_pbl_amt") is not None:
                    out[name] = float(o.get("orr_pbl_amt") or 0.0)
            except Exception as e:
                logger.warning(f"매수가능금액 조회 실패({name}): {e}")
        if out["usd"] is not None or out["krw"] is not None:
            _ORDERABLE_CACHE[key] = (time.time(), dict(out))
        return out

    def with_orderable(self, balance: Dict[str, Any], ticker: str = "TQQQ") -> Dict[str, Any]:
        """잔고에 실제 주문 가능 금액을 얹는다. 예수금은 usdDeposit · krwDepositRaw 로 남긴다."""
        if use_mock():
            return balance                       # 모의계좌는 예수금 = 주문가능 (달러만)
        ob = self.orderable(ticker)
        out = {**balance, "usdDeposit": balance.get("usdAvailable"), "krwDepositRaw": balance.get("krwDeposit")}
        if ob["usd"] is not None:
            out["usdAvailable"] = ob["usd"]
        if ob["krw"] is not None:
            out["krwDeposit"] = ob["krw"]
        out["orderableKnown"] = ob["usd"] is not None or ob["krw"] is not None
        return out

    def held_qty(self, ticker: str) -> float:
        """계좌의 실제 보유 주수. 체결 확인에 쓴다."""
        return float(self.get_balance(fresh=True)
                     .get("qtyByTicker", {}).get(ticker.upper().strip(), 0.0))

    def _require_market_open(self, what: str) -> None:
        ses = market_session()
        if not ses["open"]:
            raise NamuhError(
                f"미국 정규장이 열려 있지 않아 {what}를 보류합니다 — {ses['reason']}. "
                f"닫힌 장에 낸 주문은 체결되지 않는데 장부에는 남을 수 있습니다.")

    def _order_dates(self) -> List[str]:
        """주문체결내역의 주문일자 후보. 미국 날짜와 한국 날짜가 갈리는 시간(한국 0~5시)이 있다.

        2026-10-02 모의계좌 실측: 한국 23시대 주문은 그날 날짜(미국 날짜와 같다)로 나온다.
        자정 뒤 주문이 어느 쪽으로 잡히는지는 확인하지 못해 둘 다 본다.
        """
        et, _ = _us_eastern_now()
        kst = datetime.now(timezone.utc) + timedelta(hours=9)
        return list(dict.fromkeys([et.strftime("%Y%m%d"), kst.strftime("%Y%m%d")]))

    def order_fill(self, order_id: Any) -> Optional[Dict[str, Any]]:
        """주문번호 하나의 실제 체결 (POST /gbstock/inquiry/v1/unexecuted — 이름과 달리 체결 · 미체결 모두).

        종목 칸(iem_cd)에는 티커가 아니라 ISIN 이 온다(TQQQ = US74347X8314) — 주문번호로 찾는다.
        반환 {qty 체결수량, price 체결가, unfilled 미체결, canceled 취소, limit 주문단가, date} · 없으면 None.
        """
        try:
            want = int(str(order_id))
        except (TypeError, ValueError):
            return None
        return self.order_statuses([want]).get(want)

    def order_statuses(self, order_ids: List[Any]) -> Dict[int, Dict[str, Any]]:
        """주문번호 여러 개의 체결 · 취소 상태를 날짜당 한 번의 조회로 본다 (order_fill 과 같은 형식).

        매매구분 칸은 sby_dit_cd 다 (2026-12-21 부터 옛 이름 oss_sby_dit_cd 는 IGW40099 로 거부된다).
        봇 주문이 앱에서 취소됐는지 장중에 몇 분마다 살피는 데 쓴다 — 주문마다 조회하면
        호출 한도(429)를 금방 태운다. 목록에 없는 주문번호는 결과에 넣지 않는다.
        """
        want = set()
        for x in order_ids:
            try:
                want.add(int(str(x)))
            except (TypeError, ValueError):
                continue
        found: Dict[int, Dict[str, Any]] = {}
        cancels: Dict[int, Dict[str, Any]] = {}
        if not want:
            return found
        for dt in self._order_dates():
            res = _nh_post(f"{trade_base_url()}/gbstock/inquiry/v1/unexecuted", read=True, auth=self,
                           json={"Input_0": {"orr_dt": dt, "act_no": self.account_no, "sby_dit_cd": "0",
                                             "sot_dit": "1", "ost_cns_dit": "0"}}, timeout=10)
            try:
                body = res.json()
            except Exception:
                raise NamuhError(f"주문체결내역 응답을 읽지 못했습니다 (HTTP {res.status_code})")
            if res.status_code != 200:
                raise NamuhError(f"주문체결내역 조회 실패 ({body.get('rsp_cd')}): {body.get('rsp_msg')}", body)
            for r in body.get("Output_0") or []:
                try:
                    orr, org = int(r.get("orr_no")), int(r.get("org_orr_no") or 0)
                except (TypeError, ValueError):
                    continue
                if orr in want and orr not in found:
                    found[orr] = {"qty": float(r.get("cns_qty") or 0), "price": float(r.get("cns_pr") or 0),
                                  "unfilled": float(r.get("ny_cns_orr_qty") or 0),
                                  "canceled": float(r.get("can_qty") or 0),
                                  "limit": float(r.get("fc_orr_uit_pr") or 0), "date": str(r.get("orr_dt") or dt)}
                if org in want and str(r.get("cor_can_dit_cd") or "") == "2" and org not in cancels:
                    # 앱 등에서 취소하면 원주문 줄이 목록에서 빠지고 '취소' 줄(org_orr_no = 원주문)만 남는다
                    # (2026-10-30 SOXL: LOC 5건 · 지정가 매도 1건). 원주문 줄이 없으면 체결 0 · 전량 취소로 본다.
                    cancels[org] = {"qty": 0.0, "price": 0.0, "unfilled": 0.0, "canceled": float(r.get("orr_qty") or 0),
                                    "limit": 0.0, "date": str(r.get("orr_dt") or dt), "canceledBy": str(orr)}
            if want <= set(found):
                break
        for org, c in cancels.items():
            found.setdefault(org, c)
        return found

    @staticmethod
    def is_canceled(st: Optional[Dict[str, Any]], units: float) -> bool:
        """이 주문이 (체결 없이 남은 몫까지) 취소돼 더는 거래소에 살아 있지 않은가."""
        if not st:
            return False
        if st.get("canceledBy"):
            return True
        return float(st.get("unfilled") or 0) <= 0 and float(st.get("canceled") or 0) > 0 \
            and float(st.get("qty") or 0) < float(units) - 1e-9

    def _fill_price(self, order_id: Any, filled: float) -> Optional[float]:
        """체결된 주문의 실제 체결가. 못 찾으면 None (호출부는 주문 판단 시세로 적는다)."""
        if not order_id or str(order_id).startswith(("UNKNOWN", "MOCK")):
            return None
        for i in range(FILL_LOOKUP_TRIES):
            try:
                f = self.order_fill(order_id)
            except Exception as e:                # 체결가는 덤이다 — 조회가 어떻게 실패해도 주문 결과를 망치지 않는다
                logger.warning(f"체결가 조회 실패 ({order_id} · {i + 1}/{FILL_LOOKUP_TRIES}): {e}")
                f = None
            if f and f["price"] > 0 and f["qty"] >= filled - 1e-9:
                return f["price"]
            if i < FILL_LOOKUP_TRIES - 1:
                time.sleep(FILL_LOOKUP_WAIT)
        logger.warning(f"주문 {order_id} 의 실제 체결가를 찾지 못했습니다 — 판단 시점 시세로 적습니다.")
        return None

    def _cancel_rest(self, order_id: Any, sym: str, order_type: str) -> Tuple[bool, str]:
        """남은 미체결을 거둔다. (거뒀거나 거둘 필요 없음, 안내 문구)."""
        if order_type == ORD_LOC:
            return True, ""                      # LOC 는 마감에 붙는 것이라 거두지 않는다
        if not order_id:
            return False, " 주문번호를 몰라 남은 주문을 거둘 수 없습니다 — 나무증권 앱에서 확인하세요."
        try:
            self.cancel_order(order_id, sym)
            return True, " 남은 미체결 주문은 취소했습니다."
        except Exception as e:
            return False, f" 남은 미체결 주문 취소도 실패했습니다({e})."

    def _resolve_unknown(self, side: str, sym: str, qty: int, price: float, qty_before: float,
                         order_id: str, order_type: str, why: str) -> Dict[str, Any]:
        """결과를 모르는 주문을 잔고 변화로 확인한다.

        전량 체결이 잔고로 확인되면 정상 체결로 돌려준다(호출부가 평소대로 장부에 적는다).
        그 밖에는 — 안 붙음 · 일부만 · 잔고를 못 읽음 — 주문이 살아 있을 수 있으므로
        OrderUnknown 을 던진다. 주문번호를 알면 남은 것을 거둔다.
        """
        what = "매수" if side == "buy" else "매도"
        sign = 1.0 if side == "buy" else -1.0
        deadline = time.time() + UNKNOWN_RESOLVE_SEC
        moved, reads = 0.0, 0
        while True:
            try:
                now_qty = self.held_qty(sym)
                reads += 1
                moved = max(0.0, (now_qty - qty_before) * sign)
                if moved >= qty - 1e-9:
                    break
            except NamuhError as e:
                logger.warning(f"{sym} {what} 결과 확인용 잔고 조회 실패: {e}")
            if time.time() >= deadline:
                break
            time.sleep(UNKNOWN_POLL_SEC)
        if reads and moved >= qty - 1e-9:
            logger.warning(f"{sym} {what} 주문 응답을 못 받았지만({why}) 잔고로 {qty}주 체결을 확인했습니다.")
            fp = self._fill_price(order_id, qty) if order_id else None
            out = {"orderId": order_id or f"UNKNOWN-{int(time.time())}", "ticker": sym, "units": float(qty),
                   "price": price, "fillPrice": fp, "status": "FILLED", "requestedUnits": float(qty),
                   "orderType": order_type, "resolvedFromUnknown": True}
            out["amountUsd" if side == "buy" else "proceedsUsd"] = qty * (fp or price)
            return out
        cancelled, note = self._cancel_rest(order_id, sym, order_type)
        seen = (f"잔고로 본 체결 {moved:.0f}/{qty}주" if reads else "잔고도 읽지 못했습니다")
        raise OrderUnknown(
            f"{sym} {what} 주문 결과를 확인하지 못했습니다 — {why}. {seen}.{note} "
            f"다시 주문하지 않습니다. 장부와 계좌가 맞고 정규장이 끝나면 봇이 다시 움직입니다.",
            side=side, ticker=sym, qty=qty, price=price, qty_before=qty_before,
            order_id=order_id, filled=moved, order_type=order_type)

    def market_buy(self, ticker: str, amount_usd: float = 0.0,
                   order_type: str = "", units: float = 0.0,
                   limit_price: float = 0.0,
                   await_fill: bool = True) -> Dict[str, Any]:
        """미국 주식 매수 (라오어 무한매수 금액 또는 정수 주수 기준 주문).

        await_fill=False 는 LOC(장마감 지정가) 전용이다. LOC 는 마감
        동시호가에서만 붙으므로 접수 직후 몇 초를 기다려봐야 늘 '미체결'
        이다. 그때 예외를 던지면 호출부는 '안 샀다' 로 처리하는데 주문은
        거래소에 살아 있어, 봉마다 주문이 쌓인다. 그래서 LOC 는 접수만
        확인하고 (status=ACCEPTED, units=0) 체결은 다음 세션에 잔고
        변화로 정산한다.
        """
        sym = ticker.upper().strip()
        order_type = (order_type or DEFAULT_ORDER_TYPE).strip()
        price = limit_price if limit_price > 0 else self.get_price(sym)
        if price <= 0:
            raise NamuhError(f"현재가를 조회할 수 없습니다: {sym}")
        # 상한을 따로 주지 않은 지정가는 현재가 + 여유폭으로 건다. 이 값이
        # 수량 계산의 기준도 되므로, 최악의 체결가로 사도 배정액을 넘지 않는다.
        if limit_price <= 0 and order_type != ORD_MARKET:
            price = round(price * (1 + LIMIT_SLIP_PCT / 100.0), 2)

        if units > 0:
            qty = int(units)
        else:
            # 배정액을 넘지 않게 내림한다.
            qty = int(amount_usd // price)
        if qty < 1:
            raise NamuhError(
                f"1회 배정액 ${amount_usd:,.2f} 이 {sym} 1주 값 ${price:,.2f} 보다 "
                f"작아 매수하지 않습니다. 분할수를 줄이거나 운용자본을 늘리세요.")
        actual_amt = qty * price

        if not self.configured:
            logger.info(f"[모의 주문] 나무증권 매수 접수: {sym} {qty}주 @ ${price:,.2f} (${actual_amt:,.2f}) | {order_type or 'LOC'}")
            return {
                "orderId": f"MOCK-BUY-{int(time.time()*1000)}",
                "ticker": sym,
                "units": float(qty),
                "price": price,
                "amountUsd": actual_amt,
                "status": "FILLED",
                "orderType": order_type or "LOC",
            }

        # 실주문 전에 장이 열려 있는지 본다.
        self._require_market_open("매수")
        # 잔고를 한 번만 받아 두 곳에 쓴다: 체결 확인의 기준 수량, 증거금 통화 선택.
        bal_before = self.get_balance(fresh=True)
        qty_before = float(bal_before.get("qtyByTicker", {}).get(sym, 0.0))

        # 공식 문서: POST /gbstock/order/v1/buy
        # 예전에는 한국투자증권 규격(/uapi/overseas-stock/v1/trading/order,
        # TR TTTT1002U, CANO 8+2 분할)을 쓰고 있었다.
        inp = {
            "act_no": self.account_no,          # 11자리 그대로
            "fc_sec_trd_nat_cd": NAT_US,        # 200.미국
            "iem_cd": sym,                      # 예: AAPL (순수 티커)
            "orr_qty": int(qty),
            "ahi_nmn_pr_tp_cd": order_type,
            "wtm_cur_knd_cd": margin_code(qty * price, self.with_orderable(bal_before, sym)),
        }
        # 단가는 지정가 계열에서만 필수다 (00/11/12/61/62/63). 소수점 2자리.
        if order_type != ORD_MARKET:
            inp["fc_orr_uit_pr"] = round(price, 2)

        try:
            # 주문은 재시도하지 않는다 (read=False)
            res = _nh_post(f"{trade_base_url()}/gbstock/order/v1/buy", read=False,
                           auth=self, json={"Input_0": inp}, timeout=10)
        except NamuhError:
            raise
        except Exception as e:
            if not maybe_sent(e):
                raise NamuhError(f"나무증권 매수 주문 통신 오류 (주문이 나가기 전): {e}")
            if not await_fill:
                raise OrderUnknown(
                    f"{sym} LOC 매수 접수 응답이 끊겼습니다 ({type(e).__name__}) — 접수됐을 수 있어 다시 내지 "
                    f"않습니다. 마감 뒤 잔고로 확인합니다.", side="buy", ticker=sym, qty=qty, price=price,
                    qty_before=qty_before, order_type=order_type)
            return self._resolve_unknown("buy", sym, qty, price, qty_before, "", order_type,
                                         f"주문 응답이 끊겼습니다 ({type(e).__name__})")
        try:
            res_data = res.json()
        except Exception:
            if 400 <= res.status_code < 500:
                raise NamuhError(f"나무증권 매수 주문 거부 (HTTP {res.status_code}): {(res.text or '')[:160]}")
            if not await_fill:
                raise OrderUnknown(f"{sym} LOC 매수 응답을 읽지 못했습니다 (HTTP {res.status_code}) — 다시 내지 않습니다.",
                                   side="buy", ticker=sym, qty=qty, price=price, qty_before=qty_before,
                                   order_type=order_type)
            return self._resolve_unknown("buy", sym, qty, price, qty_before, "", order_type,
                                         f"주문 응답을 읽지 못했습니다 (HTTP {res.status_code})")

        # 주문 완료 코드는 00171 이다 (rt_cd 가 아니다).
        rsp_cd = str(res_data.get("rsp_cd", ""))
        order_id = str((res_data.get("Output_0") or {}).get("orr_no") or "")
        if res.status_code >= 500 and not order_id:
            # 게이트웨이 시간 초과(502 · 504)는 JSON 오류 본문을 줘도 주문이 이미 거래소에 닿았을 수 있다
            if not await_fill:
                raise OrderUnknown(f"{sym} LOC 매수 응답이 서버 오류(HTTP {res.status_code} · {rsp_cd})입니다 — "
                                   f"접수됐을 수 있어 다시 내지 않습니다.", side="buy", ticker=sym, qty=qty,
                                   price=price, qty_before=qty_before, order_type=order_type)
            return self._resolve_unknown("buy", sym, qty, price, qty_before, "", order_type,
                                         f"서버 오류 응답 (HTTP {res.status_code} · {rsp_cd})")
        if res.status_code != 200 or (not order_id and rsp_cd != "00171"):
            raise NamuhError(
                f"나무증권 매수 주문 실패 ({rsp_cd}): "
                f"{res_data.get('rsp_msg') or (res.text or '')[:160]}", res_data)

        if not await_fill:
            # LOC: 접수만 확인한다. 체결은 마감 뒤 잔고로 정산한다.
            return {
                "orderId": order_id,
                "ticker": sym,
                "units": 0.0,                 # 아직 아무것도 안 샀다
                "requestedUnits": float(qty),
                "price": price,
                "amountUsd": 0.0,
                "status": "ACCEPTED",
                "orderType": order_type,
                "qtyBefore": qty_before,
            }

        # 접수됐다고 체결된 것이 아니다. 실제 보유 수량 변화로 확인한다.
        self._fill_unreadable = False
        filled = self._await_fill(sym, qty_before, qty, "매수")
        if filled <= 0 and self._fill_unreadable:
            return self._resolve_unknown("buy", sym, qty, price, qty_before, order_id, order_type,
                                         f"접수(주문번호 {order_id}) 뒤 체결을 확인할 잔고를 읽지 못했습니다")
        if filled <= 0:
            cancelled, note = self._cancel_rest(order_id, sym, order_type)
            if not cancelled:
                raise OrderUnknown(
                    f"매수 주문({order_id})이 체결되지 않았는데 취소도 되지 않았습니다 — 주문이 살아 있을 수 "
                    f"있습니다.{note}", side="buy", ticker=sym, qty=qty, price=price, qty_before=qty_before,
                    order_id=order_id, order_type=order_type)
            raise NamuhError(
                f"매수 주문({order_id})이 체결되지 않았습니다 — {ORDER_TYPE_NAMES.get(order_type, order_type)} "
                f"${price:,.2f}. 장부를 바꾸지 않습니다.{note}")
        rest_unknown = False
        if filled < qty:
            # 일부만 붙었다 — 남은 주문이 거래소에 살아 있으면 나중에 붙어 장부 밖 물량이 된다
            cancelled, note = self._cancel_rest(order_id, sym, order_type)
            rest_unknown = not cancelled
            logger.warning(f"{sym} 매수 부분 체결 {filled:.0f}/{qty}주.{note}")
        # 실제 체결가 — 지정가는 한도보다 싸게 붙는다. 장부 · 손익 · 양도세 기록에 쓴다.
        fp = self._fill_price(order_id, filled)
        return {
            "remainderUnknown": rest_unknown,
            "orderId": order_id,
            "ticker": sym,
            "units": float(filled),
            "price": price,
            "fillPrice": fp,
            "amountUsd": filled * (fp or price),
            "status": "FILLED" if filled >= qty else "PARTIAL",
            "requestedUnits": float(qty),
            "orderType": order_type,
        }

    def cancel_order(self, order_id: Any, ticker: str,
                     qty: float = 0.0) -> Dict[str, Any]:
        """주문 취소 (POST /gbstock/order/v1/cancel).

        LOC 는 마감까지 거래소에 살아 있다. 익절로 포지션을 닫았는데 매수
        LOC 가 남아 있으면 마감 동시호가에 체결돼 포지션이 되살아난다.
        그래서 장부를 비울 때는 미체결 주문도 같이 거둬들여야 한다.

        NYSE 는 15:50 ET 이후 LOC 취소를 받지 않는다. 그 뒤의 취소는
        거부되므로, 호출부는 실패를 정상 경로로 다뤄야 한다.
        """
        sym = ticker.upper().strip()
        inp = {
            "act_no": self.account_no,
            "org_orr_no": int(order_id),
            "fc_sec_trd_nat_cd": NAT_US,
            "iem_cd": sym,
            "all_pat_dit_cd": "2" if qty and qty > 0 else "1",   # 2:일부, 1:전체
        }
        if qty and qty > 0:
            inp["can_qty"] = int(qty)

        try:
            res = _nh_post(f"{trade_base_url()}/gbstock/order/v1/cancel", read=False,
                           auth=self, json={"Input_0": inp}, timeout=10)
            data = res.json()
        except Exception as e:
            raise NamuhError(f"나무증권 주문 취소 통신 오류: {e}")

        rsp_cd = str(data.get("rsp_cd", ""))
        new_id = str((data.get("Output_0") or {}).get("orr_no") or "")
        # 취소 완료 코드는 00192 다.
        if res.status_code != 200 or (not new_id and rsp_cd != "00192"):
            raise NamuhError(
                f"나무증권 주문 취소 실패 ({rsp_cd}): "
                f"{data.get('rsp_msg') or (res.text or '')[:160]}", data)
        return {"cancelOrderId": new_id, "originalOrderId": str(order_id),
                "ticker": sym, "rspCd": rsp_cd}

    def _withdraw_unfilled(self, order_id: Any, sym: str, order_type: str) -> str:
        """즉시 체결을 기대한 주문이 안 붙었으면 거둬들인다.

        지정가는 안 붙어도 거래소에 그대로 남는다. 장부는 '안 샀다' 인데
        주문은 살아 있으니, 봉마다 주문이 쌓이고 나중에 한꺼번에 체결된다.
        LOC 는 원래 마감에 붙는 것이라 여기서 취소하지 않는다.
        """
        if order_type == ORD_LOC:
            return ""
        try:
            self.cancel_order(order_id, sym)
            return " 미체결 주문은 취소했습니다."
        except Exception as e:
            return f" 미체결 주문 취소도 실패했습니다({e}) — 나무증권 앱에서 확인하세요."

    @property
    def _fill_unreadable(self) -> bool:
        # 두 봇이 계좌 객체 하나를 같이 쓴다 — 스레드마다 따로 둔다 (한쪽이 다른 쪽 값을 덮지 않게)
        return getattr(_FILL_TL, "unreadable", False)

    @_fill_unreadable.setter
    def _fill_unreadable(self, v: bool) -> None:
        _FILL_TL.unreadable = bool(v)

    def _await_fill(self, sym: str, qty_before: float, want: float,
                    what: str, tries: int = 6, wait: float = 1.0) -> float:
        """주문 뒤 보유 수량이 얼마나 변했는지 확인한다 (실체결 수량).

        빗썸 경로가 이미 같은 방식으로 실체결을 맞춘다. 접수 응답의 수량을
        믿지 않는 이유는 지정가가 미체결·부분체결로 끝날 수 있어서다.
        """
        sign = 1.0 if what == "매수" else -1.0
        moved = 0.0
        reads = 0
        self._fill_unreadable = False
        for i in range(tries):
            time.sleep(wait)
            try:
                now_qty = self.held_qty(sym)
                reads += 1
            except NamuhError as e:
                logger.warning(f"체결 확인용 잔고 조회 실패({i + 1}/{tries}): {e}")
                continue
            moved = (now_qty - qty_before) * sign
            if moved >= want - 1e-9:
                return moved
        # 한 번도 못 읽었으면 '안 붙었다' 가 아니라 '모른다' 다 (호출부가 OrderUnknown 으로 다룬다)
        self._fill_unreadable = reads == 0
        if moved > 0:
            logger.warning(f"{sym} {what} 부분 체결: {moved:.0f}/{want:.0f}주")
        return max(0.0, moved)

    def market_sell(self, ticker: str, units: float,
                    order_type: str = "", limit_price: float = 0.0,
                    await_fill: bool = True) -> Dict[str, Any]:
        """미국 주식 매도 (전량 또는 쿼터 매도).

        await_fill=False 는 지정가를 걸어 두기만 한다 (무매법 엑셀 방식의 평단×1.10 매도).
        체결은 호출부가 주문번호로(order_fill) 확인한다. 응답이 끊기면 다시 내지 않도록 OrderUnknown.
        """
        sym = ticker.upper().strip()
        order_type = (order_type or DEFAULT_ORDER_TYPE).strip()
        price = limit_price if limit_price > 0 else self.get_price(sym)
        if limit_price <= 0 and order_type != ORD_MARKET:
            # 매도는 현재가보다 낮게 걸어야 즉시 붙는다.
            price = round(price * (1 - LIMIT_SLIP_PCT / 100.0), 2)

        # 없는 주식을 팔지 않는다. 예전에는 max(1, int(units)) 라
        # 0.4주 보유에도 1주 매도 주문을 냈다.
        qty = int(units)
        if qty < 1:
            raise NamuhError(
                f"{sym} 매도 수량이 1주 미만입니다 ({units:.4f}주). "
                f"미국 주식은 소수점 매도를 지원하지 않아 주문하지 않습니다.")
        proceeds = qty * price

        if not self.configured:
            logger.info(f"[모의 주문] 나무증권 매도 접수: {sym} {qty}주 @ ${price:,.2f} (${proceeds:,.2f})")
            return {
                "orderId": f"MOCK-SELL-{int(time.time()*1000)}",
                "ticker": sym,
                "units": float(qty) if await_fill else 0.0,
                "price": price,
                "proceedsUsd": proceeds,
                "status": "FILLED",
            }

        self._require_market_open("매도")

        # 장부보다 실제 보유가 적으면 있는 만큼만 판다 (빗썸 경로와 같은 규칙).
        qty_before = self.held_qty(sym)
        if qty_before < qty:
            if qty_before < 1:
                raise NamuhError(
                    f"{sym} 계좌 보유량이 {qty_before:.0f}주라 매도할 수 없습니다 "
                    f"(장부 {units:.4f}주). 장부와 계좌가 어긋났습니다.")
            logger.warning(f"{sym} 장부 {qty}주 > 계좌 {qty_before:.0f}주 — 있는 만큼만 매도합니다.")
            qty = int(qty_before)
            proceeds = qty * price

        # 공식 문서: POST /gbstock/order/v1/sell
        # 매도에는 증거금통화종류코드(wtm_cur_knd_cd)가 없다.
        inp = {
            "act_no": self.account_no,
            "fc_sec_trd_nat_cd": NAT_US,
            "iem_cd": sym,
            "orr_qty": int(qty),
            "ahi_nmn_pr_tp_cd": order_type,
        }
        if order_type != ORD_MARKET:
            inp["fc_orr_uit_pr"] = round(price, 2)

        try:
            res = _nh_post(f"{trade_base_url()}/gbstock/order/v1/sell", read=False,
                           auth=self, json={"Input_0": inp}, timeout=10)
        except NamuhError:
            raise
        except Exception as e:
            if not maybe_sent(e):
                raise NamuhError(f"나무증권 매도 주문 통신 오류 (주문이 나가기 전): {e}")
            if not await_fill:
                raise OrderUnknown(
                    f"{sym} 지정가 매도 접수 응답이 끊겼습니다 ({type(e).__name__}) — 접수됐을 수 있어 다시 내지 "
                    f"않습니다.", side="sell", ticker=sym, qty=qty, price=price, qty_before=qty_before,
                    order_type=order_type)
            return self._resolve_unknown("sell", sym, qty, price, qty_before, "", order_type,
                                         f"주문 응답이 끊겼습니다 ({type(e).__name__})")
        try:
            res_data = res.json()
        except Exception:
            if 400 <= res.status_code < 500:
                raise NamuhError(f"나무증권 매도 주문 거부 (HTTP {res.status_code}): {(res.text or '')[:160]}")
            if not await_fill:
                raise OrderUnknown(f"{sym} 지정가 매도 응답을 읽지 못했습니다 (HTTP {res.status_code}) — 다시 내지 않습니다.",
                                   side="sell", ticker=sym, qty=qty, price=price, qty_before=qty_before,
                                   order_type=order_type)
            return self._resolve_unknown("sell", sym, qty, price, qty_before, "", order_type,
                                         f"주문 응답을 읽지 못했습니다 (HTTP {res.status_code})")

        rsp_cd = str(res_data.get("rsp_cd", ""))
        order_id = str((res_data.get("Output_0") or {}).get("orr_no") or "")
        if res.status_code >= 500 and not order_id:
            if not await_fill:
                raise OrderUnknown(f"{sym} 지정가 매도 응답이 서버 오류(HTTP {res.status_code} · {rsp_cd})입니다 — "
                                   f"접수됐을 수 있어 다시 내지 않습니다.", side="sell", ticker=sym, qty=qty,
                                   price=price, qty_before=qty_before, order_type=order_type)
            return self._resolve_unknown("sell", sym, qty, price, qty_before, "", order_type,
                                         f"서버 오류 응답 (HTTP {res.status_code} · {rsp_cd})")
        if res.status_code != 200 or (not order_id and rsp_cd != "00171"):
            raise NamuhError(
                f"나무증권 매도 주문 실패 ({rsp_cd}): "
                f"{res_data.get('rsp_msg') or (res.text or '')[:160]}", res_data)

        if not await_fill:
            # 걸어 두는 지정가: 접수만 확인한다. 체결은 호출부가 주문번호로 본다.
            return {"orderId": order_id, "ticker": sym, "units": 0.0, "requestedUnits": float(qty),
                    "price": price, "proceedsUsd": 0.0, "status": "ACCEPTED"}

        self._fill_unreadable = False
        filled = self._await_fill(sym, qty_before, qty, "매도")
        if filled <= 0 and self._fill_unreadable:
            return self._resolve_unknown("sell", sym, qty, price, qty_before, order_id, order_type,
                                         f"접수(주문번호 {order_id}) 뒤 체결을 확인할 잔고를 읽지 못했습니다")
        if filled <= 0:
            cancelled, note = self._cancel_rest(order_id, sym, order_type)
            if not cancelled:
                raise OrderUnknown(
                    f"매도 주문({order_id})이 체결되지 않았는데 취소도 되지 않았습니다 — 주문이 살아 있을 수 "
                    f"있습니다.{note}", side="sell", ticker=sym, qty=qty, price=price, qty_before=qty_before,
                    order_id=order_id, order_type=order_type)
            raise NamuhError(
                f"매도 주문({order_id})이 체결되지 않았습니다 — "
                f"{ORDER_TYPE_NAMES.get(order_type, order_type)} ${price:,.2f}. "
                f"장부를 바꾸지 않습니다.{note}")
        rest_unknown = False
        if filled < qty:
            cancelled, note = self._cancel_rest(order_id, sym, order_type)
            rest_unknown = not cancelled
            logger.warning(f"{sym} 매도 부분 체결 {filled:.0f}/{qty}주.{note}")
        fp = self._fill_price(order_id, filled)
        return {
            "remainderUnknown": rest_unknown,
            "orderId": order_id,
            "ticker": sym,
            "units": float(filled),
            "price": price,
            "fillPrice": fp,
            "proceedsUsd": filled * (fp or price),
            "status": "FILLED" if filled >= qty else "PARTIAL",
            "requestedUnits": float(qty),
            "orderType": order_type,
        }


_default_account = NamuhAccount()

def get_price(ticker: str) -> float:
    """모듈 레벨 현재가 조회 편의 함수."""
    return _default_account.get_price(ticker)

def get_ticker(ticker: str) -> Dict[str, Any]:
    """모듈 레벨 틱 시세 조회 편의 함수."""
    return _default_account.get_ticker(ticker)

def get_candles(ticker: str, interval: str = "1h", limit: int = 200) -> List[Dict[str, Any]]:
    """모듈 레벨 캔들 조회 편의 함수."""
    return _default_account.get_candles(ticker, interval=interval, limit=limit)
