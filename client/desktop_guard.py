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
        import winreg
        dirs = [r"C:\Users\Public\Desktop"]
        users_root = r"C:\Users"
        if os.path.isdir(users_root):
            try:
                for entry in os.listdir(users_root):
                    if entry.lower() in ("default", "default user", "all users"):
                        continue
                    for sub in ("Desktop", os.path.join("OneDrive", "Desktop"), os.path.join("OneDrive", "바탕 화면")):
                        d = os.path.join(users_root, entry, sub)
                        if os.path.isdir(d):
                            dirs.append(d)
            except Exception:
                pass
        user_desk = os.path.join(os.path.expanduser("~"), "Desktop")
        if os.path.isdir(user_desk):
            dirs.append(user_desk)

        # 레지스트리(HKEY_USERS)에서 리다이렉트된 바탕화면 경로(Shell Folders / User Shell Folders) 탐색
        try:
            i = 0
            while True:
                try:
                    sid = winreg.EnumKey(winreg.HKEY_USERS, i)
                except OSError:
                    break
                i += 1
                if sid.endswith("_Classes") or sid in (".DEFAULT", "S-1-5-18", "S-1-5-19", "S-1-5-20"):
                    continue
                profile_dir = ""
                try:
                    with winreg.OpenKey(
                        winreg.HKEY_LOCAL_MACHINE,
                        rf"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList\{sid}",
                    ) as pk:
                        profile_dir, _ = winreg.QueryValueEx(pk, "ProfileImagePath")
                        profile_dir = os.path.expandvars(str(profile_dir))
                except Exception:
                    pass
                for reg_sub in (
                    rf"{sid}\Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
                    rf"{sid}\Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
                ):
                    try:
                        with winreg.OpenKey(winreg.HKEY_USERS, reg_sub) as k:
                            val, _ = winreg.QueryValueEx(k, "Desktop")
                            p = str(val)
                            if profile_dir and "%USERPROFILE%" in p.upper():
                                p = re.sub(r"%USERPROFILE%", lambda _: profile_dir, p, flags=re.IGNORECASE)
                            p = os.path.expandvars(p)
                            if os.path.isdir(p):
                                dirs.append(p)
                    except Exception:
                        pass
        except Exception:
            pass

        seen = set()
        out = []
        for d in dirs:
            nd = os.path.normcase(os.path.abspath(d))
            if os.path.isdir(d) and nd not in seen:
                seen.add(nd)
                out.append(d)
        logger.info(f"📂 탐색된 바탕화면 디렉터리: {out}")
        return out

    def collect_desktop_shortcuts(self, item_names: list) -> dict:
        """기준 PC 바탕화면에서 표준 레이아웃에 해당하는 .lnk/.url 파일들을 base64로 수집 (넷플릭스/팟플레이어 제외)"""
        target_norms = {self._norm_name(n) for n in item_names if n}
        target_strips = {self._strip_num_norm(n) for n in item_names if n}
        shortcuts = {}
        for d in self._desktop_dirs():
            try:
                for fname in os.listdir(d):
                    if not fname.lower().endswith((".lnk", ".url")):
                        continue
                    stem = os.path.splitext(fname)[0]
                    if any(ex in stem.lower() for ex in ("넷플릭스", "netflix", "팟플레이어", "potplayer")):
                        continue
                    if self._norm_name(stem) in target_norms or self._strip_num_norm(stem) in target_strips:
                        fpath = os.path.join(d, fname)
                        if fname not in shortcuts and os.path.isfile(fpath) and os.path.getsize(fpath) < 262144:
                            with open(fpath, "rb") as f:
                                shortcuts[fname] = base64.b64encode(f.read()).decode("ascii")
            except Exception as e:
                logger.warning(f"바로가기 수집 예외({d}): {e}")
        return shortcuts

    @staticmethod
    def _dedup_key(stem: str) -> str:
        s = re.sub(r"^\s*\d+\s*[\.\-\)]\s*", "", stem)
        while True:
            ns = re.sub(r"(\s*-\s*바로\s*가기|\s*바로\s*가기|\s*-\s*복사본|\s*\(\d+\))+\s*$", "", s)
            if ns == s:
                break
            s = ns
        return s.replace(" ", "").lower()

    def sync_shortcuts(self, shortcuts: dict) -> dict:
        """1~8 연번 자동 변경, 누락 표준 .lnk/.url 복사 및 중복 바로가기 자동 정리"""
        copied = []
        removed = []
        renamed = []
        dirs = self._desktop_dirs()
        public_dir = r"C:\Users\Public\Desktop"
        if not os.path.isdir(public_dir) and dirs:
            public_dir = dirs[0]

        # Step A: 8.누드 사진 전용관 -> 7번, 9.극장최신영화 -> 8번 연번 자동 변경
        for d in dirs:
            try:
                for fname in list(os.listdir(d)):
                    src = os.path.join(d, fname)
                    low_fn = fname.lower()
                    if not (low_fn.endswith((".lnk", ".url")) or os.path.isdir(src)):
                        continue
                    stem, ext = (fname, "") if os.path.isdir(src) else os.path.splitext(fname)
                    st_norm = self._norm_name(stem)
                    new_stem = None
                    if st_norm.startswith("8.누드사진"):
                        new_stem = "7.누드 사진 전용관"
                    elif st_norm.startswith("9.극장최신"):
                        new_stem = "8.극장최신영화"
                    if new_stem:
                        dst = os.path.join(d, new_stem + ext)
                        try:
                            if not os.path.exists(dst):
                                os.rename(src, dst)
                                renamed.append(f"{fname}->{new_stem}{ext}")
                            elif os.path.normcase(src) != os.path.normcase(dst):
                                os.remove(src)
                                removed.append(fname)
                        except Exception as re_err:
                            logger.warning(f"바로가기 이름 변경 실패({fname}): {re_err}")
            except Exception:
                pass

        # Step B: 없는 표준 바로가기 복사
        existing_norms = set()
        existing_dedup = set()
        for d in dirs:
            try:
                for fname in os.listdir(d):
                    if fname.lower().endswith((".lnk", ".url")):
                        stem = os.path.splitext(fname)[0]
                        existing_norms.add(self._norm_name(stem))
                        existing_dedup.add(self._dedup_key(stem))
            except Exception:
                pass

        for fname, b64 in (shortcuts or {}).items():
            safe_name = os.path.basename(fname)
            if not safe_name.lower().endswith((".lnk", ".url")):
                continue
            stem = os.path.splitext(safe_name)[0]
            if "넷플릭스" in stem or "netflix" in stem.lower():
                continue
            st_norm = self._norm_name(stem)
            st_dedup = self._dedup_key(stem)
            if st_norm not in existing_norms and (len(st_dedup) < 2 or st_dedup not in existing_dedup):
                try:
                    dest = os.path.join(public_dir, safe_name)
                    with open(dest, "wb") as f:
                        f.write(base64.b64decode(b64))
                    existing_norms.add(st_norm)
                    if len(st_dedup) >= 2:
                        existing_dedup.add(st_dedup)
                    copied.append(safe_name)
                except Exception as e:
                    logger.warning(f"바로가기 복사 실패({safe_name}): {e}")

        # Step C: 중복 바로가기 자동 정리 (PC-04 하단 복사본 등 + 7.중국전용관 + 번호없는 신작전용관)
        existing_files = []
        for d in dirs:
            try:
                for fname in os.listdir(d):
                    if fname.lower().endswith((".lnk", ".url")):
                        existing_files.append((d, fname, os.path.join(d, fname)))
            except Exception:
                pass

        has_5_china = any(self._norm_name(os.path.splitext(fn)[0]) == "5.중국전용관" for _, fn, _ in existing_files)
        has_1_sinjak = any(self._norm_name(os.path.splitext(fn)[0]) == "1.신작전용관" for _, fn, _ in existing_files)

        surviving_files = []
        for d, fn, fpath in existing_files:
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
                    continue
                except Exception as e:
                    logger.warning(f"중복 바로가기 삭제 실패({fpath}): {e}")
            surviving_files.append((d, fn, fpath))

        standard_stems = {self._norm_name(os.path.splitext(fn)[0]) for fn in (shortcuts or {}).keys()}
        standard_keys = {self._dedup_key(os.path.splitext(fn)[0]) for fn in (shortcuts or {}).keys()}
        standard_keys.update({
            "신작전용관", "일본노모전용관", "일본유모전용관", "서양노모전용관",
            "중국전용관", "일본자막전용관", "누드사진전용관", "극장최신영화", "한국소설",
        })

        groups = {}
        for d, fn, fpath in surviving_files:
            stem = os.path.splitext(fn)[0]
            if "넷플릭스" in stem or "netflix" in stem.lower():
                continue
            dk = self._dedup_key(stem)
            if dk in standard_keys:
                groups.setdefault(dk, []).append((d, fn, fpath, stem))

        for dk, grp in groups.items():
            if len(grp) <= 1:
                continue
            grp.sort(key=lambda item: (
                0 if self._norm_name(item[3]) in standard_stems else 1,
                0 if not any(tok in item[3] for tok in ("바로 가기", "바로가기", "복사본", "(")) else 1,
                len(item[1]),
            ))
            for _, fn, fpath, _ in grp[1:]:
                try:
                    os.remove(fpath)
                    removed.append(fn)
                except Exception as e:
                    logger.warning(f"중복 바로가기 정리 실패({fpath}): {e}")

        if copied or removed or renamed:
            try:
                ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
            except Exception:
                pass
            time.sleep(1.0)

        return {"copied": copied, "removed": removed, "renamed": renamed}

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

    def maintain_potplayer(self, check_update: bool = True) -> dict:
        """팟플레이어 최신 버전 자동 업데이트(1일 1회) 및 실행 시 최소화 방지·적정 크기(65%) 복원 테스트"""
        import json
        import subprocess
        import urllib.request
        from datetime import datetime

        candidates = [
            r"C:\Program Files\DAUM\PotPlayer\PotPlayerMini64.exe",
            r"C:\Program Files\DAUM\PotPlayer\PotPlayer64.exe",
            r"C:\Program Files (x86)\DAUM\PotPlayer\PotPlayerMini.exe",
            r"C:\Program Files (x86)\DAUM\PotPlayer\PotPlayer.exe",
        ]
        exe_path = next((p for p in candidates if os.path.isfile(p)), None)
        if not exe_path:
            return {"status": "not_installed"}

        updated = False
        state_file = r"C:\ZeusAgent\potplayer_update_state.json"
        today_str = datetime.now().strftime("%Y-%m-%d")
        state = {}
        try:
            if os.path.isfile(state_file):
                with open(state_file, "r", encoding="utf-8") as f:
                    state = json.load(f) or {}
        except Exception:
            state = {}

        if check_update and state.get("last_checked_date") != today_str:
            is_x86 = "(x86)" in exe_path
            setup_url = (
                "https://t1.daumcdn.net/potplayer/PotPlayer/Version/Latest/PotPlayerSetup.exe"
                if is_x86
                else "https://t1.daumcdn.net/potplayer/PotPlayer/Version/Latest/PotPlayerSetup64.exe"
            )
            try:
                req = urllib.request.Request(setup_url, method="HEAD", headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    etag = resp.headers.get("ETag", "")
                    clen = resp.headers.get("Content-Length", "")
                    lmod = resp.headers.get("Last-Modified", "")
                sig = f"{etag}|{clen}|{lmod}".strip("|")
                if sig and sig != state.get("last_sig", ""):
                    installer = r"C:\ZeusAgent\PotPlayerSetup_latest.exe"
                    try:
                        os.makedirs(r"C:\ZeusAgent", exist_ok=True)
                        dl_req = urllib.request.Request(setup_url, headers={"User-Agent": "Mozilla/5.0"})
                        with urllib.request.urlopen(dl_req, timeout=60) as dl_resp, open(installer, "wb") as out_f:
                            shutil.copyfileobj(dl_resp, out_f)
                        subprocess.run(
                            ["taskkill", "/F", "/IM", "PotPlayer*"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=10,
                        )
                        time.sleep(0.5)
                        subprocess.run([installer, "/S"], timeout=120)
                        updated = True
                        state["last_sig"] = sig
                        state["last_updated_date"] = today_str
                    finally:
                        try:
                            if os.path.isfile(installer):
                                os.remove(installer)
                        except Exception:
                            pass
                elif sig:
                    state["last_sig"] = sig
                state["last_checked_date"] = today_str
                try:
                    os.makedirs(r"C:\ZeusAgent", exist_ok=True)
                    with open(state_file, "w", encoding="utf-8") as f:
                        json.dump(state, f, ensure_ascii=False, indent=2)
                except Exception:
                    pass
            except Exception as ue:
                logger.warning(f"팟플레이어 업데이트 확인 생략: {ue}")

        # 실제 데스크톱에 팟플레이어 실행 후 최소화 여부 및 창 크기 테스트/정규화
        self._ensure_desktop()
        import win32con
        import win32process

        si = win32process.STARTUPINFO()
        si.lpDesktop = r"WinSta0\Default"
        si.dwFlags = win32con.STARTF_USESHOWWINDOW
        si.wShowWindow = win32con.SW_SHOWNORMAL
        try:
            win32process.CreateProcess(
                None,
                f'"{exe_path}"',
                None,
                None,
                False,
                0,
                None,
                os.path.dirname(exe_path),
                si,
            )
        except Exception as ce:
            return {"status": "launch_failed", "exe": exe_path, "updated": updated, "error": str(ce)}

        user32 = ctypes.windll.user32

        class RECT(ctypes.Structure):
            _fields_ = [
                ("left", ctypes.c_long),
                ("top", ctypes.c_long),
                ("right", ctypes.c_long),
                ("bottom", ctypes.c_long),
            ]

        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def find_pot_windows():
            found = []

            def cb(hwnd, lparam):
                if not user32.IsWindowVisible(hwnd):
                    return True
                cls_buf = ctypes.create_unicode_buffer(256)
                user32.GetClassNameW(hwnd, cls_buf, 256)
                ttl_buf = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, ttl_buf, 256)
                cl = cls_buf.value.lower()
                tl = ttl_buf.value.lower()
                if "potplayer" in cl or "potplayer" in tl or "팟플레이어" in ttl_buf.value:
                    found.append(hwnd)
                return True

            user32.EnumWindows(WNDENUMPROC(cb), 0)
            return found

        pot_hwnds = []
        for _ in range(16):
            pot_hwnds = find_pot_windows()
            if pot_hwnds:
                break
            time.sleep(0.25)

        if not pot_hwnds:
            return {"status": "window_not_found", "exe": exe_path, "updated": updated}

        hwnd = pot_hwnds[0]
        was_minimized = bool(user32.IsIconic(hwnd))
        rc_before = RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rc_before))
        before_rect = [
            rc_before.left,
            rc_before.top,
            rc_before.right - rc_before.left,
            rc_before.bottom - rc_before.top,
        ]

        sw = user32.GetSystemMetrics(0) or 1920
        sh = user32.GetSystemMetrics(1) or 1080
        tw = int(sw * 0.65)
        th = int(sh * 0.65)
        tx = max(0, (sw - tw) // 2)
        ty = max(0, (sh - th) // 2)

        SW_RESTORE = 9
        SWP_NOZORDER = 0x0004
        SWP_NOACTIVATE = 0x0010
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetWindowPos(hwnd, 0, tx, ty, tw, th, SWP_NOZORDER | SWP_NOACTIVATE)
        time.sleep(0.4)

        rc_after = RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rc_after))
        after_rect = [
            rc_after.left,
            rc_after.top,
            rc_after.right - rc_after.left,
            rc_after.bottom - rc_after.top,
        ]
        is_minimized_after = bool(user32.IsIconic(hwnd))

        WM_CLOSE = 0x0010
        for h in find_pot_windows():
            user32.PostMessageW(h, WM_CLOSE, 0, 0)
        time.sleep(1.0)

        return {
            "status": "ok",
            "exe": exe_path,
            "updated": updated,
            "was_minimized": was_minimized,
            "is_minimized_after": is_minimized_after,
            "before_rect": before_rect,
            "after_rect": after_rect,
        }
