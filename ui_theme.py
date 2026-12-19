"""集中视觉令牌、全局样式表与用户可读文案。

本模块刻意不导入 PySide6：界面层在需要时把这里生成的字符串交给 Qt，
而配置、网络与存储层可以安全地复用其中的文案与异常转换，不会拖慢导入。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict

# ---------------------------------------------------------------------------
# 色彩与字体令牌：温灰中性底盘 + 掺灰降饱和语义色
# ---------------------------------------------------------------------------
PALETTE: Dict[str, str] = {
    # 中性哑光底盘
    "bg": "#F4F4F2",
    "surface": "#FBFBFA",
    "surface_muted": "#EFEFEC",
    "hover": "#E4E5E1",
    "border": "#E0E0DC",
    "border_strong": "#C7C8C2",
    # 文字层级
    "fg": "#1D1F21",
    "fg_soft": "#474B50",
    "fg_muted": "#72777E",
    # 主色与焦点
    "primary": "#3F556B",
    "primary_hover": "#34475A",
    "on_primary": "#F8F9FA",
    "accent_soft": "#EAEFF4",
    "focus": "#56708A",
    # 正常复习（岩板灰蓝）
    "blue_accent": "#3F556B",
    "blue_tag_bg": "#E6ECF2",
    # 超期未复习（陶土暗砖红）
    "red_accent": "#99413B",
    "red_tag_bg": "#F5E9E8",
    # 重新激活（哑光赭琥珀）
    "yellow_accent": "#8C6B3F",
    "yellow_tag_bg": "#F4EEE3",
    # 合适结论（鼠尾草灰绿）
    "success": "#4B6E5B",
    "success_soft": "#EBF2EE",
    # 纠错模式（暖陶灰橙）
    "corr_accent": "#9E5B36",
    "corr_soft": "#F6EDE6",
    "corr_border": "#C99A7C",
    # 警告 / 危险
    "warning": "#8C6B3F",
    "warning_soft": "#F4EEE3",
    "danger": "#99413B",
    "danger_soft": "#F5E9E8",
}

FONTS: Dict[str, str] = {
    "sans": (
        '"Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", '
        '"PingFang SC", sans-serif'
    ),
    "mono": '"Cascadia Code", "JetBrains Mono", "Consolas", monospace',
}

CARD_STATUS_LABELS: Dict[str, str] = {
    "blue": "正常复习",
    "red": "超期未复习",
    "yellow": "又回来啦",
}

CARD_STATUS_HINTS: Dict[str, str] = {
    "blue": "最近复习过，保持当前节奏即可。",
    "red": "距上次复习已超过 7 天，建议尽快打卡。",
    "yellow": "曾被移出列表，再次划到后重新回到复习库。",
}

# 键 -> (显示文字, 色调属性值)。色调由 build_popup_stylesheet 统一定义。
POPUP_BADGE_META: Dict[str, tuple[str, str]] = {
    "loading": ("解析中", "muted"),
    "word": ("单词已入库", "info"),
    "phrase": ("短语已入库", "info"),
    "incremental": ("增量更新句库", "info"),
    "resurrected": ("又回来啦", "warning"),
    "non_fixed": ("非固定短语 · 不入库", "muted"),
    "sentence": ("句段直译 · 不入库", "muted"),
    "correction_loading": ("纠错模式 · 不入库", "correction"),
    "correction": ("纠错模式 · 不入库", "correction"),
    "error": ("请求异常", "danger"),
    "missing_key": ("需要配置 API Key", "danger"),
}

MISSING_API_KEY_MESSAGE = (
    "尚未配置 API Key，请点击下方「配置模型服务」填入密钥后重试。"
)

_MODEL_ACCESS_ERROR = "模型服务未授权访问，请在设置中检查 API Key 与模型名称。"
_UPDATE_ACCESS_ERROR = "GitHub 更新源拒绝访问，请检查仓库是否公开及当前网络能否访问 GitHub。"
_MODEL_HTTP_ERRORS = {
    400: "模型服务拒绝了请求参数，请检查模型名称与接口地址是否匹配。",
    401: _MODEL_ACCESS_ERROR,
    402: "模型服务提示余额或可用额度不足，请检查账户后重试。",
    403: _MODEL_ACCESS_ERROR,
    404: "找不到模型接口，请检查 Base URL 是否填写了服务商要求的接口路径。",
    429: "模型请求过于频繁或账户额度不足，请稍后重试或检查账户额度。",
}
_UPDATE_HTTP_ERRORS = {
    401: _UPDATE_ACCESS_ERROR,
    403: _UPDATE_ACCESS_ERROR,
    404: "找不到 GitHub 更新文件，请检查仓库和分支是否正确、公开且已发布更新文件。",
    429: "GitHub 更新请求过于频繁，请稍后重试。",
}


def repolish(widget: Any) -> None:
    """更新 Qt 动态属性后重新应用样式（避免在列表循环里反复 setStyleSheet）。"""
    try:
        style = widget.style()
        style.unpolish(widget)
        style.polish(widget)
        widget.update()
    except Exception:
        pass


def format_user_error(exc: Exception, *, context: str = "model") -> str:
    """把网络、解析与文件异常转换为平实中文原因与下一步建议。"""
    import httpx

    is_update = context == "update"
    if not is_update and str(exc).strip() == MISSING_API_KEY_MESSAGE:
        return MISSING_API_KEY_MESSAGE

    service = "GitHub 更新源" if is_update else "模型服务"
    if isinstance(exc, httpx.TimeoutException):
        return f"{service}响应超时，请检查网络后重试。"
    if isinstance(exc, httpx.HTTPStatusError):
        errors = _UPDATE_HTTP_ERRORS if is_update else _MODEL_HTTP_ERRORS
        status = exc.response.status_code
        if status in errors:
            return errors[status]
        if 500 <= status < 600:
            return f"{service}暂时不可用，请稍后重试。"
        return f"{service}未能处理请求，请稍后重试。"
    if isinstance(exc, (httpx.RequestError, httpx.InvalidURL)):
        settings = "网络连接、代理和仓库设置" if is_update else "网络连接、代理和 Base URL"
        return f"无法连接到{service}，请检查{settings}后重试。"

    if is_update and isinstance(exc, ValueError):
        return "无法读取 GitHub 更新内容，请确认版本清单和更新文件已正确发布。"
    if isinstance(exc, (json.JSONDecodeError, KeyError, IndexError)) and not is_update:
        return (
            "无法读取模型返回的内容，请稍后重试。"
            "若持续出现，请尝试更换模型或缩短输入。"
        )
    if isinstance(exc, sqlite3.Error):
        return "本地词库操作失败，请确认数据目录可写且词库未被其他程序占用后重试。"
    if isinstance(exc, OSError):
        if is_update:
            return "无法保存更新文件，请确认安装目录可写且文件未被其他程序占用后重试。"
        return "文件或目录操作失败，请检查目标路径是否存在以及当前账户是否有写入权限。"
    if is_update:
        return "更新请求未完成，请检查网络和仓库设置后重试。"
    return "操作未完成，请稍后重试。"


# ---------------------------------------------------------------------------
# 全局样式构建器
# ---------------------------------------------------------------------------
def build_main_stylesheet() -> str:
    """主窗口、设置/更新弹窗与列表卡片共用的全局样式。"""
    p = PALETTE
    f = FONTS
    return f"""
    QMainWindow, QDialog {{
        background-color: {p['bg']};
    }}
    QWidget {{
        color: {p['fg']};
        font-family: {f['sans']};
        font-size: 13px;
    }}
    QLabel {{
        background: transparent;
    }}
    QLabel#AppTitle {{
        font-size: 21px;
        font-weight: 600;
        color: {p['fg']};
    }}
    QLabel#TopStats {{
        font-family: {f['mono']};
        font-size: 12px;
        color: {p['fg_muted']};
    }}
    QLabel#Subtle {{
        color: {p['fg_muted']};
        font-size: 12px;
    }}
    QLabel#SectionTitle {{
        font-size: 13px;
        font-weight: 600;
        color: {p['fg_soft']};
    }}
    QLabel#InfoPanel {{
        background-color: {p['surface_muted']};
        border: 1px solid {p['border']};
        border-radius: 8px;
        padding: 8px 11px;
        color: {p['fg_soft']};
        font-size: 12px;
    }}
    QLabel#EmptyState {{
        color: {p['fg_muted']};
        font-size: 14px;
        padding: 56px 24px;
    }}
    QLabel#ErrorText {{
        color: {p['danger']};
        background-color: {p['danger_soft']};
        border: 1px solid #D9C2C0;
        border-radius: 7px;
        padding: 9px 11px;
    }}

    QPushButton#PageTab {{
        background-color: transparent;
        color: {p['fg_muted']};
        border: none;
        border-radius: 0;
        border-bottom: 3px solid transparent;
        font-size: 17px;
        font-weight: 600;
        padding: 6px 10px 9px;
    }}
    QPushButton#PageTab:hover {{ color: {p['primary']}; }}
    QPushButton#PageTab:checked {{
        color: {p['fg']};
        border-bottom-color: {p['primary']};
    }}
    QPlainTextEdit, QTextBrowser, QListWidget, QTableWidget, QKeySequenceEdit {{
        background: {p['surface']};
        color: {p['fg']};
        border: 1px solid {p['border_strong']};
        border-radius: 7px;
        padding: 6px;
        selection-background-color: {p['accent_soft']};
        selection-color: {p['fg']};
    }}
    QPlainTextEdit:focus, QKeySequenceEdit:focus {{ border-color: {p['focus']}; }}
    QHeaderView::section {{
        background: {p['accent_soft']};
        color: {p['fg_soft']};
        border: none;
        padding: 6px 8px;
        font-weight: 600;
    }}
    QTableWidget::item {{
        border: none;
        border-bottom: 1px solid {p['border']};
        padding: 4px;
    }}
    QTableWidget::item:selected {{
        background: {p['accent_soft']};
        color: {p['fg']};
    }}
    QSplitter::handle {{ background-color: transparent; }}
    QSplitter::handle:hover {{ background-color: {p['border_strong']}; }}
    QFrame#WritingPrompt {{
        background-color: {p['surface']};
        border: 1px solid {p['border']};
        border-radius: 8px;
    }}
    QLabel#BodyText {{ font-size: 15px; color: {p['fg']}; }}
    QLabel#CaptionText {{ font-size: 13px; color: {p['fg_soft']}; }}
    QPlainTextEdit#WritingEditor {{
        padding: 14px;
        font-family: "Segoe UI", "Microsoft YaHei UI", sans-serif;
        font-size: 17px;
        border-color: {p['border']};
    }}
    QPlainTextEdit#WritingEditor:focus {{ border-color: {p['focus']}; }}
    QTextBrowser#TrainingFeedback {{ padding: 12px; font-size: 14px; }}
    QTabWidget::pane {{ border: none; }}
    QTabBar::tab {{
        background: transparent; color: {p['fg_muted']}; padding: 8px 16px;
        border-bottom: 2px solid transparent;
    }}
    QTabBar::tab:selected {{
        color: {p['primary']}; border-bottom: 2px solid {p['primary']}; font-weight: 600;
    }}

    /* ---- 按钮等级：primary / default / ghost / danger ---- */
    QPushButton {{
        background-color: {p['surface']};
        color: {p['fg_soft']};
        border: 1px solid {p['border_strong']};
        border-radius: 6px;
        padding: 5px 12px;
        min-height: 18px;
    }}
    QPushButton:hover {{
        background-color: {p['hover']};
        color: {p['fg']};
    }}
    QPushButton:pressed {{
        background-color: {p['border']};
    }}
    QPushButton:disabled {{
        background-color: {p['surface_muted']};
        color: {p['fg_muted']};
        border-color: {p['border']};
    }}
    QPushButton[variant="primary"] {{
        background-color: {p['primary']};
        color: {p['on_primary']};
        border: 1px solid {p['primary']};
        font-weight: 600;
    }}
    QPushButton[variant="primary"]:hover {{
        background-color: {p['primary_hover']};
        border-color: {p['primary_hover']};
    }}
    QPushButton[variant="default"] {{
        background-color: {p['surface']};
        color: {p['fg_soft']};
        border: 1px solid {p['border_strong']};
    }}
    QPushButton[variant="ghost"] {{
        background-color: transparent;
        color: {p['fg_muted']};
        border: 1px solid transparent;
        padding: 4px 9px;
    }}
    QPushButton[variant="ghost"]:hover {{
        background-color: {p['hover']};
        color: {p['fg']};
        border-color: {p['border']};
    }}
    QPushButton[variant="danger"] {{
        background-color: transparent;
        color: {p['danger']};
        border: 1px solid transparent;
        padding: 4px 9px;
    }}
    QPushButton[variant="danger"]:hover {{
        background-color: {p['danger_soft']};
        border-color: #D9C2C0;
    }}

    /* ---- 过滤条 ---- */
    QFrame#ControlBar {{
        background-color: {p['surface']};
        border: 1px solid {p['border']};
        border-radius: 10px;
    }}
    QPushButton#FilterButton {{
        background-color: transparent;
        color: {p['fg_soft']};
        border: 1px solid transparent;
        border-radius: 6px;
        padding: 4px 8px;
        font-size: 12px;
    }}
    QPushButton#FilterButton:hover {{
        background-color: {p['hover']};
    }}
    QPushButton#FilterButton:checked {{
        background-color: {p['primary']};
        color: {p['on_primary']};
        border-color: {p['primary']};
        font-weight: 600;
    }}
    QPushButton#FilterButton[filterKey="red"]:checked {{
        background-color: {p['red_accent']};
        color: #FAF5F4;
        border-color: {p['red_accent']};
    }}
    QPushButton#FilterButton[filterKey="yellow"]:checked {{
        background-color: {p['yellow_accent']};
        color: #FBF7F0;
        border-color: {p['yellow_accent']};
    }}
    QPushButton#FilterButton[filterKey="blue"]:checked {{
        background-color: {p['blue_accent']};
        color: {p['on_primary']};
        border-color: {p['blue_accent']};
    }}
    QLabel#FilterDot {{
        border-radius: 3px;
        background-color: {p['border_strong']};
    }}
    QLabel#FilterDot[dotColor="red"] {{ background-color: {p['red_accent']}; }}
    QLabel#FilterDot[dotColor="yellow"] {{ background-color: {p['yellow_accent']}; }}
    QLabel#FilterDot[dotColor="blue"] {{ background-color: {p['blue_accent']}; }}

    /* ---- 输入控件 ---- */
    QLineEdit, QComboBox, QSpinBox {{
        background-color: {p['surface']};
        color: {p['fg']};
        border: 1px solid {p['border_strong']};
        border-radius: 6px;
        padding: 5px 8px;
        selection-background-color: {p['accent_soft']};
        selection-color: {p['fg']};
    }}
    QLineEdit:hover, QComboBox:hover, QSpinBox:hover {{
        border-color: {p['fg_muted']};
    }}
    QLineEdit:focus, QComboBox:focus, QSpinBox:focus {{
        border-color: {p['focus']};
    }}
    QLineEdit[mono="true"] {{
        font-family: {f['mono']};
        font-size: 12px;
    }}
    QComboBox QAbstractItemView {{
        background-color: {p['surface']};
        border: 1px solid {p['border_strong']};
        selection-background-color: {p['accent_soft']};
        selection-color: {p['fg']};
        outline: none;
    }}
    QCheckBox {{
        color: {p['fg_soft']};
        spacing: 7px;
    }}
    QCheckBox::indicator {{
        width: 15px;
        height: 15px;
        border: 1px solid {p['border_strong']};
        border-radius: 4px;
        background-color: {p['surface']};
    }}
    QCheckBox::indicator:checked {{
        background-color: {p['primary']};
        border-color: {p['primary']};
    }}
    QFormLayout QLabel {{
        color: {p['fg_soft']};
    }}

    /* ---- 复习卡片 ---- */
    QFrame#VocabCard {{
        background-color: {p['surface']};
        border: 1px solid {p['border']};
        border-left: 4px solid {p['border_strong']};
        border-radius: 10px;
    }}
    QFrame#VocabCard:hover {{
        background-color: #F7F7F4;
        border-color: {p['border_strong']};
    }}
    QFrame#VocabCard[cardColor="blue"] {{
        border-left-color: {p['blue_accent']};
    }}
    QFrame#VocabCard[cardColor="red"] {{
        border-left-color: {p['red_accent']};
    }}
    QFrame#VocabCard[cardColor="yellow"] {{
        border-left-color: {p['yellow_accent']};
    }}
    QLabel#CardTerm {{
        font-size: 19px;
        font-weight: 600;
        color: {p['fg']};
    }}
    QLabel#CardPhonetic {{
        font-size: 12px;
        color: {p['fg_muted']};
    }}
    QLabel#CardType {{
        font-size: 11px;
        color: {p['fg_muted']};
        background-color: {p['surface_muted']};
        border: 1px solid {p['border']};
        border-radius: 4px;
        padding: 1px 6px;
    }}
    QLabel#CardReturned {{
        font-size: 11px;
        color: {p['yellow_accent']};
        background-color: {p['yellow_tag_bg']};
        border: 1px solid #D8C6A4;
        border-radius: 4px;
        padding: 1px 6px;
    }}
    QLabel#CardStatus {{
        font-size: 11px;
        font-weight: 600;
        border-radius: 9px;
        padding: 2px 8px;
        background-color: {p['blue_tag_bg']};
        color: {p['blue_accent']};
    }}
    QLabel#CardStatus[statusTone="red"] {{
        background-color: {p['red_tag_bg']};
        color: {p['red_accent']};
    }}
    QLabel#CardStatus[statusTone="yellow"] {{
        background-color: {p['yellow_tag_bg']};
        color: {p['yellow_accent']};
    }}
    QLabel#CardMeanings {{
        font-size: 14px;
        color: {p['fg_soft']};
    }}
    QLabel#CardStats {{
        font-family: {f['mono']};
        font-size: 11px;
        color: {p['fg_muted']};
    }}
    QLabel#CardHint {{
        font-size: 11px;
        color: {p['fg_muted']};
    }}
    QPushButton#CardDanger:hover {{
        background-color: {p['danger_soft']};
        color: {p['danger']};
        border-color: #D9C2C0;
    }}
    QFrame#SentenceFrame {{
        background-color: {p['surface_muted']};
        border: 1px solid {p['border']};
        border-radius: 8px;
    }}
    QLabel#SentenceBlock {{
        background-color: {p['surface']};
        border: 1px solid {p['border']};
        border-radius: 6px;
        padding: 7px 9px;
        font-size: 12px;
        color: {p['fg_soft']};
    }}

    /* ---- 滚动区 ---- */
    QScrollArea {{
        border: none;
        background: transparent;
    }}
    QWidget#CardsCanvas {{
        background: transparent;
    }}
    QScrollBar:vertical {{
        background: transparent;
        width: 10px;
        margin: 2px 0 2px 0;
    }}
    QScrollBar::handle:vertical {{
        background-color: {p['border_strong']};
        border-radius: 5px;
        min-height: 28px;
    }}
    QScrollBar::handle:vertical:hover {{
        background-color: {p['fg_muted']};
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
        height: 0;
    }}
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
        background: transparent;
    }}
    QScrollBar:horizontal {{
        height: 8px;
        background: transparent;
    }}
    QScrollBar::handle:horizontal {{
        background-color: {p['border_strong']};
        border-radius: 4px;
    }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
        width: 0;
    }}

    QToolTip {{
        background-color: {p['surface']};
        color: {p['fg_soft']};
        border: 1px solid {p['border_strong']};
        padding: 4px 7px;
    }}
    QMenu {{
        background-color: {p['surface']};
        color: {p['fg']};
        border: 1px solid {p['border_strong']};
        padding: 4px;
    }}
    QMenu::item {{
        padding: 5px 18px;
        border-radius: 4px;
    }}
    QMenu::item:selected {{
        background-color: {p['accent_soft']};
    }}
    QMenu::separator {{
        height: 1px;
        background-color: {p['border']};
        margin: 4px 6px;
    }}
    """


def build_dialog_stylesheet() -> str:
    """设置、更新与模拟划词弹窗的样式（复用主表并补充对话框细节）。"""
    p = PALETTE
    return build_main_stylesheet() + f"""
    QDialog {{
        background-color: {p['bg']};
    }}
    QFrame#DialogPanel {{
        background-color: {p['surface']};
        border: 1px solid {p['border']};
        border-radius: 10px;
    }}
    QLabel#DialogStatus {{
        background-color: {p['surface']};
        border: 1px solid {p['border']};
        border-radius: 8px;
        padding: 10px 12px;
        color: {p['fg_soft']};
    }}
    """


def build_popup_stylesheet() -> str:
    """悬浮翻译 / 纠错气泡窗样式。"""
    p = PALETTE
    f = FONTS
    return f"""
    QFrame#PopupCard {{
        background-color: {p['surface']};
        border: 1px solid {p['border_strong']};
        border-radius: 12px;
    }}
    QFrame#PopupCard[popupMode="correction"] {{
        background-color: #FDFAF7;
        border-color: {p['corr_border']};
    }}
    QLabel {{
        background: transparent;
        color: {p['fg']};
        font-family: {f['sans']};
    }}
    QLabel#PopupTitle {{
        font-size: 17px;
        font-weight: 600;
        color: {p['fg']};
    }}
    QLabel#PopupBadge {{
        font-size: 11px;
        font-weight: 600;
        padding: 2px 8px;
        border-radius: 8px;
        background-color: {p['surface_muted']};
        color: {p['fg_muted']};
        border: 1px solid {p['border']};
    }}
    QLabel#PopupBadge[badge="info"] {{
        background-color: {p['blue_tag_bg']};
        color: {p['blue_accent']};
        border-color: #C9D5E0;
    }}
    QLabel#PopupBadge[badge="warning"] {{
        background-color: {p['yellow_tag_bg']};
        color: {p['yellow_accent']};
        border-color: #D8C6A4;
    }}
    QLabel#PopupBadge[badge="danger"] {{
        background-color: {p['danger_soft']};
        color: {p['danger']};
        border-color: #D9C2C0;
    }}
    QLabel#PopupBadge[badge="correction"] {{
        background-color: {p['corr_soft']};
        color: {p['corr_accent']};
        border-color: {p['corr_border']};
    }}
    QLabel#PopupPhonetic {{
        font-size: 12px;
        color: {p['fg_muted']};
    }}
    QLabel#PopupWarning {{
        background-color: {p['warning_soft']};
        color: #6E5931;
        border: 1px solid #D8C6A4;
        border-radius: 6px;
        padding: 6px 9px;
        font-size: 12px;
    }}
    QLabel#PopupBody {{
        font-size: 13px;
        color: {p['fg']};
    }}
    QPushButton#PopupClose {{
        background: transparent;
        color: {p['fg_muted']};
        border: none;
        border-radius: 5px;
        padding: 1px 6px;
        font-size: 16px;
    }}
    QPushButton#PopupClose:hover {{
        background-color: {p['hover']};
        color: {p['danger']};
    }}
    QPushButton#PopupCopy {{
        background: transparent;
        color: {p['fg_muted']};
        border: 1px solid {p['border']};
        border-radius: 6px;
        padding: 3px 8px;
        font-size: 11px;
    }}
    QPushButton#PopupCopy:hover {{
        background-color: {p['hover']};
        color: {p['fg']};
    }}
    QPushButton#PopupAction {{
        background-color: {p['surface_muted']};
        color: {p['fg_soft']};
        border: 1px solid {p['border_strong']};
        border-radius: 6px;
        padding: 3px 10px;
        font-size: 12px;
    }}
    QPushButton#PopupAction:hover {{
        background-color: {p['hover']};
    }}
    QPushButton#PopupSettings {{
        background-color: {p['primary']};
        color: {p['on_primary']};
        border: 1px solid {p['primary']};
        border-radius: 6px;
        padding: 6px 12px;
        font-size: 12px;
        font-weight: 600;
    }}
    QPushButton#PopupSettings:hover {{
        background-color: {p['primary_hover']};
        border-color: {p['primary_hover']};
    }}
    """
