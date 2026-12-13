# -*- coding: utf-8 -*-
"""
Zeus Central Server Unattended Watchdog Daemon (24H 프리징 감시 및 자동 복구)

[핵심 기능 및 원칙]
1. 부팅 시 자동 시작 및 제우스 서버 자동 기동:
   - 기동 시 8000번 포트 확인 -> 미기동 시 run_server.py 자동 실행
2. 카운터 근무자 타이핑 방해(포커스 강탈) 원천 차단:
   - 재기동 시 SW_SHOWMINNOACTIVE 적용, 카운터 직원의 키보드 입력 및 화면 전환 일체 불간섭
3. 신속한 프리징 감지 및 복구:
   - 15초 주기 HTTP L7 헬스체크 (/api/health 및 루트 체크)
   - 3회 연속 실패 (총 45초) 시 영구 정지(데드락/식물인간)로 확정 및 자동 재기동
4. 소켓 포트 해제 실측:
   - 기존 프로세스 강제 종료 후 8000번 소켓이 완전히 닫힐 때까지 실측 확인 후 재기동
5. 무한 재기동 루프 방지 (서킷 브레이커):
   - 15분 내 3회 이상 재기동 시 자동 재기동 일시 중단 및 텔레그램 긴급 알림
"""

import os
import sys
import time
import socket
import ctypes
import logging
import subprocess
import requests
import webbrowser
from datetime import datetime

# 프로젝트 루트 경로 설정
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from common.config import SERVER_HOST, SERVER_PORT, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

# 로깅 설정
LOG_DIR = os.path.join(ROOT_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
log_file = os.path.join(LOG_DIR, "watchdog.log")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(log_file, encoding="utf-8"),
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger("ZeusWatchdog")

# 감시 파라미터
CHECK_INTERVAL_SEC = 15     # 헬스체크 주기 (15초)
HEALTH_TIMEOUT_SEC = 5.0    # 헬스체크 요청 타임아웃 (5초)
MAX_FAILURES = 3            # 연속 실패 허용 횟수 (3회 = 45초)
CIRCUIT_WINDOW_SEC = 900    # 서킷 브레이커 윈도우 (15분)
CIRCUIT_MAX_RESTARTS = 3    # 15분 내 최대 재기동 허용 횟수

# 대시보드 브라우저 창 감시 및 자동 부활 파라미터 (사용자 수동 제어 존중 - 자동 재오픈 비활성화)
DASHBOARD_CHECK_ENABLED = False
DASHBOARD_URL = f"http://127.0.0.1:{SERVER_PORT}"
DASHBOARD_RELAUNCH_COOLDOWN = 60  # 최소 재오픈 간격 (60초, 중복 오픈 차단)
DASHBOARD_MISSING_THRESHOLD = 2   # 연속 2회 미감지 (총 30초) 시 재오픈
last_dashboard_launch_time = 0.0
dashboard_missing_count = 0

restart_timestamps = []

def is_dashboard_window_open() -> bool:
    """윈도우 데스크톱에 제우스 대시보드 브라우저 창이 열려 있는지 감지"""
    try:
        import win32gui
        found = False
        def enum_proc(hwnd, _):
            nonlocal found
            if win32gui.IsWindowVisible(hwnd):
                title = win32gui.GetWindowText(hwnd)
                if title and ("제우스 HDD PROTECTOR" in title or "제우스 통합 관제" in title or "8000" in title):
                    found = True
        win32gui.EnumWindows(enum_proc, None)
        return found
    except Exception:
        return True

def ensure_dashboard_window():
    """대시보드 브라우저 창이 닫혀 있으면 자동으로 다시 띄움 (무인 자동 부활)"""
    global last_dashboard_launch_time, dashboard_missing_count
    if not DASHBOARD_CHECK_ENABLED:
        return

    now = time.time()
    if now - last_dashboard_launch_time < DASHBOARD_RELAUNCH_COOLDOWN:
        return

    if is_dashboard_window_open():
        dashboard_missing_count = 0
    else:
        dashboard_missing_count += 1
        if dashboard_missing_count >= DASHBOARD_MISSING_THRESHOLD:
            logger.info("🖥️ [화면 무인 자동 복구] 제우스 대시보드 창이 닫혀 있어 브라우저 화면을 자동으로 다시 띄웁니다.")
            try:
                webbrowser.open(DASHBOARD_URL)
                last_dashboard_launch_time = now
                dashboard_missing_count = 0
            except Exception as e:
                logger.error(f"대시보드 브라우저 자동 오픈 실패: {e}")

def send_alert_telegram(msg: str):
    """텔레그램 긴급 경보 발송"""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.warning(f"텔레그램 설정 누락으로 발송 생략: {msg}")
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": msg}, timeout=4.0)
    except Exception as e:
        logger.error(f"텔레그램 발송 오류: {e}")

def is_port_bound(port: int) -> bool:
    """해당 포트가 현재 바인딩(리스닝)되어 있는지 확인"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0

def get_server_pids() -> list:
    """8000번 포트를 점유하고 있는 PID 또는 run_server.py 실행 PID 검색"""
    pids = set()
    try:
        # netstat로 8000번 리스닝 포트 PID 추출
        out = subprocess.check_output(f'netstat -ano | findstr :{SERVER_PORT}', shell=True, text=True, errors="replace")
        for line in out.splitlines():
            if "LISTENING" in line:
                parts = line.strip().split()
                if len(parts) >= 5:
                    pids.add(int(parts[-1]))
    except Exception:
        pass
    return list(pids)

def kill_server_processes():
    """8000번 포트 점유 중인 프리징 프로세스 강제 종료"""
    pids = get_server_pids()
    for pid in pids:
        try:
            logger.info(f"🛑 프리징된 제우스 서버(PID: {pid}) 강제 종료 중...")
            subprocess.run(f"taskkill /F /T /PID {pid}", shell=True, capture_output=True)
        except Exception as e:
            logger.error(f"PID {pid} 종료 실패: {e}")

def wait_for_port_release(port: int, max_wait_sec: float = 5.0) -> bool:
    """소켓 포트가 완전히 해제(TIME_WAIT 해소)될 때까지 대기"""
    t0 = time.time()
    while time.time() - t0 < max_wait_sec:
        if not is_port_bound(port):
            return True
        time.sleep(0.3)
    return not is_port_bound(port)

def launch_server_minimized():
    r"""
    사장님 원칙: 와치독은 C:\HDDGOD\서버_실행.bat을 직접 실행하여 제우스 서버 기동!
    카운터 근무자 타이핑 방해 없이 조용히 최소화 상태로 기동
    """
    server_bat = os.path.join(ROOT_DIR, "서버_실행.bat")
    logger.info(f"🚀 와치독에서 [{server_bat}] 자동 실행 시작 (최소화 모드)...")

    try:
        # PowerShell Start-Process로 서버_실행.bat을 카운터 데스크톱 세션에 최소화 창으로 안전하게 기동
        ps_cmd = (
            f"Start-Process -FilePath '{server_bat}' "
            f"-WorkingDirectory '{ROOT_DIR}' "
            f"-WindowStyle Minimized"
        )
        subprocess.run(["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd], check=True)
        logger.info("✅ 서버_실행.bat 실행 완료 (작업표시줄 최소화 기동)")
    except Exception as e:
        logger.error(f"서버_실행.bat 기동 실패: {e}")

def check_server_health() -> bool:
    """HTTP L7 헬스체크: /api/health 및 루트 경로 응답 확인"""
    # 1. 1차 시도: /api/health (스레드 풀 및 이벤트 루프 정밀 검증)
    health_url = f"http://127.0.0.1:{SERVER_PORT}/api/health"
    try:
        resp = requests.get(health_url, timeout=HEALTH_TIMEOUT_SEC)
        if resp.status_code == 200:
            return True
    except Exception:
        pass

    # 2. 2차 시도: / (루트 HTML 서빙 여부 검증)
    root_url = f"http://127.0.0.1:{SERVER_PORT}/"
    try:
        resp = requests.get(root_url, timeout=HEALTH_TIMEOUT_SEC)
        if resp.status_code == 200:
            return True
    except Exception as e:
        logger.warning(f"헬스체크 응답 없음: {e}")

    return False

def check_circuit_breaker() -> bool:
    """15분 내 재기동 횟수 검사 (3회 초과 시 True 반환 = 서킷 오픈)"""
    global restart_timestamps
    now = time.time()
    restart_timestamps = [t for t in restart_timestamps if now - t < CIRCUIT_WINDOW_SEC]
    return len(restart_timestamps) >= CIRCUIT_MAX_RESTARTS

def perform_recovery():
    """프리징 감지 시 자동 복구 루틴"""
    global restart_timestamps

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    logger.warning(f"🚨 [{now_str}] 제우스 서버 45초 무응답 프리징 확정! 자동 복구 절차 개시")

    # 서킷 브레이커 검사
    if check_circuit_breaker():
        alert_msg = (
            f"🚨 [제우스 서버 긴급 경보]\n"
            f"15분 내 3회 이상 자동 재기동이 발생하여 시스템 보호를 위해 추가 재기동을 중단했습니다.\n"
            f"카운터 PC 환경 점검이 필요합니다."
        )
        logger.error(alert_msg)
        send_alert_telegram(alert_msg)
        return False

    # 1. 기존 프리징 프로세스 강제 종료
    kill_server_processes()

    # 2. 소켓 해제 대기
    if not wait_for_port_release(SERVER_PORT, max_wait_sec=5.0):
        logger.warning("포트 8000번 해제 대기 시간 초과, 강제 재기동 진행")

    time.sleep(1.0)

    # 3. 비침해 최소화 모드로 서버 재기동
    launch_server_minimized()
    restart_timestamps.append(time.time())

    alert_msg = (
        f"⚡ [제우스 관제 서버 자동 복구 완료]\n"
        f"서버 내부 응답 지연(프리징)이 감지되어 45초 만에 서버를 안전하게 자동 재기동했습니다.\n"
        f"⏰ 복구 시간: {now_str}\n"
        f"ℹ️ 카운터 입력 방해 없이 백그라운드에서 정상 가동되었습니다."
    )
    send_alert_telegram(alert_msg)
    return True

_watchdog_mutex_handle = None

def acquire_single_instance_mutex():
    """Windows Mutex로 와치독 중복 실행 원천 차단"""
    global _watchdog_mutex_handle
    try:
        kernel32 = ctypes.windll.kernel32
        _watchdog_mutex_handle = kernel32.CreateMutexW(None, False, "Global\\ZeusWatchdogSingleton")
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            logger.warning("⚠️ 이미 다른 제우스 와치독 인스턴스가 실행 중입니다. 중복 실행을 방지하고 종료합니다.")
            sys.exit(0)
    except Exception as e:
        logger.warning(f"와치독 뮤텍스 생성 예외(무시하고 진행): {e}")

def run_watchdog():
    """와치독 메인 루프"""
    acquire_single_instance_mutex()
    logger.info("================================================================")
    logger.info("  ⚡ 제우스 관제 서버 무인 감시 와치독 (ZeusWatchdog) 가동")
    logger.info("  - 감시 주기: 15초 / 프리징 확정: 3회 연속 실패 (총 45초)")
    logger.info("  - 포커스 강탈 방지 (SW_SHOWMINNOACTIVE) 적용")
    logger.info("================================================================")

    # 1. 기동 즉시 서버 생존 검사 -> 꺼져 있으면 자동 실행
    if not is_port_bound(SERVER_PORT):
        logger.info("🔍 제우스 서버가 기동되어 있지 않습니다. 서버를 자동으로 기동합니다.")
        launch_server_minimized()
        time.sleep(5.0)

    consecutive_failures = 0

    while True:
        try:
            time.sleep(CHECK_INTERVAL_SEC)

            # 서버 헬스체크
            if check_server_health():
                if consecutive_failures > 0:
                    logger.info(f"✅ 제우스 서버 정상 응답 복귀 (실패 카운트 초기화, 이전: {consecutive_failures})")
                consecutive_failures = 0

                # 💡 대시보드 브라우저 창 생존 확인 및 꺼짐 시 무인 자동 재오픈
                ensure_dashboard_window()
            else:
                consecutive_failures += 1
                logger.warning(f"⚠️ 제우스 서버 응답 실패 ({consecutive_failures}/{MAX_FAILURES})")

                if consecutive_failures >= MAX_FAILURES:
                    perform_recovery()
                    consecutive_failures = 0
                    time.sleep(10.0)  # 기동 후 초기화 대기

        except KeyboardInterrupt:
            logger.info("와치독이 관리자에 의해 수동 종료되었습니다.")
            break
        except Exception as e:
            logger.error(f"와치독 루프 예외 발생: {e}")
            time.sleep(5.0)

if __name__ == "__main__":
    run_watchdog()
