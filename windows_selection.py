"""Windows 选区探测。只在用户按快捷键且 UIA 无法取词时尝试复制。"""
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
import queue
import re
import threading
import time

import pythoncom
import win32clipboard as clipboard
import win32gui
import win32process
from PySide6.QtCore import QAbstractNativeEventFilter, QObject, Signal
from PySide6.QtWidgets import QApplication

from extractor import clean_text, extract_enclosing_sentence

HOTKEY_ID = 0x5743
MAX_SELECTED = 12000
CONTEXT_CHARS = 768
COPY_HELP = "无法安全取得选区。请手动复制文本，在复习库的「模拟划词」中粘贴。"
UPGRADE_HELP = "无法启动 Windows 自动取词。请安装 v1.2 完整版，源码版请更新 requirements.txt 依赖。"


def parse_hotkey(text):
    if text.upper() in ("CTRL+C", "CTRL+X", "CTRL+V", "CTRL+A", "CTRL+Z"):
        raise ValueError("请保留系统的复制、剪切、粘贴、全选和撤销快捷键。")
    keys = text.upper().split("+")
    flags = {"CTRL": 2, "ALT": 1, "SHIFT": 4, "META": 8, "WIN": 8}
    if (len(keys) < 2 or not all(k in flags for k in keys[:-1])
            or len(set(keys)) != len(keys)
            or not re.fullmatch(r"[A-Z0-9]|F(?:[1-9]|1[01])", keys[-1])):
        raise ValueError("请选择带修饰键的字母、数字或 F1–F11，例如 Ctrl+Alt+T。")
    vk = ord(keys[-1]) if len(keys[-1]) == 1 else 111 + int(keys[-1][1:])
    return sum({flags[k] for k in keys[:-1]}) | 0x4000, vk  # MOD_NOREPEAT


def check_available(key):
    """在更改配置前试注册，保留当前仍能工作的组合键。"""
    flags, vk = parse_hotkey(key)
    if not ctypes.windll.user32.RegisterHotKey(None, HOTKEY_ID + 1, flags, vk):
        raise ValueError(f"快捷键 {key} 已被占用或系统保留，请更换组合键。")
    ctypes.windll.user32.UnregisterHotKey(None, HOTKEY_ID + 1)


class SelectionHotkey(QAbstractNativeEventFilter):
    def __init__(self, callback):
        super().__init__()
        self.callback = callback
        self.current = None
        QApplication.instance().installNativeEventFilter(self)

    def configure(self, key):
        if key == self.current:
            return
        if self.current:
            ctypes.windll.user32.UnregisterHotKey(None, HOTKEY_ID)
            self.current = None
        if key:
            flags, vk = parse_hotkey(key)
            if not ctypes.windll.user32.RegisterHotKey(None, HOTKEY_ID, flags, vk):
                raise ValueError(f"快捷键 {key} 已被占用或系统保留。请到设置中更换。")
            self.current = key

    def nativeEventFilter(self, event_type, message):
        if self.current and bytes(event_type).startswith(b"windows"):
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == 0x0312 and msg.wParam == HOTKEY_ID:
                self.callback()
                return True, 0
        return False, 0

    def close(self):
        self.configure(None)
        QApplication.instance().removeNativeEventFilter(self)


def foreign_window():
    try:
        hwnd = win32gui.GetForegroundWindow()
        if hwnd and win32process.GetWindowThreadProcessId(hwnd)[1] != os.getpid():
            return hwnd
    except Exception:
        pass
    return 0


class SelectionBlocked(Exception):
    """无法可靠界定来源或恢复剪贴板，禁止继续复制。"""


def _plain_clipboard():
    # 已打开剪贴板。拒绝富文本、文件、图片及自定义格式，避免格式丢失。
    fmt = clipboard.EnumClipboardFormats(0)
    if not fmt:
        return None
    while fmt:
        if fmt not in (1, 7, 13, 16):  # TEXT / OEMTEXT / UNICODETEXT / LOCALE
            raise SelectionBlocked(COPY_HELP)
        fmt = clipboard.EnumClipboardFormats(fmt)
    if not clipboard.IsClipboardFormatAvailable(13):
        raise SelectionBlocked(COPY_HELP)
    data = clipboard.GetClipboardData(13)
    if not isinstance(data, str) or len(data) > 500000:
        raise SelectionBlocked(COPY_HELP)
    return data


def _send_copy():
    user32 = ctypes.windll.user32
    user32.keybd_event(0x11, 0, 0, 0)
    try:
        user32.keybd_event(0x43, 0, 0, 0)
        user32.keybd_event(0x43, 0, 2, 0)
    finally:
        user32.keybd_event(0x11, 0, 2, 0)


def _copy_selection(hwnd, owner, cancelled):
    if win32gui.GetClassName(hwnd) in ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS"):
        raise SelectionBlocked(COPY_HELP)
    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    clipboard.OpenClipboard(owner)
    try:
        original = _plain_clipboard()
        before = clipboard.GetClipboardSequenceNumber()
    finally:
        clipboard.CloseClipboard()
    if not before or cancelled() or foreign_window() != hwnd:
        raise SelectionBlocked(COPY_HELP)
    if clipboard.GetClipboardSequenceNumber() != before:
        raise SelectionBlocked(COPY_HELP)
    _send_copy()
    # 不写哨兵。验证发起复制的进程，持锁读取并恢复，避免覆盖其他应用的新内容。
    for _ in range(45):
        time.sleep(0.01)
        if clipboard.GetClipboardSequenceNumber() == before:
            continue
        try:
            clipboard.OpenClipboard(owner)
        except Exception:
            continue
        try:
            source = clipboard.GetClipboardOwner()
            if not source or win32process.GetWindowThreadProcessId(source)[1] != pid:
                raise SelectionBlocked(COPY_HELP)
            try:
                text = clipboard.GetClipboardData(13) if clipboard.IsClipboardFormatAvailable(13) else ""
            finally:
                clipboard.EmptyClipboard()
                if original is not None:
                    clipboard.SetClipboardText(original, 13)
        finally:
            clipboard.CloseClipboard()
        if len(text) > MAX_SELECTED:
            raise SelectionBlocked("选区过长，请缩短后再试。")
        return clean_text(text)
    raise SelectionBlocked(COPY_HELP)


def _read_range(rng, api):
    # 只跨进程读取有限字符。分别取左右文本以定位重复出现的同一个词。
    selected = rng.GetText(MAX_SELECTED + 1) or ""
    if len(selected) > MAX_SELECTED:
        raise SelectionBlocked("选区过长，请缩短后再试。")
    text = clean_text(selected)
    if not text:
        return None
    sentence = ""
    if len(selected) < CONTEXT_CHARS:
        try:
            start, end = api.TextPatternRangeEndpoint_Start, api.TextPatternRangeEndpoint_End
            left, right = rng.Clone(), rng.Clone()
            left.MoveEndpointByRange(end, rng, start)
            right.MoveEndpointByRange(start, rng, end)
            left.MoveEndpointByUnit(start, api.TextUnit_Character, -CONTEXT_CHARS)
            right.MoveEndpointByUnit(end, api.TextUnit_Character, CONTEXT_CHARS)
            before = left.GetText(CONTEXT_CHARS) or ""
            after = right.GetText(CONTEXT_CHARS) or ""
            paragraph = before + selected + after
            sentence = extract_enclosing_sentence(paragraph, len(before), len(before) + len(selected))
            # 避免把截断的长段落当成完整短句。
            if ((len(before) >= CONTEXT_CHARS and sentence.startswith(before[:32]))
                    or (len(after) >= CONTEXT_CHARS and sentence.endswith(after[-32:]))
                    or sentence.strip() == text):
                sentence = ""
        except Exception:
            pass
    return text, clean_text(sentence)


@dataclass(frozen=True)
class Probe:
    token: int
    hwnd: int
    point: tuple
    pos: object
    manual: bool
    owner: int


class AutomationReader:
    """所有 UIA 对象均属于同一 MTA 线程，跨线程只传文本。"""

    def __init__(self):
        import comtypes.client
        import comtypes.gen
        # PyInstaller 中生成到内存，兼容 comtypes 1.5 的空命名空间路径。
        if not comtypes.gen.__path__:
            comtypes.gen.__path__.append(os.path.join(comtypes.__path__[0], "gen"))
        previous = comtypes.client.gen_dir
        try:
            comtypes.client.gen_dir = None
            self.api = comtypes.client.GetModule("UIAutomationCore.dll")
        finally:
            comtypes.client.gen_dir = previous
        self.client = comtypes.client.CreateObject(
            self.api.CUIAutomation8, interface=self.api.IUIAutomation2
        )
        self.client.ConnectionTimeout = 500
        self.client.TransactionTimeout = 400

    def _selection(self, node, hwnd):
        # Chromium 的文本节点可能属于渲染进程。只沿父链寻找文档，限制层数。
        walker = self.client.RawViewWalker
        for _ in range(6):
            if not node:
                break
            if node.CurrentIsPassword or node.CurrentProcessId == os.getpid():
                raise SelectionBlocked()
            native = node.CurrentNativeWindowHandle
            if native and win32gui.GetAncestor(native, 2) != hwnd:
                break
            try:
                pattern = node.GetCurrentPattern(self.api.UIA_TextPatternId)
                if pattern:
                    ranges = pattern.QueryInterface(self.api.IUIAutomationTextPattern).GetSelection()
                    if ranges and ranges.Length > 1:
                        raise SelectionBlocked("请只选择一段连续文字。")
                    if ranges and ranges.Length == 1:
                        result = _read_range(ranges.GetElement(0), self.api)
                        if result:
                            return result
            except SelectionBlocked:
                raise
            except Exception:
                pass
            if native == hwnd:
                break
            node = walker.GetParentElement(node)
        return None

    def read(self, request, cancelled):
        hwnd = request.hwnd
        if cancelled() or foreign_window() != hwnd:
            return None
        focus = self.client.GetFocusedElement()
        if not focus or focus.CurrentIsPassword or focus.CurrentProcessId == os.getpid():
            raise SelectionBlocked()
        if not request.manual:
            x, y = request.point
            target = win32gui.WindowFromPoint((x, y))
            if not target or win32gui.GetAncestor(target, 2) != hwnd:
                return None
            hit = self.client.ElementFromPoint(self.api.tagPOINT(x, y))
            if not hit or hit.CurrentIsPassword:
                raise SelectionBlocked()
            found = self._selection(hit, hwnd)
            if found:
                return (*found, "global_uia")
        found = self._selection(focus, hwnd)
        if found:
            return (*found, "global_uia")
        if request.manual:
            # 等用户放开快捷键，不能把 Ctrl+Alt+C 发送到前台。
            for _ in range(100):
                if cancelled() or foreign_window() != hwnd:
                    return None
                if not any(ctypes.windll.user32.GetAsyncKeyState(k) & 0x8000
                           for k in (16, 17, 18, 91, 92)):
                    break
                time.sleep(0.012)
            else:
                raise SelectionBlocked("请松开快捷键后重试。")
            latest = self.client.GetFocusedElement()
            if not latest or latest.CurrentIsPassword or not self.client.CompareElements(focus, latest):
                raise SelectionBlocked()
            text = _copy_selection(hwnd, request.owner, cancelled)
            if text:
                return text, "", "global_clipboard"
        return None


class ProbeWorker(QObject):
    ready = Signal(object, object, str)
    failed = Signal(str)

    def __init__(self):
        super().__init__()
        # comtypes 首次导入时初始化 STA，必须在 Qt 主线程完成。
        import comtypes  # noqa: F401
        self._requests = queue.Queue(maxsize=1)
        self._stopped = threading.Event()
        self.latest = 0
        self.thread = threading.Thread(target=self._run, name="WTranslator-UIA", daemon=True)

    def submit(self, request):
        self.latest = request.token
        self._replace(request)

    def _replace(self, item):
        try:
            self._requests.get_nowait()
        except queue.Empty:
            pass
        self._requests.put_nowait(item)

    def _run(self):
        try:
            pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
        except Exception:
            self.failed.emit(UPGRADE_HELP)
            return
        reader = None
        try:
            try:
                reader = AutomationReader()
            except Exception:
                self.failed.emit(UPGRADE_HELP)
                return
            while not self._stopped.is_set():
                request = self._requests.get()
                if request is None:
                    break

                def cancelled(token=request.token):
                    return self._stopped.is_set() or self.latest != token

                data, error = None, ""
                try:
                    data = reader.read(request, cancelled)
                    if not data:
                        error = COPY_HELP
                except SelectionBlocked as exc:
                    error = str(exc)
                except Exception:
                    error = COPY_HELP
                if not cancelled():
                    self.ready.emit(request, data, error)
        finally:
            del reader
            pythoncom.CoUninitialize()

    def stop(self):
        self._stopped.set()
        self._replace(None)
