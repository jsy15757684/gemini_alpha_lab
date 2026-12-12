"""장부 자동 백업 — 봇 상태(bots_namuh.json)와 체결 일지(trades_namuh.json)를 하루 한 번 보관한다.

data/backups/YYYY-MM-DD/ 에 그날 처음 본 모습을 복사해 두고, 30일이 지난 날짜 폴더는
정리한다. 두 파일은 늘 os.replace 로 통째로 바뀌므로 복사본이 반쯤 쓰인 상태가 되지 않는다.

되돌리기는 사람이 한다 (봇을 멈춘 상태에서):
    sudo systemctl stop bithumb-namuh
    sudo -u bithumb cp data/backups/<날짜>/bots_namuh.json data/bots_namuh.json
    sudo -u bithumb cp data/backups/<날짜>/trades_namuh.json data/trades_namuh.json
    sudo systemctl start bithumb-namuh
"""
import logging
import os
import re
import shutil
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

KEEP_DAYS = 30
CHECK_EVERY_SEC = 3600
_DATE_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _default_dir() -> str:
    from services import botstore
    return os.path.join(os.path.dirname(botstore.STORE_FILE), "backups")


def _default_files() -> List[str]:
    from services import botstore, tradelog
    return [botstore.namuh_store_file(), tradelog.LOG_FILE]


def backup_now(files: Optional[List[str]] = None, root: Optional[str] = None,
               today: Optional[date] = None) -> Optional[str]:
    """오늘 폴더가 없으면 만들고 파일을 복사한다. 만든 폴더 경로, 이미 있으면 None."""
    files = files if files is not None else _default_files()
    root = root or _default_dir()
    today = today or datetime.now(timezone.utc).date()
    dest = os.path.join(root, today.isoformat())
    if os.path.isdir(dest):
        return None
    os.makedirs(root, mode=0o700, exist_ok=True)
    tmp = dest + ".tmp"
    if os.path.isdir(tmp):
        shutil.rmtree(tmp)
    os.makedirs(tmp, mode=0o700)
    copied = 0
    for f in files:
        if f and os.path.isfile(f):
            out = os.path.join(tmp, os.path.basename(f))
            shutil.copyfile(f, out)
            os.chmod(out, 0o600)
            copied += 1
    os.replace(tmp, dest)       # 다 복사한 뒤에만 날짜 폴더가 생긴다
    logger.info(f"장부 백업: {dest} ({copied}개 파일)")
    return dest


def prune(root: Optional[str] = None, keep_days: int = KEEP_DAYS,
          today: Optional[date] = None) -> List[str]:
    """keep_days 보다 오래된 날짜 폴더만 지운다 (이름이 YYYY-MM-DD 인 것만 · 다른 건 손대지 않는다)."""
    root = root or _default_dir()
    today = today or datetime.now(timezone.utc).date()
    cutoff = today - timedelta(days=keep_days)
    gone = []
    if not os.path.isdir(root):
        return gone
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if not (_DATE_DIR.match(name) and os.path.isdir(path) and not os.path.islink(path)):
            continue
        try:
            d = date.fromisoformat(name)
        except ValueError:
            continue
        if d < cutoff:
            shutil.rmtree(path)
            gone.append(name)
    if gone:
        logger.info(f"장부 백업 정리: {KEEP_DAYS}일 지난 {len(gone)}개 ({gone[0]}~{gone[-1]})")
    return gone


def status(root: Optional[str] = None) -> Dict[str, Any]:
    root = root or _default_dir()
    days = sorted(n for n in (os.listdir(root) if os.path.isdir(root) else [])
                  if _DATE_DIR.match(n) and os.path.isdir(os.path.join(root, n)))
    return {"count": len(days), "latest": days[-1] if days else None,
            "oldest": days[0] if days else None, "keepDays": KEEP_DAYS}


def run_once() -> None:
    try:
        backup_now()
        prune()
    except Exception as e:
        logger.error(f"장부 백업 실패: {e}")


_thread: Optional[threading.Thread] = None


def start() -> None:
    """워커에서 한 번. 바로 한 번, 그 뒤 한 시간마다 '오늘 백업이 있나' 를 본다."""
    global _thread
    if _thread and _thread.is_alive():
        return

    def loop():
        while True:
            run_once()
            time.sleep(CHECK_EVERY_SEC)

    _thread = threading.Thread(target=loop, daemon=True, name="ledger-backup")
    _thread.start()
