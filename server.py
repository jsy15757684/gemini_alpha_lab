"""빗썸 원화 자동매매 콘솔 — API 서버.

범위: 빗썸 원화마켓 5종의 시세 / 전략 백테스트 / 자동매매 봇. 그 외 기능은 없다.

인증: 모든 데이터 API 는 세션 뒤에 있다. APP_ACCESS_PASSWORD 가 없으면
열린 상태가 아니라 잠긴 상태로 실패한다(fail closed).
"""

import os
import sys
import math
import logging
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, CURRENT_DIR)

# .env 파일이 있으면 환경변수로 자동 로드 (직접 실행 및 supervisor 대비)
#
# APP_SKIP_DOTENV=1 이면 읽지 않는다. 화면 확인용 로컬 인스턴스를 띄울 때
# 실계좌 키가 섞여 들어가는 것을 막기 위한 장치다. 호출부가 미리
# os.environ 에서 키를 지워도 여기서 .env 를 다시 주입하면 무의미해진다
# — 실제로 그렇게 실계좌 인증 호출이 한 번 나갔다(화이트리스트가 막았다).
_skip_dotenv = (os.getenv("APP_SKIP_DOTENV") or "").strip().lower() in ("1", "true", "yes", "on")
_env_file = os.path.join(CURRENT_DIR, ".env")
if _skip_dotenv:
    print("APP_SKIP_DOTENV=1 — .env 를 읽지 않습니다 (격리 실행)")
elif os.path.exists(_env_file):
    try:
        with open(_env_file, "r", encoding="utf-8") as _f:
            for _line in _f:
                _line = _line.strip()
                if not _line or _line.startswith("#") or "=" not in _line:
                    continue
                _k, _v = _line.split("=", 1)
                _k = _k.strip()
                _v = _v.strip()
                if (_v.startswith('"') and _v.endswith('"')) or (_v.startswith("'") and _v.endswith("'")):
                    _v = _v[1:-1]
                # 빈 값은 넣지 않는다 — scripts/load_env.sh 와 같은 규칙이다.
                # os.getenv(name, default) 는 변수가 '있지만 빈' 경우 default 가
                # 아니라 '' 를 돌려주므로, 빈 값을 주입하면 float()/int() 변환이
                # import 시점에 터져 서버가 부팅조차 못 한다. 실제로 .env 의
                # 'APP_SESSION_TTL_SEC=' 한 줄 때문에 systemd 가 64회 재시작했다.
                if _k and _v and _k not in os.environ:
                    os.environ[_k] = _v
    except Exception as _e:
        print(f"Warning: .env 로드 중 오류: {_e}")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

from services import auth, namuh, muma_sheet, tradelog, pead
from services import roles, worker_client
from services.worker_client import WorkerDown
from services.keystore import namuh_keystore
from services.strategy import StrategyParams, compute_indicators, entry_rule_catalog
from services.trader import MAX_ACTIVE_BOTS, TooManyBots, LiquidationFailed, bot_manager
from services.envconf import env_int

# /docs · /openapi.json 은 /api 밖이라 로그인 없이 열렸다. 전체 API 지도를 내줄 이유가 없다.
app = FastAPI(title="알파랩 자동매매 콘솔", version="4.0.0", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(GZipMiddleware, minimum_size=500)

# Host 헤더 검사 — DNS 리바인딩 막기. 아무 웹사이트나 자기 이름을 127.0.0.1 로 바꿔
# SSH 터널로 열린 콘솔에 같은 출처로 붙어 로그인을 두드릴 수 있다(2026-10-08 보안 점검).
# 콘솔은 터널(localhost)로만 연다. 다른 이름으로 열어야 하면 APP_ALLOWED_HOSTS 에 더한다.
from starlette.middleware.trustedhost import TrustedHostMiddleware   # noqa: E402
_hosts = [h.strip() for h in os.getenv("APP_ALLOWED_HOSTS", "127.0.0.1,localhost,testserver").split(",") if h.strip()]
app.add_middleware(TrustedHostMiddleware, allowed_hosts=_hosts)

_origins = [o.strip() for o in os.getenv("APP_ALLOWED_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(CORSMiddleware, allow_origins=_origins, allow_credentials=True,
                   allow_methods=["GET", "POST"], allow_headers=["Content-Type"])

# 서버 시작 시 봇 복원 결과. 화면이 '보류된 봇' 을 알려주는 데 쓴다.
RESTORE_SUMMARY: Dict[str, Any] = {"restored": 0, "resumed": 0, "held": 0, "notes": []}

PUBLIC_API_PATHS = {"/api/health", "/api/auth/status", "/api/auth/login", "/api/auth/logout"}


# crypto 프로세스가 통째로 워커에 넘기는 경로. 나무증권 호출은 워커 하나만 한다.
WORKER_PREFIXES = ("/api/namuh/", "/api/muma/")


def _forward_raw(method: str, path: str, query: str, body: bytes, ctype: Optional[str]) -> Response:
    try:
        status, _, raw = worker_client.call(method, path + (f"?{query}" if query else ""),
                                            body=body or None, content_type=ctype, timeout=60)
    except WorkerDown as e:
        return JSONResponse(status_code=503, content={"detail": str(e), "code": "WORKER_DOWN"})
    return Response(content=raw, status_code=status, media_type="application/json")


CSRF_HEADER = "x-requested-with"
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _security_headers(resp: Response) -> Response:
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    return resp


@app.middleware("http")
async def auth_gate(request: Request, call_next):
    return _security_headers(await _auth_gate(request, call_next))


async def _auth_gate(request: Request, call_next):
    path = request.url.path
    if roles.ROLE == "namuh":
        # 워커는 crypto 프로세스만 부른다. 화면·로그인·정적 파일을 내주지 않는다.
        if path == "/api/health":
            return await call_next(request)
        if not roles.valid_internal(request.headers.get(roles.INTERNAL_HEADER)):
            return JSONResponse(status_code=403, content={"detail": "내부 요청이 아닙니다."})
        return await call_next(request)
    if path.startswith("/api/") and request.method in UNSAFE_METHODS and not request.headers.get(CSRF_HEADER):
        # CSRF: 쿠키는 같은 사이트(localhost 의 다른 포트 등)에서 온 폼에도 붙는다.
        # 화면은 모든 변경 요청에 이 헤더를 붙인다. 폼 · 다른 출처 스크립트는 못 붙인다
        # (CORS 가 Content-Type 외 헤더를 허용하지 않는다). 전체 정지 한 번이면 전 포지션이 팔린다.
        return JSONResponse(status_code=403, content={"detail": "허용되지 않은 요청입니다 (CSRF 보호).",
                                                      "code": "CSRF"})
    if not path.startswith("/api/") or path in PUBLIC_API_PATHS or request.method == "OPTIONS":
        return await call_next(request)
    if not auth.is_configured():
        return JSONResponse(status_code=503, content={
            "detail": "서버에 APP_ACCESS_PASSWORD 가 설정되지 않아 모든 데이터 API 가 잠겨 있습니다.",
            "code": "AUTH_NOT_CONFIGURED"})
    if not auth.validate_session(request.cookies.get(auth.COOKIE_NAME)):
        return JSONResponse(status_code=401,
                            content={"detail": "로그인이 필요합니다.", "code": "AUTH_REQUIRED"})
    if roles.ROLE == "crypto" and path.startswith(WORKER_PREFIXES):
        raw_path = request.scope.get("raw_path", b"").decode("latin-1").lower()
        if ".." in path or "%2e" in raw_path or "//" in path:
            # 접두사만 보고 넘기면 /api/namuh/../bot/deploy 가 워커의 다른 경로로 풀린다
            return JSONResponse(status_code=400, content={"detail": "잘못된 경로입니다."})
        from starlette.concurrency import run_in_threadpool
        body = await request.body()
        return await run_in_threadpool(_forward_raw, request.method, path, request.url.query,
                                       body, request.headers.get("content-type"))
    return await call_next(request)


@app.on_event("shutdown")
def _shutdown_save():
    """종료 직전 봇 상태를 한 번 더 저장한다 (평소에도 바뀔 때마다 저장된다)."""
    try:
        if bot_manager.bots:
            bot_manager.persist()
            logger.info(f"종료: 봇 상태 저장 ({len(bot_manager.bots)}개)")
    except Exception as e:
        logger.error(f"종료 중 봇 상태 저장 실패: {e}")


@app.on_event("startup")
def _startup_log():
    logger.info(f"프로세스 역할: {roles.ROLE}"
                + (f" · 나무증권 워커 {roles.WORKER_URL}" if roles.ROLE == "crypto" else ""))
    if roles.split():
        roles.internal_token()          # 먼저 뜬 쪽이 만든다
    logger.info(auth.password_debug_line())
    if auth.is_configured() and auth.password_strength_warning():
        logger.warning(auth.password_strength_warning())
    ns = namuh_keystore.status()
    if roles.ROLE == "crypto":
        logger.info("나무증권: 워커 프로세스가 맡습니다 (이 프로세스는 나무증권을 호출하지 않습니다)")
    elif ns.get("connected"):
        from services import namuh as _nm
        _mock = _nm.use_mock()
        logger.info(
            f"나무증권 키: 등록됨({ns['source']}) · 계좌 {ns.get('maskedAccount') or '미설정'} · "
            f"{'🧪 모의투자' if _mock else '💰 실계좌'} ({_nm.trade_base_url()})")
        if not _mock:
            logger.warning("나무증권이 실계좌로 설정돼 있습니다 — 주문이 실제로 나갑니다. "
                           "모의로 돌리려면 NAMUH_MOCK=1 을 넣으세요.")
        # 계좌 종류가 모드와 맞는지 기동 때 한 번 본다. 모의 계좌 번호로 실전을
        # 돌리면(또는 반대) 주문이 전부 거부되는데, 첫 주문 때까지 모른다.
        try:
            _ac = namuh_keystore.account.check_account_type()
            if _ac["verified"] and not _ac["ok"]:
                logger.error(f"나무증권 계좌 불일치 — {_ac['message']}")
            elif _ac["verified"]:
                logger.info(f"나무증권 {_ac['message']}")
            else:
                logger.warning(f"나무증권 {_ac['message']}")
        except Exception as e:
            logger.warning(f"나무증권 계좌 종류 확인 실패: {e}")
    else:
        logger.info("나무증권 키: 미등록")

    # 저장된 봇을 복원한다. LIVE 포지션은 거래소 실제 보유량과 대조한 뒤에만 재가동한다.
    global RESTORE_SUMMARY
    RESTORE_SUMMARY = bot_manager.restore(namuh_keystore.account)

    # 장부 자동 백업 (하루 한 번 · 30일 보관)
    if roles.owns("namuh"):
        from services import ledger_backup
        ledger_backup.start()

    # 나무증권 장 전 점검 (09:00~09:29 ET, 실전 봇이 있을 때만 · 주문 없음)
    if roles.owns("namuh"):
        from services import nh_watch
        nh_watch.start(lambda: namuh_keystore.account,
                       lambda: any(b.broker == "namuh" and b.mode == "LIVE" and b.is_running
                                   for b in list(bot_manager.bots.values())))

    # 국내 PEAD 스윙 엔진 (기준선 기본 60일) (모의 전용 · 주문 없음). APP_PEAD=0 으로 끈다.
    if roles.owns("namuh") and \
            (os.getenv("APP_PEAD") or "1").strip().lower() not in ("0", "false", "no", "off"):
        try:
            pead.get(namuh_keystore.account).start()
        except Exception as e:
            logger.error(f"국내 PEAD 시작 실패 (서버는 계속 뜹니다): {e}")


# ───────────────────────── 인증 ─────────────────────────

class LoginRequest(BaseModel):
    password: str


@app.get("/api/health")
def health():
    return {"status": "ok", "app": "알파랩 자동매매 콘솔", "version": "4.0.0"}


@app.get("/api/auth/status")
def auth_status(request: Request):
    configured = auth.is_configured()
    return {"configured": configured,
            "authenticated": configured and auth.validate_session(
                request.cookies.get(auth.COOKIE_NAME)),
            "lockedForSeconds": int(auth.lock_remaining(auth.client_ip(request))),
            "warning": auth.password_strength_warning()}


@app.post("/api/auth/login")
def login(req: LoginRequest, request: Request):
    ip = auth.client_ip(request)
    if not auth.is_configured():
        raise HTTPException(503, "서버에 APP_ACCESS_PASSWORD 가 설정되지 않았습니다.")
    locked = auth.lock_remaining(ip)
    if locked > 0:
        raise HTTPException(429, f"로그인 시도가 너무 많습니다. {math.ceil(locked / 60)}분 후 다시 시도하세요.")
    if not auth.verify_password(req.password):
        remaining = auth.register_failure(ip)
        logger.warning(f"로그인 실패 ip={ip}")
        if remaining > 0:
            raise HTTPException(429, f"로그인 시도 한도를 초과했습니다. {math.ceil(remaining / 60)}분 후 다시 시도하세요.")
        raise HTTPException(401, f"비밀번호가 올바르지 않습니다. (남은 시도 {auth.attempts_left(ip)}회)")

    auth.clear_failures(ip)
    token, expires = auth.create_session()
    logger.info(f"로그인 성공 ip={ip}")
    resp = JSONResponse({"success": True, "expiresAt": int(expires)})
    resp.set_cookie(auth.COOKIE_NAME, token, max_age=int(auth.SESSION_TTL_SEC),
                    httponly=True, samesite="strict",
                    secure=auth.is_https(request), path="/")
    return resp


@app.post("/api/auth/logout")
def logout(request: Request):
    auth.destroy_session(request.cookies.get(auth.COOKIE_NAME))
    resp = JSONResponse({"success": True})
    resp.delete_cookie(auth.COOKIE_NAME, path="/")
    return resp


# ───────────────────────── 시세 ─────────────────────────

@app.get("/api/coins")
def coins():
    """화면 구성에 필요한 미국 ETF 종목 목록."""
    return {"coins": [{"code": c, "name": info["name"]} for c, info in namuh.NAMUH_STOCKS.items()],
            "intervals": ["1d"],
            "entryRules": entry_rule_catalog(),
            "defaults": StrategyParams().to_dict()}


@app.get("/api/prices")
def prices():
    """미국 ETF 종목 현재가."""
    if roles.ROLE == "crypto":
        try:
            w = worker_client.get_json("/api/namuh/prices", timeout=15)
            return {"prices": [
                {"coin": r.get("symbol") or r.get("coin"), "name": r.get("name", ""),
                 "price": r.get("price"), "changePercent": r.get("changePercent"),
                 **({"error": r["error"]} if "error" in r else {})}
                for r in w.get("prices", [])
            ]}
        except WorkerDown:
            pass
    out = []
    for c, info in namuh.NAMUH_STOCKS.items():
        try:
            t = namuh_keystore.account.get_ticker(c)
            out.append({"coin": c, "name": info["name"], "price": t["price"], "changePercent": t.get("changePercent")})
        except Exception as e:
            out.append({"coin": c, "name": info["name"], "error": str(e)})
    return {"prices": out}


# ───────────────────────── 봇 ─────────────────────────

class DeployRequest(BaseModel):
    coin: str = "TQQQ"
    interval: str = "1d"
    # 기본값을 두지 않는다 — 실주문 봇은 요청에 "LIVE" 가 명시됐을 때만 만든다
    mode: str = ""
    capitalKrw: float = 1_000.0   # 미국 ETF는 달러($) 기준
    broker: str = "namuh"
    params: Dict[str, Any] = {}

    @field_validator("capitalKrw")
    @classmethod
    def _finite_capital(cls, v: float) -> float:
        # JSON NaN 은 float 로 그대로 들어온다. NaN 은 모든 '< 최소' · '잔고 부족' 비교가
        # 거짓이라 실전 가동 검사를 전부 통과하고, 그 뒤 매 틱 int(NaN) 으로 터진다.
        if not math.isfinite(v) or v <= 0 or v > 1e13:
            raise ValueError("운용 자본은 0 보다 큰 유한한 숫자여야 합니다.")
        return v


class BotIdRequest(BaseModel):
    botId: str


class PauseBuyRequest(BaseModel):
    botId: str
    paused: bool


class SimCompareRequest(BaseModel):
    coin: str
    capital: float = 4000.0
    years: int = 5
    base: Dict[str, Any] = {}
    alt: Dict[str, Any] = {}


class BotSettingsRequest(BaseModel):
    botId: str
    raoerVersion: Optional[str] = None
    useMacroGear: Optional[bool] = None
    targetProfitPct: Optional[float] = None
    compoundProfit: Optional[bool] = None


def _worker_or_raise(method: str, path: str, payload: Any = None, timeout: float = 90.0) -> Any:
    """워커 응답을 그대로 돌려주고, 실패는 같은 상태코드로 올린다."""
    try:
        status, body, raw = worker_client.call(method, path, json=payload, timeout=timeout)
    except WorkerDown as e:
        raise HTTPException(503, str(e))
    if status >= 300:
        detail = body.get("detail") if isinstance(body, dict) else raw[:200].decode("utf-8", "replace")
        raise HTTPException(status, detail)
    return body


@app.post("/api/bot/deploy")
def deploy_bot(req: DeployRequest):
    if roles.ROLE == "crypto":
        return _worker_or_raise("POST", "/api/bot/deploy", req.dict())
    coin = req.coin.upper().strip()

    # 전략은 라오어 무한매수만 허용
    if (req.params or {}).get("strategyType") != "raoer_infinite":
        raise HTTPException(400, "strategyType 은 raoer_infinite(무한매수) 여야 합니다.")

    if coin not in namuh.NAMUH_STOCKS:
        raise HTTPException(400, f"나무증권 지원 종목이 아닙니다: {coin} (지원: {', '.join(namuh.NAMUH_STOCKS.keys())})")
    if req.capitalKrw < 10:
        raise HTTPException(400, "미국주식 운용 자본은 $10 이상이어야 합니다.")
    mode = req.mode.strip().upper()
    if mode == "PAPER":
        raise HTTPException(400, "모의투자(PAPER) 모드는 제거되었습니다. 실전(LIVE) 모드만 가동할 수 있습니다.")
    if mode != "LIVE":
        raise HTTPException(400, "mode 에 LIVE 를 명시해야 봇을 만듭니다 (실주문이 나갑니다).")

    if not namuh_keystore.account.configured:
        raise HTTPException(400, "실전(LIVE) 가동 전에 나무증권 API 키를 등록해야 합니다.")
    # 나무증권 시세로 확인한다. get_price 는 나무증권이 실패하면 공개 시세(Yahoo)로 넘어가
    # 통과하므로, 나무증권에서 거래할 수 없는 종목도 봇이 만들어지고 그날 밤 주문에서야 실패한다.
    try:
        q = namuh_keystore.account.quote(coin)
        if float(q.get("price") or 0) <= 0:
            raise namuh.NamuhError(f"{coin} 현재가가 0 입니다.")
    except Exception as e:
        msg = getattr(e, "message", None) or str(e)
        raise HTTPException(503, f"나무증권에서 {coin} 시세를 받지 못해 봇을 만들지 않습니다 — "
                                 f"나무증권에서 거래할 수 없는 종목이거나 연결 문제입니다: {msg[:160]}")

    if mode == "LIVE":
        test = namuh_keystore.account.test_connection()
        if not test.get("success"):
            raise HTTPException(400, f"나무증권 실계좌 연결 실패: {test.get('message')}")
        from services.fx import get_official_fx
        fx = (get_official_fx() or {}).get("rate")
        bp = namuh.buying_power_usd(namuh_keystore.account.with_orderable(test.get("balance") or {}), fx)
        cc = namuh.capital_check(bot_manager.all_status(), bp["total"])
        if cc["committed"] > 0 and cc["free"] < req.capitalKrw:
            per = " · ".join(f"{r['coin']} ${r['need']:,.2f}" for r in cc["bots"] if r["need"] > 0)
            raise HTTPException(400,
                f"돌고 있는 봇들이 앞으로 쓸 현금 ${cc['committed']:,.2f}({per})을 빼면 새 봇에 쓸 수 있는 돈은 "
                f"${max(0.0, cc['free']):,.2f} 뿐입니다 — 운용 자본 ${req.capitalKrw:,.2f} 를 줄이거나 입금한 뒤 다시 가동하세요. "
                f"(주문 가능 ${cc['orderable']:,.2f})")
        if bp["total"] < req.capitalKrw:
            parts = [f"달러 ${bp['usd']:,.2f}"]
            if bp["krwCounted"]:
                parts.append(f"원화 {bp['krw']:,.0f}원(≈${bp['krwAsUsd']:,.2f})")
            elif bp["krw"] > 0 and not namuh.use_mock():
                parts.append(f"원화 {bp['krw']:,.0f}원은 세지 않음"
                             + (" — 공시환율을 받지 못함" if not fx else " — NAMUH_MARGIN=usd"))
            raise HTTPException(400,
                f"나무증권 매수 여력(${bp['total']:,.2f})이 운용 자본(${req.capitalKrw:,.2f})보다 "
                f"적습니다 · {' + '.join(parts)}")

    try:
        bot = bot_manager.deploy(coin, req.interval, mode, req.capitalKrw,
                                 req.params,
                                 namuh_account=namuh_keystore.account, broker="namuh")
    except TooManyBots as e:
        raise HTTPException(429, str(e))
    return bot.status()


def _merge_restore(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, Any]:
    return {"restored": a.get("restored", 0) + b.get("restored", 0),
            "resumed": a.get("resumed", 0) + b.get("resumed", 0),
            "held": a.get("held", 0) + b.get("held", 0),
            "notes": list(a.get("notes", [])) + list(b.get("notes", [])),
            **({"fatal": True} if a.get("fatal") or b.get("fatal") else {})}


@app.get("/api/bot/list")
def list_bots():
    out = {"bots": bot_manager.all_status(),
           "activeCount": bot_manager.active_count(), "maxActive": MAX_ACTIVE_BOTS,
           "restoreSummary": RESTORE_SUMMARY, "role": roles.ROLE}
    if roles.ROLE == "crypto":
        # 워커가 꺼져 있어도 크립토 봇은 보여야 한다. 대신 사실을 알린다 —
        # 나무증권 봇이 '없는' 것처럼 보이면 안 된다.
        try:
            w = worker_client.get_json("/api/bot/list", timeout=10)
            out["bots"] += w.get("bots", [])
            out["activeCount"] += w.get("activeCount", 0)
            out["restoreSummary"] = _merge_restore(RESTORE_SUMMARY, w.get("restoreSummary") or {})
        except WorkerDown as e:
            out["workerError"] = f"{e} — 나무증권 봇 목록을 가져오지 못했습니다. 봇은 워커에서 계속 돌 수 있습니다."
    return out


@app.get("/api/internal/trade_rows")
def internal_trade_rows():
    """워커의 체결 일지 원본. crypto 프로세스가 합쳐서 화면에 보여 준다."""
    return {"rows": tradelog.all_rows(), "warning": tradelog.warning()}


@app.get("/api/bot/trades")
def bot_trades():
    """모든 봇의 실시간 매매 일지 및 누적 손익 정산 데이터."""
    if roles.ROLE != "crypto":
        return bot_manager.all_trade_history()
    # crypto 쪽 일지에 남아 있는 나무증권 행(나누기 전 기록)은 빼고, 워커가
    # 옮겨 간 뒤 쌓은 일지를 합친다. 같은 체결이 두 번 세어지지 않게 한다.
    # 예전 빗썸(암호화폐) 체결은 보여 주지 않는다 — all_trade_history 가 미국 ETF 행만 남긴다.
    rows = []
    warns = [tradelog.warning()] if tradelog.warning() else []
    try:
        w = worker_client.get_json("/api/internal/trade_rows", timeout=15)
        rows += w.get("rows", [])
        if w.get("warning"):
            warns.append(f"나무증권 일지: {w['warning']}")
    except WorkerDown as e:
        rows += [r for r in tradelog.all_rows() if tradelog.is_namuh_row(r)]
        warns.append(f"{e} — 나무증권 체결은 나누기 전 기록까지만 보입니다.")
    return bot_manager.all_trade_history(rows=rows, ledger_warning=" · ".join(warns) or None)


@app.get("/api/muma/table")
def muma_table():
    """무매법.xlsx 의 현황 · 당일 주문 · 매수 기록 · 월별 실현 표를 봇 장부로 만든다."""
    bots = [b for b in bot_manager.all_status() if b.get("currency") == "USD"]
    trades_by_bot = {bid: list(bot.trade_history) for bid, bot in bot_manager.bots.items()}
    holdings, account_error = None, None
    if bots and namuh_keystore.account.configured:
        try:
            # 8초 캐시를 쓴다. 이 표 때문에 호출 한도를 더 쓰지 않는다.
            holdings = namuh_keystore.account.get_balance().get("holdings") or {}
        except namuh.NamuhError as e:
            account_error = e.message
    out = muma_sheet.build(bots, trades_by_bot, holdings, tradelog.all_rows())
    out["accountError"] = account_error
    return out


@app.get("/api/muma/cycle_chart")
def muma_cycle_chart(botId: str, start: str):
    """사이클 차트 — 그 사이클의 일봉 종가 · 매수/매도 지점 · 평단 변화 · 익절선 (읽기만 한다)."""
    import re as _re
    from services import raoer_sim
    if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", start or ""):
        raise HTTPException(400, "시작일 형식이 올바르지 않습니다.")
    rows = tradelog.all_rows()
    b = bot_manager.get(botId)
    st = b.status() if b else None
    ticker = (st or {}).get("coin") or next((r.get("coin") for r in rows if r.get("botId") == botId), None)
    if not ticker or ticker not in namuh.NAMUH_STOCKS:
        raise HTTPException(404, "그 봇의 체결을 찾지 못했습니다.")
    try:
        prices = raoer_sim._fetch_daily(ticker, "2y")
    except Exception:
        logger.exception("사이클 차트 시세 조회 실패")
        prices = []
    tp = None
    if b:
        try:
            tp = float(b._target_tp())
        except Exception:
            tp = float(b.params.targetProfitPct)
    try:
        out = muma_sheet.cycle_chart(rows, botId, start, prices, st, tp)
    except ValueError as e:
        raise HTTPException(404, str(e))
    out["priceError"] = None if prices else "과거 시세를 받지 못해 체결 지점만 보여 줍니다."
    return out


@app.post("/api/bot/stop")
def stop_bot(req: BotIdRequest):
    if roles.ROLE == "crypto" and not bot_manager.get(req.botId):
        return _worker_or_raise("POST", "/api/bot/stop", req.dict())
    try:
        stopped = bot_manager.stop(req.botId)
    except LiquidationFailed as e:
        raise HTTPException(409, str(e))
    if not stopped:
        raise HTTPException(404, f"봇을 찾을 수 없습니다: {req.botId}")
    return {"success": True, "botId": req.botId}


@app.post("/api/bot/reconcile")
def bot_reconcile(req: BotIdRequest):
    """계좌 수량이 장부보다 적을 때 장부를 계좌에 맞춘다 (빠진 주식은 직접 판 것으로 적는다)."""
    if roles.ROLE == "crypto" and not bot_manager.get(req.botId):
        return _worker_or_raise("POST", "/api/bot/reconcile", req.dict())
    try:
        r = bot_manager.reconcile(req.botId)
    except ValueError as e:
        raise HTTPException(409, str(e))
    except Exception:
        logger.exception("장부 맞추기 실패")
        raise HTTPException(502, "계좌 수량을 읽지 못했습니다 — 잠시 뒤 다시 해 보세요.")
    if r is None:
        raise HTTPException(404, f"봇을 찾을 수 없습니다: {req.botId}")
    return {"success": True, "botId": req.botId, **r}


_HEALTH = {"at": 0.0, "data": None}


@app.get("/api/health/check")
def health_check(fresh: bool = False):
    """화면 점검 카드 — 아침 점검 보고(scripts/daily_report.py)와 같은 내용. 10분 캐시 · 읽기만 한다."""
    import time as _t
    age = _t.time() - _HEALTH["at"]
    # '다시 점검' 을 연타해도 로그 24시간 읽기(journalctl)를 30초에 한 번만 돌린다
    if _HEALTH["data"] and (age < 30 or (not fresh and age < 600)):
        return _HEALTH["data"]
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "daily_report", os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "daily_report.py"))
    dr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dr)
    alerts, lines = dr.build_parts(dr.gather())
    out = {"ok": not alerts, "alerts": [dr.mask(a) for a in alerts], "lines": [dr.mask(x) for x in lines],
           "at": _t.strftime("%m/%d %H:%M")}
    _HEALTH.update(at=_t.time(), data=out)
    return out


@app.post("/api/bot/pause_buy")
def bot_pause_buy(req: PauseBuyRequest):
    """매수만 멈춤 / 다시 시작 — 익절 매도 · 쿼터 대응은 계속한다."""
    if roles.ROLE == "crypto" and not bot_manager.get(req.botId):
        return _worker_or_raise("POST", "/api/bot/pause_buy", req.dict())
    r = bot_manager.set_buy_paused(req.botId, req.paused)
    if r is None:
        raise HTTPException(404, f"봇을 찾을 수 없습니다: {req.botId}")
    return {"success": True, "botId": req.botId, **r}


class StopAfterCycleRequest(BaseModel):
    botId: str
    on: bool = True


@app.post("/api/bot/stop_after_cycle")
def bot_stop_after_cycle(req: StopAfterCycleRequest):
    """이번 사이클 끝나면 멈춤 예약 / 취소 — 사이클이 끝나는 순간 매수 멈춤으로 바뀐다."""
    if roles.ROLE == "crypto" and not bot_manager.get(req.botId):
        return _worker_or_raise("POST", "/api/bot/stop_after_cycle", req.dict())
    r = bot_manager.set_stop_after_cycle(req.botId, req.on)
    if r is None:
        raise HTTPException(404, f"봇을 찾을 수 없습니다: {req.botId}")
    return {"success": True, "botId": req.botId, **r}


@app.post("/api/backtest/compare")
def backtest_compare(req: SimCompareRequest):
    """지금 설정과 바꿀 설정을 같은 과거(시작일을 옮긴 1년 구간들)로 돌려 비교한다. 계좌는 쓰지 않는다."""
    from services import raoer_sim
    coin = req.coin.upper().strip()
    if coin not in namuh.NAMUH_STOCKS:
        raise HTTPException(400, f"지원 종목이 아닙니다: {coin}")
    if not (math.isfinite(req.capital) and 10 <= req.capital <= 10_000_000):
        raise HTTPException(400, "운용자본이 올바르지 않습니다.")
    cfgs = {}
    for name, c in (("base", req.base), ("alt", req.alt)):
        c = dict(c or {})
        if c.get("locMode", "half_half") != "half_half":
            raise HTTPException(400, "과거 비교는 반반 LOC 방식만 지원합니다 (엑셀 방식은 아직 없음).")
        c["strategyType"] = "raoer_infinite"
        cfgs[name] = c
    try:
        return raoer_sim.compare(coin, cfgs, req.capital, req.years)
    except raoer_sim.SimError as e:
        raise HTTPException(502, str(e))
    except Exception:
        logger.exception("백테스트 비교 실패")
        raise HTTPException(502, "과거 시세로 비교하지 못했습니다 — 잠시 뒤 다시 해 보세요 (자세한 내용은 서버 로그).")


@app.post("/api/bot/settings")
def bot_settings(req: BotSettingsRequest):
    """돌고 있는 봇의 버전 · 매크로 기어 · 익절 목표 · 복리를 장부를 그대로 둔 채 바꾼다."""
    if roles.ROLE == "crypto" and not bot_manager.get(req.botId):
        return _worker_or_raise("POST", "/api/bot/settings", req.dict())
    if req.raoerVersion is not None and req.raoerVersion not in ("v1", "v4"):
        raise HTTPException(400, "버전은 v1 또는 v4 입니다.")
    if req.targetProfitPct is not None and not (math.isfinite(req.targetProfitPct) and 0.5 <= req.targetProfitPct <= 100):
        raise HTTPException(400, "익절 목표는 0.5 ~ 100% 입니다.")
    try:
        r = bot_manager.update_settings(req.botId, req.dict(exclude={"botId"}))
    except ValueError as e:
        raise HTTPException(409, str(e))
    if r is None:
        raise HTTPException(404, f"봇을 찾을 수 없습니다: {req.botId}")
    return {"success": True, "botId": req.botId, **r}


@app.post("/api/bot/delete")
def delete_bot(req: BotIdRequest):
    if roles.ROLE == "crypto" and not bot_manager.get(req.botId):
        return _worker_or_raise("POST", "/api/bot/delete", req.dict())
    try:
        deleted = bot_manager.delete(req.botId)
    except LiquidationFailed as e:
        # 팔지 못한 봇은 지우지 않는다. 지우면 계좌에 주인 없는 물량이 남는다.
        raise HTTPException(409, str(e))
    if not deleted:
        raise HTTPException(404, f"봇을 찾을 수 없습니다: {req.botId}")
    global RESTORE_SUMMARY
    RESTORE_SUMMARY["notes"] = [n for n in RESTORE_SUMMARY.get("notes", []) if req.botId not in n]
    RESTORE_SUMMARY["held"] = len(RESTORE_SUMMARY["notes"])
    return {"success": True, "botId": req.botId}


@app.post("/api/bot/dismiss_restore_notice")
def dismiss_restore_notice():
    """보류 알림을 닫는다.

    상태 파일을 아예 읽지 못한 경우(fatal)는 닫아 주지 않는다. 그 상황은
    빗썸에 포지션이 남았는데 감시하는 봇이 없는 상태라, 화면에서 사라지면
    안 된다. 재시작해서 원인이 풀려야 없어진다.
    """
    global RESTORE_SUMMARY
    if RESTORE_SUMMARY.get("fatal"):
        return {"success": False,
                "message": "봇 상태를 복원하지 못한 알림은 닫을 수 없습니다. "
                           "원인을 고친 뒤 서비스를 재시작하세요."}
    if roles.ROLE == "crypto":
        try:
            w = _worker_or_raise("POST", "/api/bot/dismiss_restore_notice", timeout=15)
            if not w.get("success"):
                return w
        except HTTPException as e:
            return {"success": False, "message": f"나무증권 쪽 알림을 닫지 못했습니다: {e.detail}"}
    RESTORE_SUMMARY = {"restored": len(bot_manager.bots), "resumed": bot_manager.active_count(), "held": 0, "notes": []}
    return {"success": True}


@app.post("/api/bot/stop_all")
def stop_all_bots():
    n, skipped = bot_manager.stop_all()
    if roles.ROLE == "crypto":
        try:
            w = _worker_or_raise("POST", "/api/bot/stop_all", timeout=180)
            n += w.get("stoppedCount", 0)
            skipped += w.get("skipped", [])
        except HTTPException as e:
            raise HTTPException(e.status_code,
                                f"나무증권 봇 정지에 실패했습니다: {e.detail}")
    return {"success": True, "stoppedCount": n, "skipped": skipped}


@app.get("/api/account")
def account_status():
    """레거시 호환용 (빗썸 제거됨)."""
    return {"connected": False, "source": "none"}


# ───────────────────────── 나무증권 (해외주식) ─────────────────────────

class NamuhKeyRequest(BaseModel):
    appKey: str
    appSecret: str
    accountNo: str = ""


@app.get("/api/namuh/stocks")
def namuh_stocks():
    """나무증권 지원 미국 ETF 종목 목록."""
    return {"stocks": [{"code": c, **info} for c, info in namuh.NAMUH_STOCKS.items()]}


@app.get("/api/namuh/conn")
def namuh_conn():
    """상태 배지 — 최근 NH 호출 결과 요약. 새 호출을 하지 않는다."""
    from services import nh_watch
    return nh_watch.status(configured=namuh_keystore.account.configured)


@app.post("/api/namuh/preflight")
def namuh_preflight():
    """장 전 점검을 지금 한 번 (잔고 · 체결내역 조회 · 주문 없음 · 30초에 한 번)."""
    from services import nh_watch
    nh_watch.run_preflight(namuh_keystore.account, manual=True)
    return nh_watch.status(configured=namuh_keystore.account.configured)


@app.get("/api/namuh/account")
def namuh_account_status():
    st = namuh_keystore.status()
    st["mock"] = namuh.use_mock()
    if namuh_keystore.account.configured:
        try:
            bal = namuh_keystore.account.get_balance()
            # get_balance 는 종목코드를 키로 한 dict 를 준다. 화면은 배열을
            # 기대하므로 여기서 한 번만 바꿔준다 — 이걸 빼먹어서 보유 ETF 가
            # 항상 '없음' 으로 나왔었다.
            holdings = [
                {"symbol": t, "name": v.get("name") or t,
                 "quantity": v.get("qty", 0.0),
                 "sellableQty": v.get("sellableQty", 0.0),
                 "avgPrice": v.get("avgPrice", 0.0),
                 "lastPrice": v.get("lastPrice", 0.0),
                 "evalAmountUsd": v.get("evalAmountUsd", 0.0),
                 "pnlUsd": v.get("pnlUsd", 0.0)}
                for t, v in (bal.get("holdings") or {}).items()
            ]
            from services.fx import get_official_fx
            # 예수금이 아니라 실제 주문 가능 금액(결제 전 매도 대금 · 원화 증거금 포함)으로 보여 준다
            bal = namuh_keystore.account.with_orderable(bal)
            bp = namuh.buying_power_usd(bal, (get_official_fx() or {}).get("rate"))
            st.update({
                "balanceOk": True,
                "buyingPower": bp,
                "capitalCheck": namuh.capital_check(bot_manager.all_status(), bp["total"]),
                "marginPref": namuh.MARGIN_PREF,
                "usdAvailable": bal.get("usdAvailable", 0.0),
                "usdTotal": bal.get("usdTotal", 0.0),
                "krwDeposit": bal.get("krwDeposit", 0.0),
                "totalAssetKrw": bal.get("totalAssetKrw", 0.0),
                "holdings": holdings,
            })
        except namuh.NamuhError as e:
            st.update({"balanceOk": False, "error": e.message})
    return st


@app.post("/api/namuh/test")
def namuh_test(req: NamuhKeyRequest):
    return namuh.NamuhAccount(req.appKey, req.appSecret, req.accountNo).test_connection()


@app.post("/api/namuh/save")
def namuh_save(req: NamuhKeyRequest):
    result = namuh.NamuhAccount(req.appKey, req.appSecret, req.accountNo).test_connection()
    if not result.get("success"):
        raise HTTPException(400, result.get("message", "나무증권 인증에 실패했습니다."))
    try:
        namuh_keystore.save(req.appKey.strip(), req.appSecret.strip(), req.accountNo.strip())
    except PermissionError as e:
        raise HTTPException(409, str(e))
    return {"success": True, **namuh_keystore.status()}


@app.post("/api/namuh/clear")
def namuh_clear():
    try:
        namuh_keystore.clear()
    except PermissionError as e:
        raise HTTPException(409, str(e))
    return {"success": True, **namuh_keystore.status()}


@app.get("/api/namuh/prices")
def namuh_prices():
    """미국 ETF 현재가 조회."""
    out = []
    for c, info in namuh.NAMUH_STOCKS.items():
        try:
            ticker = namuh_keystore.account.get_ticker(c)
            out.append(ticker)
        except Exception as e:
            out.append({"symbol": c, "name": info["name"], "error": str(e)})
    return {"prices": out}


@app.get("/api/namuh/candles")
def namuh_candles(symbol: str = Query(...), interval: str = Query("1h")):
    """미국 ETF 캔들 및 지표."""
    sym = symbol.upper().strip()
    if sym not in namuh.NAMUH_STOCKS:
        raise HTTPException(400, f"지원하지 않는 종목: {sym}")
    try:
        rows = namuh_keystore.account.get_candles(sym, interval, limit=200)
        p = StrategyParams()
        bars = compute_indicators(rows, p)
    except Exception as e:
        raise HTTPException(502, str(e))
    return {"symbol": sym, "name": namuh.NAMUH_STOCKS[sym]["name"], "interval": interval,
            "candles": bars, "params": p.to_dict(), "dataSource": "namuh-plug"}


@app.get("/api/calendar/us_market")
def us_market_calendar(year: int):
    """거래 달력용 — 그 해 미국장 휴장일 · 13:00 조기 마감일."""
    from services.market_schedule import get_nyse_holidays, get_nyse_half_days
    if not 2000 <= year <= 2100:
        raise HTTPException(400, "연도가 올바르지 않습니다.")
    return {"year": year,
            "holidays": {d.isoformat(): n for d, n in get_nyse_holidays(year).items()},
            "halfDays": {d.isoformat(): n for d, n in get_nyse_half_days(year).items()}}


@app.get("/api/namuh/market_status")
def namuh_market_status():
    """미국 증시 운영 시간, 서머타임 및 휴장일 판정 정보."""
    from services.market_schedule import get_us_market_status
    return get_us_market_status()


@app.get("/api/namuh/tax")
def namuh_tax_status():
    """해외주식 연간 250만 원 비과세 소진율 및 예상 세액 정보."""
    history = bot_manager.all_trade_history()
    summary = history.get("summary", {})
    return {
        "success": True,
        "taxTracker": summary.get("taxTracker", {}),
        "stocksSummary": summary.get("stocks", {}),
    }


@app.get("/api/namuh/macro_regime")
def namuh_macro_regime():
    """나스닥(QQQ) 200일 이동평균 및 VIX 기반 3단 변속 기어 국면."""
    from services.macro_regime import get_macro_regime
    return get_macro_regime()


# ───────────────────────── 국내 PEAD · 기준선 스윙 (모의) ─────────────────────────


class EnableRequest(BaseModel):
    on: bool


class PeadParamsRequest(BaseModel):
    seedKrw: Optional[float] = None
    maxSlots: Optional[int] = None
    candidateMultiplier: Optional[int] = None
    approvalMode: Optional[str] = None
    minOpYoyPct: Optional[float] = None
    minRevYoyPct: Optional[float] = None
    minVolRatio: Optional[float] = None
    minDayGainPct: Optional[float] = None
    maxDayGainPct: Optional[float] = None
    maxWickRatio: Optional[float] = None
    maxPrior20dGainPct: Optional[float] = None
    requireSmartMoney: Optional[bool] = None
    exitMaPeriod: Optional[int] = None
    maxHoldDays: Optional[int] = None
    indexBearBufferPct: Optional[float] = None


class PeadCodeRequest(BaseModel):
    code: str
    force: bool = False


@app.get("/api/namuh/pead")
def namuh_pead_status():
    """국내 PEAD 스윙(모의) 상태 조회."""
    return pead.get(namuh_keystore.account).status()


@app.post("/api/namuh/pead/enable")
def namuh_pead_enable(req: EnableRequest):
    eng = pead.get(namuh_keystore.account)
    eng.set_enabled(req.on)
    return eng.status()


@app.post("/api/namuh/pead/params")
def namuh_pead_params(req: PeadParamsRequest):
    eng = pead.get(namuh_keystore.account)
    eng.update_params(req.model_dump(exclude_none=True))
    return eng.status()


@app.post("/api/namuh/pead/scan")
def namuh_pead_scan():
    """코스피200 ∪ 코스닥150 전종목 즉시 백그라운드 스캔 시작."""
    eng = pead.get(namuh_keystore.account)
    return eng.start_scan_async()


@app.post("/api/namuh/pead/approve")
def namuh_pead_approve(req: PeadCodeRequest):
    """포착된 시그널(또는 관심 종목)을 빈 슬롯에 모의 매수."""
    eng = pead.get(namuh_keystore.account)
    ok, msg = eng.buy_candidate(req.code, force=req.force)
    if not ok:
        raise HTTPException(400, msg)
    return eng.status()


@app.post("/api/namuh/pead/reject")
def namuh_pead_reject(req: PeadCodeRequest):
    eng = pead.get(namuh_keystore.account)
    eng.reject_candidate(req.code)
    return eng.status()


@app.post("/api/namuh/pead/close")
def namuh_pead_close(req: PeadCodeRequest):
    eng = pead.get(namuh_keystore.account)
    ok, msg = eng.close_position(req.code, kind="MANUAL", reason="사용자 수동 청산")
    if not ok:
        raise HTTPException(400, msg)
    return eng.status()


# ───────────────────────── 정적 파일 ─────────────────────────

static_dir = os.path.join(CURRENT_DIR, "static")
os.makedirs(static_dir, exist_ok=True)
app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.get("/")
def index():
    f = os.path.join(static_dir, "index.html")
    if os.path.exists(f):
        return FileResponse(f, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
    return HTMLResponse("<h1>빗썸 원화 자동매매 콘솔</h1>")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server:app", host="127.0.0.1", port=env_int("PORT", 8888), reload=True,
                # 프록시 헤더를 믿지 않는다. 자세한 이유는 deploy/service-start.sh 참고.
                proxy_headers=auth.trusted_proxy_count() > 0)
