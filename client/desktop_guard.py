import os
import re
import time
import base64
import shutil
import ctypes
from ctypes import wintypes
import logging

logger = logging.getLogger(__name__)

class DesktopGuard:
    def __init__(self):
        self.base_dir = r"C:\ZeusAgent"
        self.wallpaper_backup = os.path.join(self.base_dir, "saved_wallpaper.jpg")
        
    def get_current_wallpaper(self) -> str:
        """현재 윈도우 배경화면 경로 가져오기"""
        ubuf = ctypes.create_unicode_buffer(512)
        # SPI_GETDESKWALLPAPER = 0x0073 (115)
        ctypes.windll.user32.SystemParametersInfoW(115, len(ubuf), ubuf, 0)
        return ubuf.value

    def set_wallpaper(self, path: str):
        """배경화면 강제 설정"""
        # SPI_SETDESKWALLPAPER = 20
        # SPIF_UPDATEINIFILE = 1, SPIF_SENDWININICHANGE = 2 => 3
        ctypes.windll.user32.SystemParametersInfoW(20, 0, path, 3)

    def restore_wallpaper(self):
        """백업된 배경화면이 있으면 부팅 시 즉시 적용"""
        if os.path.exists(self.wallpaper_backup):
            current = self.get_current_wallpaper()
            if current != self.wallpaper_backup:
                self.set_wallpaper(self.wallpaper_backup)
                logger.info("🛡️ [DesktopGuard] 바탕화면 배경화면 영구 복구 완료!")

    def monitor_wallpaper_loop(self):
        """배경화면 변경 감지 루프 (데몬 스레드용)"""
        last_wallpaper = self.get_current_wallpaper()
        while True:
            time.sleep(5)
            try:
                current = self.get_current_wallpaper()
                if current and current != last_wallpaper and current != self.wallpaper_backup:
                    # 배경화면이 바뀌었다면 즉시 백업
                    if os.path.exists(current):
                        shutil.copy2(current, self.wallpaper_backup)
                        last_wallpaper = current
                        logger.info(f"🛡️ [DesktopGuard] 새로운 배경화면 감지 및 영구 보존 백업 완료: {current}")
            except Exception:
                pass


class DesktopIconArranger:
    """Win32 SysListView32 제어로 바탕화면 아이콘 좌표 캡처 및 자동 정렬"""

    LVM_GETITEMCOUNT = 0x1004
    LVM_SETITEMPOSITION = 0x100F
    LVM_GETITEMPOSITION = 0x1010
    LVM_SETITEMPOSITION32 = 0x1031
    LVM_GETITEMSPACING = 0x1033
    LVM_GETITEMTEXTW = 0x1073
    LVS_AUTOARRANGE = 0x0100
    GWL_STYLE = -16

    class _LVITEMW(ctypes.Structure):
        _fields_ = [
            ("mask", wintypes.UINT),
            ("iItem", ctypes.c_int),
            ("iSubItem", ctypes.c_int),
            ("state", wintypes.UINT),
            ("stateMask", wintypes.UINT),
            ("pszText", ctypes.c_void_p),
            ("cchTextMax", ctypes.c_int),
            ("iImage", ctypes.c_int),
            ("lParam", ctypes.c_ssize_t),
        ]

    @staticmethod
    def _ensure_desktop():
        try:
            u = ctypes.windll.user32
            hw = u.OpenWindowStationW("WinSta0", False, 0x037F)
            if hw:
                u.SetProcessWindowStation(hw)
            hd = u.OpenDesktopW("default", 0, False, 0x01FF)
            if hd:
                u.SetThreadDesktop(hd)
        except Exception:
            pass

    @staticmethod
    def _find_desktop_listview() -> int:
        u = ctypes.windll.user32
        progman = u.FindWindowW("Progman", None)
        defview = u.FindWindowExW(progman, 0, "SHELLDLL_DefView", None) if progman else 0
        if not defview:
            found = [0]
            WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

            def cb(hwnd, lp):
                dv = u.FindWindowExW(hwnd, 0, "SHELLDLL_DefView", None)
                if dv:
                    found[0] = dv
                    return False
                return True

            u.EnumWindows(WNDENUMPROC(cb), 0)
            defview = found[0]
        return u.FindWindowExW(defview, 0, "SysListView32", None) if defview else 0

    @staticmethod
    def _norm_name(name: str) -> str:
        return "".join((name or "").lower().split())

    @staticmethod
    def _strip_num_norm(name: str) -> str:
        s = (name or "").strip()
        s = re.sub(r"^\d+\s*[.\-_)]\s*", "", s)
        s = re.sub(r"\s*-\s*바로\s*가기$", "", s)
        s = re.sub(r"\s*바로\s*가기$", "", s)
        s = re.sub(r"\(\d+\)", "", s)
        return "".join(s.lower().split())

    def _read_items(self, lv: int):
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        cnt = u.SendMessageW(lv, self.LVM_GETITEMCOUNT, 0, 0)
        sp = u.SendMessageW(lv, self.LVM_GETITEMSPACING, 0, 0)
        cell_w = (sp & 0xFFFF) or 76
        cell_h = ((sp >> 16) & 0xFFFF) or 101
        if cell_w < 50:
            cell_w = 76
        if cell_h < 60:
            cell_h = 101

        pid = wintypes.DWORD()
        u.GetWindowThreadProcessId(lv, ctypes.byref(pid))
        hproc = k.OpenProcess(0x0038, False, pid.value)
        if not hproc:
            return [], cell_w, cell_h

        k.VirtualAllocEx.restype = ctypes.c_void_p
        k.VirtualAllocEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD, wintypes.DWORD]
        k.VirtualFreeEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD]
        k.WriteProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
        k.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]

        mem_item = k.VirtualAllocEx(hproc, None, ctypes.sizeof(self._LVITEMW), 0x3000, 0x04)
        mem_txt = k.VirtualAllocEx(hproc, None, 512, 0x3000, 0x04)
        mem_pt = k.VirtualAllocEx(hproc, None, 8, 0x3000, 0x04)
        items = []
        try:
            for i in range(cnt):
                lvi = self._LVITEMW(mask=1, iItem=i, iSubItem=0, pszText=mem_txt, cchTextMax=250)
                k.WriteProcessMemory(hproc, mem_item, ctypes.byref(lvi), ctypes.sizeof(lvi), None)
                u.SendMessageW(lv, self.LVM_GETITEMTEXTW, i, mem_item)
                tbuf = ctypes.create_unicode_buffer(256)
                k.ReadProcessMemory(hproc, mem_txt, tbuf, 512, None)
                u.SendMessageW(lv, self.LVM_GETITEMPOSITION, i, mem_pt)
                pt = wintypes.POINT()
                k.ReadProcessMemory(hproc, mem_pt, ctypes.byref(pt), 8, None)
                items.append({"idx": i, "name": tbuf.value, "x": pt.x, "y": pt.y})
        finally:
            if mem_item:
                k.VirtualFreeEx(hproc, mem_item, 0, 0x8000)
            if mem_txt:
                k.VirtualFreeEx(hproc, mem_txt, 0, 0x8000)
            if mem_pt:
                k.VirtualFreeEx(hproc, mem_pt, 0, 0x8000)
            k.CloseHandle(hproc)
        return items, cell_w, cell_h

    def capture_layout(self) -> dict:
        self._ensure_desktop()
        lv = self._find_desktop_listview()
        if not lv:
            return {"status": "error", "message": "SysListView32 not found", "raw_items": []}
        u = ctypes.windll.user32
        sw = u.GetSystemMetrics(0) or 1920
        sh = u.GetSystemMetrics(1) or 1080
        items, cw, ch = self._read_items(lv)
        raw_items = [{"name": it["name"], "x": it["x"], "y": it["y"]} for it in items]
        return {"status": "ok", "screen_w": sw, "screen_h": sh, "cell_w": cw, "cell_h": ch, "raw_items": raw_items}

    def arrange_icons(self, layout: dict) -> dict:
        self._ensure_desktop()
        lv = self._find_desktop_listview()
        if not lv:
            return {"status": "error", "message": "SysListView32 not found"}

        u = ctypes.windll.user32
        u.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.SendMessageW.restype = ctypes.c_ssize_t

        try:
            style = u.GetWindowLongPtrW(lv, self.GWL_STYLE)
            if style & self.LVS_AUTOARRANGE:
                u.SetWindowLongPtrW(lv, self.GWL_STYLE, style & ~self.LVS_AUTOARRANGE)
        except Exception:
            pass

        sw = u.GetSystemMetrics(0) or 1920
        sh = u.GetSystemMetrics(1) or 1080
        cur_items, cw, ch = self._read_items(lv)
        if not cur_items:
            return {"status": "ok", "matched": 0, "extra": 0, "total": 0}

        origin_x = int(float(layout.get("origin_x_ratio", 0.0094)) * sw)
        origin_y = int(float(layout.get("origin_y_ratio", 0.1157)) * sh)

        def move_idx(idx: int, x: int, y: int):
            lparam = ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)
            u.SendMessageW(lv, self.LVM_SETITEMPOSITION, idx, lparam)

        # Pass 1: 기존 아이콘을 오른쪽 임시 구역으로 대피시켜 격자 충돌 0% 보장
        park_x = max(int(sw * 0.72), sw - cw * 2)
        for i, it in enumerate(cur_items):
            move_idx(it["idx"], park_x, (i % 8) * ch)
        time.sleep(0.05)

        used_indices = set()
        occupied = set()
        matched_cnt = 0
        max_row = 0
        missing_specs = []

        # Pass 2: 기준 레이아웃 아이콘 칼각 배치 (정확 일치 -> 공백 무시 -> 앞번호 무시)
        spec_items = layout.get("items", [])
        for spec in spec_items:
            sname = spec.get("name", "")
            col = int(spec.get("col", 0))
            row = int(spec.get("row", 0))
            max_row = max(max_row, row)

            s_exact = sname.strip().lower()
            s_norm = self._norm_name(sname)
            s_strip = self._strip_num_norm(sname)
            target_idx = None
            for it in cur_items:
                if it["idx"] in used_indices:
                    continue
                if it["name"].strip().lower() == s_exact:
                    target_idx = it["idx"]
                    break
            if target_idx is None:
                for it in cur_items:
                    if it["idx"] in used_indices:
                        continue
                    if self._norm_name(it["name"]) == s_norm:
                        target_idx = it["idx"]
                        break
            if target_idx is None and len(s_strip) >= 2:
                for it in cur_items:
                    if it["idx"] in used_indices:
                        continue
                    if self._strip_num_norm(it["name"]) == s_strip:
                        target_idx = it["idx"]
                        break
            if target_idx is not None:
                used_indices.add(target_idx)
                occupied.add((col, row))
                move_idx(target_idx, origin_x + col * cw, origin_y + row * ch)
                matched_cnt += 1
            else:
                missing_specs.append(sname)

        # Pass 3: 기준에 없는 아이콘(extra)은 왼쪽 영역(col 0~4) 아래 빈칸 우선 배치 (중앙 사진 불침범)
        extra_items = [it for it in cur_items if it["idx"] not in used_indices]
        max_visible_row = max(max_row + 1, int((sh - origin_y - 60) // ch) - 1)
        slots = []
        for r in range(max_row + 1, max_visible_row + 1):
            for c in range(5):
                if (c, r) not in occupied:
                    slots.append((c, r))
        for r in range(max_row, -1, -1):
            for c in range(5):
                if (c, r) not in occupied:
                    slots.append((c, r))
        if origin_y - ch >= 4:
            for c in range(5):
                if (c, -1) not in occupied:
                    slots.append((c, -1))

        for idx_pos, it in enumerate(extra_items):
            if idx_pos < len(slots):
                c, r = slots[idx_pos]
            else:
                overflow = idx_pos - len(slots)
                c = 5 + (overflow // max(1, max_visible_row + 1))
                r = overflow % max(1, max_visible_row + 1)
            move_idx(it["idx"], origin_x + c * cw, origin_y + r * ch)

        u.InvalidateRect(lv, None, True)
        return {
            "status": "ok",
            "matched": matched_cnt,
            "extra": len(extra_items),
            "total": len(cur_items),
            "missing_specs": missing_specs,
        }

    @staticmethod
    def _desktop_dirs() -> list:
        dirs = [r"C:\Users\Public\Desktop"]
        users_root = r"C:\Users"
        if os.path.isdir(users_root):
            try:
                for entry in os.listdir(users_root):
                    if entry.lower() in ("public", "default", "default user", "all users"):
                        continue
                    d = os.path.join(users_root, entry, "Desktop")
                    if os.path.isdir(d):
                        dirs.append(d)
            except Exception:
                pass
        user_desk = os.path.join(os.path.expanduser("~"), "Desktop")
        if os.path.isdir(user_desk):
            dirs.append(user_desk)
        seen = set()
        out = []
        for d in dirs:
            nd = os.path.normcase(os.path.abspath(d))
            if os.path.isdir(d) and nd not in seen:
                seen.add(nd)
                out.append(d)
        return out

    def collect_desktop_shortcuts(self, item_names: list) -> dict:
        """기준 PC 바탕화면에서 표준 레이아웃에 해당하는 .lnk 파일들을 base64로 수집 (넷플릭스 제외)"""
        target_norms = {self._norm_name(n) for n in item_names if n}
        target_strips = {self._strip_num_norm(n) for n in item_names if n}
        shortcuts = {}
        for d in self._desktop_dirs():
            try:
                for fname in os.listdir(d):
                    if not fname.lower().endswith(".lnk"):
                        continue
                    stem = os.path.splitext(fname)[0]
                    if "넷플릭스" in stem or "netflix" in stem.lower():
                        continue
                    if self._norm_name(stem) in target_norms or self._strip_num_norm(stem) in target_strips:
                        fpath = os.path.join(d, fname)
                        if fname not in shortcuts and os.path.isfile(fpath) and os.path.getsize(fpath) < 262144:
                            with open(fpath, "rb") as f:
                                shortcuts[fname] = base64.b64encode(f.read()).decode("ascii")
            except Exception as e:
                logger.warning(f"바로가기 수집 예외({d}): {e}")
        return shortcuts

    def sync_shortcuts(self, shortcuts: dict) -> dict:
        """없는 표준 .lnk 복사 및 중복(7.중국 전용관, 번호없는 신작전용관) 삭제"""
        copied = []
        removed = []
        dirs = self._desktop_dirs()
        public_dir = r"C:\Users\Public\Desktop"
        if not os.path.isdir(public_dir) and dirs:
            public_dir = dirs[0]

        existing_norms = set()
        existing_strips = set()
        existing_files = []
        for d in dirs:
            try:
                for fname in os.listdir(d):
                    if fname.lower().endswith(".lnk"):
                        stem = os.path.splitext(fname)[0]
                        existing_norms.add(self._norm_name(stem))
                        existing_strips.add(self._strip_num_norm(stem))
                        existing_files.append((d, fname, os.path.join(d, fname)))
            except Exception:
                pass

        for fname, b64 in (shortcuts or {}).items():
            safe_name = os.path.basename(fname)
            if not safe_name.lower().endswith(".lnk"):
                continue
            stem = os.path.splitext(safe_name)[0]
            if "넷플릭스" in stem or "netflix" in stem.lower():
                continue
            st_norm = self._norm_name(stem)
            st_strip = self._strip_num_norm(stem)
            if st_norm not in existing_norms and (len(st_strip) < 2 or st_strip not in existing_strips):
                try:
                    dest = os.path.join(public_dir, safe_name)
                    with open(dest, "wb") as f:
                        f.write(base64.b64decode(b64))
                    existing_norms.add(st_norm)
                    if len(st_strip) >= 2:
                        existing_strips.add(st_strip)
                    existing_files.append((public_dir, safe_name, dest))
                    copied.append(safe_name)
                except Exception as e:
                    logger.warning(f"바로가기 복사 실패({safe_name}): {e}")

        has_5_china = any(self._norm_name(os.path.splitext(fn)[0]) == "5.중국전용관" for _, fn, _ in existing_files)
        has_1_sinjak = any(self._norm_name(os.path.splitext(fn)[0]) == "1.신작전용관" for _, fn, _ in existing_files)

        for _, fn, fpath in existing_files:
            stem_norm = self._norm_name(os.path.splitext(fn)[0])
            should_del = False
            if has_5_china and stem_norm == "7.중국전용관":
                should_del = True
            elif has_1_sinjak and stem_norm == "신작전용관":
                should_del = True
            if should_del:
                try:
                    os.remove(fpath)
                    removed.append(fn)
                except Exception as e:
                    logger.warning(f"중복 바로가기 삭제 실패({fpath}): {e}")

        if copied or removed:
            try:
                ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
            except Exception:
                pass
            time.sleep(1.0)

        return {"copied": copied, "removed": removed}

    def normalize_browser_windows(self) -> dict:
        """열려있는 인터넷 창(Chrome/Edge)을 1개만 남기고 우측 하단 작은 크기로 통일 후 최소화-복원하여 크기 고정"""
        self._ensure_desktop()
        user32 = ctypes.windll.user32

        class RECT(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        browsers = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        excluded_keywords = ("pica", "피카", "netflix", "넷플릭스")

        def enum_cb(hwnd, lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            cls_buf = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls_buf, 256)
            if cls_buf.value != "Chrome_WidgetWin_1":
                return True
            title_buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, title_buf, 512)
            title = (title_buf.value or "").strip()
            if not title:
                return True
            t_low = title.lower()
            if any(k in t_low for k in excluded_keywords):
                return True
            rc = RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                w = rc.right - rc.left
                h = rc.bottom - rc.top
                if w > 200 and h > 150:
                    browsers.append((hwnd, title))
            return True

        cb = WNDENUMPROC(enum_cb)
        user32.EnumWindows(cb, 0)

        if not browsers:
            return {"status": "no_browser", "found": 0, "closed": 0}

        WM_CLOSE = 0x0010
        closed_cnt = 0
        for hwnd, _ in browsers[1:]:
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            closed_cnt += 1
        if closed_cnt > 0:
            time.sleep(0.5)

        target = browsers[0][0]
        sw = user32.GetSystemMetrics(0) or 1920
        sh = user32.GetSystemMetrics(1) or 1080
        tw = int(sw * 0.34)
        th = int(sh * 0.35)
        tx = max(0, sw - tw - 20)
        ty = max(0, sh - th - 60)

        SW_RESTORE = 9
        SW_MINIMIZE = 6
        SWP_NOZORDER = 0x0004
        SWP_NOACTIVATE = 0x0010

        user32.ShowWindow(target, SW_RESTORE)
        user32.SetWindowPos(target, 0, tx, ty, tw, th, SWP_NOZORDER | SWP_NOACTIVATE)
        time.sleep(0.3)
        user32.ShowWindow(target, SW_MINIMIZE)
        time.sleep(0.4)
        user32.ShowWindow(target, SW_RESTORE)
        time.sleep(0.2)
        user32.SetWindowPos(target, 0, tx, ty, tw, th, SWP_NOZORDER | SWP_NOACTIVATE)

        return {
            "status": "ok",
            "found": len(browsers),
            "closed": closed_cnt,
            "target_rect": [tx, ty, tw, th],
        }
