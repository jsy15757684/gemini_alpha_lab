"""나무증권 토큰 무효(IGW40043) 복구.

12/08: 화면 프로세스가 메모리 토큰 만료를 보고 디스크를 안 보고 새로 발급 →
NH 가 워커의 토큰을 무효로 만들어 워커가 IGW40043 만 받았다.
"""
import json, os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from services import namuh

tmp = tempfile.mkdtemp()
namuh.TOKEN_FILE = os.path.join(tmp, "tok.json")
namuh._NH_MIN_INTERVAL = 0


class R:
    def __init__(self, code, body):
        self.status_code, self._b, self.text = code, body, json.dumps(body)
    def json(self):
        return self._b


issued = []
valid = {"T0"}


def fake_post(url, **kw):
    if url.endswith("/oauth2/token"):
        t = f"N{len(issued)+1}"
        issued.append(t)
        valid.clear(); valid.add(t)          # NH: 새 토큰이 나오면 앞 토큰은 무효
        return R(200, {"access_token": t, "expires_in": 86400})
    tok = (kw.get("headers") or {}).get("Authorization", "").replace("Bearer ", "")
    if tok not in valid:
        return R(200, {"rsp_cd": "IGW40043", "rsp_msg": "유효하지 않은 token 입니다."})
    return R(200, {"rsp_cd": "00000", "Output_0": {"trdprc": "50.0"}, "tok": tok})


namuh.requests.post = fake_post


def write_disk(tok):
    a = namuh.NamuhAccount("k", "s", "12345678901")
    json.dump({"keyId": a._token_cache_key(), "token": tok,
               "expiresAt": time.time() + 80000}, open(namuh.TOKEN_FILE, "w"))


# 1) 다른 프로세스가 새 토큰을 받아 디스크에 둠 → 재발급 없이 디스크 토큰으로 바꿔 성공
a = namuh.NamuhAccount("k", "s", "12345678901")
a._token, a._token_expires_at = "OLD", time.time() + 80000
valid.clear(); valid.add("D1"); write_disk("D1")
res = namuh._nh_post("https://x/q", read=True, auth=a, json={})
assert res.json()["tok"] == "D1", res.json()
assert issued == [], issued
print("ok 디스크 토큰으로 복구 (재발급 없음)")

# 2) 디스크도 같은 무효 토큰 → 한 번 재발급해서 성공
valid.clear(); write_disk("D1")
res = namuh._nh_post("https://x/q", read=True, auth=a, json={})
assert res.json()["tok"] == "N1" and issued == ["N1"], (res.json(), issued)
print("ok 재발급 1회로 복구")

# 3) 60초 안에 또 무효 → 재발급 안 하고 실패 응답 그대로 (핑퐁 방지)
valid.clear()
res = namuh._nh_post("https://x/q", read=True, auth=a, json={})
assert res.json()["rsp_cd"] == "IGW40043" and issued == ["N1"], issued
print("ok 60초 안 재발급 안 함")

# 4) 주문(read=False)도 토큰 무효면 한 번만 다시 보냄
a2 = namuh.NamuhAccount("k", "s", "12345678901")
a2._token, a2._token_expires_at = "OLD", time.time() + 80000
valid.clear(); valid.add("D2"); write_disk("D2")
calls = []
orig = namuh.requests.post
namuh.requests.post = lambda url, **kw: (calls.append(url), orig(url, **kw))[1]
res = namuh._nh_post("https://x/order", read=False, auth=a2, json={})
namuh.requests.post = orig
assert res.json()["tok"] == "D2" and len(calls) == 2, calls
print("ok 주문도 토큰 무효면 한 번만 재전송")

# 5) 메모리 토큰 만료 시 발급 전에 디스크부터 본다 (이번 사고의 원인)
a3 = namuh.NamuhAccount("k", "s", "12345678901")
a3._token, a3._token_expires_at = "EXPIRED", time.time() - 10
valid.clear(); valid.add("D3"); write_disk("D3")
n = len(issued)
assert a3.get_token() == "D3" and len(issued) == n
print("ok 만료 시 디스크 토큰 우선")
print("ALL OK")
