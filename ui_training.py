"""按需创建的写作工作台。所有网络结果在 UI 线程按任务身份提交。"""
import re
import threading

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
    QScrollArea, QSizePolicy, QSplitter, QStackedWidget, QTextBrowser, QVBoxLayout, QWidget,
)

from async_tasks import TaskRunner
from config import load_config
from llm_service import LLMService
from papers import decode_image, options
from training import RUBRIC, evaluate, fetch_images, select_task
from training_store import TrainingStore
from ui_theme import PALETTE, repolish
from ui_training_dialogs import (
    ComparisonDialog, CorrectionDialog, FigureDialog, HistoryDialog, TopicDialog,
    button, error_text, html_text, label, local_time, science_label,
)


def count_english(text):
    return len(re.findall(r"[A-Za-z]+(?:[-'’][A-Za-z]+)*", text))


class FigureLabel(QLabel):
    clicked = Signal()

    def __init__(self, data):
        super().__init__()
        self.original = QPixmap.fromImage(decode_image(data, 1800))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("点击查看大图")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(1)
        self._fit(440)

    def _fit(self, width):
        width = min(max(1, width), self.original.width())
        scaled = self.original.scaledToWidth(width, Qt.TransformationMode.SmoothTransformation)
        self.setPixmap(scaled)
        self.setFixedHeight(scaled.height())

    def resizeEvent(self, event):
        if event.size().width() != event.oldSize().width():
            self._fit(event.size().width())
        super().resizeEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)


class TrainingPage(QWidget):
    def __init__(self, storage, on_added, open_settings, resume=None):
        super().__init__()
        self.repo = TrainingStore(storage)
        self.on_added, self.settings = on_added, open_settings
        self.task = None
        self.images = []
        self.attempt = None
        self.runner = TaskRunner(self)
        self._cancelled = threading.Event()
        self._busy = ""
        self._narrow = None
        self._draft_timer = QTimer(self)
        self._draft_timer.setSingleShot(True)
        self._draft_timer.setInterval(450)
        self._draft_timer.timeout.connect(self.flush_draft)
        self._build()
        self._show_task(self.repo.load(resume))

    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(9)
        controls = QHBoxLayout()
        self.swap = button("换一题", self.choose)
        self.next = button("同篇下一段", lambda: self.choose(True))
        controls.addWidget(self.swap)
        controls.addWidget(self.next)
        self.meta = label("", "Subtle", True)
        controls.addWidget(self.meta, 1)
        self.history = button("历史记录", self.show_history)
        self.options = button("选题设置", self.preferences)
        controls.addWidget(self.history)
        controls.addWidget(self.options)
        root.addLayout(controls)
        status_row = QHBoxLayout()
        self.status = label("", "Subtle", True)
        self.cancel_btn = button("停止", self.cancel)
        self.setup_btn = button("配置模型", self.settings)
        self.load_btn = button("重载原图", self.load_images)
        status_row.addWidget(self.status, 1)
        for btn in (self.cancel_btn, self.setup_btn, self.load_btn):
            status_row.addWidget(btn)
        root.addLayout(status_row)
        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)
        self.empty = QWidget()
        empty_layout = QVBoxLayout(self.empty)
        empty_layout.setContentsMargins(24, 20, 24, 20)
        empty_layout.addStretch(2)
        self.intro = label("从一段研究结果开始", "AppTitle")
        self.selection = label("", "SectionTitle", True)
        for widget in (self.intro, self.selection, label(
            "阅读中文题面和论文原图，用英文重写 80–180 词的论证。\n"
            "提交后先看分项反馈，自主修改，再揭示原文和建议改写。",
            "", True
        )):
            widget.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty_layout.addWidget(widget)
            empty_layout.addSpacing(8)
        self.first = button("获取练习题", self.choose, "primary")
        empty_layout.addWidget(self.first, 0, Qt.AlignmentFlag.AlignHCenter)
        empty_layout.addSpacing(8)
        empty_layout.addWidget(label("仅选整刊开放获取的研究论文，保留配图和出处。", "Subtle"),
                               0, Qt.AlignmentFlag.AlignHCenter)
        empty_layout.addStretch(3)
        self.stack.addWidget(self.empty)

        self.practice = QWidget()
        area = QVBoxLayout(self.practice)
        area.setContentsMargins(0, 0, 0, 0)
        self.mode_bar = QHBoxLayout()
        self.prompt_btn = button("中文题面与原图", lambda: self._view("prompt"))
        self.edit_btn = button("英文写作", lambda: self._view("editor"))
        self.result_btn = button("评阅反馈", lambda: self._view("feedback"))
        for btn in (self.prompt_btn, self.edit_btn, self.result_btn):
            btn.setCheckable(True)
            btn.setObjectName("FilterButton")
            self.mode_bar.addWidget(btn)
        self.mode_bar.addStretch(1)
        self.version = QComboBox()
        self.version.setMinimumWidth(148)
        self.version.currentIndexChanged.connect(self.select_version)
        self.mode_bar.addWidget(self.version)
        self.issue_btn = button("修正题面", self.correct, "ghost")
        self.mode_bar.addWidget(self.issue_btn)
        area.addLayout(self.mode_bar)
        self.split = QSplitter(Qt.Orientation.Horizontal)
        self.split.setChildrenCollapsible(False)
        self.split.setHandleWidth(10)
        self.question = QScrollArea()
        self.question.setWidgetResizable(True)
        self.question.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.question.setFrameShape(QFrame.Shape.NoFrame)
        self.split.addWidget(self.question)

        self.right = QStackedWidget()
        self.compose = QWidget()
        write = QVBoxLayout(self.compose)
        write.setContentsMargins(0, 0, 0, 0)
        self.editor = QPlainTextEdit()
        self.editor.setObjectName("WritingEditor")
        self.editor.setPlaceholderText("在这里写下英文段落…")
        self.editor.setTabChangesFocus(True)
        self.editor.textChanged.connect(self._changed)
        write.addWidget(self.editor, 1)
        footer = QHBoxLayout()
        self.count = label("", "Subtle")
        self.saved = label("", "Subtle")
        footer.addWidget(self.count)
        footer.addStretch(1)
        footer.addWidget(self.saved)
        write.addLayout(footer)
        self.right.addWidget(self.compose)
        self.feedback = QTextBrowser()
        self.feedback.setOpenExternalLinks(False)
        self.feedback.setObjectName("TrainingFeedback")
        self.right.addWidget(self.feedback)
        self.split.addWidget(self.right)
        self.split.setSizes([480, 520])
        area.addWidget(self.split, 1)
        self.stack.addWidget(self.practice)
        actions = QHBoxLayout()
        self.archive_btn = button("完成训练", self.archive)
        self.archive_btn.setToolTip("归档作答和反馈，仅在本地保留低分辨率历史图片")
        self.compare_btn = button("揭示原文与改写", self.reveal)
        self.revise = button("返回修改", lambda: self._view("editor"), "primary")
        self.submit = button("提交评阅", self.grade, "primary")
        self.hint = label("", "Subtle", True)
        actions.addWidget(self.archive_btn)
        actions.addWidget(self.hint, 1)
        actions.addWidget(self.compare_btn)
        actions.addWidget(self.revise)
        actions.addWidget(self.submit)
        area.addLayout(actions)
        self._mode = "editor"
        self._message("")

    def _message(self, text="", *, error=False, setup=False):
        self.status.setObjectName("ErrorText" if error else "Subtle")
        repolish(self.status)
        self.status.setText(text)
        self.status.setVisible(bool(text))
        self.setup_btn.setVisible(setup)
        self.cancel_btn.setVisible(bool(self._busy))
        self.load_btn.setVisible(bool(self.task) and not self.task["archived"]
                                 and not self.images and not self._busy)

    def _welcome(self):
        cfg = options(load_config())
        topics = "、".join(cfg["keywords"][:3]) or "不限主题"
        if len(cfg["keywords"]) > 3:
            topics += f" 等 {len(cfg['keywords'])} 个关键词"
        self.selection.setText(f"{len(cfg['journals'])} 本期刊  ·  {cfg['start']}–{cfg['end']}  ·  "
                               + topics)

    def _changed(self):
        text = self.editor.toPlainText()
        self.count.setText(f"{count_english(text)} 个英文词")
        if self.task and not self.task["archived"]:
            self.saved.setText("正在保存…")
            self._draft_timer.start()
        self._actions()

    def flush_draft(self):
        self._draft_timer.stop()
        if self.task and not self.task["archived"]:
            draft = self.editor.toPlainText()
            if draft == self.task["draft"]:
                self.saved.setText("已保存到本地")
                return True
            try:
                self.repo.save_draft(self.task["id"], draft)
                self.task["draft"] = draft
                self.saved.setText("已保存到本地")
            except Exception as exc:
                self.saved.setText("保存失败")
                self._message(error_text(exc), error=True)
                return False
        return True

    def _show_task(self, task, images=None, version_id=None):
        self._draft_timer.stop()
        self.task, self.images, self.attempt = task, images or [], None
        self._message()
        self.stack.setCurrentWidget(self.practice if task else self.empty)
        self.swap.setVisible(bool(task))
        self.next.setVisible(bool(task))
        if not task:
            self.meta.setText("结果与讨论 · 英文回译")
            self._welcome()
            self._actions()
            return
        self.meta.setText(f"{task['journal']}  ·  {task['year']}  ·  {task['section']}")
        self.editor.blockSignals(True)
        self.editor.setPlainText(task["draft"])
        self.editor.setReadOnly(bool(task["archived"]))
        self.editor.blockSignals(False)
        self.count.setText(f"{count_english(task['draft'])} 个英文词")
        self.saved.setText("已完成 · 只读" if task["archived"] else "已保存到本地")
        self._render_question()
        self._versions(version_id)
        self._view("feedback" if self.attempt and task["archived"] else
                   ("prompt" if self.width() < 1020 else "editor"))
        if not task["archived"] and not self.images:
            self.load_images()

    def _render_question(self):
        task = self.task
        box = QFrame()
        box.setObjectName("WritingPrompt")
        layout = QVBoxLayout(box)
        layout.setContentsMargins(17, 14, 17, 18)
        layout.setSpacing(10)
        header = QHBoxLayout()
        header.addWidget(label("中文题面", "SectionTitle"))
        header.addStretch(1)
        kind = "原文节选" if task["source"].get("fragment") else "原段落"
        header.addWidget(label(f'{kind} {len(task["original"].split())} 词', "Subtle"))
        layout.addLayout(header)
        if task["issue"]:
            layout.addWidget(label("已校订 · " + task["issue"], "Subtle", True))
        layout.addWidget(science_label(task["chinese"], "BodyText"))
        for idx, fig in enumerate(task["figures"]):
            data = self.images[idx] if self.images else fig["thumbnail"]
            title = QHBoxLayout()
            title.addWidget(label(fig["label"], "SectionTitle"))
            title.addStretch()
            title.addWidget(button("放大原图" if self.images else "查看缩略图",
                                   lambda _, i=idx: self.zoom(i), "ghost"))
            layout.addLayout(title)
            picture = FigureLabel(data)
            picture.clicked.connect(lambda i=idx: self.zoom(i))
            layout.addWidget(picture)
            layout.addWidget(science_label(fig["chinese"], "CaptionText"))
        layout.addSpacing(6)
        src = task["source"]
        byline = (src["authors"][0] + (" 等" if len(src["authors"]) > 1 else "")) if src["authors"] else task["journal"]
        layout.addWidget(label(f"{byline}  ·  {src['license']}  ·  题面及图注已翻译\nDOI  {task['doi']}",
                               "Subtle", True))
        layout.addStretch(1)
        self.question.setWidget(box)

    def zoom(self, index):
        fig = self.task["figures"][index]
        data = self.images[index] if self.images else fig["thumbnail"]
        dialog = FigureDialog(data, fig["label"] + (" · 论文原图" if self.images else " · 历史缩略图"), self)
        dialog.exec()
        dialog.deleteLater()


    def _versions(self, version_id=None):
        self._attempts = self.repo.versions(self.task["id"])
        self.version.blockSignals(True)
        self.version.clear()
        for entry in self._attempts:
            self.version.addItem(f"第 {entry['version']} 版   {entry['score']} 分 · {entry['grade']}", entry["id"])
        if version_id is not None:
            self.version.setCurrentIndex(max(0, self.version.findData(version_id)))
        self.version.blockSignals(False)
        self._render_feedback()

    def select_version(self, idx):
        if idx >= 0:
            self._render_feedback()
            self._view("feedback")

    def _render_feedback(self):
        aid = self.version.currentData()
        if aid is None:
            self.attempt = None
            self.feedback.clear()
            return
        a = self.attempt = self.repo.attempt(self.task["id"], aid)
        f = a["feedback"]
        trend = "　→　".join(str(v["score"]) for v in reversed(self._attempts))
        label_color = PALETTE["primary"]
        parts = [
            f'<h2 style="color:{label_color}">{a["score"]} / 100　{a["grade"]}</h2>',
            f'<p>第 {a["version"]} 版 · {local_time(a["created_at"])} · {html_text(a["model"])}</p>',
            f'<p>历次得分　{trend}</p>',
            f'<p><b>{"已结合原图核查" if f["image_checked"] else "未进行图像核查"}</b>　'
            f'{html_text(f["image_notes"] or "仅依据中文题面与图注评阅。")}</p>',
            f'<p>{html_text(f["strength"])}</p>',
        ]
        if f["prompt_issue"]:
            parts.append(f'<p><b>题面可能有误</b>　{html_text(f["prompt_issue"])}</p>')
        if (a["prompt"]["chinese"] != self.task["chinese"]
                or [f["caption"] for f in a["prompt"]["figures"]] !=
                   [f["chinese"] for f in self.task["figures"]]):
            parts.append('<p><b>此评分使用修正前的题面，原题面见下方。</b></p>')
        for name, maximum in RUBRIC.items():
            parts.append(f'<p><b style="color:{label_color}">{name}　{f["scores"][name]} / {maximum}</b>'
                         f'<br/>{html_text(f["reasons"][name])}</p>')
        if f["issues"]:
            parts.append('<h3>逐项反馈</h3>')
        for i, issue in enumerate(f["issues"], 1):
            parts.append(f'<p><b>{i}. {html_text(issue["category"])}</b>　{html_text(issue["problem"])}</p>')
            if issue["quote"]:
                parts.append(f'<p style="color:{label_color}">{html_text(issue["quote"])}</p>')
            parts.append(f'<p>{html_text(issue["reason"])}<br/><b>修改方向</b>　'
                         f'{html_text(issue["direction"])}</p>')
        parts.append(f'<h3>本版作答</h3><p>{html_text(a["body"])}</p>')
        parts.append(f'<h3>评阅时的题面</h3><p>{html_text(a["prompt"]["chinese"])}</p>')
        for figure in a["prompt"]["figures"]:
            parts.append(f'<p>{html_text(figure["label"])}　{html_text(figure["caption"])}</p>')
        self.feedback.setHtml('<div style="line-height:150%">' + "".join(parts) + "</div>")
        self.feedback.verticalScrollBar().setValue(0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._narrow != (self.width() < 1020):
            self._view(self._mode)

    def _view(self, mode):
        self._narrow = self.width() < 1020
        if mode == "prompt" and not self._narrow:
            mode = "editor"
        self._mode = mode
        self.prompt_btn.setVisible(self._narrow)
        self.prompt_btn.setChecked(mode == "prompt")
        self.edit_btn.setChecked(mode == "editor")
        self.result_btn.setChecked(mode == "feedback")
        self.question.setVisible(mode == "prompt" or not self._narrow)
        self.right.setVisible(mode != "prompt")
        self.right.setCurrentWidget(self.feedback if mode == "feedback" else self.compose)
        self._actions()

    def _actions(self):
        busy = bool(self._busy)
        for btn in (self.first, self.swap, self.next, self.history, self.options, self.version):
            btn.setEnabled(not busy)
        if not self.task:
            return
        archived = bool(self.task["archived"])
        rated = bool(self.attempt)
        self.version.setVisible(rated)
        self.result_btn.setVisible(rated)
        self.issue_btn.setVisible(rated and not archived)
        self.issue_btn.setEnabled(not busy)
        self.compare_btn.setVisible(rated)
        self.compare_btn.setEnabled(not busy)
        self.compare_btn.setText("查看原文与改写" if rated and self.attempt.get("comparison") else "揭示原文与改写")
        self.archive_btn.setVisible(rated and not archived)
        self.archive_btn.setEnabled(not busy)
        self.revise.setVisible(not archived and self._mode != "editor")
        self.revise.setText("开始写作" if self._mode == "prompt" else "返回修改")
        self.submit.setVisible(not archived and self._mode == "editor")
        self.submit.setEnabled(not busy and count_english(self.editor.toPlainText()) > 0)
        self.submit.setText("再次评阅" if rated else "提交评阅")
        if archived:
            hint = "训练已完成 · 仅保留缩略图"
        elif rated:
            hint = "可先修改，再按需对照原文。"
        else:
            hint = "独立评分只参考题面、图注和可用配图。"
        self.hint.setText(hint)

    def _start(self, name, worker, callback):
        if self._busy:
            return
        self._busy = name
        self._cancelled = threading.Event()
        event = self._cancelled
        path = self.repo.store.db_path.resolve()
        self._message(name)
        self._actions()

        def finish(result=None, error=None):
            if event.is_set() or path != self.repo.store.db_path.resolve():
                return
            self._busy = ""
            self._message()
            try:
                if error:
                    self._message(error_text(error), error=True)
                else:
                    callback(result)
            except Exception as exc:
                self._message(error_text(exc), error=True)
            self._actions()

        self.runner.run_latest(lambda: worker(event.is_set), finish, lambda exc: finish(error=exc))

    def cancel(self):
        self._cancelled.set()
        self.runner.cancel_pending()
        self._busy = ""
        self._message("已停止等待，当前内容已保留。已发出的模型请求仍可能计费。")
        self._actions()

    def _configured(self):
        if not load_config().get("api_key", "").strip():
            self._message("请先配置模型服务，再开始写作训练。", error=True, setup=True)
            return False
        return True

    def choose(self, same=False):
        if not self._configured() or not self.flush_draft():
            return
        cfg = load_config().copy()
        used, seen = self.repo.used()
        base = self.task if same else None

        def opened(item):
            # 请求期间允许继续输入，换题前保存最后一次按键。
            if not self.flush_draft():
                return
            tid = self.repo.create(item)
            self._show_task(self.repo.load(tid), [f["image"] for f in item["figures"]])

        self._start("正在核验开放期刊、匹配配图并翻译段落…",
                    lambda cancel: select_task(cfg, used, seen, base, cancel), opened)

    def load_images(self):
        task = self.task
        if not task or task["archived"]:
            return

        def loaded(images):
            self.images = images
            self._render_question()
            self._message()

        self._start("正在载入论文原图，当前可查看缩略图…",
                    lambda cancel: fetch_images(task, cancel), loaded)

    def grade(self):
        if not self._configured() or not self.flush_draft() or self.task["archived"]:
            return
        cfg = load_config().copy()
        body = self.task["draft"].strip()
        if not count_english(body):
            self._message("请先输入英文作答。", error=True)
            return
        task, images = self.task, self.images
        service = LLMService.from_config(cfg)

        def reviewed(result):
            aid = self.repo.submit(task["id"], result)
            self._versions(aid)
            self._view("feedback")

        self._start("正在独立评阅提交时的版本，期间的修改会另存为草稿…",
                    lambda _: evaluate(service, task, body, images, cfg.get("training_vision", "auto")),
                    reviewed)

    def reveal(self):
        if not self.attempt:
            return
        dialog = ComparisonDialog(self.repo, self.task, self.attempt, self.on_added, self)
        dialog.exec()
        dialog.deleteLater()
        self._actions()

    def correct(self):
        if not self.flush_draft():
            return
        hint = ((self.attempt.get("comparison") or {}).get("prompt_issue")
                or self.attempt["feedback"].get("prompt_issue", ""))
        dialog = CorrectionDialog(self.repo, self.task, hint, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._show_task(self.repo.load(self.task["id"]), self.images, self.attempt["id"])
            self._message("题面已修正，可重新提交以获得新的评阅记录。")
        dialog.deleteLater()

    def archive(self):
        if not self.flush_draft():
            return
        if not self._attempts:
            return
        latest = self.repo.attempt(self.task["id"], self._attempts[0]["id"])
        if self.task["draft"].strip() != latest["body"]:
            if QMessageBox.question(self, "确认完成训练", "当前草稿与最近提交稿不同。归档会保留草稿和已有评分，但不能再提交。仍要完成吗？",
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        try:
            self.repo.archive(self.task["id"])
            self._show_task(self.repo.load(self.task["id"]))
            self._message("已归档。可在历史记录中查看每版作答与评阅。")
        except Exception as exc:
            self._message(error_text(exc), error=True)

    def preferences(self):
        dialog = TopicDialog(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._welcome()
            self._message("选题设置已保存，新条件将在下次换题时使用。")
        dialog.deleteLater()

    def show_history(self):
        if not self.flush_draft():
            return
        dialog = HistoryDialog(self.repo, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._show_task(self.repo.load(dialog.chosen))
        dialog.deleteLater()

    def suspend(self):
        if not self.flush_draft():
            return False
        self._cancelled.set()
        self.runner.cancel_pending()
        self.images = []
        return self.task["id"] if self.task else None
