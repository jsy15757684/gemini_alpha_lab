"""나무증권 연결 감시 — 화면 상태 배지와 장 전 주문 경로 점검.

12/08: 토큰이 무효가 돼 시세가 조용히 공개 시세로 넘어가 있었다. 잔고 배지는
2분마다 잔고만 보므로 그걸 늦게 알았고, 그대로 밤이 됐으면 LOC 접수가 막혔다.

1) 상태 배지 — NH 호출이 끝날 때마다 성공·실패·토큰 무효·공개 시세 대체를
   기록해 두고, 화면이 그 요약을 본다 (호출을 새로 하지 않는다).
   체결내역처럼 봇이 꼭 필요로 하는 조회는 따로 기억한다. 12/21 에는 체결내역만
   하루 종일 거부됐는데, 잔고 · 시세가 성공할 때마다 배지가 초록으로 돌아갔다.
2) 장 전 점검 — LOC 접수 창은 정규장 개장(09:30 ET)에 열린다. 그 30분 전
   (09:00~09:29 ET)에 잔고와 체결내역을 한 번씩 조회해 인증·체결 확인이 되는지 본다.
   주문은 내지 않는다. 토큰이 무효면 _nh_post 가 알아서 되살린다. 실패하면
   5분마다 다시 보고, 결과를 배지와 점검 카드에 띄운다.
"""
import json
import logging
import os
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_S: Dict[str, Any] = {"okAt": 0.0, "failAt": 0.0, "failMsg": "", "authFailAt": 0.0, "authMsg": "",
                      "fallbackAt": 0.0, "fallbackMsg": "", "recoverAt": 0.0, "recoverMsg": ""}
# 다른 호출의 성공으로 덮이면 안 되는 조회 → 화면 이름. 그 조회가 다시 성공해야 풀린다.
WATCHED = {"unexecuted": "체결내역 조회", "buyableAmount": "주문가능금액 조회"}
WATCH_BAD_COUNT = 3                        # 연달아 이만큼 실패하면 빨강, 그 전에는 노랑
_EP: Dict[str, Dict[str, Any]] = {}        # 이름 → {fails, failAt, msg} (실패 중인 것만 있다)
_PRE: Dict[str, Any] = {"sessionDate": None, "at": 0.0, "ok": None, "message": "", "tries": 0}

PRE_START = (9, 0)      # ET — 접수 창(09:30) 30분 전
PRE_END = (9, 30)
PRE_RETRY_SEC = 300
FALLBACK_FRESH_SEC = 180
MANUAL_MIN_GAP_SEC = 30


def _short(msg: Any, n: int = 160) -> str:
    return str(msg or "")[:n]


# ── 기록 (namuh.py 가 부른다) ──
def mark_ok(ep: str = "") -> None:
    with _lock:
        _EP.pop(ep, None)
        _S["okAt"] = time.time()


def mark_fail(msg: Any, auth: bool = False, ep: str = "") -> None:
    with _lock:
        now = time.time()
        if ep in WATCHED:
            _EP[ep] = {"fails": _EP.get(ep, {}).get("fails", 0) + 1, "failAt": now, "msg": _short(msg)}
        if auth:
            _S["authFailAt"], _S["authMsg"] = now, _short(msg)
        else:
            _S["failAt"], _S["failMsg"] = now, _short(msg)


def mark_fallback(sym: str, msg: Any) -> None:
    with _lock:
        _S["fallbackAt"], _S["fallbackMsg"] = time.time(), _short(f"{sym}: {msg}")


def mark_recover(msg: str) -> None:
    with _lock:
        _S["recoverAt"], _S["recoverMsg"] = time.time(), _short(msg)


def _token_hours() -> Optional[float]:
    from services.namuh import TOKEN_FILE
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            return round((float(json.load(f).get("expiresAt") or 0) - time.time()) / 3600, 1)
    except (OSError, ValueError):
        return None


def _ago(ts: float, now: float) -> Optional[int]:
    return int(now - ts) if ts else None


def status(configured: bool = True, now: Optional[float] = None) -> Dict[str, Any]:
    """배지용 요약. state: ok · warn · bad · idle · off."""
    now = time.time() if now is None else now
    with _lock:
        s, pre = dict(_S), dict(_PRE)
        broken = sorted(((k, dict(v)) for k, v in _EP.items()), key=lambda x: -x[1]["fails"])
    from services import market_schedule as ms
    today = ms.session_date()
    pre_today = pre if pre.get("sessionDate") == today else None

    if not configured:
        state, label = "off", "나무증권 미연동"
    elif s["authFailAt"] and s["authFailAt"] > s["okAt"]:
        state, label = "bad", "나무증권 인증 실패"
    elif pre_today and pre_today.get("ok") is False:
        state, label = "bad", "장 전 점검 실패"
    elif broken:
        state = "bad" if broken[0][1]["fails"] >= WATCH_BAD_COUNT else "warn"
        label = f"{WATCHED[broken[0][0]]} 실패"
    elif s["fallbackAt"] and now - s["fallbackAt"] < FALLBACK_FRESH_SEC:
        state, label = "warn", "공개 시세로 대체 중"
    elif s["failAt"] and s["failAt"] > s["okAt"]:
        state, label = "warn", "나무증권 응답 지연"
    elif s["okAt"]:
        state, label = "ok", "나무증권 정상"
    else:
        state, label = "idle", "나무증권 호출 대기"

    th = _token_hours() if configured else None
    return {
        "state": state, "label": label, "tokenHours": th,
        "lastOkAgo": _ago(s["okAt"], now),
        "lastFail": ({"ago": _ago(s["failAt"], now), "message": s["failMsg"]} if s["failAt"] else None),
        "lastAuthFail": ({"ago": _ago(s["authFailAt"], now), "message": s["authMsg"]} if s["authFailAt"] else None),
        "lastFallback": ({"ago": _ago(s["fallbackAt"], now), "message": s["fallbackMsg"]} if s["fallbackAt"] else None),
        "lastRecover": ({"ago": _ago(s["recoverAt"], now), "message": s["recoverMsg"]} if s["recoverAt"] else None),
        "broken": [{"name": WATCHED[k], "fails": v["fails"], "ago": _ago(v["failAt"], now), "message": v["msg"]}
                   for k, v in broken],
        "preflight": ({**pre_today, "ago": _ago(pre_today["at"], now)} if pre_today else None),
        "preflightWindowEt": f"{PRE_START[0]:02d}:{PRE_START[1]:02d}~{PRE_END[0]:02d}:{PRE_END[1] - 1:02d}",
    }


# ── 장 전 점검 ──
def run_preflight(account, manual: bool = False) -> Dict[str, Any]:
    """잔고와 체결내역을 한 번씩 조회해 인증·체결 확인이 되는지 본다. 주문은 내지 않는다."""
    from services import market_schedule as ms
    from services.namuh import NamuhError
    sd = ms.session_date()
    with _lock:
        if manual and time.time() - _PRE["at"] < MANUAL_MIN_GAP_SEC:
            return dict(_PRE)
        tries = (_PRE["tries"] if _PRE["sessionDate"] == sd else 0) + 1
    ok, msg = False, ""
    try:
        if not account.configured:
            msg = "나무증권 키가 없습니다"
        else:
            bal = account.get_balance(fresh=True)
            account.order_statuses([1])          # 없는 번호 — 조회가 거부되지 않는지만 본다
            ok = True
            msg = f"잔고 · 체결내역 조회 정상 (USD 예수금 ${float(bal.get('usdAvailable') or 0):,.2f})"
    except NamuhError as e:
        msg = _short(e.message)
    except Exception as e:
        msg = _short(f"{type(e).__name__}: {e}")
    with _lock:
        _PRE.update(sessionDate=sd, at=time.time(), ok=ok, message=msg, tries=tries, manual=manual)
        out = dict(_PRE)
    if ok:
        logger.info(f"장 전 점검 통과: {msg}")
    else:
        logger.error(f"장 전 점검 실패 ({tries}번째) — 오늘 주문이나 체결 확인이 막힐 수 있습니다: {msg}")
    return out


def _due(now_et: datetime, has_live: bool) -> bool:
    """지금 장 전 점검을 (다시) 할 때인가."""
    from services import market_schedule as ms
    if not has_live:
        return False
    if ms.get_us_market_status(now_et)["status"] != "PRE_MARKET":
        return False
    hm = (now_et.hour, now_et.minute)
    if not (PRE_START <= hm < PRE_END):
        return False
    sd = ms.session_date(now_et)
    with _lock:
        if _PRE["sessionDate"] != sd:
            return True
        if _PRE["ok"]:
            # 통과했으면 끝. 단 한 시간 넘게 지난 통과(새벽에 누른 수동 점검)는 다시 본다
            return time.time() - _PRE["at"] > 3600
        return time.time() - _PRE["at"] >= PRE_RETRY_SEC


_thread: Optional[threading.Thread] = None


def start(account_fn: Callable[[], Any], has_live_fn: Callable[[], bool]) -> None:
    """워커에서 한 번 부른다. 30초마다 장 전 점검할 때인지 본다."""
    global _thread
    if _thread and _thread.is_alive():
        return

    def loop():
        from services import market_schedule as ms
        while True:
            try:
                now_et = datetime.now(ms.EASTERN_TZ)
                if _due(now_et, has_live_fn()):
                    run_preflight(account_fn())
            except Exception as e:
                logger.warning(f"장 전 점검 루프 오류: {e}")
            time.sleep(30)

    _thread = threading.Thread(target=loop, daemon=True, name="nh-preflight")
    _thread.start()
    logger.info("나무증권 장 전 점검: 미국 거래일 09:00~09:29 ET (실전 봇이 있을 때)")
