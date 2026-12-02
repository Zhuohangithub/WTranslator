import html
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Dict, List, Optional

from PySide6.QtCore import Qt, QTimer, Signal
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
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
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
    PROVIDER_PRESETS,
    create_desktop_shortcut,
    get_current_version,
    get_data_dir,
    load_config,
    migrate_data_dir,
    save_config,
)
from extractor import SelectionContext, classify_selection, count_words
from llm_service import fetch_available_models
from storage import VocabStorage
from ui_theme import (
    CARD_STATUS_LABELS,
    PALETTE,
    build_dialog_stylesheet,
    build_main_stylesheet,
    format_user_error,
    repolish,
)
from updater import UpdateInfo, apply_online_update, check_for_updates, restart_application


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

    STYLE_MAP = {
        "blue": {
            "accent": PALETTE["blue_accent"],
            "tag_bg": PALETTE["blue_tag_bg"],
            "tag_fg": PALETTE["blue_accent"],
            "status_text": f"● {CARD_STATUS_LABELS['blue']}",
        },
        "red": {
            "accent": PALETTE["red_accent"],
            "tag_bg": PALETTE["red_tag_bg"],
            "tag_fg": PALETTE["red_accent"],
            "status_text": f"● {CARD_STATUS_LABELS['red']}",
        },
        "yellow": {
            "accent": PALETTE["yellow_accent"],
            "tag_bg": PALETTE["yellow_tag_bg"],
            "tag_fg": PALETTE["yellow_accent"],
            "status_text": f"● {CARD_STATUS_LABELS['yellow']}",
        },
    }

    def __init__(
        self, data: Dict[str, Any], parent: Optional[QWidget] = None
    ) -> None:
        super().__init__(parent)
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
        self.term_lbl.setMinimumWidth(0)
        header.addWidget(self.term_lbl)

        self.phonetic_lbl = QLabel()
        self.phonetic_lbl.setObjectName("CardPhonetic")
        self.phonetic_lbl.setMinimumWidth(0)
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

        # 3. 底部栏：复习统计 + 展开历史句子
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.stats_lbl = QLabel()
        self.stats_lbl.setObjectName("CardStats")
        footer.addWidget(self.stats_lbl)

        footer.addStretch(1)

        self.click_hint_lbl = QLabel("点击卡片空白处打卡")
        self.click_hint_lbl.setObjectName("CardHint")
        footer.addWidget(self.click_hint_lbl)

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

        self.refresh_ui(data)

    # ------------------------------------------------------------------
    # 渲染
    # ------------------------------------------------------------------
    def refresh_ui(self, data: Dict[str, Any]) -> None:
        self.data = data
        color_key = data.get("box_color", "blue")
        theme = self.STYLE_MAP.get(color_key, self.STYLE_MAP["blue"])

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
        sents = data.get("sentences") or []
        sent_cnt = len(sents)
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
        sents = self.data.get("sentences") or []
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
        sent_cnt = len(self.data.get("sentences") or [])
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
        self.setMinimumWidth(560)
        self.setStyleSheet(build_dialog_stylesheet())
        self._focus_api_key = focus_api_key
        self._before_migrate = before_migrate
        self._task_runner: Optional[TaskRunner] = None
        self._fetching = False

        cfg = load_config()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)

        intro = QLabel("模型服务、取词范围与数据目录设置会立即生效。")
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
            "开启全局划词模式（除 Word 外，在浏览器/阅读器中也弹出 T 图标）"
        )
        self.global_chk.setChecked(bool(cfg.get("global_mode", False)))
        form.addRow("取词范围：", self.global_chk)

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
        form.addRow("桌面快捷方式：", shortcut_btn)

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
        self.setWindowTitle("模拟划词翻译测试")
        self.setMinimumWidth(500)
        self.setStyleSheet(build_dialog_stylesheet())
        self.on_trigger_context = on_trigger_context

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(10)

        form = QFormLayout()
        form.setSpacing(9)

        self.sel_edit = QLineEdit("ephemeral")
        self.sel_edit.setPlaceholderText("输入模拟划选的单词、短语或长句")
        form.addRow("模拟划选文本：", self.sel_edit)

        self.sent_edit = QLineEdit(
            "Fame in the internet age is often ephemeral, fading away within a few days."
        )
        self.sent_edit.setPlaceholderText(
            "输入该词所在的完整英文句子（可留空或输入超上限长句测试拦截）"
        )
        form.addRow("隐形捕获原句：", self.sent_edit)

        layout.addLayout(form)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        run_btn = QPushButton("立即触发 T 图标翻译弹窗")
        _set_variant(run_btn, "primary")
        run_btn.clicked.connect(lambda: self._on_run("translate"))
        btn_row.addWidget(run_btn)

        corr_btn = QPushButton("触发纠错模式弹窗")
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

    FIRST_BATCH_SIZE = 35
    APPEND_BATCH_SIZE = 30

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
        self._pending_ids: List[int] = []
        self._render_token = 0

        self.setWindowTitle(
            f"WTranslator v{get_current_version()} - 英语词句复习卡片库"
        )
        self.resize(1180, 780)
        self.setMinimumSize(880, 560)
        self.setStyleSheet(build_main_stylesheet())

        central = QWidget()
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(18, 14, 18, 12)
        root_layout.setSpacing(9)

        # ---- 顶栏：标题 + 等宽统计 + 安静的操作按钮 ----
        top_bar = QHBoxLayout()
        top_bar.setSpacing(8)

        title_col = QVBoxLayout()
        title_col.setSpacing(0)
        self.title_lbl = QLabel("词句复习库")
        self.title_lbl.setObjectName("AppTitle")
        title_col.addWidget(self.title_lbl)

        self.stats_lbl = QLabel("共 0 词 · 待复习 0")
        self.stats_lbl.setObjectName("TopStats")
        title_col.addWidget(self.stats_lbl)
        top_bar.addLayout(title_col)
        top_bar.addStretch(1)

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

        root_layout.addLayout(top_bar)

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

        # ---- 卡片滚动区 ----
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)

        self.cards_container = QWidget()
        self.cards_container.setObjectName("CardsCanvas")
        self.cards_layout = QVBoxLayout(self.cards_container)
        self.cards_layout.setContentsMargins(2, 2, 8, 2)
        self.cards_layout.setSpacing(10)

        self._empty_lbl = QLabel(
            "当前列表暂无卡片。\n"
            "在 Word 中划选生词或短语并点击『T』图标，"
            "或点击右上角『模拟划词』开始。"
        )
        self._empty_lbl.setObjectName("EmptyState")
        self._empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_lbl.setWordWrap(True)
        self.cards_layout.addWidget(self._empty_lbl)
        self.cards_layout.addStretch(1)

        self.scroll.setWidget(self.cards_container)
        root_layout.addWidget(self.scroll, 1)

        # ---- 页底单行按需折叠说明 ----
        footer = QHBoxLayout()
        self.info_toggle = QPushButton("操作说明 ▾")
        _set_variant(self.info_toggle, "ghost")
        self.info_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.info_toggle.clicked.connect(self._toggle_info)
        footer.addWidget(self.info_toggle)
        footer.addStretch(1)
        root_layout.addLayout(footer)

        self.info_panel = QLabel(
            "在 Word 中划词后，点击左侧半透明 <b>T</b> 图标查词并自动收录；"
            "点击右侧 <b>C</b> 框可识别所在句子、判断用词是否合适并给出可替代词（不存单词本）。"
            "点击卡片空白处代表已复习一次；超过 7 天未复习会显示暗砖红状态；"
            "移出列表后若再次划到该词，会以“又回来啦”状态重新回归。"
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
    def reload_cards(self, from_db: bool = True) -> None:
        """从数据库批量加载一次，或仅按当前内存数据重新过滤渲染。"""
        if from_db:
            db_path = self.storage.db_path.resolve()
            cards = self.storage.list_active_cards()
            if db_path != self._cards_db_path:
                for widget in self._widget_pool.values():
                    self.cards_layout.removeWidget(widget)
                    widget.hide()
                    widget.deleteLater()
                self._widget_pool.clear()
                self._card_widgets.clear()
                self._cards_db_path = db_path
            self._all_cards = cards
        self._card_index = {card["id"]: card for card in self._all_cards}
        self._update_counts()
        self._apply_filter_and_render()

    def _matches_current_view(self, card: Dict[str, Any]) -> bool:
        if (
            self._filter_color != "all"
            and card.get("box_color") != self._filter_color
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

    def _apply_filter_and_render(self) -> None:
        self._render_token += 1
        token = self._render_token
        self._pending_ids = []

        filtered = [
            card for card in self._all_cards if self._matches_current_view(card)
        ]

        # 只移除已挂载的卡片控件并隐藏，保留实例池供后续筛选复用。
        while self.cards_layout.count() > 2:
            item = self.cards_layout.takeAt(1)
            widget = item.widget()
            if widget is not None:
                widget.hide()
        self._card_widgets.clear()

        if not filtered:
            if self._all_cards:
                self._empty_lbl.setText(
                    "没有匹配的卡片。\n试试清除搜索词，或切换到其他筛选视角。"
                )
            else:
                self._empty_lbl.setText(
                    "当前列表暂无卡片。\n"
                    "在 Word 中划选生词或短语并点击『T』图标，"
                    "或点击右上角『模拟划词』开始。"
                )
            self._empty_lbl.show()
            return

        self._empty_lbl.hide()
        first_batch = filtered[: self.FIRST_BATCH_SIZE]
        self._pending_ids = [card["id"] for card in filtered[self.FIRST_BATCH_SIZE :]]
        self._mount_cards(first_batch)
        if self._pending_ids:
            QTimer.singleShot(0, lambda: self._append_batch(token))

    def _mount_cards(self, cards: List[Dict[str, Any]]) -> None:
        for card in cards:
            vocab_id = card["id"]
            widget = self._widget_pool.get(vocab_id)
            if widget is None:
                widget = VocabCardWidget(card, self.cards_container)
                widget.reviewed.connect(self._on_card_reviewed)
                widget.deleted.connect(self._on_card_deleted)
                self._widget_pool[vocab_id] = widget
            elif widget.data is not card:
                widget.refresh_ui(card)
            # 插在拉伸项之前，保持“空状态 / 卡片 / 弹簧”的布局结构。
            self.cards_layout.insertWidget(self.cards_layout.count() - 1, widget)
            widget.show()
            self._card_widgets[vocab_id] = widget

    def _append_batch(self, token: int) -> None:
        if token != self._render_token or not self._pending_ids:
            return
        batch_ids = self._pending_ids[: self.APPEND_BATCH_SIZE]
        del self._pending_ids[: self.APPEND_BATCH_SIZE]
        batch = [
            self._card_index[card_id]
            for card_id in batch_ids
            if card_id in self._card_index
        ]
        self._mount_cards(batch)
        if self._pending_ids:
            QTimer.singleShot(0, lambda: self._append_batch(token))

    # ------------------------------------------------------------------
    # 局部增量操作
    # ------------------------------------------------------------------
    def _on_card_reviewed(self, vocab_id: int) -> None:
        updated = self.storage.mark_reviewed(vocab_id)
        if not updated:
            return

        replaced = False
        for index, card in enumerate(self._all_cards):
            if card["id"] == vocab_id:
                self._all_cards[index] = updated
                replaced = True
                break
        if not replaced:
            self._all_cards.append(updated)
        self._card_index[vocab_id] = updated

        widget = self._widget_pool.get(vocab_id)
        if widget is not None and widget.data is not updated:
            widget.refresh_ui(updated)
        self._update_counts()

    def _on_card_deleted(self, vocab_id: int) -> None:
        self.storage.soft_delete_card(vocab_id)
        self._all_cards = [
            card for card in self._all_cards if card["id"] != vocab_id
        ]
        self._card_index.pop(vocab_id, None)
        self._pending_ids = [
            card_id for card_id in self._pending_ids if card_id != vocab_id
        ]

        widget = self._card_widgets.pop(vocab_id, None)
        if widget is None:
            widget = self._widget_pool.pop(vocab_id, None)
        else:
            self._widget_pool.pop(vocab_id, None)
        if widget is not None:
            self.cards_layout.removeWidget(widget)
            widget.hide()
            widget.deleteLater()

        self._update_counts()
        if not self._card_widgets and not self._pending_ids:
            self._empty_lbl.setText(
                "当前列表暂无卡片。\n"
                "在 Word 中划选生词或短语并点击『T』图标，"
                "或点击右上角『模拟划词』开始。"
                if not self._all_cards
                else "当前筛选下已没有卡片。"
            )
            self._empty_lbl.show()

    # ------------------------------------------------------------------
    # 弹窗与说明
    # ------------------------------------------------------------------
    def open_settings_dialog(self, focus_api_key: bool = False) -> None:
        self._flush_search()
        dialog = SettingsDialog(
            self,
            focus_api_key=focus_api_key,
            before_migrate=self.storage.close,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.reload_cards()

    def open_settings(self) -> None:
        self.open_settings_dialog(focus_api_key=False)

    def open_update_dialog(self) -> None:
        dialog = UpdateDialog(self)
        dialog.exec()

    def _open_manual_test(self) -> None:
        if not self.on_manual_test:
            return
        dialog = ManualTestDialog(self.on_manual_test, self)
        dialog.exec()

    def _toggle_info(self) -> None:
        visible = not self.info_panel.isVisible()
        self.info_panel.setVisible(visible)
        self.info_toggle.setText("收起说明 ▴" if visible else "操作说明 ▾")

    def closeEvent(self, event) -> None:
        self._search_timer.stop()
        self._render_token += 1
        super().closeEvent(event)
