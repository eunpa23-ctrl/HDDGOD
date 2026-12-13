# -*- coding: utf-8 -*-
"""
피카 매니저 실시간 손님 입퇴실 & 결제 금액 감지 및 자정 마감 보고서 발송 모듈
- 손님 로그인 감지: 좌석(1~8번) LOCKED/OFFLINE -> USING 전이 시 결제 금액 차액 계산 후 텔레그램 발송
- 손님 로그아웃 감지: 좌석 USING -> LOCKED/OFFLINE 전이 시 텔레그램 발송
- 자정 직전(23:59) 일일 마감: 피카 [보고서] 탭 자동 캡처 후 사진 + 종합합계 텔레그램 전송
"""

import os
import sys
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
import time
import asyncio
import logging
import ctypes
from ctypes import wintypes
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, Tuple
from PIL import ImageGrab
import requests

from common.config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
from server.pica_counter_controller import ensure_desktop, get_pica_hwnd, get_counter_seat_states, _action_lock

logger = logging.getLogger("PicaSalesNotifier")
user32 = ctypes.windll.user32

# 탭 버튼 화면 좌표 (1920x1080 기준)
TAB_COORDS = {
    "STORE": (310, 65),       # [매장관리]
    "REPORT": (750, 65),      # [보고서]
    "SUB_TODAY": (330, 115),  # [보고서] -> [오늘 매출]
    "SUB_MONTH": (690, 115),  # [보고서] -> [월 매출]
}

_cached_vault_hwnds: Dict[str, int] = {"counter": 0, "kiosk": 0, "total": 0}

def get_pica_vault_amounts() -> Dict[str, int]:
    """
    피카 매니저 하단 상태표시줄 Win32 컨트롤에서 실시간 금고 잔액 추출
    - counter: 카운터 금고 (예: 641,200)
    - kiosk: 판매기기(선불기) 금고 (예: 6,107,000)
    - total: 총 합계 (예: 6,748,200)
    - 피카 창이 최소화(IsIconic)되어 있어도 캐시된 컨트롤 HWND로 100% 정상 추출
    """
    global _cached_vault_hwnds
    ensure_desktop()
    pica = get_pica_hwnd()
    if not pica:
        return {"counter": 0, "kiosk": 0, "total": 0}

    amounts = {"counter": 0, "kiosk": 0, "total": 0}

    # 피카 창이 최소화되어 있는 경우: 캐시된 HWND로부터 직접 GetWindowTextW 읽기
    if user32.IsIconic(pica):
        for k in ["counter", "kiosk", "total"]:
            h = _cached_vault_hwnds.get(k)
            if h and user32.IsWindow(h):
                length = user32.GetWindowTextLengthW(h)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(h, buf, length + 1)
                    txt = buf.value.replace(",", "").strip()
                    if txt.isdigit():
                        amounts[k] = int(txt)
        if amounts["total"] == 0 and (amounts["counter"] > 0 or amounts["kiosk"] > 0):
            amounts["total"] = amounts["counter"] + amounts["kiosk"]
        if amounts["total"] > 0 or amounts["kiosk"] > 0 or amounts["counter"] > 0:
            return amounts

    # 피카 창이 활성화/표출 상태인 경우: 화면 좌표 기반 탐색 및 HWND 캐싱
    def enum_bottom(h, lp):
        r = wintypes.RECT()
        user32.GetWindowRect(h, ctypes.byref(r))
        # 하단 상태표시줄 영역 (y: 1000~1035)
        if 1000 <= r.top <= 1035:
            length = user32.GetWindowTextLengthW(h)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(h, buf, length + 1)
                txt = buf.value.replace(",", "").strip()
                if txt.isdigit():
                    val = int(txt)
                    # 위치에 따라 구분 (x좌표 기준)
                    center_x = (r.left + r.right) // 2
                    if 450 <= center_x <= 630 and amounts["counter"] == 0:
                        amounts["counter"] = val
                        _cached_vault_hwnds["counter"] = h
                    elif 680 <= center_x <= 850 and amounts["kiosk"] == 0:
                        amounts["kiosk"] = val
                        _cached_vault_hwnds["kiosk"] = h
                    elif 880 <= center_x <= 1030 and amounts["total"] == 0:
                        amounts["total"] = val
                        _cached_vault_hwnds["total"] = h
        return True

    W = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_size_t, ctypes.c_size_t)
    user32.EnumChildWindows(pica, W(enum_bottom), 0)

    # total이 0이고 counter/kiosk가 있으면 합산 보정
    if amounts["total"] == 0 and (amounts["counter"] > 0 or amounts["kiosk"] > 0):
        amounts["total"] = amounts["counter"] + amounts["kiosk"]

    return amounts

REPORT_DIGIT_TEMPLATES = {
    '0': ['.####.', '##..##', '##..##', '##..##', '##..##', '##..##', '##..##', '##..##', '##..##', '.####.'],
    '1': ['.##', '###', '.##', '.##', '.##', '.##', '.##', '.##', '.##', '.##'],
    '2': ['.####.', '##..##', '##..##', '....##', '...##.', '..##..', '.##...', '##....', '##....', '######'],
    '3': ['.####.', '##..##', '....##', '....##', '.####.', '....##', '....##', '....##', '##..##', '.####.'],
    '4': ['...##.', '..###.', '..###.', '.##.##', '.##.##', '##..##', '##..##', '######', '...##.', '...##.'],
    '5': ['######', '##....', '##....', '##....', '#####.', '##..##', '....##', '....##', '##..##', '.####.'],
    '6': ['.####.', '##..##', '##....', '##....', '#####.', '##..##', '##..##', '##..##', '##..##', '.####.'],
    '7': ['######', '....##', '....##', '...##.', '...##.', '...##.', '..##..', '..##..', '..##..', '..##..'],
    '8': ['.####.', '##..##', '##..##', '##..##', '.####.', '##..##', '##..##', '##..##', '##..##', '.####.'],
    '9': ['.####.', '##..##', '##..##', '##..##', '##..##', '.#####', '....##', '....##', '##..##', '.####.'],
}

def parse_report_amount_from_image(im) -> int:
    """피카 [보고서] 화면 캡처에서 '오늘매출 종합합계' 금액을 도트 매칭으로 정확히 파싱"""
    try:
        # 종합합계 금액 좌표 영역: x: 920~1000, y: 175~198 (1920x1080 기준)
        crop = im.crop((920, 175, 1000, 198)).convert('L')
        w, h = crop.size
        cols = [any(crop.getpixel((x, y)) < 128 for y in range(h)) for x in range(w)]
        segments = []
        in_seg = False
        start_x = 0
        for x in range(w):
            if cols[x] and not in_seg:
                in_seg = True
                start_x = x
            elif not cols[x] and in_seg:
                in_seg = False
                segments.append((start_x, x - 1))
        if in_seg:
            segments.append((start_x, w - 1))

        parsed = []
        for sx, ex in segments:
            seg_w = ex - sx + 1
            lines = []
            for y in range(h):
                row = ''.join('#' if crop.getpixel((x, y)) < 128 else '.' for x in range(sx, ex + 1))
                if '#' in row:
                    lines.append(row)
            if len(lines) <= 3:  # 쉼표(,) 건너뛰기
                continue
            best_ch = '?'
            best_diff = 999
            for ch, tmpl in REPORT_DIGIT_TEMPLATES.items():
                th, tw = len(tmpl), len(tmpl[0])
                diff = sum(
                    1 for r in range(max(len(lines), th)) for c in range(max(seg_w, tw))
                    if (lines[r][c] if r < len(lines) and c < seg_w else '.') != (tmpl[r][c] if r < th and c < tw else '.')
                )
                if diff < best_diff:
                    best_diff = diff
                    best_ch = ch
            if best_diff <= 15:
                parsed.append(best_ch)
        res = ''.join(parsed)
        return int(res) if res.isdigit() else 0
    except Exception as e:
        logger.error(f"보고서 금액 파싱 오류: {e}")
        return 0

_last_known_today_sales = 0
_last_known_today_date = ""
_cached_month_prev_sales = 0
_cached_month_prev_date = ""

def _reset_stale_sales_caches(today_str: Optional[str] = None) -> str:
    """날짜 또는 월이 변경된 경우 이전 일/월 매출 캐시를 초기화합니다."""
    global _last_known_today_sales, _last_known_today_date
    global _cached_month_prev_sales, _cached_month_prev_date
    if not today_str:
        today_str = datetime.now().strftime("%Y-%m-%d")
    cur_month = today_str[:7]
    if _cached_month_prev_date and not _cached_month_prev_date.startswith(cur_month):
        logger.info(
            f"월 변경 감지({_cached_month_prev_date} -> {today_str}): "
            f"이번달 누적 매출 캐시 초기화 (기존 {_cached_month_prev_sales:,}원)"
        )
        _cached_month_prev_sales = 0
        _cached_month_prev_date = ""
    if _last_known_today_date and _last_known_today_date != today_str:
        if (
            _last_known_today_date.startswith(cur_month)
            and _last_known_today_sales > 0
            and _cached_month_prev_date == _last_known_today_date
        ):
            _cached_month_prev_sales += _last_known_today_sales
            logger.info(
                f"동월 날짜 변경({ _last_known_today_date } -> {today_str}): "
                f"전일 매출 {_last_known_today_sales:,}원 임시 이월 -> 누적 {_cached_month_prev_sales:,}원"
            )
        logger.info(
            f"날짜 변경 감지({_last_known_today_date} -> {today_str}): "
            f"오늘 매출 캐시 초기화 (기존 {_last_known_today_sales:,}원)"
        )
        _last_known_today_sales = 0
        _last_known_today_date = today_str
    return today_str

REGULAR_DIGIT_TEMPLATES = {
    '0': ['.###.', '#...#', '#...#', '#...#', '#...#', '#...#', '#...#', '#...#', '#...#', '.###.'],
    '1': ['.#', '##', '.#', '.#', '.#', '.#', '.#', '.#', '.#', '.#'],
    '2': ['.###.', '#...#', '#...#', '....#', '...#.', '..#..', '.#...', '#....', '#....', '#####'],
    '3': ['.###.', '#...#', '....#', '....#', '.###.', '....#', '....#', '....#', '#...#', '.###.'],
    '4': ['...#.', '..##.', '..##.', '.#.#.', '.#.#.', '#..#.', '#..#.', '#####', '...#.', '...#.'],
    '5': ['#####', '#....', '#....', '#....', '####.', '#...#', '....#', '....#', '#...#', '.###.'],
    '6': ['.###.', '#...#', '#....', '#....', '####.', '#...#', '#...#', '#...#', '#...#', '.###.'],
    '7': ['#####', '....#', '....#', '...#.', '...#.', '...#.', '..#..', '..#..', '..#..', '..#..'],
    '8': ['.###.', '#...#', '#...#', '#...#', '.###.', '#...#', '#...#', '#...#', '#...#', '.###.'],
    '9': ['.###.', '#...#', '#...#', '#...#', '#...#', '.####', '....#', '....#', '#...#', '.###.'],
}

def parse_left_summary_total_from_image(im) -> int:
    """피카 [월 매출] 등 좌측 '결제수단별 매출 -> 합계' 금액을 5x10 도트 매칭으로 파싱"""
    try:
        crop = im.crop((80, 343, 155, 360)).convert('L')
        w, h = crop.size
        cols = [any(crop.getpixel((x, y)) < 128 for y in range(h)) for x in range(w)]
        segments = []
        in_seg = False
        start_x = 0
        for x in range(w):
            if cols[x] and not in_seg:
                in_seg = True
                start_x = x
            elif not cols[x] and in_seg:
                in_seg = False
                segments.append((start_x, x - 1))
        if in_seg:
            segments.append((start_x, w - 1))

        parsed = []
        for sx, ex in segments:
            seg_w = ex - sx + 1
            lines = []
            for y in range(h):
                row = ''.join('#' if crop.getpixel((x, y)) < 128 else '.' for x in range(sx, ex + 1))
                if '#' in row:
                    lines.append(row)
            if len(lines) <= 3:
                continue
            best_ch = '?'
            best_diff = 999
            for ch, tmpl in REGULAR_DIGIT_TEMPLATES.items():
                th, tw = len(tmpl), len(tmpl[0])
                diff = sum(
                    1 for r in range(max(len(lines), th)) for c in range(max(seg_w, tw))
                    if (lines[r][c] if r < len(lines) and c < seg_w else '.') != (tmpl[r][c] if r < th and c < tw else '.')
                )
                if diff < best_diff:
                    best_diff = diff
                    best_ch = ch
            if best_diff <= 12:
                parsed.append(best_ch)
        res = ''.join(parsed)
        return int(res) if res.isdigit() else 0
    except Exception as e:
        logger.error(f"월매출 좌측 합계 파싱 오류: {e}")
        return 0

def _pick_month_tab_calendar_day(picker_left: int, picker_top: int, target_date: datetime):
    """[월 매출] 날짜 선택기 팝업에서 '오늘' 배너로 당월 이동 후 지정 일자 클릭"""
    # 날짜 선택기 클릭 -> 달력 팝업 열기
    click_coords(picker_left + 45, picker_top + 14)
    time.sleep(0.25)
    # 상단 '오늘' 배너 클릭 -> 현재 연/월(당월)로 즉시 이동
    click_coords(picker_left + 123, picker_top + 43)
    time.sleep(0.2)
    # 7열(일~토) x 6행 달력 그리드에서 목표 일자(1일 또는 어제) 좌표 계산
    first_col = (target_date.replace(day=1).weekday() + 1) % 7
    idx = first_col + (target_date.day - 1)
    row, col = idx // 7, idx % 7
    click_coords(picker_left + 36 + col * 29, picker_top + 109 + row * 21)
    time.sleep(0.2)

def _set_pica_month_date_range(now: datetime):
    """[월 매출] 탭 조회 기간을 '이번달 1일 ~ 어제'로 자동 설정 후 [검색] 클릭"""
    if now.day <= 1:
        return
    start_date = now.replace(day=1)
    end_date = now - timedelta(days=1)
    # 월 전환 시 시작일 > 종료일 역전 방지를 위해 종료일(392, 140) 먼저 선택 후 시작일(248, 140) 선택
    _pick_month_tab_calendar_day(392, 140, end_date)
    _pick_month_tab_calendar_day(248, 140, start_date)
    click_coords(941, 154)
    time.sleep(0.7)

def get_month_prev_sales(force_refresh: bool = False) -> int:
    """
    피카 [보고서] -> [월 매출] 탭에서 '이번달 1일 ~ 어제' 누적 매출을 추출 및 일일 캐시.
    (매월 1일인 경우 전일까지 누적은 0원)
    """
    global _cached_month_prev_sales, _cached_month_prev_date
    now = datetime.now()
    today_str = _reset_stale_sales_caches(now.strftime("%Y-%m-%d"))

    if now.day == 1:
        _cached_month_prev_sales = 0
        _cached_month_prev_date = today_str
        return 0

    if not force_refresh and _cached_month_prev_date == today_str and _cached_month_prev_sales > 0:
        return _cached_month_prev_sales

    with _action_lock:
        ensure_desktop()
        pica = get_pica_hwnd()
        if not pica:
            return _cached_month_prev_sales

        if user32.IsIconic(pica) and not force_refresh:
            return _cached_month_prev_sales

        orig_pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(orig_pt))
        try:
            force_activate_window(pica)
            time.sleep(0.3)
            click_coords(*TAB_COORDS["REPORT"])
            time.sleep(0.5)
            click_coords(*TAB_COORDS["SUB_MONTH"])
            time.sleep(0.7)
            _set_pica_month_date_range(now)
            im = ImageGrab.grab()
            val = parse_left_summary_total_from_image(im)
            if val == 0:
                time.sleep(0.4)
                im = ImageGrab.grab()
                val = parse_left_summary_total_from_image(im)

            click_coords(*TAB_COORDS["SUB_TODAY"])
            time.sleep(0.2)
            click_coords(*TAB_COORDS["STORE"])
            if val > 0:
                _cached_month_prev_sales = val
                _cached_month_prev_date = today_str
                logger.info(f"피카 [월 매출] (1일~어제) 누적 매출 추출 성공: {val:,}원")
            return _cached_month_prev_sales
        except Exception as e:
            logger.error(f"월매출 추출 오류: {e}")
            return _cached_month_prev_sales
        finally:
            user32.SetCursorPos(orig_pt.x, orig_pt.y)

def get_monthly_total_sales(today_sales: Optional[int] = None, force_refresh_prev: bool = False) -> int:
    """이번달 실시간 총매출 = (이번달 1일~어제 누적) + (오늘 총매출)"""
    _reset_stale_sales_caches()
    if today_sales is None:
        today_sales = _last_known_today_sales
    prev = get_month_prev_sales(force_refresh=force_refresh_prev)
    return prev + (today_sales or 0)

def get_monthly_daily_avg_sales(month_sales: Optional[int] = None, today_sales: Optional[int] = None) -> Tuple[int, int]:
    """이번달 일평균 매출 계산 -> (일평균 금액, 경과 일수) 반환"""
    if month_sales is None:
        month_sales = get_monthly_total_sales(today_sales)
    days = max(1, datetime.now().day)
    avg = round((month_sales or 0) / days)
    return avg, days

def get_today_total_sales() -> int:
    """
    피카 매니저 [보고서] 탭에서 오늘 실제 '종합합계 총매출' 실시간 추출
    - [보고서] 탭으로 순간 전환 후 캡처 및 파싱, 즉시 [매장관리] 좌석 화면으로 복귀
    - 탭 전환 렌더링 지연 대비 최대 2회 재시도 및 마지막 유효 매출 보존
    """
    global _last_known_today_sales, _last_known_today_date
    today_str = _reset_stale_sales_caches()
    with _action_lock:
        ensure_desktop()
        pica = get_pica_hwnd()
        if not pica:
            return _last_known_today_sales

        # ⚡ 피카 창이 최소화된 경우: 점주 PC 조작 보호를 위해 탭 전환/마우스 매크로를 일체 생략하고 직전 매출 반환
        if user32.IsIconic(pica):
            logger.debug("피카 최소화 중: 점주 PC 작업 보호를 위해 [보고서] 탭 전환 생략하고 직전 매출 반환")
            return _last_known_today_sales

        orig_pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(orig_pt))
        try:
            user32.keybd_event(0x12, 0, 0, 0); user32.keybd_event(0x12, 0, 2, 0)
            user32.ShowWindow(pica, 9)
            user32.ShowWindow(pica, 3)
            user32.SetForegroundWindow(pica)
            user32.BringWindowToTop(pica)
            time.sleep(0.2)

            click_coords(*TAB_COORDS['REPORT'])
            time.sleep(0.4)
            im = ImageGrab.grab()
            val = parse_report_amount_from_image(im)

            # 렌더링이 늦어 0원이 나온 경우 0.3초 추가 대기 후 1회 재시도
            if val == 0:
                time.sleep(0.3)
                im = ImageGrab.grab()
                val = parse_report_amount_from_image(im)

            click_coords(*TAB_COORDS['STORE'])
            if val > 0:
                _last_known_today_sales = val
                _last_known_today_date = today_str
                logger.info(f"피카 [보고서] 실시간 오늘 총매출 추출 성공: {val:,}원")
                return val
            elif _last_known_today_sales > 0:
                logger.warning(f"피카 [보고서] 0원 판정 -> 최근 확인된 정상 매출({_last_known_today_sales:,}원) 반환")
                return _last_known_today_sales
            else:
                return 0
        except Exception as e:
            logger.error(f"오늘 총매출 추출 오류: {e}")
            return _last_known_today_sales
        finally:
            user32.SetCursorPos(orig_pt.x, orig_pt.y)

def click_coords(x: int, y: int):
    """지정 좌표 마우스 클릭"""
    user32.SetCursorPos(x, y)
    time.sleep(0.04)
    user32.mouse_event(2, 0, 0, 0, 0) # LEFTDOWN
    time.sleep(0.04)
    user32.mouse_event(4, 0, 0, 0, 0) # LEFTUP
    time.sleep(0.08)

def force_activate_window(hwnd: int):
    """
    윈도우 OS의 보안 포커스 제한을 안전하게 우회하여 지정 창을 최상위 전면으로 활성화
    (위험한 AttachThreadInput 완전 배제 -> 표준 AllowSetForegroundWindow + VK_MENU 트릭 사용)
    """
    try:
        ensure_desktop()
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.ShowWindow(hwnd, 3)      # SW_MAXIMIZE

        # 모든 프로세스에 포커스 전환 권한 부여 (ASFW_ANY = -1)
        user32.AllowSetForegroundWindow(-1)

        # 윈도우 OS의 포커스 락을 해제하는 안전한 가상 키 입력
        user32.keybd_event(0x12, 0, 0, 0)  # ALT DOWN
        user32.keybd_event(0x12, 0, 2, 0)  # ALT UP

        user32.SetForegroundWindow(hwnd)
        user32.BringWindowToTop(hwnd)
    except Exception as e:
        logger.error(f"창 안전 활성화 실패: {e}")

def capture_and_send_daily_closing() -> bool:
    """
    [자정 23:59 일일 마감 / 텔레그램 '보고서' 명령] 피카 [보고서] 탭 자동 캡처 및 텔레그램 전송
    - 다른 창(안티그래비티 등)이 덮고 있어도 AttachThreadInput으로 피카를 최상위 전면으로 강제 표출
    - [보고서] 탭 픽셀 밝기 실측으로 실제 매출표 화면 전환 성공 여부를 교차 검증 (최대 3회 재시도)
    - 캡처 즉시 [매장관리] 좌석 화면으로 원복
    """
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.warning("텔레그램 설정(BOT_TOKEN, CHAT_ID)이 없어 마감 보고서를 발송할 수 없습니다.")
        return False

    with _action_lock:
        ensure_desktop()
        pica = get_pica_hwnd()
        if not pica:
            logger.error("피카 윈도우를 찾을 수 없어 마감 보고서를 생성할 수 없습니다.")
            return False

        orig_pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(orig_pt))

        try:
            # 1. 피카 창 강제 최상위 전면화 (가림 창 완벽 극복)
            force_activate_window(pica)
            time.sleep(0.4)

            # 2. [보고서] 탭 전환 및 실제 표출 시각적 교차 검증 (최대 3회 재시도)
            # 1920x1080 기준 [보고서] 탭 중심: x=745, y=65 (활성화 시 밝기 > 100)
            report_opened = False
            for attempt in range(1, 4):
                click_coords(*TAB_COORDS["REPORT"])
                time.sleep(0.6)

                check_im = ImageGrab.grab(bbox=(740, 60, 750, 70))
                brightness = check_im.getpixel((5, 5))[0]
                if brightness > 100:  # 밝은 회색 탭 배경으로 전환 성공
                    report_opened = True
                    logger.info(f"피카 [보고서] 탭 활성화 확인 (시도: {attempt}회, 밝기: {brightness})")
                    break
                else:
                    logger.warning(f"피카 [보고서] 탭 미전환 감지 (밝기: {brightness}), 재시도 중... ({attempt}/3)")
                    force_activate_window(pica)
                    time.sleep(0.3)

            # 3. 고화질 캡처 (매출현황 + 오늘매출 종합합계 테이블)
            full_img = ImageGrab.grab()
            summary_crop = full_img.crop((0, 35, 1050, 520))
            os.makedirs("scratch", exist_ok=True)
            save_path = "scratch/daily_closing_report.png"
            summary_crop.save(save_path)

            # 4. 캡처 이미지에서 오늘 총매출 즉시 파싱 (중복 탭 조작 없이 즉시 추출)
            global _last_known_today_sales, _last_known_today_date
            global _cached_month_prev_sales, _cached_month_prev_date
            today_date_str = _reset_stale_sales_caches(datetime.now().strftime("%Y-%m-%d"))

            today_sales = parse_report_amount_from_image(full_img)
            if today_sales > 0:
                _last_known_today_sales = today_sales
                _last_known_today_date = today_date_str
            elif _last_known_today_sales > 0:
                today_sales = _last_known_today_sales

            # 4-1. 이번달 매출 (1일~어제 누적) 확인 및 오늘 매출 합산
            if datetime.now().day == 1:
                _cached_month_prev_sales = 0
                _cached_month_prev_date = today_date_str
            elif _cached_month_prev_date != today_date_str or _cached_month_prev_sales == 0:
                click_coords(*TAB_COORDS["SUB_MONTH"])
                time.sleep(0.7)
                _set_pica_month_date_range(datetime.now())
                m_img = ImageGrab.grab()
                m_val = parse_left_summary_total_from_image(m_img)
                if m_val > 0:
                    _cached_month_prev_sales = m_val
                    _cached_month_prev_date = today_date_str
                click_coords(*TAB_COORDS["SUB_TODAY"])
                time.sleep(0.2)

            month_sales = _cached_month_prev_sales + today_sales
            avg_sales, elapsed_days = get_monthly_daily_avg_sales(month_sales)

            # 5. 원래 화면인 [매장관리] 탭으로 즉시 복귀
            click_coords(*TAB_COORDS["STORE"])
            time.sleep(0.3)

            # 6. 텔레그램 발송
            now_str = datetime.now().strftime("%Y년 %m월 %d일 %H:%M")
            caption = (
                f"📊 [제우스 PC방 일일 최종 마감 보고서]\n"
                f"⏰ 마감 일시: {now_str}\n"
                f"🏢 대상: 피카 매니저 카운터\n"
                f"────────────────\n"
                f"💵 오늘 총매출: {today_sales:,}원\n"
                f"📅 이번달 매출: {month_sales:,}원\n"
                f"📈 이번달 일평균: {avg_sales:,}원 ({elapsed_days}일 기준)\n"
                f"────────────────\n"
                f"※ 오늘 하루 상세 종합 매출은 첨부된 화면 캡처를 확인해 주세요."
            )

            url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
            with open(save_path, "rb") as f:
                resp = requests.post(
                    url,
                    data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption},
                    files={"photo": f},
                    timeout=10
                )
                if resp.status_code == 200:
                    logger.info("✅ 일일 마감 보고서 텔레그램 발송 성공!")
                    return True
                else:
                    logger.error(f"❌ 마감 보고서 텔레그램 발송 실패: {resp.text}")
                    return False
        except Exception as e:
            logger.error(f"마감 보고서 실행 중 예외 발생: {e}")
            return False
        finally:
            user32.SetCursorPos(orig_pt.x, orig_pt.y)

_tg_session: Optional[requests.Session] = None

def get_tg_session() -> requests.Session:
    global _tg_session
    if _tg_session is None:
        _tg_session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=2, pool_maxsize=5, max_retries=1)
        _tg_session.mount("https://", adapter)
    return _tg_session

def send_telegram_text(msg: str):
    """동기식 텔레그램 단문 텍스트 발송 (타임아웃 3초 및 세션 풀 사용으로 소켓 CLOSE_WAIT 누수 방어)"""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        logger.warning("텔레그램 설정 누락으로 발송 생략")
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        s = get_tg_session()
        resp = s.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": msg}, timeout=3.5)
        if resp.status_code == 200:
            logger.info(f"✅ 텔레그램 발송 성공: {msg.splitlines()[0]}")
        else:
            logger.error(f"❌ 텔레그램 발송 실패 ({resp.status_code}): {resp.text}")
    except Exception as e:
        logger.error(f"텔레그램 발송 오류: {e}")

class PicaSalesNotifier:
    """피카 실시간 손님 입퇴실 & 결제 금액 & 자정 마감 통합 감시 데몬"""
    def __init__(self):
        self.prev_seat_states: Dict[int, str] = {}
        self.last_total_vault: int = 0
        self.last_closing_date: str = ""
        self.is_running: bool = False

        # [금고 증가 기반 결제 감지] 화면 가림과 무관하게 Win32 텍스트로 결제 감지
        self.last_vault_detail: Optional[Tuple[int, int]] = None  # (카운터 금고, 선불기 금고)
        self.vault_pending_since: Optional[float] = None  # 금고 증가 최초 감지 시각
        self.vault_pending_target: int = 0                # 유예 중인 금고 합계 금액
        self.vault_low_value: int = 0                     # 금고 감소 연속 확인용 값
        self.vault_low_count: int = 0                     # 금고 감소 연속 확인 횟수

        # [23:59 일일 마감] 재시도 횟수 관리
        self.closing_attempt_date: str = ""
        self.closing_attempts: int = 0

    # 결제 확인 유예 시간(초): 선불기 결제 후 좌석 로그인까지 걸리는 시간 고려
    VAULT_GRACE_SEC = 35
    # 최소 유효 결제 금액(원): 미세 노이즈 무시
    VAULT_MIN_DELTA = 500
    # 금고 감소를 인출/인수인계로 인정하기 위한 연속 확인 횟수
    VAULT_LOW_CONFIRM = 3
    # 23:59 마감 사진 보고 최대 시도 횟수
    CLOSING_MAX_ATTEMPTS = 3

    def _reset_vault_pending(self):
        self.vault_pending_since = None
        self.vault_pending_target = 0

    def _set_vault_baseline(self, total: int, counter: int = 0, kiosk: int = 0):
        """금고 기준 금액 갱신 (결제 유예 상태 및 감소 카운트 초기화)"""
        self.last_total_vault = total
        if counter > 0 and kiosk > 0:
            self.last_vault_detail = (counter, kiosk)
        self._reset_vault_pending()
        self.vault_low_count = 0
        self.vault_low_value = 0

    async def _check_vault_payment(self):
        """
        금고 합계 증가 기반 결제 감지 (좌석 화면이 다른 창에 가려져도 동작)
        - 35초 유예: 그 사이 손님 로그인이 감지되면 로그인 알림에 결제 금액이 통합되어 나가므로 중복 발송 없음
        - 부분 판독 방지: 카운터/선불기 금고가 모두 정상으로 읽힌 경우만 인정
        - 금고 감소는 3회 연속 확인 시에만 재기준 (순간 오독으로 인한 대형 허위 알림 차단)
        """
        try:
            vaults = await asyncio.to_thread(get_pica_vault_amounts)
        except Exception as e:
            logger.error(f"금고 금액 판독 예외: {e}")
            return

        counter = vaults.get("counter", 0)
        kiosk = vaults.get("kiosk", 0)
        total = vaults.get("total", 0)

        # 1. 부분 판독/피카 미검출 방지
        if counter <= 0 or kiosk <= 0 or total <= 0:
            return
        if total != counter + kiosk:
            return

        # 2. 기준 금액이 없으면 설정만 하고 종료
        if self.last_total_vault <= 0:
            self._set_vault_baseline(total, counter, kiosk)
            return

        # 3. 변화 없음 -> 유예/감소 상태 해제
        if total == self.last_total_vault:
            self._reset_vault_pending()
            self.vault_low_count = 0
            self.last_vault_detail = (counter, kiosk)
            return

        # 4. 금고 감소 -> 3회 연속 같은 값일 때만 인출/인수인계로 인정
        if total < self.last_total_vault:
            self._reset_vault_pending()
            if self.vault_low_value == total:
                self.vault_low_count += 1
            else:
                self.vault_low_value = total
                self.vault_low_count = 1
            if self.vault_low_count >= self.VAULT_LOW_CONFIRM:
                logger.info(f"금고 감소 확인 (인출/인수인계): {self.last_total_vault:,}원 -> {total:,}원, 기준 재설정")
                self._set_vault_baseline(total, counter, kiosk)
            return

        # 5. 금고 증가
        self.vault_low_count = 0
        delta = total - self.last_total_vault
        if delta < self.VAULT_MIN_DELTA:
            return

        now_ts = time.time()
        if self.vault_pending_since is None or total != self.vault_pending_target:
            # 최초 감지 또는 유예 중 추가 결제 -> 유예 시간 재시작
            self.vault_pending_since = now_ts
            self.vault_pending_target = total
            logger.info(f"💳 금고 증가 감지 (+{delta:,}원), {self.VAULT_GRACE_SEC}초 동안 좌석 로그인 연동 대기")
            return

        if now_ts - self.vault_pending_since < self.VAULT_GRACE_SEC:
            return

        # 6. 유예 시간 경과 -> 좌석 로그인과 연동되지 않은 결제로 독립 발송
        source_line = ""
        if self.last_vault_detail:
            prev_c, prev_k = self.last_vault_detail
            dc = counter - prev_c
            dk = kiosk - prev_k
            if dc + dk == delta and dc >= 0 and dk >= 0:
                parts = []
                if dk > 0:
                    parts.append(f"선불기 {dk:,}원")
                if dc > 0:
                    parts.append(f"카운터 {dc:,}원")
                if parts:
                    source_line = f"🏧 결제처: {' / '.join(parts)}\n"

        now_time = datetime.now().strftime("%H:%M:%S")
        
        # 금고 독립 결제 시 현재 가동률 계산
        using_count = 0
        total_pc_count = 8
        try:
            cur_states = get_counter_seat_states()
            if cur_states:
                total_pc_count = len(cur_states)
                using_count = sum(1 for s in cur_states.values() if s == "USING")
        except Exception:
            pass
        occupancy_rate = round((using_count / total_pc_count) * 100, 1) if total_pc_count > 0 else 0.0

        # 오늘 총매출 & 이번달 매출 산출 (금고 합계 대신 실제 매출 표기)
        global _last_known_today_sales, _last_known_today_date
        today_str = _reset_stale_sales_caches()
        today_sales = await asyncio.to_thread(get_today_total_sales)
        try:
            from server.pica_counter_controller import is_pica_window_iconic
            if is_pica_window_iconic() and delta > 0:
                _last_known_today_sales += delta
                _last_known_today_date = today_str
                today_sales = _last_known_today_sales
        except Exception:
            pass
        month_sales = await asyncio.to_thread(get_monthly_total_sales, today_sales)

        msg = (
            f"💳 [결제 감지]\n"
            f"────────────────\n"
            f"💵 결제 금액: {delta:,}원\n"
            f"{source_line}"
            f"⏰ 결제 시간: {now_time}\n"
            f"💵 오늘 총매출: {today_sales:,}원\n"
            f"📅 이번달 매출: {month_sales:,}원\n"
            f"📊 현재 매장 가동률: {using_count}/{total_pc_count}대 ({occupancy_rate}%)\n"
            f"────────────────"
        )
        logger.info(f"💳 좌석 연동 없는 결제 감지 -> 텔레그램 발송: {delta:,}원")
        self._set_vault_baseline(total, counter, kiosk)
        await asyncio.to_thread(send_telegram_text, msg)

    async def _run_daily_closing(self, today_str: str):
        """23:59 일일 마감: 사진 보고 최대 3회 시도, 모두 실패 시 총매출 텍스트 보고로 반드시 1회 발송"""
        if self.closing_attempt_date != today_str:
            self.closing_attempt_date = today_str
            self.closing_attempts = 0

        self.closing_attempts += 1
        logger.info(f"⏰ 23:59 일일 마감 보고 발송 시도 ({self.closing_attempts}/{self.CLOSING_MAX_ATTEMPTS})")
        success = False
        try:
            success = await asyncio.to_thread(capture_and_send_daily_closing)
        except Exception as e:
            logger.error(f"마감 보고서 발송 예외: {e}")

        if success:
            self.last_closing_date = today_str
            return

        if self.closing_attempts >= self.CLOSING_MAX_ATTEMPTS:
            _reset_stale_sales_caches(today_str)
            now_str = datetime.now().strftime("%Y년 %m월 %d일 %H:%M")
            month_sales = get_monthly_total_sales(_last_known_today_sales)
            avg_sales, elapsed_days = get_monthly_daily_avg_sales(month_sales)
            msg = (
                f"📊 [제우스 PC방 일일 최종 마감 보고서 (텍스트 대체)]\n"
                f"⏰ 마감 일시: {now_str}\n"
                f"────────────────\n"
                f"💵 오늘 총매출: {_last_known_today_sales:,}원\n"
                f"📅 이번달 매출: {month_sales:,}원\n"
                f"📈 이번달 일평균: {avg_sales:,}원 ({elapsed_days}일 기준)\n"
                f"────────────────\n"
                f"※ 보고서 화면 캡처 전송에 실패하여 마지막으로 확인된 총매출을 텍스트로 보냅니다."
            )
            await asyncio.to_thread(send_telegram_text, msg)
            self.last_closing_date = today_str
            logger.warning("23:59 사진 마감 보고 3회 실패 -> 총매출 텍스트 보고로 대체 발송 완료")

    def init_baseline(self):
        """초기 상태 및 기준 금고 잔액 동기화"""
        try:
            self.prev_seat_states = get_counter_seat_states()
            vaults = get_pica_vault_amounts()
            self.last_total_vault = vaults.get("total", 0)
            if vaults.get("counter", 0) > 0 and vaults.get("kiosk", 0) > 0:
                self.last_vault_detail = (vaults["counter"], vaults["kiosk"])
            today_sales = get_today_total_sales()
            month_sales = get_monthly_total_sales(today_sales)
            logger.info(f"피카 감시 데몬 초기화 완료: 좌석상태={self.prev_seat_states}, 오늘총매출={today_sales:,}원, 이번달매출={month_sales:,}원")
        except Exception as e:
            logger.error(f"초기화 예외: {e}")

    async def run_loop(self):
        """비동기 실시간 감시 메인 루프 (약 2.5초 주기)"""
        self.is_running = True
        self.init_baseline()
        logger.info("🚀 피카 실시간 손님 입퇴실 & 결제 금액 감시 루프 시작")

        while self.is_running:
            try:
                now = datetime.now()
                today_str = now.strftime("%Y-%m-%d")

                # 1. [자정 23:59 일일 마감 체크] (23시 59분에 실행, 사진 실패 시 텍스트 폴백 보장)
                if now.hour == 23 and now.minute == 59 and self.last_closing_date != today_str:
                    await self._run_daily_closing(today_str)
                    await asyncio.sleep(5)
                    continue

                # 2. [실시간 좌석 상태 변화 확인]
                current_states = await asyncio.to_thread(get_counter_seat_states)
                if current_states and self.prev_seat_states:
                    for seat, cur_st in current_states.items():
                        prev_st = self.prev_seat_states.get(seat, "LOCKED")

                        # A. [손님 로그인 감지]: LOCKED/OFFLINE -> USING
                        if prev_st in ("LOCKED", "OFFLINE") and cur_st == "USING":
                            logger.info(f"🔔 [좌석 {seat}번] 손님 로그인 감지! ({prev_st} -> USING)")
                            # 선불기/카운터 결제 데이터 피카 창 반영 대기 (1.5초)
                            await asyncio.sleep(1.5)
                            new_vaults = await asyncio.to_thread(get_pica_vault_amounts)
                            curr_total = new_vaults.get("total", 0)

                            delta = 0
                            if self.last_total_vault > 0 and curr_total > self.last_total_vault:
                                delta = curr_total - self.last_total_vault
                            elif self.last_total_vault > 0 and curr_total <= self.last_total_vault:
                                # 결제가 1초 정도 더 늦게 들어오는 경우 대비 (추가 1.5초 후 재확인)
                                await asyncio.sleep(1.5)
                                retry_vaults = await asyncio.to_thread(get_pica_vault_amounts)
                                retry_total = retry_vaults.get("total", 0)
                                if retry_total > self.last_total_vault:
                                    curr_total = retry_total
                                    delta = curr_total - self.last_total_vault

                            today_sales = await asyncio.to_thread(get_today_total_sales)
                            month_sales = await asyncio.to_thread(get_monthly_total_sales, today_sales)
                            now_time = datetime.now().strftime("%H:%M:%S")

                            # 현재 이용 중인 좌석 수 및 가동률 산출
                            using_count = sum(1 for st in current_states.values() if st == "USING")
                            total_pc_count = len(current_states) if current_states else 8
                            occupancy_rate = round((using_count / total_pc_count) * 100, 1) if total_pc_count > 0 else 0.0

                            if delta > 0:
                                msg = (
                                    f"🟢 [PC {seat}번] 손님 로그인\n"
                                    f"────────────────\n"
                                    f"💳 결제 금액: {delta:,}원\n"
                                    f"⏰ 로그인 시간: {now_time}\n"
                                    f"💵 오늘 총매출: {today_sales:,}원\n"
                                    f"📅 이번달 매출: {month_sales:,}원\n"
                                    f"📊 매장 가동률: {using_count}/{total_pc_count}대 ({occupancy_rate}%)\n"
                                    f"────────────────"
                                )
                                self._set_vault_baseline(curr_total, new_vaults.get("counter", 0), new_vaults.get("kiosk", 0))
                            else:
                                msg = (
                                    f"🟢 [PC {seat}번] 손님 로그인\n"
                                    f"────────────────\n"
                                    f"⏰ 로그인 시간: {now_time} (기존 잔여시간 이용)\n"
                                    f"💵 오늘 총매출: {today_sales:,}원\n"
                                    f"📅 이번달 매출: {month_sales:,}원\n"
                                    f"📊 매장 가동률: {using_count}/{total_pc_count}대 ({occupancy_rate}%)\n"
                                    f"────────────────"
                                )
                                if curr_total > 0:
                                    self._set_vault_baseline(curr_total, new_vaults.get("counter", 0), new_vaults.get("kiosk", 0))

                            await asyncio.to_thread(send_telegram_text, msg)

                        # B. [손님 로그아웃 감지]: USING -> LOCKED/OFFLINE
                        elif prev_st == "USING" and cur_st in ("LOCKED", "OFFLINE"):
                            logger.info(f"🔔 [좌석 {seat}번] 손님 로그아웃 감지! (USING -> {cur_st})")
                            now_time = datetime.now().strftime("%H:%M:%S")
                            
                            # 로그아웃 후 남은 이용 좌석 수 및 가동률 산출
                            using_count = sum(1 for s_k, st in current_states.items() if (st == "USING" and s_k != seat))
                            total_pc_count = len(current_states) if current_states else 8
                            occupancy_rate = round((using_count / total_pc_count) * 100, 1) if total_pc_count > 0 else 0.0

                            msg = (
                                f"🔴 [PC {seat}번] 손님 이용 종료 (로그아웃)\n"
                                f"────────────────\n"
                                f"⏰ 이용 종료 시간: {now_time}\n"
                                f"📊 남은 이용 좌석: {using_count}/{total_pc_count}대 ({occupancy_rate}%)\n"
                                f"────────────────"
                            )
                            await asyncio.to_thread(send_telegram_text, msg)

                    self.prev_seat_states = current_states

                # 3. [금고 합계 증가 기반 결제 감지 (화면 가림 무관)]
                # 좌석이 다른 창에 가려져 상태를 못 읽거나, 먹거리/카운터 결제 등 좌석 전이가 없는 결제도 35초 유예 후 감지
                await self._check_vault_payment()

            except Exception as e:
                logger.error(f"감시 루프 오류: {e}")

            await asyncio.sleep(2.5)

pica_sales_notifier = PicaSalesNotifier()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    # 금고 잔액 추출 테스트
    vaults = get_pica_vault_amounts()
    print("현재 금고 잔액:", vaults)
    # 23:59 마감 보고서 발송 테스트
    # capture_and_send_daily_closing()
