# -*- coding: utf-8 -*-
r"""
제우스 HDD PROTECTOR - 실시간 화면 스트리밍 및 원격 제어 입력 모듈
G:\내 드라이브\PROJECT\HDDGOD\client\screen_streamer.py
"""
import io
import time
import base64
import hashlib
import logging
import ctypes
from ctypes import wintypes
import threading
from PIL import Image

try:
    import mss
    HAS_MSS = True
except ImportError:
    HAS_MSS = False

try:
    import pyautogui
    pyautogui.FAILSAFE = False
    HAS_PYAUTOGUI = True
except ImportError:
    HAS_PYAUTOGUI = False

logger = logging.getLogger("ScreenStreamer")
_thread_local = threading.local()
_capture_lock = threading.Lock()

QUALITY_PRESETS = {
    "low": (960, 42),
    "medium": (1280, 58),
    "high": (1600, 75),
}

# Win32 SendInput 구조체 및 가상 키 매핑 (한글/특수키 100% 무인 입력)
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
ULONG_PTR = ctypes.c_size_t

class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]

class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("padding", ctypes.c_byte * 28)]

class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]

class CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hCursor", wintypes.HANDLE),
        ("ptScreenPos", wintypes.POINT),
    ]

class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]

_TEXT_CONTROL_CLASSES = ("edit", "richedit", "textbox", "scintilla", "omnibox")

VK_MAP = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "ctrl": 0x11, "control": 0x11, "alt": 0x12,
    "esc": 0x1B, "escape": 0x1B, "space": 0x20,
    "pageup": 0x21, "pagedown": 0x22, "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "delete": 0x2E, "del": 0x2E,
    "win": 0x5B, "lwin": 0x5B, "winleft": 0x5B,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74,
    "f6": 0x75, "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79,
    "f11": 0x7A, "f12": 0x7B,
}

def _send_unicode_text(text: str) -> bool:
    """Win32 SendInput KEYEVENTF_UNICODE로 한글/영문/특수문자 직접 주입"""
    if not text:
        return True
    try:
        user32 = ctypes.windll.user32
        inputs = []
        for ch in text:
            # 줄바꿈은 Enter 키로 처리
            if ch == "\n":
                for flags in (0, KEYEVENTF_KEYUP):
                    inp = INPUT(type=INPUT_KEYBOARD)
                    inp.union.ki = KEYBDINPUT(wVk=0x0D, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
                    inputs.append(inp)
                continue
            code = ord(ch)
            # BMP 외 문자(이모지 등)는 UTF-16 서로게이트 페어로 분할
            units = [code] if code <= 0xFFFF else [
                0xD800 + ((code - 0x10000) >> 10),
                0xDC00 + ((code - 0x10000) & 0x3FF),
            ]
            for u in units:
                down = INPUT(type=INPUT_KEYBOARD)
                down.union.ki = KEYBDINPUT(wVk=0, wScan=u, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0)
                up = INPUT(type=INPUT_KEYBOARD)
                up.union.ki = KEYBDINPUT(wVk=0, wScan=u, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)
                inputs.extend([down, up])
        if not inputs:
            return True
        arr = (INPUT * len(inputs))(*inputs)
        sent = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
        return sent > 0
    except Exception as e:
        logger.warning(f"유니코드 입력 실패: {e}")
        return False

def _resolve_vk(key: str) -> int:
    k = str(key).strip().lower()
    if k in VK_MAP:
        return VK_MAP[k]
    if len(k) == 1 and ("a" <= k <= "z" or "0" <= k <= "9"):
        return ord(k.upper())
    return 0

def _send_vk_press(vk: int) -> None:
    user32 = ctypes.windll.user32
    user32.keybd_event(vk, 0, 0, 0)
    user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)

def _send_vk_hotkey(keys: list) -> bool:
    vks = [_resolve_vk(k) for k in keys]
    if not vks or any(v == 0 for v in vks):
        return False
    user32 = ctypes.windll.user32
    for vk in vks:
        user32.keybd_event(vk, 0, 0, 0)
    time.sleep(0.02)
    for vk in reversed(vks):
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
    return True

def ensure_default_desktop():
    """백그라운드/가상 데스크톱 환경에서도 실제 물리 화면(WinSta0\\default 데스크톱)에 스레드를 바인딩"""
    try:
        user32 = ctypes.windll.user32
        hwinsta = user32.OpenWindowStationW("WinSta0", False, 0x037F)
        if hwinsta:
            user32.SetProcessWindowStation(hwinsta)
        hDesk = user32.OpenDesktopW("default", 0, False, 0x01FF) # GENERIC_ALL
        if hDesk:
            user32.SetThreadDesktop(hDesk)
    except Exception:
        pass

def get_thread_sct():
    """스레드별 독립적인 mss 인스턴스 반환 (Windows GDI 스레드 제약 완벽 해결)"""
    if not HAS_MSS:
        return None
    ensure_default_desktop()
    if not hasattr(_thread_local, 'sct') or _thread_local.sct is None:
        try:
            _thread_local.sct = mss.mss()
        except Exception as e:
            logger.error(f"mss init failed: {e}")
            _thread_local.sct = None
    return _thread_local.sct

class ScreenStreamer:
    """초고속 화면 캡처 및 모바일 터치/마우스 원격 제어 처리기"""

    def __init__(self, target_width: int = 1600, quality: int = 75):
        self.target_width = target_width
        self.quality = quality
        self._quality_preset = "high"
        self._last_frame_hash = None
        self._last_sent_ts = 0.0
        
        # 윈도우 OS 디스플레이 배율(DPI 125%, 150% 등)에 의한 마우스 좌표 왜곡 100% 방지
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2) # Per-monitor DPI aware
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

        ensure_default_desktop()
        user32 = ctypes.windll.user32
        self.screen_w = user32.GetSystemMetrics(0)
        self.screen_h = user32.GetSystemMetrics(1)
        if self.screen_w <= 0: self.screen_w = 1920
        if self.screen_h <= 0: self.screen_h = 1080

    def set_quality(self, preset: str) -> None:
        """화질 프리셋(low/medium/high) 변경 및 다음 프레임 강제 전송"""
        p = str(preset or "medium").lower()
        if p in QUALITY_PRESETS:
            self.target_width, self.quality = QUALITY_PRESETS[p]
            self._quality_preset = p
            self.reset_frame_cache()
            logger.info(f"📡 원격 화질 변경: {p} ({self.target_width}px, Q={self.quality})")

    def reset_frame_cache(self) -> None:
        """정지 화면 스킵 캐시를 초기화하여 다음 캡처에서 즉시 전체 프레임 전송"""
        self._last_frame_hash = None
        self._last_sent_ts = 0.0

    def is_text_input_active(self) -> bool:
        """원격 PC 현재 포커스/커서가 텍스트 입력 필드(I-Beam, 캐럿, Edit 컨트롤)인지 클릭 좌표 영역 대조로 정밀 판별"""
        ensure_default_desktop()
        try:
            user32 = ctypes.windll.user32
            user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
            user32.LoadCursorW.restype = wintypes.HANDLE
            h_ibeam = user32.LoadCursorW(None, ctypes.c_void_p(32513))  # IDC_IBEAM

            ci = CURSORINFO(cbSize=ctypes.sizeof(CURSORINFO))
            has_ci = bool(user32.GetCursorInfo(ctypes.byref(ci)))
            if has_ci and h_ibeam and ci.hCursor == h_ibeam:
                return True

            if has_ci:
                px, py = ci.ptScreenPos.x, ci.ptScreenPos.y
            else:
                pt_cur = wintypes.POINT()
                if not user32.GetCursorPos(ctypes.byref(pt_cur)):
                    return False
                px, py = pt_cur.x, pt_cur.y

            def _pt_in_rect(rc, pad_x: int = 8, pad_y: int = 8) -> bool:
                return (
                    (rc.left - pad_x) <= px <= (rc.right + pad_x)
                    and (rc.top - pad_y) <= py <= (rc.bottom + pad_y)
                )

            def _pt_in_hwnd(hwnd, pad: int = 8) -> bool:
                if not hwnd or not user32.IsWindowVisible(hwnd):
                    return False
                rc = wintypes.RECT()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                    return False
                if (rc.right - rc.left) <= 0 or (rc.bottom - rc.top) <= 0:
                    return False
                return _pt_in_rect(rc, pad, pad)

            fg = user32.GetForegroundWindow()
            if fg:
                tid = user32.GetWindowThreadProcessId(fg, None)
                if tid:
                    gti = GUITHREADINFO(cbSize=ctypes.sizeof(GUITHREADINFO))
                    if user32.GetGUIThreadInfo(tid, ctypes.byref(gti)):
                        if gti.hwndFocus:
                            cls_buf = ctypes.create_unicode_buffer(128)
                            user32.GetClassNameW(gti.hwndFocus, cls_buf, 128)
                            cls_lower = cls_buf.value.lower()
                            if any(tok in cls_lower for tok in _TEXT_CONTROL_CLASSES):
                                return _pt_in_hwnd(gti.hwndFocus, pad=8)

                        if gti.hwndCaret and (gti.flags & 1) and user32.IsWindowVisible(gti.hwndCaret):
                            rc = wintypes.RECT()
                            if user32.GetWindowRect(gti.hwndCaret, ctypes.byref(rc)):
                                w = rc.right - rc.left
                                h = rc.bottom - rc.top
                                if 0 < w <= 900 and 0 < h <= 200:
                                    return _pt_in_rect(rc, 8, 8)
                                if gti.rcCaret.right > gti.rcCaret.left or gti.rcCaret.bottom > gti.rcCaret.top:
                                    pt1 = wintypes.POINT(gti.rcCaret.left, gti.rcCaret.top)
                                    pt2 = wintypes.POINT(gti.rcCaret.right, gti.rcCaret.bottom)
                                    if user32.ClientToScreen(gti.hwndCaret, ctypes.byref(pt1)) and user32.ClientToScreen(gti.hwndCaret, ctypes.byref(pt2)):
                                        caret_rc = wintypes.RECT(
                                            min(pt1.x, pt2.x),
                                            min(pt1.y, pt2.y),
                                            max(pt1.x, pt2.x),
                                            max(pt1.y, pt2.y),
                                        )
                                        return _pt_in_rect(caret_rc, 180, 45)
            return False
        except Exception:
            return False

    def capture_frame_base64(self, force: bool = False) -> str:
        """화면을 캡처하여 최적화된 JPEG base64 문자열로 반환 (정지 화면 중복 전송 스킵)"""
        ensure_default_desktop()
        with _capture_lock:
            try:
                img = None
                sct = get_thread_sct()
                if sct:
                    try:
                        monitor = sct.monitors[1]
                        sct_img = sct.grab(monitor)
                        img = Image.frombytes("RGB", sct_img.size, sct_img.bgra, "raw", "BGRX")
                    except Exception as e1:
                        try:
                            _thread_local.sct = mss.mss()
                            sct = _thread_local.sct
                            monitor = sct.monitors[1]
                            sct_img = sct.grab(monitor)
                            img = Image.frombytes("RGB", sct_img.size, sct_img.bgra, "raw", "BGRX")
                        except Exception as e2:
                            logger.error(f"mss grab failed: e1={e1}, e2={e2}")
                            img = None

                if not img:
                    try:
                        from PIL import ImageGrab
                        img = ImageGrab.grab()
                    except Exception as e_grab:
                        logger.error(f"ImageGrab failed: {e_grab}")
                        pass

                if not img:
                    w = self.screen_w if self.screen_w > 0 else 1920
                    h = self.screen_h if self.screen_h > 0 else 1080
                    img = Image.new("RGB", (w, h), color=(15, 23, 42))

                # 캡처된 원본 모니터 크기로 해상도 동기화 (DPI 오차 0%)
                self.screen_w = img.width
                self.screen_h = img.height

                # 화면 위에 실제 마우스 커서 화살표 선명하게 합성
                try:
                    class POINT(ctypes.Structure):
                        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
                    pt = POINT()
                    if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                        cx, cy = pt.x, pt.y
                        if 0 <= cx < img.width and 0 <= cy < img.height:
                            from PIL import ImageDraw
                            draw = ImageDraw.Draw(img)
                            points = [
                                (cx, cy),
                                (cx, cy + 18),
                                (cx + 5, cy + 14),
                                (cx + 9, cy + 21),
                                (cx + 12, cy + 19),
                                (cx + 8, cy + 12),
                                (cx + 14, cy + 12)
                            ]
                            draw.polygon(points, fill="white", outline="black")
                except Exception:
                    pass

                # 가로 폭 리사이즈 (대역폭 절약 및 모바일 최적화)
                if img.width > self.target_width:
                    ratio = self.target_width / float(img.width)
                    new_height = int(float(img.height) * ratio)
                    img = img.resize((self.target_width, new_height), Image.Resampling.BILINEAR)

                # 정지 화면 감지 (64x36 그레이스케일 해시 비교 -> 변화 없으면 최대 1.5초간 전송 생략)
                now_ts = time.time()
                thumb = img.resize((64, 36), Image.Resampling.NEAREST).convert("L")
                frame_hash = hashlib.md5(thumb.tobytes()).digest()
                if not force and self._last_frame_hash == frame_hash and (now_ts - self._last_sent_ts) < 1.5:
                    return ""

                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=self.quality, optimize=True)
                self._last_frame_hash = frame_hash
                self._last_sent_ts = now_ts
                return base64.b64encode(buf.getvalue()).decode("utf-8")
            except Exception as e:
                logger.error(f"화면 캡처 실패: {e}")
                return ""

    def handle_remote_input(self, event_type: str, data: dict) -> None:
        """모바일 터치 및 마우스/키보드 입력 이벤트 실행"""
        ensure_default_desktop()
        try:
            # 좌표 비율 (0.0 ~ 1.0) -> 실제 모니터 해상도 픽셀 변환
            x_ratio = data.get("x", 0.0)
            y_ratio = data.get("y", 0.0)
            real_x = int(x_ratio * self.screen_w)
            real_y = int(y_ratio * self.screen_h)

            if event_type == "MOUSE_DOWN":
                btn = data.get("button", "left")
                ctypes.windll.user32.SetCursorPos(real_x, real_y)
                if btn == "right":
                    ctypes.windll.user32.mouse_event(8, 0, 0, 0, 0) # Right Down
                else:
                    ctypes.windll.user32.mouse_event(2, 0, 0, 0, 0) # Left Down

            elif event_type == "MOUSE_UP":
                btn = data.get("button", "left")
                ctypes.windll.user32.SetCursorPos(real_x, real_y)
                if btn == "right":
                    ctypes.windll.user32.mouse_event(16, 0, 0, 0, 0) # Right Up
                else:
                    ctypes.windll.user32.mouse_event(4, 0, 0, 0, 0) # Left Up

            elif event_type == "CLICK":
                btn = data.get("button", "left")
                ctypes.windll.user32.SetCursorPos(real_x, real_y)
                import time
                if btn == "right":
                    time.sleep(0.015)
                    ctypes.windll.user32.mouse_event(8, 0, 0, 0, 0) # Right Down
                    time.sleep(0.015)
                    ctypes.windll.user32.mouse_event(16, 0, 0, 0, 0) # Right Up
                elif btn == "double":
                    time.sleep(0.01)
                    ctypes.windll.user32.mouse_event(2, 0, 0, 0, 0)
                    time.sleep(0.02)
                    ctypes.windll.user32.mouse_event(4, 0, 0, 0, 0)
                    time.sleep(0.03)
                    ctypes.windll.user32.mouse_event(2, 0, 0, 0, 0)
                    time.sleep(0.02)
                    ctypes.windll.user32.mouse_event(4, 0, 0, 0, 0)
                else:
                    time.sleep(0.005)
                    ctypes.windll.user32.mouse_event(2, 0, 0, 0, 0) # Left Down
                    time.sleep(0.005)
                    ctypes.windll.user32.mouse_event(4, 0, 0, 0, 0) # Left Up

            elif event_type == "MOVE":
                ctypes.windll.user32.SetCursorPos(real_x, real_y)

            elif event_type == "WHEEL":
                if x_ratio > 0 or y_ratio > 0:
                    ctypes.windll.user32.SetCursorPos(real_x, real_y)
                delta = int(data.get("delta", 0))
                ctypes.windll.user32.mouse_event(0x0800, 0, 0, delta, 0) # MOUSEEVENTF_WHEEL

            elif event_type == "TEXT":
                text = data.get("text", "")
                if text:
                    if not _send_unicode_text(text) and HAS_PYAUTOGUI:
                        pyautogui.write(text)

            elif event_type == "KEY":
                key = data.get("key", "")
                if key:
                    vk = _resolve_vk(key)
                    if vk:
                        _send_vk_press(vk)
                    elif HAS_PYAUTOGUI:
                        pyautogui.press(key)

            elif event_type == "HOTKEY":
                keys = data.get("keys", [])
                if keys:
                    if not _send_vk_hotkey(keys) and HAS_PYAUTOGUI:
                        pyautogui.hotkey(*keys)

            elif event_type == "SET_QUALITY":
                self.set_quality(data.get("preset", "medium"))

            elif event_type == "REQUEST_KEYFRAME":
                self.reset_frame_cache()

        except Exception as e:
            logger.error(f"원격 입력 처리 오류: {e}")

if __name__ == "__main__":
    streamer = ScreenStreamer()
    b64 = streamer.capture_frame_base64()
    print("캡처 성공 길이:", len(b64))
