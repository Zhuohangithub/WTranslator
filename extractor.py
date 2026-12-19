import ctypes
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

import win32gui
import win32process

from config import windows_com_client

WORD_REGEX = re.compile(r"[A-Za-z]+(?:['’-][A-Za-z]+)*")
# 取词热路径预编译：避免每次划词重复解析正则表达式。
MULTI_SENTENCE_REGEX = re.compile(r"[.?!;。？！；]\s+\S")
TRAILING_WORD_REGEX = re.compile(r"([A-Za-z.]+)$")
SINGLE_LETTER_ABBR_REGEX = re.compile(r"[a-z]\.")
WHITESPACE_REGEX = re.compile(r"\s+")

# 前台窗口判定缓存：同一窗口句柄无需重复 OpenProcess / QueryFullProcessImageNameW。
_foreground_hwnd: int = 0
_foreground_is_word: bool = False

# 常见缩写词集合（带句号但不代表句尾）
ABBREVIATIONS = {
    "mr.", "mrs.", "ms.", "dr.", "prof.", "sr.", "jr.", "st.", "mt.",
    "vs.", "etc.", "e.g.", "i.e.", "fig.", "figs.", "eq.", "al.",
    "no.", "vol.", "pp.", "ch.", "sec.", "inc.", "ltd.", "co.", "corp.",
    "u.s.", "u.k.", "a.m.", "p.m.", "jan.", "feb.", "mar.", "apr.",
    "jun.", "jul.", "aug.", "sep.", "sept.", "oct.", "nov.", "dec.",
}


@dataclass
class SelectionContext:
    selected_text: str
    selection_type: str  # 'word' | 'phrase' | 'sentence'
    word_count: int
    sentence: str
    sentence_word_count: int
    sentence_over_limit: bool
    sentence_limit: int
    source_app: str  # 'word' | 'global_uia' | 'global_clipboard'


def clean_text(raw: str) -> str:
    """清理 Word 控制字符（如表格单元格尾符 \r\x07、软回车等）。"""
    if not raw:
        return ""
    text = raw.replace("\r\x07", " ").replace("\x07", " ").replace("\x0b", "\n")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()


def extract_words(text: str) -> List[str]:
    """提取文本中的所有英文单词。"""
    return WORD_REGEX.findall(text or "")


def count_words(text: str) -> int:
    """统计英文单词数量。"""
    return len(extract_words(text))


def classify_selection(text: str) -> Tuple[str, int]:
    """
    根据选中内容分流：
    - 1 个英文单词 -> 'word'
    - 2 ~ 5 个英文单词（且无换行或句内终止标点） -> 'phrase'
    - 6 个词及以上（或包含多句/非纯词组） -> 'sentence'
    """
    cleaned = clean_text(text)
    words = extract_words(cleaned)
    n_words = len(words)

    if n_words == 0:
        return "sentence", 0

    # 如果包含换行符或明显的多句标点，直接归为句子/段落
    if "\n" in cleaned or MULTI_SENTENCE_REGEX.search(cleaned):
        return "sentence", n_words

    if n_words == 1:
        return "word", 1
    if 2 <= n_words <= 5:
        return "phrase", n_words
    return "sentence", n_words


def _is_sentence_boundary(text: str, dot_idx: int) -> bool:
    """判断 text[dot_idx] 处的标点符号是否为真正的句子结束边界。"""
    ch = text[dot_idx]
    if ch in "?!？！。":
        return True
    if ch != ".":
        return False

    # 小数点判断，例如 3.14
    if (
        dot_idx > 0
        and dot_idx + 1 < len(text)
        and text[dot_idx - 1].isdigit()
        and text[dot_idx + 1].isdigit()
    ):
        return False

    # 提取句号前的词检查是否为常见缩写（如 Mr. / e.g. / U.S.）
    before = text[: dot_idx + 1].rstrip()
    token_match = TRAILING_WORD_REGEX.search(before)
    if token_match:
        token = token_match.group(1).lower()
        if token in ABBREVIATIONS:
            return False
        # 单字母缩写如 "J. K. Rowling"
        if SINGLE_LETTER_ABBR_REGEX.fullmatch(token):
            return False

    # 句号后面如果紧跟小写字母（无空格或有空格但小写），通常不是句末
    after = text[dot_idx + 1 :].lstrip()
    if after and after[0].islower():
        return False

    return True


def extract_enclosing_sentence(
    paragraph: str, sel_start: int, sel_end: int
) -> str:
    """
    在段落文本中，围绕 [sel_start, sel_end] 隐形向前后搜索句首和句尾。
    """
    if not paragraph:
        return ""

    n = len(paragraph)
    sel_start = max(0, min(sel_start, n))
    sel_end = max(sel_start, min(sel_end, n))

    # 1. 向前搜索句首
    sent_start = 0
    for i in range(sel_start - 1, -1, -1):
        if paragraph[i] == "\n":
            sent_start = i + 1
            break
        if paragraph[i] in ".?!。？！" and _is_sentence_boundary(paragraph, i):
            sent_start = i + 1
            break

    # 2. 向后搜索句尾
    sent_end = n
    for i in range(sel_end, n):
        if paragraph[i] == "\n":
            sent_end = i
            break
        if paragraph[i] in ".?!。？！" and _is_sentence_boundary(paragraph, i):
            sent_end = i + 1
            break

    sentence = paragraph[sent_start:sent_end].strip()
    return WHITESPACE_REGEX.sub(" ", sentence)


def _detect_word_foreground(hwnd: int) -> bool:
    cls_name = win32gui.GetClassName(hwnd)
    if cls_name in ("OpusApp", "KWPSFrame"):
        return True

    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    if not pid:
        return False
    h_proc = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
    if not h_proc:
        return False
    try:
        buf = ctypes.create_unicode_buffer(260)
        size = ctypes.c_ulong(260)
        if ctypes.windll.kernel32.QueryFullProcessImageNameW(
            h_proc, 0, buf, ctypes.byref(size)
        ):
            exe_name = buf.value.rsplit("\\", 1)[-1].lower()
            return exe_name in ("winword.exe", "wps.exe")
    finally:
        ctypes.windll.kernel32.CloseHandle(h_proc)
    return False


def is_word_foreground() -> bool:
    """
    微秒级检查当前活动窗口是否为 Microsoft Word（或 WPS 文字）。
    优先通过 Win32 窗口类名 'OpusApp' 零开销判定，回退到原生进程名查询；
    同一前台窗口句柄的结果会被缓存，避免轮询时反复打开进程。
    """
    global _foreground_hwnd, _foreground_is_word
    try:
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            _foreground_hwnd = 0
            _foreground_is_word = False
            return False
        if hwnd == _foreground_hwnd:
            return _foreground_is_word
        result = _detect_word_foreground(hwnd)
        _foreground_hwnd = hwnd
        _foreground_is_word = result
        return result
    except Exception:
        pass
    return False


def _active_word():
    """只读取当前前台的文档，防止多个 Word 实例之间发生串读。"""
    hwnd = win32gui.GetForegroundWindow()
    kind = win32gui.GetClassName(hwnd)
    if kind not in ("OpusApp", "KWPSFrame"):
        return None
    app = windows_com_client().GetActiveObject(
        "KWPS.Application" if kind == "KWPSFrame" else "Word.Application"
    )
    # 兼容没有暴露 Hwnd 的早期接口。
    handle = getattr(app.ActiveWindow, "Hwnd", None)
    if handle and (int(handle) & 0xffffffff) != (hwnd & 0xffffffff):
        return None
    return app


def has_word_selection_fast() -> bool:
    """
    在 Word 中快速、隐形地检查当前是否有选中的非空文本（不修改任何 UI 状态）。
    用于决定松开鼠标后是否弹出半透明 'T' 图标。
    """
    try:
        app = _active_word()
        if app is None:
            return False
        sel = app.Selection
        if sel is None or sel.Range is None:
            return False
        if sel.Range.Start == sel.Range.End:
            return False
        return True
    except Exception:
        return False


def _extract_from_word_com() -> Optional[Tuple[str, str]]:
    """
    第一级通道：通过 Word COM 接口隐形提取【选中文本】与【所在整句】。
    使用 Range.Duplicate 在内存中操作，Word 界面选区绝不闪烁或移动。
    """
    try:
        app = _active_word()
        if app is None:
            return None
        sel_range = app.Selection.Range
        if sel_range is None or sel_range.Start == sel_range.End:
            return None

        selected_text = clean_text(sel_range.Text)
        if not selected_text:
            return None

        # 在内存中克隆所在段落 Range，隐形计算句首与句尾
        sentence = ""
        try:
            para_range = sel_range.Paragraphs(1).Range.Duplicate
            raw_para = para_range.Text or ""
            rel_start = max(0, sel_range.Start - para_range.Start)
            rel_end = rel_start + len(sel_range.Text or "")

            # 若偏移位置与选中内容吻合，用缩写感知切句器提取整句
            extracted = extract_enclosing_sentence(raw_para, rel_start, rel_end)
            if extracted and selected_text.lower() in extracted.lower():
                sentence = clean_text(extracted)
            elif raw_para and selected_text.lower() in raw_para.lower():
                idx = raw_para.lower().find(selected_text.lower())
                extracted = extract_enclosing_sentence(
                    raw_para, idx, idx + len(selected_text)
                )
                if extracted:
                    sentence = clean_text(extracted)
        except Exception:
            pass

        # 若段落级切分未命中（如跨段落或特殊域），回退到克隆 Range.Expand(wdSentence=3)
        if not sentence:
            try:
                dup_range = sel_range.Duplicate
                dup_range.Expand(3)  # wdSentence = 3
                sentence = clean_text(dup_range.Text)
            except Exception:
                sentence = selected_text

        return selected_text, sentence
    except Exception:
        return None


def capture_selection(
    sentence_word_limit: int = 50,
    global_mode: bool = False,
    for_correction: bool = False,
) -> Optional[SelectionContext]:
    """Word COM 入口。非 Word 选区交由独立的 UIA 工作线程读取，绝不隐式复制。"""
    if not is_word_foreground():
        return None
    extracted = _extract_from_word_com()
    if not extracted:
        return None
    return make_context(extracted, "word", sentence_word_limit, for_correction)


def make_context(
    extracted: Tuple[str, str],
    source_app: str,
    sentence_word_limit: int = 50,
    for_correction: bool = False,
) -> SelectionContext:
    selected_text, full_sentence = extracted
    sel_type, word_cnt = classify_selection(selected_text)

    if for_correction:
        sent_word_cnt = count_words(full_sentence) if full_sentence else 0
        return SelectionContext(
            selected_text=selected_text,
            selection_type=sel_type,
            word_count=word_cnt,
            sentence=full_sentence,
            sentence_word_count=sent_word_cnt,
            sentence_over_limit=False,
            sentence_limit=sentence_word_limit,
            source_app=source_app,
        )

    if sel_type == "sentence":
        # 句子或段落模式直接翻译选中内容本身
        return SelectionContext(
            selected_text=selected_text,
            selection_type="sentence",
            word_count=word_cnt,
            sentence="",
            sentence_word_count=word_cnt,
            sentence_over_limit=False,
            sentence_limit=sentence_word_limit,
            source_app=source_app,
        )

    sent_word_cnt = count_words(full_sentence) if full_sentence else 0
    over_limit = sent_word_cnt > sentence_word_limit

    # 超过词数上限则不向 AI 发送该句子
    effective_sentence = "" if over_limit else full_sentence

    return SelectionContext(
        selected_text=selected_text,
        selection_type=sel_type,
        word_count=word_cnt,
        sentence=effective_sentence,
        sentence_word_count=sent_word_cnt,
        sentence_over_limit=over_limit,
        sentence_limit=sentence_word_limit,
        source_app=source_app,
    )
