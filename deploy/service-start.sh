#!/bin/bash
# systemd 가 실행하는 진입점.
# .env 를 run.sh 와 동일한 파서로 읽어 로컬과 서버의 동작이 갈리지 않게 한다.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

# shellcheck source=../scripts/load_env.sh
. "$DIR/scripts/load_env.sh"

if load_env_file "$DIR/.env"; then
    echo "[service] .env 로드 (설정 ${ENV_LOADED}개, 빈 값 ${ENV_SKIPPED}개 건너뜀)"
else
    echo "[service] .env 가 없습니다. 기동은 하지만 모든 데이터 API 가 잠깁니다." >&2
fi

if [ -z "${APP_ACCESS_PASSWORD:-}" ]; then
    echo "[service] APP_ACCESS_PASSWORD 가 없습니다. .env 를 채우고 재시작하세요." >&2
fi

PORT="${PORT:-8888}"

# uvicorn 은 --proxy-headers 가 기본 켜짐이고 허용 목록이 127.0.0.1 이다.
# 이 앱은 127.0.0.1 로만 접속되므로 '모든 요청이 신뢰하는 프록시에서 왔다' 가
# 되어, 클라이언트가 보낸 X-Forwarded-For 가 그대로 request.client.host 를
# 덮어쓴다. 그러면 로그인 시도 제한이 헤더 값만 바꿔서 무력화된다.
# 앞단에 프록시를 둔 경우(APP_TRUST_PROXY)에만 켠다.
if [ -n "${APP_TRUST_PROXY:-}" ] && [ "${APP_TRUST_PROXY}" != "0" ]; then
    PROXY_ARGS="--proxy-headers --forwarded-allow-ips=${APP_FORWARDED_ALLOW_IPS:-127.0.0.1}"
    echo "[service] 프록시 헤더 신뢰: 켬 (APP_TRUST_PROXY=${APP_TRUST_PROXY})"
else
    PROXY_ARGS="--no-proxy-headers"
fi

# 종료 때 처리 중인 요청을 기다리는 한도. 없으면 끝없이 기다리다 systemd 가
# 90초 뒤 SIGKILL 로 죽인다 (12/08: 토큰 무효로 시세 조회가 줄줄이 밀려 있던
# 워커가 그렇게 죽었다). 한도가 지나면 uvicorn 이 남은 요청을 끊고 정상 종료한다.
# 봇 스레드는 daemon 이고 상태는 바뀔 때마다 저장돼 있으며, 종료 직전에 한 번 더 저장한다.
GRACEFUL="${APP_GRACEFUL_SHUTDOWN_SEC:-15}"

echo "[service] 127.0.0.1:${PORT} 에서 기동합니다"
exec "$DIR/venv/bin/python3" -m uvicorn server:app \
     --host 127.0.0.1 --port "${PORT}" ${PROXY_ARGS} \
     --timeout-graceful-shutdown "${GRACEFUL}"
