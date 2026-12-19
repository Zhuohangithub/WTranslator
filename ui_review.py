from bisect import bisect_right
from datetime import datetime
import html
import importlib.util
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Dict, List, Optional

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QKeySequenceEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

# OTA 兼容：旧版 main.py 热加载本模块时，确保新增根目录模块可被导入。
_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

from async_tasks import TaskRunner
from config import (
    APP_DIR,
    MigrationBlocked,
    PROVIDER_PRESETS,
    backup_library,
    create_desktop_shortcut,
    get_current_version,
    get_data_dir,
    get_db_path,
    load_config,
    migrate_data_dir,
    save_config,
)
from extractor import SelectionContext, classify_selection, count_words
from llm_service import fetch_available_models
from storage import VocabStorage
from learning import LibraryRunner, DOMAINS, PURPOSES, get_relations, add_relation
from ui_learning import BatchDialog, SceneDialog
from windows_selection import UPGRADE_HELP, check_available, parse_hotkey
from ui_theme import (
    CARD_STATUS_LABELS,
    PALETTE,
    build_dialog_stylesheet,
    build_main_stylesheet,
    format_user_error,
    repolish,
)
from updater import UpdateInfo, apply_online_update, check_for_updates, restart_application


def _needs_full_package() -> bool:
    return bool(getattr(sys, "frozen", False)) and importlib.util.find_spec("comtypes") is None


def _package_notice() -> QLabel:
    # 旧 EXE 只能更新脚本。这里使用固定的官方地址，绝不将远程更新说明作为可点击的 HTML。
    label = QLabel(
        '旧版程序缺少全局划词或写作训练组件。请'
        '<a href="https://github.com/Zhuohangithub/WTranslator/releases/tag/v1.2.0">'
        '下载 v1.2.0 完整安装包</a>，退出托盘程序后解压到新目录。原词库可继续使用。'
    )
    label.setTextFormat(Qt.TextFormat.RichText)
    label.setOpenExternalLinks(True)
    label.setWordWrap(True)
    return label


def _set_variant(button: QPushButton, variant: str) -> None:
    button.setProperty("variant", variant)
    repolish(button)


def _set_mono(edit: QLineEdit) -> None:
    edit.setProperty("mono", "true")
    repolish(edit)


def _highlight_term_html(sentence: str, term: str) -> str:
    """在英文例句中高亮显示目标单词或短语（采用低饱和岩板灰蓝）。"""
    escaped_sent = html.escape(sentence)
    escaped_term = html.escape(term.strip())
    if not escaped_term:
        return escaped_sent
    pattern = re.compile(re.escape(escaped_term), re.IGNORECASE)
    return pattern.sub(
        lambda m: (
            f"<b style='color:{PALETTE['primary']}; background:{PALETTE['accent_soft']}; "
            f"padding:0 4px; border-radius:3px;'>{m.group(0)}</b>"
        ),
        escaped_sent,
    )


class VocabCardWidget(QFrame):
    """
    英语复习词语/短语卡片组件：
    - 左侧 4px 结构化语义色带 + 细边框 + 文字状态标签表达三态；
    - 点击卡片主体：打卡已复习；
    - 点击展开按钮：按需创建历史例句控件（默认收起时不实例化任何例句 QLabel）；
    - 点击移出按钮：软删除卡片（不删底层存储）。
    """

    reviewed = Signal(int)
    deleted = Signal(int)
    resized = Signal()
    edit_scene = Signal(int)
    related_added = Signal()

    def __init__(
        self, data: Dict[str, Any], parent: Optional[QWidget] = None, *, storage=None
    ) -> None:
        super().__init__(parent)
        self.storage = storage
        self.data = data
        self.vocab_id: int = data["id"]
        self._expanded = False
        self._sentences_rendered = False
        self._just_clicked_review = False
        self.setObjectName("VocabCard")
        self.setProperty("cardColor", data.get("box_color", "blue"))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(14, 12, 14, 12)
        self.main_layout.setSpacing(7)

        # 1. 顶部栏：词条 + 音标 + 类型 + 状态 + 移出按钮
        header = QHBoxLayout()
        header.setSpacing(8)

        self.term_lbl = QLabel()
        self.term_lbl.setObjectName("CardTerm")
        self.term_lbl.setWordWrap(True)
        self.term_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.term_lbl.setMinimumWidth(0)
        header.addWidget(self.term_lbl)

        self.phonetic_lbl = QLabel()
        self.phonetic_lbl.setObjectName("CardPhonetic")
        self.phonetic_lbl.setMinimumWidth(0)
        self.phonetic_lbl.setTextFormat(Qt.TextFormat.PlainText)
        header.addWidget(self.phonetic_lbl)

        self.type_lbl = QLabel()
        self.type_lbl.setObjectName("CardType")
        header.addWidget(self.type_lbl)

        header.addStretch(1)

        self.returned_badge = QLabel("曾回归")
        self.returned_badge.setObjectName("CardReturned")
        header.addWidget(self.returned_badge)

        self.status_lbl = QLabel()
        self.status_lbl.setObjectName("CardStatus")
        header.addWidget(self.status_lbl)

        self.del_btn = QPushButton("移出列表")
        self.del_btn.setObjectName("CardDanger")
        self.del_btn.setProperty("variant", "ghost")
        self.del_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.del_btn.setToolTip(
            "仅从复习列表隐藏，不删除底层数据；下次划到该词会显示『又回来啦』黄框"
        )
        self.del_btn.clicked.connect(self._on_delete_clicked)
        header.addWidget(self.del_btn)

        self.main_layout.addLayout(header)

        # 2. 词性与释义区
        self.meanings_lbl = QLabel()
        self.meanings_lbl.setObjectName("CardMeanings")
        self.meanings_lbl.setWordWrap(True)
        self.meanings_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.main_layout.addWidget(self.meanings_lbl)

        self.scenes_lbl = QLabel()
        self.scenes_lbl.setObjectName("Subtle")
        self.scenes_lbl.setWordWrap(True)
        self.scenes_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.main_layout.addWidget(self.scenes_lbl)

        # 3. 底部栏：复习统计 + 展开历史句子
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.stats_lbl = QLabel()
        self.stats_lbl.setObjectName("CardStats")
        footer.addWidget(self.stats_lbl)

        footer.addStretch(1)

        self.setToolTip("点击卡片空白处打卡")
        self.scene_btn = QPushButton("编辑场景")
        self.scene_btn.setProperty("variant", "ghost")
        self.scene_btn.clicked.connect(lambda: self.edit_scene.emit(self.vocab_id))
        footer.addWidget(self.scene_btn)
        self.related_btn = QPushButton("关联词汇")
        self.related_btn.setProperty("variant", "ghost")
        self.related_btn.clicked.connect(self._toggle_related)
        footer.addWidget(self.related_btn)

        self.expand_btn = QPushButton()
        self.expand_btn.setObjectName("CardAction")
        self.expand_btn.setProperty("variant", "ghost")
        self.expand_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.expand_btn.clicked.connect(self._toggle_sentences)
        footer.addWidget(self.expand_btn)

        self.main_layout.addLayout(footer)

        # 4. 可展开的历史句子容器（默认不创建任何子 QLabel）
        self.sentences_frame = QFrame()
        self.sentences_frame.setObjectName("SentenceFrame")
        self.sentences_layout = QVBoxLayout(self.sentences_frame)
        self.sentences_layout.setContentsMargins(10, 8, 10, 8)
        self.sentences_layout.setSpacing(6)
        self.sentences_frame.hide()
        self.main_layout.addWidget(self.sentences_frame)
        self.related_frame = QFrame()
        self.related_frame.setObjectName("SentenceFrame")
        self.related_layout = QVBoxLayout(self.related_frame)
        self.related_frame.hide()
        self.main_layout.addWidget(self.related_frame)

        self.refresh_ui(data)

    # ------------------------------------------------------------------
    # 渲染
    # ------------------------------------------------------------------
    def refresh_ui(self, data: Dict[str, Any]) -> None:
        if self.vocab_id != data["id"]:
            self.reset_details()
            self._just_clicked_review = False
        self.vocab_id = data["id"]
        self.data = data
        if not self.related_frame.isHidden():
            self._render_related()
        color_key = data.get("box_color", "blue")

        self.setProperty("cardColor", color_key)
        repolish(self)

        self.term_lbl.setText(data.get("term", ""))
        phonetic = data.get("phonetic") or ""
        self.phonetic_lbl.setText(phonetic)
        self.phonetic_lbl.setVisible(bool(phonetic))

        is_word = data.get("term_type") == "word"
        self.type_lbl.setText("单词" if is_word else "短语")

        show_ever_returned = bool(data.get("ever_returned")) and color_key != "yellow"
        self.returned_badge.setVisible(show_ever_returned)

        self.status_lbl.setText(CARD_STATUS_LABELS.get(color_key, "正常复习"))
        self.status_lbl.setProperty("statusTone", color_key)
        repolish(self.status_lbl)

        # 渲染词性与词义（单词带词性，短语不带词性）
        meanings = data.get("meanings") or []
        meaning_lines: List[str] = []
        for item in meanings:
            pos = str(item.get("pos") or "").strip()
            meaning = html.escape(str(item.get("meaning") or ""))
            if pos and is_word:
                meaning_lines.append(
                    f"<span style='background:{PALETTE['blue_tag_bg']}; "
                    f"color:{PALETTE['primary']}; padding:1px 6px; border-radius:4px; "
                    f"font-weight:600; font-size:12px;'>{html.escape(pos)}</span> "
                    f"<span>{meaning}</span>"
                )
            else:
                meaning_lines.append(f"<span>{meaning}</span>")
        scenes = ["  ·  ".join(filter(None, pair)) for pair in data.get("scenes", [])]
        self.scenes_lbl.setText("     /     ".join(scenes) or "待分类")
        self.meanings_lbl.setText(
            "<br/>".join(meaning_lines) if meaning_lines else "（暂无释义）"
        )

        # 渲染复习次数与距离上次复习时间
        rev_cnt = data.get("review_count", 0)
        if self._just_clicked_review:
            stats_text = (
                f"刚刚已打卡复习 · 累计复习 <b>{rev_cnt}</b> 次 · "
                f"距上次间隔：<b>{data.get('last_interval_text', '首次复习')}</b>"
            )
        elif rev_cnt == 0:
            stats_text = f"尚未复习（收录于 <b>{data.get('elapsed_text', '刚刚')}</b> 前）"
        else:
            stats_text = (
                f"已复习 <b>{rev_cnt}</b> 次 · "
                f"距上次复习：<b>{data.get('elapsed_text', '刚刚')}</b> "
                f"（上次间隔：{data.get('last_interval_text', '-')}）"
            )
        self.stats_lbl.setText(stats_text)
        self._just_clicked_review = False

        # 历史例句：收起态绝不创建 QLabel；展开态数据变化时重建。
        sent_cnt = data.get("sentence_count", len(data.get("sentences") or []))
        if sent_cnt > 0:
            self.expand_btn.show()
        else:
            self.expand_btn.hide()
            self.sentences_frame.hide()
            self._expanded = False

        if self._expanded:
            self._render_sentences_if_needed(force=True)
            self.sentences_frame.show()
        else:
            self._clear_sentences()
            self.sentences_frame.hide()

        self._update_expand_text()

    def reset_details(self):
        self._expanded = False
        self.sentences_frame.hide()
        self._clear_sentences()
        self._clear_related()
        self._update_expand_text()

    def _clear_related(self):
        self.related_frame.hide()
        self.related_btn.setText("关联词汇")
        while self.related_layout.count():
            widget = self.related_layout.takeAt(0).widget()
            if widget:
                widget.deleteLater()

    def _toggle_related(self):
        if self.related_frame.isHidden():
            self._render_related()
        else:
            self._clear_related()
        self.resized.emit()

    def _render_related(self):
        self._clear_related()
        self.related_btn.setText("收起关联")
        rows = get_relations(self.storage, self.vocab_id) if self.storage else []
        if not rows:
            note = QLabel("暂无关联词。新词将自动整理，旧词可用「批量智能整理」补齐。")
            note.setWordWrap(True)
            self.related_layout.addWidget(note)
        group = None
        for item in rows:
            key = item["sense"], item["kind"], item["pos"]
            if key != group:
                header = QLabel("  ·  ".join(key))
                header.setTextFormat(Qt.TextFormat.PlainText)
                header.setObjectName("SectionTitle")
                self.related_layout.addWidget(header)
                group = key
            row = QWidget()
            line = QHBoxLayout(row)
            line.setContentsMargins(0, 1, 0, 3)
            info = QLabel()
            info.setTextFormat(Qt.TextFormat.PlainText)
            info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            info.setWordWrap(True)
            info.setText("\n".join(filter(None, [
                item["term"] + "    " + item["meaning"], item["collocation"], item["contrast"]
            ])))
            line.addWidget(info, 1)
            active = item.get("card_state") not in (None, "deleted")
            add = QPushButton("已收录" if active else "加入复习")
            add.setEnabled(not active)
            add.clicked.connect(lambda _, entry=item, btn=add: self._add_relation(entry, btn))
            line.addWidget(add)
            self.related_layout.addWidget(row)
        self.related_frame.show()

    def _add_relation(self, item, button):
        try:
            add_relation(self.storage, item)
            button.setText("已收录")
            button.setEnabled(False)
            self.related_added.emit()
        except Exception as exc:
            QMessageBox.warning(self, "无法收录", format_user_error(exc))

    def _clear_sentences(self) -> None:
        while self.sentences_layout.count():
            item = self.sentences_layout.takeAt(0)
            child = item.widget()
            if child is not None:
                child.deleteLater()
        self._sentences_rendered = False

    def _render_sentences_if_needed(self, force: bool = False) -> None:
        if self._sentences_rendered and not force:
            return
        self._clear_sentences()
        sents = (self.storage.examples(self.vocab_id) if self.storage else self.data.get("sentences")) or []
        for idx, sentence in enumerate(sents, 1):
            highlighted = _highlight_term_html(
                sentence.get("sentence", ""), self.data.get("term", "")
            )
            translation = html.escape(sentence.get("translation") or "")
            usage = html.escape(sentence.get("usage_note") or "")

            block = QLabel()
            block.setObjectName("SentenceBlock")
            block.setWordWrap(True)
            block.setTextFormat(Qt.TextFormat.RichText)
            block.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
            html_parts = [f"<div><b>[{idx}]</b> {highlighted}</div>"]
            if sentence.get("domain"):
                scene = " · ".join(filter(None, [sentence["domain"], sentence.get("purpose")]))
                html_parts.append(f"<div>{html.escape(scene)}</div>")
            if usage:
                html_parts.append(
                    f"<div style='color:{PALETTE['primary']}; margin-top:3px;'>"
                    f"<b>句中用法：</b>{usage}</div>"
                )
            if translation:
                html_parts.append(
                    f"<div style='color:{PALETTE['fg_muted']}; margin-top:2px;'>"
                    f"<b>译文：</b>{translation}</div>"
                )
            block.setText("".join(html_parts))
            self.sentences_layout.addWidget(block)
        self._sentences_rendered = True

    def _update_expand_text(self) -> None:
        sent_cnt = self.data.get("sentence_count", len(self.data.get("sentences") or []))
        if sent_cnt > 0:
            self.expand_btn.setText(
                f"收起句子 ({sent_cnt})" if self._expanded else f"展开句子 ({sent_cnt})"
            )

    def _toggle_sentences(self) -> None:
        self._expanded = not self._expanded
        if self._expanded:
            self._render_sentences_if_needed()
            self.sentences_frame.show()
        else:
            self.sentences_frame.hide()
            # 收起后释放例句控件，保证长列表始终维持低控件数量。
            self._clear_sentences()
        self._update_expand_text()
        self.resized.emit()

    def _on_delete_clicked(self) -> None:
        self.deleted.emit(self.vocab_id)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._just_clicked_review = True
            self.reviewed.emit(self.vocab_id)
            event.accept()
            return
        super().mousePressEvent(event)


class SettingsDialog(QDialog):
    """API Key、在线拉取模型列表、句子词数上限及数据目录设置窗口。"""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        focus_api_key: bool = False,
        before_migrate: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("WTranslator 设置")
        self.setMinimumWidth(660)
        self.setStyleSheet(build_dialog_stylesheet())
        self._focus_api_key = focus_api_key
        self._before_migrate = before_migrate
        self._task_runner: Optional[TaskRunner] = None
        self._fetching = False

        cfg = load_config()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)

        intro = QLabel("保存后生效。翻译和新词整理会向所选模型发送词条和必要例句，并使用 API 额度。")
        intro.setObjectName("Subtle")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        form = QFormLayout()
        form.setSpacing(9)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self.preset_combo = QComboBox()
        self.preset_combo.addItem("自定义 / 当前配置")
        for name in PROVIDER_PRESETS:
            self.preset_combo.addItem(name)
        self.preset_combo.currentTextChanged.connect(self._on_preset_changed)
        form.addRow("服务商预设：", self.preset_combo)

        self.api_key_edit = QLineEdit(cfg.get("api_key", ""))
        self.api_key_edit.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
        self.api_key_edit.setPlaceholderText("填入你的 API Key（如 sk-...）")
        form.addRow("API Key：", self.api_key_edit)

        self.base_url_edit = QLineEdit(cfg.get("base_url", ""))
        _set_mono(self.base_url_edit)
        form.addRow("Base URL：", self.base_url_edit)

        # 模型下拉选择框 + 在线拉取模型按钮
        model_row = QHBoxLayout()
        model_row.setSpacing(8)
        self.model_combo = QComboBox()
        self.model_combo.setEditable(True)
        current_model = cfg.get("model", "deepseek-chat")
        default_models = [
            current_model,
            "deepseek-chat",
            "deepseek-reasoner",
            "Qwen/Qwen2.5-7B-Instruct",
            "qwen-plus",
            "glm-4-flash",
            "gpt-4o-mini",
        ]
        seen = set()
        for model in default_models:
            if model and model not in seen:
                seen.add(model)
                self.model_combo.addItem(model)
        self.model_combo.setCurrentText(current_model)
        model_row.addWidget(self.model_combo, 1)

        self.fetch_models_btn = QPushButton("拉取模型列表")
        _set_variant(self.fetch_models_btn, "default")
        self.fetch_models_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.fetch_models_btn.clicked.connect(self._on_fetch_models)
        model_row.addWidget(self.fetch_models_btn)
        form.addRow("模型名称：", model_row)

        self.fetch_status_lbl = QLabel("")
        self.fetch_status_lbl.setObjectName("Subtle")
        self.fetch_status_lbl.setWordWrap(True)
        self.fetch_status_lbl.hide()
        form.addRow("", self.fetch_status_lbl)

        self.limit_spin = QSpinBox()
        self.limit_spin.setRange(10, 300)
        self.limit_spin.setValue(int(cfg.get("sentence_word_limit", 50)))
        self.limit_spin.setSuffix(" 词")
        form.addRow("句子词数上限：", self.limit_spin)

        self.global_chk = QCheckBox(
            "开启全局划词，选中文字后显示 T / C"
        )
        self.global_chk.setChecked(bool(cfg.get("global_mode", False)))
        form.addRow("取词范围：", self.global_chk)
        self.hotkey_edit = QKeySequenceEdit(QKeySequence(cfg.get("selection_hotkey", "Ctrl+Alt+T")))
        self.hotkey_edit.setMaximumSequenceLength(1)
        self.hotkey_edit.setEnabled(self.global_chk.isChecked())
        self.global_chk.toggled.connect(self.hotkey_edit.setEnabled)
        self.hotkey_edit.setToolTip("选区未弹出 T / C 时使用，仅在全局划词开启时生效。")
        form.addRow("取词快捷键：", self.hotkey_edit)

        self.repo_edit = QLineEdit(
            cfg.get("github_repo", "Zhuohangithub/WTranslator")
        )
        self.repo_edit.setPlaceholderText("用户名/仓库名，如 Zhuohangithub/WTranslator")
        _set_mono(self.repo_edit)
        form.addRow("GitHub 更新源：", self.repo_edit)

        # 数据存储目录选择（默认安装目录）
        data_row = QHBoxLayout()
        data_row.setSpacing(6)
        self.data_dir_edit = QLineEdit(str(get_data_dir()))
        self.data_dir_edit.setPlaceholderText(f"留空则默认在安装目录：{APP_DIR}")
        _set_mono(self.data_dir_edit)
        data_row.addWidget(self.data_dir_edit, 1)

        browse_btn = QPushButton("选择目录")
        _set_variant(browse_btn, "default")
        browse_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        browse_btn.clicked.connect(self._on_browse_data_dir)
        data_row.addWidget(browse_btn)

        open_dir_btn = QPushButton("打开目录")
        _set_variant(open_dir_btn, "ghost")
        open_dir_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        open_dir_btn.clicked.connect(self._on_open_data_dir)
        data_row.addWidget(open_dir_btn)
        form.addRow("数据存储目录：", data_row)

        # 桌面快捷方式
        shortcut_btn = QPushButton("在桌面生成快捷方式")
        _set_variant(shortcut_btn, "default")
        shortcut_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        shortcut_btn.clicked.connect(self._on_create_shortcut)
        action_row = QHBoxLayout()
        action_row.addWidget(shortcut_btn)
        backup = QPushButton("备份当前词库与训练")
        backup.setToolTip("保存为新的 SQLite 文件，含词库、训练记录和缩略图，不含 API Key。")
        backup.clicked.connect(self._on_backup)
        action_row.addWidget(backup)
        form.addRow("本地工具：", action_row)

        layout.addLayout(form)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        cancel_btn = QPushButton("取消")
        _set_variant(cancel_btn, "ghost")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("保存配置")
        _set_variant(save_btn, "primary")
        save_btn.clicked.connect(self._on_save)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        layout.addLayout(btn_row)

    # ------------------------------------------------------------------
    # 焦点与生命周期
    # ------------------------------------------------------------------
    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self._focus_api_key:
            QTimer.singleShot(0, self._focus_api_key_widget)

    def _focus_api_key_widget(self) -> None:
        try:
            self.api_key_edit.setFocus(Qt.FocusReason.OtherFocusReason)
            self.api_key_edit.selectAll()
        except RuntimeError:
            # 窗口可能在单次定时器触发前已被关闭。
            pass

    def closeEvent(self, event) -> None:
        if self._task_runner is not None:
            self._task_runner.cancel_pending()
        super().closeEvent(event)

    def done(self, result: int) -> None:
        if self._task_runner is not None:
            self._task_runner.cancel_pending()
        super().done(result)

    # ------------------------------------------------------------------
    # 设置动作
    # ------------------------------------------------------------------
    def _on_browse_data_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self,
            "选择生词数据库存储目录",
            self.data_dir_edit.text().strip() or str(APP_DIR),
        )
        if chosen:
            self.data_dir_edit.setText(str(Path(chosen).resolve()))

    def _on_open_data_dir(self) -> None:
        target = Path(self.data_dir_edit.text().strip() or str(get_data_dir()))
        try:
            target.mkdir(parents=True, exist_ok=True)
            os.startfile(str(target))
        except Exception as exc:
            QMessageBox.warning(self, "无法打开目录", format_user_error(exc))

    def _on_backup(self) -> None:
        parent = self.parent()
        if isinstance(parent, ReviewMainWindow):
            if parent._training is not None and not parent._training.flush_draft():
                QMessageBox.warning(self, "无法备份", "当前草稿保存失败，请检查数据目录。")
                return
            source = parent.storage.db_path
        else:
            source = get_db_path()
        name = datetime.now().strftime("wtranslator-backup-%Y%m%d-%H%M%S.db")
        dest, _ = QFileDialog.getSaveFileName(
            self, "备份当前词库与训练", str(source.with_name(name)), "SQLite 数据库 (*.db)"
        )
        if not dest:
            return
        try:
            backup_library(source, Path(dest))
        except FileExistsError:
            QMessageBox.warning(self, "文件已存在", "请选择新的文件名，已有备份会保留。")
        except Exception as exc:
            QMessageBox.warning(self, "备份失败", format_user_error(exc))
        else:
            QMessageBox.information(self, "备份完成", "已保存词库和训练记录。模型配置需单独保管。")

    def _on_create_shortcut(self) -> None:
        ok, info = create_desktop_shortcut()
        if ok:
            QMessageBox.information(self, "已创建快捷方式", f"已在桌面生成：\n{info}")
        else:
            QMessageBox.warning(self, "创建失败", format_user_error(RuntimeError(info)))

    def _on_preset_changed(self, name: str) -> None:
        preset = PROVIDER_PRESETS.get(name)
        if preset:
            self.base_url_edit.setText(preset["base_url"])
            self.model_combo.setCurrentText(preset["model"])

    def _on_fetch_models(self) -> None:
        if self._fetching:
            return
        api_key = self.api_key_edit.text().strip()
        base_url = self.base_url_edit.text().strip()
        if not base_url:
            QMessageBox.warning(self, "缺少接口地址", "请先填写 Base URL。")
            return

        self._fetching = True
        self.fetch_models_btn.setEnabled(False)
        self.fetch_models_btn.setText("拉取中...")
        self.fetch_status_lbl.setText("正在从服务端拉取模型列表...")
        self.fetch_status_lbl.show()

        if self._task_runner is None:
            self._task_runner = TaskRunner()
        self._task_runner.run_latest(
            lambda: fetch_available_models(api_key=api_key, base_url=base_url),
            self._on_models_fetched,
            self._on_models_error,
            self._on_fetch_finished,
        )

    def _on_models_fetched(self, models: List[str]) -> None:
        if not models:
            self.fetch_status_lbl.setText(
                "服务端返回列表为空，请手动输入或检查接口地址。"
            )
            return
        previous = self.model_combo.currentText().strip()
        self.model_combo.clear()
        for model in models:
            self.model_combo.addItem(model)
        if previous in models:
            self.model_combo.setCurrentText(previous)
        else:
            self.model_combo.setCurrentIndex(0)
        self.fetch_status_lbl.setText(
            f"已成功拉取 {len(models)} 个可用模型，可在下拉框中选择。"
        )
        try:
            self.model_combo.showPopup()
        except Exception:
            pass

    def _on_models_error(self, exc: Exception) -> None:
        self.fetch_status_lbl.setText(f"拉取失败：{format_user_error(exc)}")

    def _on_fetch_finished(self) -> None:
        self._fetching = False
        self.fetch_models_btn.setEnabled(True)
        self.fetch_models_btn.setText("拉取模型列表")

    def _on_save(self) -> None:
        cfg = load_config().copy()
        current_data_dir = (cfg.get("data_dir") or "").strip()
        new_data_dir = self.data_dir_edit.text().strip()

        cfg["api_key"] = self.api_key_edit.text().strip()
        cfg["base_url"] = self.base_url_edit.text().strip()
        cfg["model"] = self.model_combo.currentText().strip()
        cfg["sentence_word_limit"] = self.limit_spin.value()
        cfg["global_mode"] = self.global_chk.isChecked()
        hotkey = self.hotkey_edit.keySequence().toString(QKeySequence.SequenceFormat.PortableText)
        if not hotkey:
            hotkey = "Ctrl+Alt+T"
        try:
            parse_hotkey(hotkey)
            current = load_config()
            if cfg["global_mode"] and (
                not current.get("global_mode") or current.get("selection_hotkey") != hotkey
            ):
                check_available(hotkey)
        except ValueError as exc:
            QMessageBox.warning(self, "无法保存快捷键", str(exc))
            return
        cfg["selection_hotkey"] = hotkey
        cfg["github_repo"] = (
            self.repo_edit.text().strip() or "Zhuohangithub/WTranslator"
        )
        try:
            if new_data_dir != current_data_dir:
                migrate_data_dir(
                    new_data_dir,
                    before_migrate=self._before_migrate,
                    config_updates=cfg,
                )
            else:
                save_config(cfg)
        except MigrationBlocked as exc:
            QMessageBox.warning(self, "暂时无法切换数据目录", str(exc))
            return
        except Exception as exc:
            QMessageBox.warning(self, "无法保存设置", format_user_error(exc))
            return
        self.accept()


class UpdateDialog(QDialog):
    """GitHub 在线检查更新与热修复一键同步窗口（全部网络操作在后台执行）。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("在线更新")
        self.setMinimumWidth(500)
        self.setStyleSheet(build_dialog_stylesheet())
        self._info: Optional[UpdateInfo] = None
        self._task_runner = TaskRunner()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(12)

        cfg = load_config()
        repo = cfg.get("github_repo", "Zhuohangithub/WTranslator")
        local_ver = get_current_version()

        self.status_lbl = QLabel()
        self.status_lbl.setObjectName("DialogStatus")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.status_lbl.setText(
            f"<b>当前版本：</b>v{html.escape(local_ver)}<br/>"
            f"<b>GitHub 仓库：</b>{html.escape(repo)}<br/><br/>"
            "正在连接 GitHub 检查最新版本..."
        )
        layout.addWidget(self.status_lbl)

        if _needs_full_package():
            layout.addWidget(_package_notice())

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        self.sync_btn = QPushButton("同步最新代码修复并重启")
        _set_variant(self.sync_btn, "primary")
        self.sync_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.sync_btn.clicked.connect(self._do_update)
        btn_row.addWidget(self.sync_btn)

        close_btn = QPushButton("关闭")
        _set_variant(close_btn, "ghost")
        close_btn.clicked.connect(self.reject)
        btn_row.addWidget(close_btn)

        layout.addLayout(btn_row)
        self._check_now()

    def closeEvent(self, event) -> None:
        self._task_runner.cancel_pending()
        super().closeEvent(event)

    def done(self, result: int) -> None:
        self._task_runner.cancel_pending()
        super().done(result)

    def _check_now(self) -> None:
        self._task_runner.run_latest(
            check_for_updates,
            self._on_check_result,
            self._on_check_error,
        )

    def _on_check_result(self, info: UpdateInfo) -> None:
        self._info = info
        cfg = load_config()
        repo = cfg.get("github_repo", "Zhuohangithub/WTranslator")

        if info.error:
            self.status_lbl.setText(
                f"<b>当前版本：</b>v{html.escape(info.local_version)}<br/>"
                f"<b>GitHub 仓库：</b>{html.escape(repo)}<br/><br/>"
                f"{html.escape(info.error)}"
            )
            return

        if info.has_update:
            self.sync_btn.setText(f"立即升级到 v{info.remote_version} 并重启")
            self.status_lbl.setText(
                f"<b>发现新版本：v{html.escape(info.remote_version)}</b>"
                f"（当前 v{html.escape(info.local_version)}）<br/><br/>"
                f"<b>更新说明：</b><br/>"
                f"{html.escape(info.changelog or '包含功能优化与问题修复。')}"
            )
        elif _needs_full_package():
            self.status_lbl.setText(
                f"脚本已更新至 v{html.escape(info.local_version)}。"
                "再次同步脚本无法补齐旧版 EXE 缺少的组件。"
            )
        else:
            self.status_lbl.setText(
                f"<b>当前已是最新版本 (v{html.escape(info.local_version)})</b><br/><br/>"
                f"<b>最近版本说明：</b>{html.escape(info.changelog or '无')}<br/><br/>"
                "<span style='color:#72777E; font-size:12px;'>"
                "提示：如果刚推送了代码修复但未修改版本号，仍可点击下方按钮强制拉取 "
                "GitHub 最新代码并重启桌面端（本地词库与配置不会丢失）。</span>"
            )

    def _on_check_error(self, exc: Exception) -> None:
        message = format_user_error(exc, context="update")
        self.status_lbl.setText(
            f"<b>检查更新失败</b><br/><br/>{html.escape(message)}"
        )

    def _do_update(self) -> None:
        self.sync_btn.setEnabled(False)
        self.sync_btn.setText("正在下载更新...")
        self._task_runner.run_latest(
            lambda: apply_online_update(self._info),
            self._on_update_result,
            self._on_update_error,
        )

    def _on_update_result(self, result: Any) -> None:
        ok, message = result
        if ok:
            QMessageBox.information(
                self, "更新成功", f"{message}\n点击确定后将立即重启桌面端。"
            )
            restart_application()
        else:
            QMessageBox.warning(self, "更新失败", message)
            self.sync_btn.setEnabled(True)
            self.sync_btn.setText("重试同步更新")

    def _on_update_error(self, exc: Exception) -> None:
        QMessageBox.warning(self, "更新失败", format_user_error(exc, context="update"))
        self.sync_btn.setEnabled(True)
        self.sync_btn.setText("重试同步更新")


class ManualTestDialog(QDialog):
    """快速模拟划词与上下文句子测试窗口。"""

    def __init__(
        self,
        on_trigger_context: Callable[[SelectionContext], None],
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("手动取词 · 模拟划词")
        self.setMinimumWidth(500)
        self.setStyleSheet(build_dialog_stylesheet())
        self.on_trigger_context = on_trigger_context

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)

        form = QFormLayout()
        form.setSpacing(9)

        self.sel_edit = QLineEdit()
        self.sel_edit.setPlaceholderText("粘贴单词、短语或句子")
        form.addRow("选中文本", self.sel_edit)

        self.sent_edit = QLineEdit()
        self.sent_edit.setPlaceholderText("可选，粘贴所在的完整英文句子")
        form.addRow("上下文", self.sent_edit)

        layout.addLayout(form)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        run_btn = QPushButton("T · 翻译")
        _set_variant(run_btn, "primary")
        run_btn.clicked.connect(lambda: self._on_run("translate"))
        btn_row.addWidget(run_btn)

        corr_btn = QPushButton("C · 纠错")
        _set_variant(corr_btn, "default")
        corr_btn.clicked.connect(lambda: self._on_run("correction"))
        btn_row.addWidget(corr_btn)
        layout.addLayout(btn_row)

    def _on_run(self, mode: str = "translate") -> None:
        selected = self.sel_edit.text().strip()
        sentence = self.sent_edit.text().strip()
        if not selected:
            return
        cfg = load_config()
        limit = int(cfg.get("sentence_word_limit", 50))
        sel_type, word_count = classify_selection(selected)
        sentence_count = count_words(sentence) if sentence else 0
        over_limit = (
            False if mode == "correction" else (sentence_count > limit)
        )

        ctx = SelectionContext(
            selected_text=selected,
            selection_type=sel_type,
            word_count=word_count,
            sentence="" if over_limit else sentence,
            sentence_word_count=sentence_count,
            sentence_over_limit=over_limit,
            sentence_limit=limit,
            source_app="word",
        )
        self.accept()
        try:
            self.on_trigger_context(ctx, mode)
        except TypeError:
            self.on_trigger_context(ctx)


class ReviewMainWindow(QMainWindow):
    """英语复习与卡片管理主窗口（内存过滤、组件复用、例句懒渲染）。"""

    FILTER_THEMES = {
        "all": {"accent": PALETTE["fg_muted"]},
        "red": {"accent": PALETTE["red_accent"]},
        "yellow": {"accent": PALETTE["yellow_accent"]},
        "blue": {"accent": PALETTE["blue_accent"]},
    }

    MAX_WIDGETS = 40
    ESTIMATE = 163
    GAP = 10

    def __init__(
        self,
        storage: VocabStorage,
        on_manual_test: Optional[Callable[[SelectionContext], None]] = None,
    ) -> None:
        super().__init__()
        self.storage = storage
        self.on_manual_test = on_manual_test
        self._filter_color = "all"  # 'all' | 'blue' | 'red' | 'yellow'
        self._search_query = ""
        self._pending_search_text = ""
        self._all_cards: List[Dict[str, Any]] = []
        self._card_index: Dict[int, Dict[str, Any]] = {}
        self._card_widgets: Dict[int, VocabCardWidget] = {}
        self._widget_pool: Dict[int, VocabCardWidget] = {}
        self._cards_db_path: Optional[Path] = None
        self._filtered = []
        self._heights = {}
        self._offsets = [0]
        self._canvas_width = 0
        self._dirty = False
        self._in_tray = False
        self._laying_out = False
        self._training = None
        self._training_resume = None
        self.before_switch = None
        self.library = LibraryRunner(storage, self)
        self.library.changed.connect(self._refresh_one)
        self.library.progress.connect(self._analysis_progress)
        self._layout_timer = QTimer(self)
        self._layout_timer.setSingleShot(True)
        self._layout_timer.timeout.connect(self._layout_window)

        self.setWindowTitle(
            f"WTranslator v{get_current_version()} · 词句复习与学术写作"
        )
        area = self.screen().availableGeometry()
        self.setMinimumSize(780, 500)
        self.resize(min(1180, area.width() - 36), min(780, area.height() - 60))
        self.setStyleSheet(build_main_stylesheet())

        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(18, 12, 18, 10)
        outer.setSpacing(9)
        top_bar = QHBoxLayout()
        top_bar.setSpacing(8)
        self.review_nav = QPushButton("词句复习库")
        self.training_nav = QPushButton("学术写作训练")
        for btn in (self.review_nav, self.training_nav):
            btn.setObjectName("PageTab")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            top_bar.addWidget(btn)
        self.review_nav.setChecked(True)
        self.review_nav.clicked.connect(self.show_review)
        self.training_nav.clicked.connect(self.show_training)
        top_bar.addStretch(1)
        self.stats_lbl = QLabel("共 0 词 · 待复习 0")
        self.stats_lbl.setObjectName("TopStats")

        if self.on_manual_test:
            test_btn = QPushButton("模拟划词")
            _set_variant(test_btn, "ghost")
            test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            test_btn.clicked.connect(self._open_manual_test)
            top_bar.addWidget(test_btn)

        update_btn = QPushButton("在线更新")
        _set_variant(update_btn, "ghost")
        update_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        update_btn.clicked.connect(self.open_update_dialog)
        top_bar.addWidget(update_btn)

        settings_btn = QPushButton("设置")
        _set_variant(settings_btn, "default")
        settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        settings_btn.clicked.connect(self.open_settings)
        top_bar.addWidget(settings_btn)

        outer.addLayout(top_bar)
        self.notice = QLabel()
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setObjectName("ErrorText")
        self.notice.setWordWrap(True)
        self.notice.hide()
        outer.addWidget(self.notice)
        self._notice_timer = QTimer(self)
        self._notice_timer.setSingleShot(True)
        self._notice_timer.timeout.connect(self.notice.hide)
        self.package_notice = _package_notice()
        outer.addWidget(self.package_notice)
        self.package_notice.setVisible(_needs_full_package())
        if not getattr(sys, "frozen", False) and importlib.util.find_spec("comtypes") is None:
            self.selection_notice(UPGRADE_HELP)
        self.pages = QStackedWidget()
        outer.addWidget(self.pages, 1)
        self.review_page = QWidget()
        self.pages.addWidget(self.review_page)
        root_layout = QVBoxLayout(self.review_page)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(8)

        # ---- 画布唯一分段过滤与防抖搜索条 ----
        control_bar = QFrame()
        control_bar.setObjectName("ControlBar")
        control_layout = QHBoxLayout(control_bar)
        control_layout.setContentsMargins(8, 5, 8, 5)
        control_layout.setSpacing(4)

        self.filter_btns: Dict[str, QPushButton] = {}
        filters = [
            ("all", "全部"),
            ("red", "超一周未复习"),
            ("yellow", "又回来啦"),
            ("blue", "正常"),
        ]
        filters_layout = QHBoxLayout()
        filters_layout.setSpacing(1)
        for key, label in filters:
            filter_wrap = QWidget()
            wrap_layout = QHBoxLayout(filter_wrap)
            wrap_layout.setContentsMargins(0, 0, 0, 0)
            wrap_layout.setSpacing(3)

            dot = QLabel()
            dot.setObjectName("FilterDot")
            dot.setFixedSize(7, 7)
            dot.setProperty("dotColor", key)
            wrap_layout.addWidget(dot)

            btn = QPushButton(label)
            btn.setObjectName("FilterButton")
            btn.setProperty("filterKey", key)
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, k=key: self._set_filter(k))
            self.filter_btns[key] = btn
            wrap_layout.addWidget(btn)
            filters_layout.addWidget(filter_wrap)

        control_layout.addLayout(filters_layout)
        control_layout.addStretch(1)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索词条、音标或中文释义")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMinimumWidth(210)
        self.search_edit.setMaximumWidth(330)
        self.search_edit.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.search_edit.textChanged.connect(self._on_search_changed)
        control_layout.addWidget(self.search_edit)

        root_layout.addWidget(control_bar)

        scenes = QHBoxLayout()
        scenes.setSpacing(8)
        self.domain_combo, self.purpose_combo = QComboBox(), QComboBox()
        self.domain_combo.addItems(["全部领域", "待分类", *DOMAINS])
        self.purpose_combo.addItems(["全部表达功能", *PURPOSES])
        for combo in (self.domain_combo, self.purpose_combo):
            combo.currentIndexChanged.connect(self._scene_filter_changed)
            scenes.addWidget(combo)
        scenes.addWidget(self.stats_lbl)
        scenes.addStretch()
        self.analysis_lbl = QLabel()
        self.analysis_lbl.setObjectName("Subtle")
        scenes.addWidget(self.analysis_lbl)
        organize = QPushButton("批量智能整理")
        organize.clicked.connect(self.open_batch)
        scenes.addWidget(organize)
        root_layout.addLayout(scenes)

        # ---- 卡片滚动区 ----
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(False)
        self.scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)

        self.cards_container = QWidget()
        self.cards_container.setObjectName("CardsCanvas")
        self._empty_lbl = QLabel(
            "当前列表暂无卡片。\n"
            "在 Word 中划选生词或短语并点击『T』图标，"
            "或点击右上角『模拟划词』开始。"
        )
        self._empty_lbl.setObjectName("EmptyState")
        self._empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_lbl.setWordWrap(True)
        self._empty_lbl.setParent(self.cards_container)

        self.scroll.setWidget(self.cards_container)
        self.scroll.viewport().installEventFilter(self)
        self.scroll.verticalScrollBar().valueChanged.connect(self._schedule_layout)
        root_layout.addWidget(self.scroll, 1)

        # ---- 页底单行按需折叠说明 ----
        footer = QHBoxLayout()
        self.info_toggle = QPushButton("操作说明")
        _set_variant(self.info_toggle, "ghost")
        self.info_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.info_toggle.clicked.connect(self._toggle_info)
        footer.addWidget(self.info_toggle)
        footer.addStretch(1)
        root_layout.addLayout(footer)

        self.info_panel = QLabel(
            "选中文字后点 <b>T</b> 翻译并收录符合条件的词条，点 <b>C</b> 纠错并查看替代表达。"
            "可在设置中开启全局划词和调整取词快捷键。<br>"
            "点击卡片空白处打卡。超过 7 天未复习会标红。移出列表后再次收录会显示“又回来啦”。"
            "领域与表达功能按同一条例句组合筛选。"
        )
        self.info_panel.setObjectName("InfoPanel")
        self.info_panel.setWordWrap(True)
        self.info_panel.setTextFormat(Qt.TextFormat.RichText)
        self.info_panel.hide()
        root_layout.addWidget(self.info_panel)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(120)
        self._search_timer.timeout.connect(self._apply_search)

        self._update_filter_styles()
        self.reload_cards()

    # ------------------------------------------------------------------
    # 搜索与筛选
    # ------------------------------------------------------------------
    def selection_notice(self, message):
        self._notice_timer.stop()
        self.notice.setText(message)
        self.notice.setVisible(bool(message))
        if message and message != UPGRADE_HELP:
            self._notice_timer.start(15000)

    def _analysis_progress(self):
        self.analysis_lbl.setToolTip(self.library.message)
        if self.library.blocked:
            self.analysis_lbl.setText("整理已暂停，请查看批量任务")
        elif self.library.message:
            self.analysis_lbl.setText(self.library.message)
        elif self.library.current:
            self.analysis_lbl.setText("正在整理词汇…")
        else:
            self.analysis_lbl.clear()

    def open_batch(self):
        dialog = BatchDialog(self.library, self)
        dialog.exec()
        dialog.deleteLater()

    def _edit_scene(self, vid):
        dialog = SceneDialog(self.storage, self._card_index[vid], self)
        dialog.exec()
        dialog.deleteLater()
        self._refresh_one(vid)
        self.library.step()

    def _scene_filter_changed(self):
        if self.domain_combo.currentIndex() == 1:
            self.purpose_combo.setCurrentIndex(0)
        self.purpose_combo.setEnabled(self.domain_combo.currentIndex() != 1)
        self._apply_filter_and_render()

    def _on_search_changed(self, text: str) -> None:
        self._pending_search_text = text
        self._search_timer.start()

    def _apply_search(self) -> None:
        self._search_query = self._pending_search_text.strip().lower()
        self._apply_filter_and_render()

    def _flush_search(self) -> None:
        """立即应用待处理的搜索词（测试与切换设置前使用）。"""
        if self._search_timer.isActive():
            self._search_timer.stop()
        self._apply_search()

    def _set_filter(self, key: str) -> None:
        self._filter_color = key
        self._update_filter_styles()
        self._apply_filter_and_render()

    def _update_filter_styles(self) -> None:
        for key, btn in self.filter_btns.items():
            btn.setChecked(key == self._filter_color)
            repolish(btn)

    def _update_counts(self) -> None:
        counts = {"all": len(self._all_cards), "red": 0, "yellow": 0, "blue": 0}
        for card in self._all_cards:
            color = card.get("box_color", "blue")
            if color in counts:
                counts[color] += 1

        self.filter_btns["all"].setText(f"全部 ({counts['all']})")
        self.filter_btns["red"].setText(f"超一周未复习 ({counts['red']})")
        self.filter_btns["yellow"].setText(f"又回来啦 ({counts['yellow']})")
        self.filter_btns["blue"].setText(f"正常 ({counts['blue']})")
        self.stats_lbl.setText(
            f"共 {counts['all']} 词 · 待复习 {counts['red']}"
        )

    # ------------------------------------------------------------------
    # 渲染管线
    # ------------------------------------------------------------------
    def vocab_updated(self):
        """托盘收录新词时不重新创建整库卡片。"""
        self.library.step()
        if self._in_tray or self.pages.currentWidget() != self.review_page:
            self._dirty = True
            return
        self.reload_cards(keep_position=True)

    def _release_cards(self):
        self._layout_timer.stop()
        for widget in self._widget_pool.values():
            widget.hide()
            widget.deleteLater()
        self._widget_pool.clear()
        self._card_widgets.clear()
        self._all_cards.clear()
        self._card_index.clear()
        self._filtered = []
        self._offsets = [0]
        self._heights.clear()
        self._dirty = True

    def reload_cards(self, from_db=True, *, keep_position=False):
        if self._in_tray or self.pages.currentWidget() != self.review_page:
            self._dirty = True
            return
        if from_db:
            db_path = self.storage.db_path.resolve()
            if db_path != self._cards_db_path:
                self._release_cards()
                self._cards_db_path = db_path
            self._all_cards = self.storage.list_summaries()
            self._dirty = False
        self._card_index = {card["id"]: card for card in self._all_cards}
        self._update_counts()
        self._apply_filter_and_render(keep_position=keep_position)

    def _matches_current_view(self, card: Dict[str, Any]) -> bool:
        if (
            self._filter_color != "all"
            and card.get("box_color") != self._filter_color
        ):
            return False
        domain = self.domain_combo.currentText() if self.domain_combo.currentIndex() else ""
        purpose = self.purpose_combo.currentText() if self.purpose_combo.currentIndex() else ""
        scenes = card.get("scenes", [])
        if domain == "待分类":
            if scenes:
                return False
        elif (domain or purpose) and not any(
            (not domain or domain == d) and (not purpose or purpose == p) for d, p in scenes
        ):
            return False
        if self._search_query:
            blob = card.get("search_blob")
            if blob is None:
                blob = self._fallback_search_blob(card)
            if self._search_query not in blob:
                return False
        return True

    @staticmethod
    def _fallback_search_blob(card: Dict[str, Any]) -> str:
        parts = [str(card.get("term") or ""), str(card.get("phonetic") or "")]
        for item in card.get("meanings") or []:
            if isinstance(item, dict):
                pos = str(item.get("pos") or "").strip()
                meaning = str(item.get("meaning") or "").strip()
                if pos:
                    parts.append(pos)
                if meaning:
                    parts.append(meaning)
        return " ".join(part for part in parts if part).lower()

    def _apply_filter_and_render(self, *, keep_position=False):
        if self._in_tray or self.pages.currentWidget() != self.review_page:
            self._dirty = True
            return
        self._filtered = [card for card in self._all_cards if self._matches_current_view(card)]
        if not keep_position:
            self.scroll.verticalScrollBar().setValue(0)
        if not self._filtered:
            self._empty_lbl.setText(
                "没有匹配的卡片。\n试试清除搜索词或切换筛选条件。"
                if self._all_cards else
                "当前列表暂无卡片。\n划选生词或短语并点击 T，或点击右上角「模拟划词」。"
            )
        self._empty_lbl.setVisible(not self._filtered)
        self._rebuild_offsets()
        self._layout_window()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Resize and obj is self.scroll.viewport():
            self._schedule_layout()
        return super().eventFilter(obj, event)

    def _schedule_layout(self, *_):
        if not self._in_tray and not self._layout_timer.isActive():
            self._layout_timer.start(0)

    def _rebuild_offsets(self):
        # 缓存实测高度，未进入视口的行只占一个估计高度。
        offsets = [0]
        for card in self._filtered:
            offsets.append(offsets[-1] + self._heights.get(card["id"], self.ESTIMATE) + self.GAP)
        self._offsets = offsets

    def _acquire(self, card, wanted):
        vid = card["id"]
        widget = self._widget_pool.get(vid)
        if widget is None:
            spare = next((k for k in self._widget_pool if k not in wanted), None)
            if spare is not None:
                widget = self._widget_pool.pop(spare)
            else:
                widget = VocabCardWidget(card, self.cards_container, storage=self.storage)
                widget.reviewed.connect(self._on_card_reviewed)
                widget.deleted.connect(self._on_card_deleted)
                widget.resized.connect(self._schedule_layout)
                widget.edit_scene.connect(self._edit_scene)
                widget.related_added.connect(self.vocab_updated, Qt.ConnectionType.QueuedConnection)
            self._widget_pool[vid] = widget
        if widget.data is not card:
            widget.refresh_ui(card)
        return widget

    def _layout_window(self):
        if self._laying_out or self._in_tray or self.pages.currentWidget() != self.review_page:
            return
        self._laying_out = True
        try:
            view = self.scroll.viewport()
            width, height = max(1, view.width()), max(1, view.height())
            if self._canvas_width != width:
                self._canvas_width = width
                self._heights.clear()
                self._rebuild_offsets()
            bar = self.scroll.verticalScrollBar()
            y = min(bar.value(), max(0, self._offsets[-1] - height))
            anchor = max(0, bisect_right(self._offsets, y) - 1)
            start = max(0, anchor - 3)
            end = min(start + self.MAX_WIDGETS, bisect_right(self._offsets, y + height) + 4)
            shown = self._filtered[start:end]
            wanted = {card["id"] for card in shown}
            changed = False
            for vid, widget in self._card_widgets.items():
                if vid not in wanted:
                    widget.hide()
                    if widget._expanded or not widget.related_frame.isHidden():
                        self._heights.pop(vid, None)
                        changed = True
                    widget.reset_details()
            self._card_widgets.clear()
            card_width = max(1, width - 10)
            for card in shown:
                widget = self._acquire(card, wanted)
                self._card_widgets[card["id"]] = widget
                widget.show()
                widget.ensurePolished()
                h = max(widget.minimumSizeHint().height(), widget.heightForWidth(card_width))
                if h < 1:
                    h = widget.sizeHint().height()
                if self._heights.get(card["id"]) != h:
                    self._heights[card["id"]] = h
                    changed = True
            if changed:
                top = self._offsets[anchor]
                self._rebuild_offsets()
                y += self._offsets[anchor] - top
            self.cards_container.resize(width, max(height, self._offsets[-1]))
            self._empty_lbl.setGeometry(0, 0, width, height)
            for i, card in enumerate(shown, start):
                self._card_widgets[card["id"]].setGeometry(
                    2, self._offsets[i] + 2, card_width, self._heights[card["id"]]
                )
            if changed:
                bar.setValue(y)
                self._schedule_layout()
        finally:
            self._laying_out = False

    def _refresh_one(self, vid):
        if self._in_tray or self.pages.currentWidget() != self.review_page:
            self._dirty = True
            return
        entries = self.storage.list_summaries(vid)
        if not entries or vid not in self._card_index:
            return
        item = entries[0]
        self._card_index[vid] = item
        for i, card in enumerate(self._all_cards):
            if card["id"] == vid:
                self._all_cards[i] = item
                break
        self._update_counts()
        self._apply_filter_and_render(keep_position=True)

    def _on_card_reviewed(self, vocab_id):
        if self.storage.mark_reviewed(vocab_id, include_sentences=False):
            self._refresh_one(vocab_id)

    def _on_card_deleted(self, vocab_id):
        self.storage.soft_delete_card(vocab_id)
        self._all_cards = [c for c in self._all_cards if c["id"] != vocab_id]
        self._card_index.pop(vocab_id, None)
        self._heights.pop(vocab_id, None)
        self._update_counts()
        self._apply_filter_and_render(keep_position=True)

    def show_review(self):
        if self._training is not None and not self._training.flush_draft():
            self.show_training()
            return
        self.pages.setCurrentWidget(self.review_page)
        self.review_nav.setChecked(True)
        self.training_nav.setChecked(False)
        if self._dirty:
            self.reload_cards(keep_position=True)
        self._schedule_layout()

    def show_training(self):
        if self._training is None:
            try:
                from ui_training import TrainingPage
            except ImportError:
                if not getattr(sys, "frozen", False):
                    raise
                # v1.1.0 的 PyInstaller 环境不含论文解析依赖 xml.etree。
                self.package_notice.show()
                self.selection_notice("写作训练需要完整安装包。当前仍可使用词句复习库。")
                self.show_review()
                return
            self._training = TrainingPage(self.storage, self.vocab_updated,
                                          self.open_settings, self._training_resume)
            self.pages.addWidget(self._training)
        self.pages.setCurrentWidget(self._training)
        self.review_nav.setChecked(False)
        self.training_nav.setChecked(True)

    def _release_training(self):
        if self._training is not None:
            resume = self._training.suspend()
            if resume is False:
                self.show_training()
                return False
            self._training_resume = resume
            self.pages.removeWidget(self._training)
            self._training.deleteLater()
            self._training = None
        return True

    def _before_migrate(self):
        if self.before_switch:
            self.before_switch()
        if not self._release_training():
            raise MigrationBlocked("请先保存写作草稿，再切换数据目录。")
        self._training_resume = None
        self.review_nav.setChecked(True)
        self.training_nav.setChecked(False)
        self.library.reset()
        self.storage.close()

    def open_settings_dialog(self, focus_api_key: bool = False) -> None:
        self._flush_search()
        dialog = SettingsDialog(
            self,
            focus_api_key=focus_api_key,
            before_migrate=self._before_migrate,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.library.step(resume=True)
            self.reload_cards(keep_position=True)
        dialog.deleteLater()

    def open_settings(self) -> None:
        self.open_settings_dialog(focus_api_key=False)

    def open_update_dialog(self) -> None:
        if self._training is not None and not self._training.flush_draft():
            self.show_training()
            return
        dialog = UpdateDialog(self)
        dialog.exec()
        dialog.deleteLater()

    def _open_manual_test(self) -> None:
        if not self.on_manual_test:
            return
        dialog = ManualTestDialog(self.on_manual_test, self)
        dialog.exec()
        dialog.deleteLater()

    def _toggle_info(self) -> None:
        visible = not self.info_panel.isVisible()
        self.info_panel.setVisible(visible)
        self.info_toggle.setText("收起说明" if visible else "操作说明")

    def showEvent(self, event):
        super().showEvent(event)
        self._in_tray = False
        if self.training_nav.isChecked():
            self.show_training()
        elif self._dirty:
            self.reload_cards()
        self._schedule_layout()

    def closeEvent(self, event) -> None:
        if not self._release_training():
            event.ignore()
            return
        self._search_timer.stop()
        self._search_query = self.search_edit.text().strip().lower()
        self._in_tray = True
        self._release_cards()
        super().closeEvent(event)
