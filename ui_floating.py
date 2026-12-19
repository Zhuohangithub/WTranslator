import ctypes
import html
import math
from pathlib import Path
import re
import sys
import time
from typing import Callable, Optional

from PySide6.QtCore import QObject, QPoint, QRect, Qt, QThread, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

import win32con
import win32gui

# OTA 兼容：旧版 main.py 热加载本模块时，确保新增根目录模块可被导入。
_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

from async_tasks import TaskRunner
from config import load_config, subscribe_config_changed
from windows_selection import (
    Probe, ProbeWorker, SelectionHotkey, foreign_window, UPGRADE_HELP,
)
from extractor import (
    SelectionContext,
    capture_selection,
    make_context,
    has_word_selection_fast,
    is_word_foreground,
)
from llm_service import TranslationResult, process_selection
from storage import VocabStorage
from ui_theme import (
    PALETTE,
    POPUP_BADGE_META,
    build_popup_stylesheet,
    format_user_error,
    repolish,
)


def _set_no_activate(hwnd: int) -> None:
    """设置窗口为 WS_EX_NOACTIVATE，点击悬浮图标时绝不抢夺原窗口（如 Word）的焦点与选区。"""
    try:
        ex_style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        win32gui.SetWindowLong(
            hwnd,
            win32con.GWL_EXSTYLE,
            ex_style | win32con.WS_EX_NOACTIVATE | win32con.WS_EX_TOOLWINDOW,
        )
    except Exception:
        pass


class TranslationWorker(QThread):
    """后台异步执行 AI 查询与数据库存储（或纠错分析），避免阻塞界面。

    保留该类以兼容既有导入接口；新代码统一使用 async_tasks.TaskRunner，
    以便快速连点时只让最新请求的结果生效。
    """

    finished_result = Signal(object)

    def __init__(
        self,
        ctx: SelectionContext,
        storage: VocabStorage,
        cfg: dict,
        parent: Optional[QWidget] = None,
        mode: str = "translate",
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.storage = storage
        self.cfg = cfg
        self.mode = mode

    def run(self) -> None:
        result = process_selection(self.ctx, self.storage, self.cfg, mode=self.mode)
        self.finished_result.emit(result)


class FloatingTIcon(QWidget):
    """
    划词后浮现的双按钮半透明悬浮框：
    - 左侧（岩板灰蓝半透明框 'T'）：点击触发查词翻译与生词入库；
    - 右侧（暖陶灰橙半透明框 'C'）：点击触发纠错模式（自动识别所在句子、
      判断是否合适并给出可替代词，不入单词本）。
    """

    clicked = Signal(QPoint)
    correction_clicked = Signal(QPoint)

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self.setFixedSize(74, 36)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hovered = False
        self._hovered_part: Optional[str] = None  # 'translate' | 'correction' | None
        self._base_opacity = 0.78

        self._left_rect = QRect(2, 2, 32, 32)
        self._right_rect = QRect(40, 2, 32, 32)

        self._auto_hide_timer = QTimer(self)
        self._auto_hide_timer.setSingleShot(True)
        self._auto_hide_timer.timeout.connect(self.hide)

    def show_near(self, global_pos: QPoint, opacity: float = 0.78) -> None:
        self._base_opacity = max(0.35, min(0.95, opacity))
        self._hovered_part = None
        self.setWindowOpacity(self._base_opacity)
        # 偏移到鼠标右下方 14px，不遮挡正选中的文字
        target = QPoint(global_pos.x() + 14, global_pos.y() + 14)
        screen = QApplication.screenAt(global_pos)
        if screen:
            area = screen.availableGeometry()
            if target.x() + self.width() > area.right():
                target.setX(global_pos.x() - self.width() - 12)
            if target.y() + self.height() > area.bottom():
                target.setY(global_pos.y() - self.height() - 12)
            target.setX(max(area.left(), target.x()))
            target.setY(max(area.top(), target.y()))
        self.move(target)
        self.show()
        _set_no_activate(int(self.winId()))
        self._auto_hide_timer.start(4500)
        self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.setWindowOpacity(0.98)
        self._auto_hide_timer.stop()
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self._hovered_part = None
        self.setWindowOpacity(self._base_opacity)
        self._auto_hide_timer.start(2500)
        self.update()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event) -> None:
        pt = event.position().toPoint()
        if self._right_rect.contains(pt):
            new_part = "correction"
        elif self._left_rect.contains(pt):
            new_part = "translate"
        else:
            new_part = None
        if new_part != self._hovered_part:
            self._hovered_part = new_part
            self.update()
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pt = event.position().toPoint()
            pos = self.pos()
            self.hide()
            if self._right_rect.contains(pt) or pt.x() >= 37:
                self.correction_clicked.emit(pos)
            else:
                self.clicked.emit(pos)
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        font = QFont("Georgia", 15, QFont.Weight.Bold)
        painter.setFont(font)

        # 1. 左侧：岩板灰蓝半透明框 ('T' 翻译模式)
        left_path = QPainterPath()
        left_path.addRoundedRect(self._left_rect, 9, 9)
        left_hover = self._hovered and (self._hovered_part in (None, "translate"))
        left_bg = (
            QColor(52, 71, 90, 242) if left_hover else QColor(63, 85, 107, 222)
        )
        painter.fillPath(left_path, left_bg)
        painter.setPen(QPen(QColor(168, 184, 200, 175), 1.4))
        painter.drawPath(left_path)
        painter.setPen(QColor(248, 249, 250))
        painter.drawText(self._left_rect, Qt.AlignmentFlag.AlignCenter, "T")

        # 2. 右侧：暖陶灰橙半透明框 ('C' 纠错模式)
        right_path = QPainterPath()
        right_path.addRoundedRect(self._right_rect, 9, 9)
        right_hover = self._hovered and (self._hovered_part == "correction")
        right_bg = (
            QColor(138, 77, 44, 242) if right_hover else QColor(158, 91, 54, 222)
        )
        painter.fillPath(right_path, right_bg)
        painter.setPen(QPen(QColor(214, 176, 150, 175), 1.4))
        painter.drawPath(right_path)
        painter.setPen(QColor(250, 246, 242))
        painter.drawText(self._right_rect, Qt.AlignmentFlag.AlignCenter, "C")


def _highlight_html(sentence: str, term: str) -> str:
    escaped_sent = html.escape(sentence)
    escaped_term = html.escape(term.strip())
    if not escaped_term:
        return escaped_sent
    pattern = re.compile(re.escape(escaped_term), re.IGNORECASE)
    return pattern.sub(
        lambda m: (
            f"<b style='color:{PALETTE['primary']}; background:{PALETTE['accent_soft']}; "
            f"padding:0 3px; border-radius:3px;'>{m.group(0)}</b>"
        ),
        escaped_sent,
    )


class TranslationPopup(QWidget):
    """点击 'T' 图标后展示的翻译结果悬浮卡片。"""

    vocab_updated = Signal()
    open_settings_requested = Signal()

    def __init__(self, on_open_review: Optional[Callable[[], None]] = None) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet(build_popup_stylesheet())
        self.on_open_review = on_open_review
        self._drag_offset: Optional[QPoint] = None
        self._copy_text = ""

        self.setMinimumWidth(380)
        self.setMaximumWidth(520)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)

        self.card = QFrame(self)
        self.card.setObjectName("PopupCard")
        self.card.setProperty("popupMode", "translate")
        outer.addWidget(self.card)

        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(16, 12, 16, 14)
        card_layout.setSpacing(8)

        # 顶部标题栏
        top_bar = QHBoxLayout()
        top_bar.setSpacing(6)

        self.title_lbl = QLabel("WTranslator")
        self.title_lbl.setObjectName("PopupTitle")
        self.title_lbl.setWordWrap(True)
        self.title_lbl.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        top_bar.addWidget(self.title_lbl, 1)

        self.badge_lbl = QLabel("")
        self.badge_lbl.setObjectName("PopupBadge")
        self.badge_lbl.setProperty("badge", "muted")
        top_bar.addWidget(self.badge_lbl)

        self.copy_btn = QPushButton("复制")
        self.copy_btn.setObjectName("PopupCopy")
        self.copy_btn.setProperty("variant", "ghost")
        self.copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_btn.setToolTip("复制当前译文或核心释义")
        self.copy_btn.clicked.connect(self._copy_current)
        self.copy_btn.hide()
        top_bar.addWidget(self.copy_btn)

        if self.on_open_review:
            review_btn = QPushButton("复习本")
            review_btn.setObjectName("PopupAction")
            review_btn.setProperty("variant", "default")
            review_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            review_btn.clicked.connect(self.on_open_review)
            top_bar.addWidget(review_btn)

        close_btn = QPushButton("×")
        close_btn.setObjectName("PopupClose")
        close_btn.setProperty("variant", "ghost")
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.hide)
        top_bar.addWidget(close_btn)

        card_layout.addLayout(top_bar)

        # 音标行
        self.phonetic_lbl = QLabel("")
        self.phonetic_lbl.setObjectName("PopupPhonetic")
        card_layout.addWidget(self.phonetic_lbl)

        # 超出句子词数上限提示框
        self.warning_lbl = QLabel("")
        self.warning_lbl.setObjectName("PopupWarning")
        self.warning_lbl.setWordWrap(True)
        self.warning_lbl.hide()
        card_layout.addWidget(self.warning_lbl)

        # 释义与语境正文区
        self.body_lbl = QLabel("")
        self.body_lbl.setObjectName("PopupBody")
        self.body_lbl.setWordWrap(True)
        self.body_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.body_lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        card_layout.addWidget(self.body_lbl)

        # 未配置 API Key 时的原地设置入口（默认隐藏）
        self.settings_btn = QPushButton("配置模型服务")
        self.settings_btn.setObjectName("PopupSettings")
        self.settings_btn.setProperty("variant", "primary")
        self.settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.settings_btn.clicked.connect(self._on_settings_clicked)
        self.settings_btn.hide()
        card_layout.addWidget(self.settings_btn, 0, Qt.AlignmentFlag.AlignLeft)

        # Esc 关闭：气泡窗或任一子控件获得焦点时均生效
        self._esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._esc_shortcut.activated.connect(self.hide)

        self._copy_timer = QTimer(self)
        self._copy_timer.setSingleShot(True)
        self._copy_timer.timeout.connect(lambda: self.copy_btn.setText("复制"))

    # ------------------------------------------------------------------
    # 主题与徽章
    # ------------------------------------------------------------------
    def _apply_card_theme(self, is_correction: bool) -> None:
        self.card.setProperty(
            "popupMode", "correction" if is_correction else "translate"
        )
        repolish(self.card)

    def _set_badge(self, key: str) -> None:
        text, tone = POPUP_BADGE_META.get(key, ("", "muted"))
        self.badge_lbl.setText(text)
        self.badge_lbl.setProperty("badge", tone)
        self.badge_lbl.setVisible(bool(text))
        repolish(self.badge_lbl)

    # ------------------------------------------------------------------
    # 加载与渲染
    # ------------------------------------------------------------------
    def show_loading(
        self, pos: QPoint, ctx: SelectionContext, mode: str = "translate"
    ) -> None:
        is_corr = mode == "correction"
        self._apply_card_theme(is_corr)
        self._copy_text = ""
        self.copy_btn.hide()
        self.settings_btn.hide()
        self.title_lbl.setText(ctx.selected_text[:60])

        if is_corr:
            self._set_badge("correction_loading")
            self.phonetic_lbl.hide()
            self.warning_lbl.hide()
            self.body_lbl.setText("正在识别所在句子并评估用词与可替代词，请稍候...")
        else:
            self._set_badge("loading")
            self.phonetic_lbl.hide()

            if ctx.sentence_over_limit:
                self.warning_lbl.setText(
                    f"所在句子超出词数上限（当前 {ctx.sentence_word_count} 词 > 上限 "
                    f"{ctx.sentence_limit} 词），本次未向 AI 发送上下文句子。"
                )
                self.warning_lbl.show()
            else:
                self.warning_lbl.hide()

            self.body_lbl.setText("正在请求 AI 解析中，请稍候...")

        self.adjustSize()
        self._place_within_screen(pos)
        self.show()
        self.raise_()

    def render_result(self, res: TranslationResult) -> None:
        self.title_lbl.setText(res.term[:80])
        if res.missing_api_key:
            self._render_missing_key(res)
            return

        if res.mode == "error":
            self._apply_card_theme(False)
            self._set_badge("error")
            self.phonetic_lbl.hide()
            self.warning_lbl.hide()
            self.copy_btn.hide()
            self.settings_btn.hide()
            message = html.escape(
                res.error_msg or "请求未完成，请稍后重试；若持续失败，请检查网络与接口设置。"
            )
            self.body_lbl.setText(
                f"<div style='background:{PALETTE['danger_soft']}; color:{PALETTE['danger']}; "
                f"border:1px solid #D9C2C0; border-radius:6px; padding:9px 11px;'>"
                f"{message}</div>"
            )
            self._copy_text = res.error_msg or ""
            self._fit_to_content()
            return

        # 纠错模式专属渲染（不存入单词本）
        if res.mode == "correction":
            self._apply_card_theme(True)
            self._set_badge("correction")
            self.phonetic_lbl.hide()
            self.warning_lbl.hide()
            self.settings_btn.hide()
            self.body_lbl.setText(self._build_correction_html(res))
            self._copy_text = self._build_correction_text(res)
            self.copy_btn.setText("复制")
            self.copy_btn.show()
            self._fit_to_content()
            return

        self._apply_card_theme(False)
        self.settings_btn.hide()

        if res.just_resurrected:
            self._set_badge("resurrected")
        elif res.is_incremental:
            self._set_badge("incremental")
        elif res.mode == "word":
            self._set_badge("word")
        elif res.mode == "phrase":
            self._set_badge("phrase")
        elif res.mode == "phrase_non_fixed":
            self._set_badge("non_fixed")
        else:
            self._set_badge("sentence")

        if res.phonetic:
            self.phonetic_lbl.setText(res.phonetic)
            self.phonetic_lbl.show()
        else:
            self.phonetic_lbl.hide()

        if res.sentence_over_limit:
            self.warning_lbl.setText(
                f"所在句子超出词数上限（当前 {res.sentence_word_count} 词 > 上限 "
                f"{res.sentence_limit} 词），未发送句子，仅展示词条释义。"
            )
            self.warning_lbl.show()
        else:
            self.warning_lbl.hide()

        self.body_lbl.setText(self._build_translation_html(res))
        self._copy_text = self._build_translation_text(res)
        self.copy_btn.setText("复制")
        self.copy_btn.show()
        self._fit_to_content()

        if res.stored:
            self.vocab_updated.emit()

    def _render_missing_key(self, res: TranslationResult) -> None:
        self._apply_card_theme(False)
        self._set_badge("missing_key")
        self.phonetic_lbl.hide()
        self.warning_lbl.hide()
        self.copy_btn.hide()
        self.settings_btn.show()
        message = html.escape(res.error_msg or "")
        self.body_lbl.setText(
            f"<div style='background:{PALETTE['accent_soft']}; "
            f"border-left:3px solid {PALETTE['primary']}; border-radius:5px; "
            f"padding:9px 11px; color:{PALETTE['fg_soft']};'>"
            f"{message}</div>"
        )
        self._copy_text = res.error_msg or ""
        self._fit_to_content()

    def _build_translation_html(self, res: TranslationResult) -> str:
        if res.mode in ("sentence", "phrase_non_fixed"):
            return (
                f"<div style='font-size:14px; color:{PALETTE['fg']}; margin-top:2px;'>"
                f"{html.escape(res.direct_translation)}</div>"
            )

        parts: list[str] = []
        # 单词展示【词性 + 释义】，短语仅展示【释义（无词性）】
        if res.meanings:
            meaning_lines = []
            for item in res.meanings:
                pos = str(item.get("pos") or "").strip()
                meaning = html.escape(str(item.get("meaning") or ""))
                if pos and res.mode == "word":
                    meaning_lines.append(
                        f"<div style='margin-bottom:3px;'>"
                        f"<span style='background:{PALETTE['blue_tag_bg']}; "
                        f"color:{PALETTE['primary']}; padding:1px 5px; border-radius:4px; "
                        f"font-weight:600; font-size:12px;'>{html.escape(pos)}</span> "
                        f"<span>{meaning}</span></div>"
                    )
                else:
                    meaning_lines.append(
                        f"<div style='margin-bottom:3px; font-weight:500;'>• {meaning}</div>"
                    )
            parts.append("".join(meaning_lines))

        if res.context_usage:
            parts.append(
                f"<div style='margin-top:8px; padding:7px 9px; "
                f"background:{PALETTE['accent_soft']}; "
                f"border-left:3px solid {PALETTE['primary']}; border-radius:4px;'>"
                f"<b style='color:{PALETTE['primary']};'>句中用法：</b>"
                f"{html.escape(res.context_usage)}</div>"
            )
        if res.sentence:
            parts.append(
                f"<div style='margin-top:6px; padding:6px 9px; "
                f"background:{PALETTE['surface_muted']}; border-radius:4px; "
                f"font-size:12px; color:{PALETTE['fg_soft']};'>"
                f"<div><b>原句：</b>{html.escape(res.sentence)}</div>"
                + (
                    f"<div style='margin-top:3px; color:{PALETTE['fg_muted']};'>"
                    f"<b>译文：</b>{html.escape(res.sentence_translation)}</div>"
                    if res.sentence_translation
                    else ""
                )
                + "</div>"
            )
        return "".join(parts) or "无返回内容"

    def _build_translation_text(self, res: TranslationResult) -> str:
        if res.mode in ("sentence", "phrase_non_fixed"):
            return res.direct_translation
        lines = [res.term]
        if res.phonetic:
            lines.append(res.phonetic)
        for item in res.meanings:
            pos = str(item.get("pos") or "").strip()
            meaning = str(item.get("meaning") or "").strip()
            lines.append(f"{pos} {meaning}".strip())
        if res.context_usage:
            lines.append(f"句中用法：{res.context_usage}")
        if res.sentence:
            lines.append(f"原句：{res.sentence}")
        if res.sentence_translation:
            lines.append(f"译文：{res.sentence_translation}")
        return "\n".join(line for line in lines if line)

    def _build_correction_html(self, res: TranslationResult) -> str:
        parts: list[str] = []
        verdict_text = html.escape(
            res.verdict or ("使用合适" if res.is_appropriate else "使用欠佳 / 建议替换")
        )
        analysis_text = html.escape(res.correction_analysis or "")
        if res.is_appropriate:
            v_bg = PALETTE["success_soft"]
            v_border = PALETTE["success"]
            v_fg = PALETTE["success"]
            v_icon = "✓"
        else:
            v_bg = PALETTE["danger_soft"]
            v_border = PALETTE["red_accent"]
            v_fg = PALETTE["red_accent"]
            v_icon = "⚠"

        parts.append(
            f"<div style='margin-top:4px; padding:8px 10px; background:{v_bg}; "
            f"border-left:3px solid {v_border}; border-radius:5px;'>"
            f"<div style='font-weight:600; color:{v_fg}; font-size:13px;'>"
            f"{v_icon} 用词评估：{verdict_text}</div>"
            + (
                f"<div style='margin-top:4px; color:{PALETTE['fg_soft']}; "
                f"font-size:12.5px;'>{analysis_text}</div>"
                if analysis_text
                else ""
            )
            + "</div>"
        )

        alt_lines = []
        for item in res.alternatives or []:
            word = html.escape(str(item.get("word") or "").strip())
            meaning = html.escape(str(item.get("meaning") or "").strip())
            if not word:
                continue
            if meaning:
                alt_lines.append(
                    f"<div style='margin-top:4px;'>"
                    f"<span style='background:{PALETTE['corr_soft']}; "
                    f"color:{PALETTE['corr_accent']}; padding:1px 6px; border-radius:4px; "
                    f"font-weight:600; font-size:12.5px;'>{word}</span> "
                    f"<span style='color:{PALETTE['fg_soft']}; font-size:12.5px;'>"
                    f"{meaning}</span></div>"
                )
            else:
                alt_lines.append(
                    f"<div style='margin-top:4px;'>"
                    f"<span style='background:{PALETTE['corr_soft']}; "
                    f"color:{PALETTE['corr_accent']}; padding:1px 6px; border-radius:4px; "
                    f"font-weight:600; font-size:12.5px;'>{word}</span></div>"
                )
        if alt_lines:
            parts.append(
                f"<div style='margin-top:8px; padding:7px 10px; "
                f"background:{PALETTE['corr_soft']}; "
                f"border:1px solid {PALETTE['corr_border']}; border-radius:5px;'>"
                f"<div style='font-weight:600; color:{PALETTE['corr_accent']}; "
                f"font-size:12.5px;'>可替代词推荐：</div>"
                f"{''.join(alt_lines)}</div>"
            )

        if res.sentence:
            parts.append(
                f"<div style='margin-top:8px; padding:6px 9px; "
                f"background:{PALETTE['surface_muted']}; border-radius:4px; "
                f"font-size:12px; color:{PALETTE['fg_soft']};'>"
                f"<div><b>识别原句：</b>{_highlight_html(res.sentence, res.term)}</div>"
                + (
                    f"<div style='margin-top:3px; color:{PALETTE['fg_muted']};'>"
                    f"<b>参考译文：</b>{html.escape(res.sentence_translation)}</div>"
                    if res.sentence_translation
                    else ""
                )
                + "</div>"
            )
        return "".join(parts) or "无返回内容"

    def _build_correction_text(self, res: TranslationResult) -> str:
        lines = [f"用词评估：{res.verdict}"]
        if res.correction_analysis:
            lines.append(res.correction_analysis)
        for item in res.alternatives or []:
            word = str(item.get("word") or "").strip()
            meaning = str(item.get("meaning") or "").strip()
            if word:
                lines.append(f"可替代词：{word} {meaning}".rstrip())
        if res.sentence:
            lines.append(f"识别原句：{res.sentence}")
        if res.sentence_translation:
            lines.append(f"参考译文：{res.sentence_translation}")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 操作
    # ------------------------------------------------------------------
    def _on_settings_clicked(self) -> None:
        self.hide()
        self.open_settings_requested.emit()

    def _copy_current(self) -> None:
        if not self._copy_text:
            return
        QApplication.clipboard().setText(self._copy_text)
        self.copy_btn.setText("已复制")
        self._copy_timer.start(1200)

    def _fit_to_content(self) -> None:
        """内容变化后重新计算尺寸，并把窗口钳回当前屏幕可视区域。"""
        self.adjustSize()
        self._place_within_screen(self.pos())

    def _place_within_screen(self, pos: QPoint) -> None:
        screen = QApplication.screenAt(pos) or QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        x = min(max(avail.left() + 10, pos.x()), avail.right() - self.width() - 10)
        y = min(max(avail.top() + 10, pos.y()), avail.bottom() - self.height() - 10)
        self.move(x, y)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = (
                event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            )
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(event)


class SelectionCoordinator(QObject):
    """手势探测、快捷键与选区生命周期。只在点击 T/C 后调用模型。"""

    notice = Signal(str)

    def __init__(
        self,
        storage: VocabStorage,
        on_open_review: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__()
        self.storage = storage
        self.t_icon = FloatingTIcon()
        self.popup = TranslationPopup(on_open_review=on_open_review)
        self.t_icon.clicked.connect(self._on_t_icon_clicked)
        self.t_icon.correction_clicked.connect(self._on_correction_icon_clicked)

        self.task_runner = TaskRunner()
        self._was_lbutton_down = False
        self._down_pos = QPoint(0, 0)
        self._down_time = 0.0
        self._last_click_time = 0.0
        self._last_click_pos = QPoint(0, 0)

        self._serial = 0
        self._worker = None
        self._snapshot = None
        self._source_hwnd = 0
        self._global = False
        self._hotkey = SelectionHotkey(self._manual_probe)
        self._unsubscribe = subscribe_config_changed(self.configure)
        self.configure(load_config())

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(35)
        self._poll_timer.timeout.connect(self._poll_mouse_state)
        self._poll_timer.start()

    def _is_point_in_widget(self, pt: QPoint, widget: QWidget) -> bool:
        return widget.isVisible() and widget.frameGeometry().contains(pt)

    def _poll_mouse_state(self) -> None:
        state = ctypes.windll.user32.GetAsyncKeyState(0x01)  # VK_LBUTTON
        is_down = (state & 0x8000) != 0

        # 鼠标既未按下、此前也未按下：无需查询 QCursor 或做窗口几何运算。
        if not is_down and not self._was_lbutton_down:
            return

        cur_pos = QCursor.pos()
        now = time.time()

        # 鼠标刚按下
        if is_down and not self._was_lbutton_down:
            self._was_lbutton_down = True
            self._down_pos = cur_pos
            self._down_time = now

            if not self._is_point_in_widget(cur_pos, self.t_icon):
                self._invalidate()

            # 如果点击在 T 图标或弹窗外部，自动收起
            if self.t_icon.isVisible() and not self._is_point_in_widget(
                cur_pos, self.t_icon
            ):
                self.t_icon.hide()
            if (
                self.popup.isVisible()
                and not self._is_point_in_widget(cur_pos, self.popup)
                and not self._is_point_in_widget(cur_pos, self.t_icon)
            ):
                self.popup.hide()
            return

        # 鼠标刚松开
        if not is_down and self._was_lbutton_down:
            self._was_lbutton_down = False

            # 如果点击在自身悬浮窗上，不触发重新弹出 T 图标
            if self._is_point_in_widget(cur_pos, self.t_icon) or self._is_point_in_widget(
                cur_pos, self.popup
            ):
                return

            dx = cur_pos.x() - self._down_pos.x()
            dy = cur_pos.y() - self._down_pos.y()
            drag_dist = math.hypot(dx, dy)
            hold_dur = now - self._down_time

            is_drag_select = drag_dist >= 5 and hold_dur >= 0.03
            is_double_click = (
                (now - self._last_click_time) <= 0.42
                and math.hypot(
                    cur_pos.x() - self._last_click_pos.x(),
                    cur_pos.y() - self._last_click_pos.y(),
                )
                <= 10
            )

            self._last_click_time = now
            self._last_click_pos = cur_pos

            if not (is_drag_select or is_double_click):
                return

            hwnd, token = foreign_window(), self._serial
            if hwnd:
                QTimer.singleShot(45, lambda: self._try_show_t_icon(cur_pos, hwnd, token))

    def _invalidate(self):
        self._serial += 1
        self._snapshot = None
        self._source_hwnd = 0
        if self._worker:
            self._worker.latest = self._serial
        self.t_icon.hide()

    def configure(self, cfg):
        self._invalidate()
        self._global = bool(cfg.get("global_mode"))
        if not self._global and self._worker:
            self._worker.stop()
            self._worker = None
        if self._global and self._worker is None:
            try:
                worker = ProbeWorker()
                self._worker = worker
                worker.ready.connect(self._on_probe)
                worker.failed.connect(self._probe_failed)
                worker.thread.start()
            except Exception:
                QTimer.singleShot(0, lambda: self.notice.emit(UPGRADE_HELP))
        try:
            self._hotkey.configure(cfg.get("selection_hotkey", "Ctrl+Alt+T") if self._global else None)
        except ValueError as exc:
            QTimer.singleShot(0, lambda msg=str(exc): self.notice.emit(msg))

    def _probe_failed(self, message):
        if self.sender() is self._worker:
            self._worker = None
            self.notice.emit(message)

    def _manual_probe(self):
        self._invalidate()
        self._try_show_t_icon(QCursor.pos(), foreign_window(), self._serial, True)

    def _try_show_t_icon(self, pos, hwnd, token, manual=False):
        if not hwnd or hwnd != foreign_window() or token != self._serial:
            return
        if is_word_foreground() and has_word_selection_fast():
            self._source_hwnd = hwnd
            self.t_icon.show_near(pos, float(load_config().get("icon_opacity", 0.78)))
            return
        if self._global and self._worker:
            self._worker.submit(Probe(token, hwnd, win32gui.GetCursorPos(), pos,
                                      manual, int(self.t_icon.winId())))
        elif manual:
            self.notice.emit(UPGRADE_HELP)

    def _on_probe(self, request, data, error):
        if (not self._global or request.token != self._serial
                or request.hwnd != foreign_window()):
            return
        if not data:
            if request.manual and error:
                self.notice.emit(error)
            return
        self._source_hwnd, self._snapshot = request.hwnd, data
        self.t_icon.show_near(request.pos, float(load_config().get("icon_opacity", 0.78)))

    def _handle_capture(self, icon_pos: QPoint, mode: str) -> None:
        if not self._source_hwnd or self._source_hwnd != foreign_window():
            self._invalidate()
            return
        cfg = load_config()
        limit = int(cfg.get("sentence_word_limit", 50))
        data = self._snapshot
        self._invalidate()
        if data:
            selected, sentence, source = data
            ctx = make_context((selected, sentence), source, limit, mode == "correction")
        else:
            ctx = capture_selection(limit, for_correction=(mode == "correction"))
        if ctx and ctx.selected_text.strip():
            self.popup.show_loading(icon_pos, ctx, mode=mode)
            self._schedule_process(ctx, mode, cfg)

    def _on_t_icon_clicked(self, icon_pos: QPoint) -> None:
        self._handle_capture(icon_pos, "translate")

    def _on_correction_icon_clicked(self, icon_pos: QPoint) -> None:
        self._handle_capture(icon_pos, "correction")

    def _schedule_process(
        self,
        ctx: SelectionContext,
        mode: str,
        cfg: Optional[dict] = None,
    ) -> None:
        active_cfg = dict(cfg or load_config())
        path = self.storage.db_path.resolve()

        def _work() -> TranslationResult:
            local = VocabStorage(path)
            try:
                return process_selection(ctx, local, active_cfg, mode=mode)
            finally:
                local.close()

        def _show(result):
            if self.storage.db_path.resolve() == path:
                self.popup.render_result(result)

        self.task_runner.run_latest(
            _work,
            _show,
            lambda exc: self._render_task_error(ctx, active_cfg, exc),
        )

    def _render_task_error(
        self,
        ctx: SelectionContext,
        cfg: dict,
        exc: Exception,
    ) -> None:
        self.popup.render_result(
            TranslationResult(
                mode="error",
                term=ctx.selected_text,
                error_msg=format_user_error(exc),
                stored=False,
                missing_api_key=not str(cfg.get("api_key", "") or "").strip(),
            )
        )

    def process_context(
        self,
        ctx: SelectionContext,
        mode: str = "translate",
        pos: Optional[QPoint] = None,
    ) -> None:
        """供『模拟划词』与主入口复用的统一查词调度。"""
        if ctx is None or not ctx.selected_text.strip():
            return
        target_pos = pos or QCursor.pos()
        self.popup.show_loading(target_pos, ctx, mode=mode)
        self._schedule_process(ctx, mode)

    def shutdown(self) -> None:
        """停止轮询并让未完成异步查询的回调立即失效。"""
        self._unsubscribe()
        self._hotkey.close()
        if self._worker:
            self._worker.stop()
            self._worker = None
        try:
            self._poll_timer.stop()
        except Exception:
            pass
        try:
            self.task_runner.cancel_pending()
        except Exception:
            pass
        try:
            self.t_icon.hide()
            self.popup.hide()
        except Exception:
            pass
