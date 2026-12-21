"""나무증권 연결 감시 — 상태 배지 판정 · 장 전 점검 (services/nh_watch.py)."""
import json, os, sys, tempfile, time
from datetime import datetime
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from services import nh_watch as w, namuh, market_schedule as ms

namuh.TOKEN_FILE = os.path.join(tempfile.mkdtemp(), "tok.json")
namuh._NH_MIN_INTERVAL = 0
ok = fail = 0


def check(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1; print("ok  ", name)
    else:
        fail += 1; print("FAIL", name, extra)


def reset():
    w._S.update(okAt=0.0, failAt=0.0, failMsg="", authFailAt=0.0, authMsg="",
                fallbackAt=0.0, fallbackMsg="", recoverAt=0.0, recoverMsg="")
    w._EP.clear()
    w._PRE.update(sessionDate=None, at=0.0, ok=None, message="", tries=0, manual=False)


# ── 배지 판정 ──
reset()
check("미연동", w.status(configured=False)["state"] == "off")
check("호출 없음 → idle", w.status()["state"] == "idle")
w.mark_ok()
check("정상", w.status()["state"] == "ok")
w.mark_fallback("TQQQ", "IGW40043")
s = w.status()
check("공개 시세 대체 → warn", s["state"] == "warn" and "대체" in s["label"], s)
check("대체는 3분 지나면 풀림", w.status(now=time.time() + 200)["state"] == "ok")
w.mark_fail("토큰 무효", auth=True)
check("인증 실패 → bad", w.status()["state"] == "bad")
time.sleep(0.01); w.mark_ok()
check("인증 실패 뒤 정상 호출 → 인증 실패 풀림", w.status(now=time.time() + 200)["state"] == "ok")

json.dump({"expiresAt": time.time() + 5 * 3600}, open(namuh.TOKEN_FILE, "w"))
check("토큰 남은 시간", abs((w.status()["tokenHours"] or 0) - 5.0) < 0.2)


# ── 장 전 점검 ──
class Acc:
    configured = True
    def __init__(self, err=None, fill_err=None): self.err, self.fill_err, self.calls = err, fill_err, 0
    def order_statuses(self, ids):
        if self.fill_err: raise namuh.NamuhError(self.fill_err)
        return {}
    def get_balance(self, fresh=False):
        self.calls += 1
        if self.err: raise namuh.NamuhError(self.err)
        return {"usdAvailable": 123.45}


reset()
r = w.run_preflight(Acc())
check("점검 통과", r["ok"] is True and "123.45" in r["message"], r)
check("통과면 배지 정상", w.status()["state"] == "ok" or w.status()["state"] == "idle")
reset()
r = w.run_preflight(Acc("나무증권 잔고 조회 거부 (IGW40043): 유효하지 않은 token"))
check("점검 실패", r["ok"] is False and r["tries"] == 1)
check("점검 실패 → 배지 bad", w.status()["state"] == "bad" and "장 전" in w.status()["label"])
r = w.run_preflight(Acc("x"))
check("재시도 횟수", r["tries"] == 2)
r = w.run_preflight(Acc(fill_err="주문체결내역 조회 실패 (IGW40099)"))
check("잔고는 돼도 체결내역이 거부되면 점검 실패", r["ok"] is False and "IGW40099" in r["message"], r)
a = Acc()
w._PRE["at"] = time.time()
r = w.run_preflight(a, manual=True)
check("수동은 30초에 한 번", a.calls == 0)

# _due: 거래일 09:00~09:29 ET 프리마켓 · 실전 봇 있을 때만
et = ms.EASTERN_TZ
# 2026-12-08 은 화요일 (거래일)
d915 = datetime(2026, 12, 8, 9, 15, tzinfo=et)
reset()
check("09:15 ET 거래일 · 실전 봇 → 점검", w._due(d915, True))
check("실전 봇 없으면 안 함", not w._due(d915, False))
check("08:50 ET 는 아직", not w._due(datetime(2026, 12, 8, 8, 50, tzinfo=et), True))
check("09:30 ET 는 지남", not w._due(datetime(2026, 12, 8, 9, 30, tzinfo=et), True))
check("토요일은 안 함", not w._due(datetime(2026, 12, 12, 9, 15, tzinfo=et), True))
check("성탄절 휴장은 안 함", not w._due(datetime(2026, 12, 25, 9, 15, tzinfo=et), True))
sd = ms.session_date(d915)
w._PRE.update(sessionDate=sd, at=time.time(), ok=True)
check("오늘 통과했으면 다시 안 함", not w._due(d915, True))
w._PRE.update(ok=False, at=time.time())
check("실패 직후엔 기다림", not w._due(d915, True))
w._PRE.update(at=time.time() - 301)
check("실패 5분 뒤 다시", w._due(d915, True))
w._PRE.update(ok=True, at=time.time() - 3700)
check("한 시간 넘은 통과(새벽 수동)는 다시", w._due(d915, True))


# ── _nh_post 가 기록을 남기나 ──
class R:
    def __init__(self, code, body): self.status_code, self._b, self.text = code, body, json.dumps(body)
    def json(self): return self._b


acc = namuh.NamuhAccount("k", "s", "12345678901")
acc._token, acc._token_expires_at = "T", time.time() + 80000
reset()
namuh.requests.post = lambda url, **kw: R(200, {"rsp_cd": "00166"})
namuh._nh_post("https://x/balance", read=True, auth=acc, json={})
check("성공 호출 → okAt", w._S["okAt"] > 0)
namuh.requests.post = lambda url, **kw: R(500, {})
namuh._nh_post("https://x/balance", read=True, auth=acc, json={})
check("HTTP 500 → 통신 실패", w._S["failAt"] > 0 and "500" in w._S["failMsg"])


# ── 12/21: 체결내역만 계속 거부되고 잔고 · 시세는 성공했다 ──
reset()
bad = {"rsp_cd": "IGW40099", "rsp_msg": "sby_dit_cd 항목을 입력하세요 12345678901"}
namuh.requests.post = lambda url, **kw: R(400, bad) if url.endswith("unexecuted") else R(200, {})
def call(ep): namuh._nh_post(f"https://x/{ep}", read=True, auth=acc, json={})
call("unexecuted"); time.sleep(0.01); call("balance")
s = w.status()
check("잔고가 성공해도 체결내역 실패는 남는다 (노랑)", s["state"] == "warn" and "체결내역" in s["label"], s)
call("unexecuted"); call("unexecuted"); time.sleep(0.01); call("current")
s = w.status()
check("연달아 3번이면 빨강 · 사유가 보인다", s["state"] == "bad" and "IGW40099" in s["broken"][0]["message"], s)
check("사유 속 계좌번호는 가린다", "12345678901" not in json.dumps(s, ensure_ascii=False))
namuh.requests.post = lambda url, **kw: R(200, {})
call("unexecuted")
check("체결내역이 다시 되면 초록", w.status()["state"] == "ok" and not w.status()["broken"], w.status())


def boom(url, **kw): raise ConnectionError("down")


namuh.requests.post = boom
try:
    namuh._nh_post("https://x/balance", read=True, auth=acc, json={})
except ConnectionError:
    pass
check("예외 → 통신 실패", "통신 오류" in w._S["failMsg"])

print(f"통과 {ok} · 실패 {fail}")
sys.exit(1 if fail else 0)
