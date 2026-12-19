"""写作训练的设置、历史、原图查看及提交后原文对照。"""
import html
import re
from datetime import date, datetime

from PySide6.QtCore import Qt, QTimer, QDate
from PySide6.QtGui import QPixmap, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDateEdit, QDialog,
    QGraphicsScene, QGraphicsView, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSpinBox, QSplitter,
    QTableWidget, QTableWidgetItem, QTabWidget, QTextBrowser, QVBoxLayout, QWidget,
)

from async_tasks import TaskRunner
from config import load_config, save_config
from llm_service import LLMService
from papers import JOURNALS, KEYWORDS, TrainingError, decode_image, options
from training import add_expression, compare
from ui_theme import PALETTE, format_user_error


def label(text="", name="", wrap=False):
    w = QLabel()
    w.setTextFormat(Qt.TextFormat.PlainText)
    w.setText(text)
    w.setWordWrap(wrap)
    if name:
        w.setObjectName(name)
    return w


def button(text, slot, style="default"):
    w = QPushButton(text)
    w.setProperty("variant", style)
    w.setCursor(Qt.CursorShape.PointingHandCursor)
    w.setAutoDefault(False)
    w.clicked.connect(slot)
    return w


def html_text(text):
    return html.escape(str(text)).replace("\n", "<br/>")


def science_html(text):
    """对 JATS 的非数字上下标做显示转换，原文、题面和评阅输入均保留纯文本。"""
    def script(m):
        tag = "sup" if m[1] == "^" else "sub"
        return f"<{tag}>{m[2]}</{tag}>"
    return re.sub(r"([_^])\(([^()<>]{1,60})\)", script, html_text(text))


def science_label(text, style):
    widget = label("", style, True)
    widget.setTextFormat(Qt.TextFormat.RichText)
    widget.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    widget.setText('<div style="line-height:145%">' + science_html(text) + "</div>")
    return widget


def error_text(exc):
    if isinstance(exc, TrainingError):
        return str(exc)
    if isinstance(exc, (ValueError, TypeError, KeyError, IndexError)):
        return "模型返回的结构不完整，已保留当前内容。请重试或更换模型。"
    return format_user_error(exc)


def local_time(iso):
    return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M")


def _size(dialog, width, height):
    area = dialog.screen().availableGeometry()
    dialog.resize(min(width, area.width()-48), min(height, area.height()-60))


class TopicDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("选题设置")
        _size(self, 610, 580)
        cfg = load_config()
        opts = options(cfg)
        root = QVBoxLayout(self)
        root.setSpacing(10)
        root.addWidget(label("期刊全名或 ISSN  ·  每行一本", "SectionTitle"))
        self.names = QPlainTextEdit("\n".join(opts["journals"]))
        root.addWidget(self.names, 2)
        root.addWidget(label("仅选 DOAJ 收录的整刊开放期刊，正文和原图需可复用。", "Subtle", True))
        root.addWidget(label("英文关键词  ·  多个词组以逗号或换行分隔，任意匹配", "SectionTitle"))
        self.keys = QPlainTextEdit(", ".join(opts["keywords"]))
        self.keys.setPlaceholderText("留空表示不限主题")
        root.addWidget(self.keys, 1)
        dates = QHBoxLayout()
        dates.addWidget(label("发表年份"))
        self.start, self.end = QSpinBox(), QSpinBox()
        for name, widget in (("start", self.start), ("end", self.end)):
            widget.setRange(1900, date.today().year)
            widget.setValue(opts[name])
            dates.addWidget(widget)
            if name == "start":
                dates.addWidget(label("至"))
        dates.addStretch()
        self.vision = QComboBox()
        self.vision.addItem("自动尝试图像核查", "auto")
        self.vision.addItem("只评阅题面与文字图注", "text")
        self.vision.setCurrentIndex(max(0, self.vision.findData(cfg.get("training_vision"))))
        dates.addWidget(self.vision)
        root.addLayout(dates)
        root.addWidget(label("出题时会发送选中段落和图注，评阅时发送中文题面和你的英文稿。自动核查还会向所配置的模型发送论文配图。", "Subtle", True))
        bar = QHBoxLayout()
        bar.addWidget(button("恢复默认", self.reset, "ghost"))
        bar.addStretch()
        bar.addWidget(button("取消", self.reject))
        bar.addWidget(button("保存", self.save, "primary"))
        root.addLayout(bar)

    def reset(self):
        self.names.setPlainText("\n".join(JOURNALS))
        self.keys.setPlainText(", ".join(KEYWORDS))
        self.start.setValue(date.today().year - 5)
        self.end.setValue(date.today().year)
        self.vision.setCurrentIndex(0)

    def save(self):
        names = list(dict.fromkeys(s.strip() for s in self.names.toPlainText().splitlines() if s.strip()))
        keys = list(dict.fromkeys(s.strip() for s in re.split("[,，;\n；]", self.keys.toPlainText()) if s.strip()))
        if not 1 <= len(names) <= 20 or self.start.value() > self.end.value():
            QMessageBox.warning(self, "请检查选题范围", "请填写 1 到 20 本期刊，并检查起止年份。")
            return
        if len(keys) > 20 or any(len(k) > 100 for k in keys + names):
            QMessageBox.warning(self, "请精简检索条件", "最多使用 20 个词组，每项不超过 100 个字符。")
            return
        try:
            save_config(dict(load_config(), training_journals=names, training_keywords=keys,
                             training_start=self.start.value(), training_end=self.end.value(),
                             training_vision=self.vision.currentData()))
        except OSError as exc:
            QMessageBox.warning(self, "保存失败", format_user_error(exc))
            return
        self.accept()


class HistoryDialog(QDialog):
    PAGE_SIZE = 50

    def __init__(self, repo, parent):
        super().__init__(parent)
        self.setWindowTitle("训练历史")
        _size(self, 1000, 600)
        self.repo = repo
        self.chosen = None
        root = QVBoxLayout(self)
        row = QHBoxLayout()
        self.keyword = QLineEdit()
        self.keyword.setClearButtonEnabled(True)
        self.keyword.setPlaceholderText("标题、DOI、正文或作答")
        row.addWidget(self.keyword, 1)
        self.journal = QComboBox()
        self.journal.addItem("全部期刊", "")
        self.journal.setMaximumWidth(270)
        for journal in repo.journals():
            self.journal.addItem(journal, journal)
        row.addWidget(self.journal)
        self.grade = QComboBox()
        for name, limits in (("全部评级", (None, None)), ("A · 90–100", (90, 100)), ("B · 80–89", (80, 89)),
                             ("C · 70–79", (70, 79)), ("D · 60–69", (60, 69)), ("E · 60 以下", (0, 59))):
            self.grade.addItem(name, limits)
        row.addWidget(self.grade)
        root.addLayout(row)
        dates = QHBoxLayout()
        self.by_date = QCheckBox("最近活动日期")
        dates.addWidget(self.by_date)
        self.start, self.end = QDateEdit(), QDateEdit()
        for widget in (self.start, self.end):
            widget.setCalendarPopup(True)
            widget.setDisplayFormat("yyyy-MM-dd")
            widget.setDate(QDate.currentDate().addDays(-29 if widget is self.start else 0))
            self.by_date.toggled.connect(widget.setEnabled)
            widget.setEnabled(False)
            dates.addWidget(widget)
            if widget is self.start:
                dates.addWidget(label("至"))
        dates.addWidget(button("清除筛选", self.reset, "ghost"))
        dates.addStretch()
        self.count = label("", "Subtle")
        self.previous = button("上一页", lambda: self.load_page(self.page - 1))
        self.more = button("下一页", lambda: self.load_page(self.page + 1))
        dates.addWidget(self.previous)
        dates.addWidget(self.count)
        dates.addWidget(self.more)
        root.addLayout(dates)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["最近活动", "论文", "期刊", "最新评分", "状态"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(False)
        self.table.setShowGrid(False)
        self.table.verticalHeader().setDefaultSectionSize(36)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.cellDoubleClicked.connect(self.open_selected)
        root.addWidget(self.table, 1)
        self.delay = QTimer(self)
        self.delay.setSingleShot(True)
        self.delay.setInterval(180)
        self.delay.timeout.connect(self.refresh)
        self.keyword.textChanged.connect(lambda: self.delay.start())
        for signal in (self.grade.currentIndexChanged, self.journal.currentIndexChanged,
                       self.start.dateChanged, self.end.dateChanged, self.by_date.toggled):
            signal.connect(self.refresh)
        bar = QHBoxLayout()
        bar.addWidget(label("打开题目可查看各版反馈、分数变化和已保存的对照。", "Subtle"))
        bar.addStretch()
        bar.addWidget(button("关闭", self.reject))
        self.open_btn = button("打开记录", self.open_selected, "primary")
        bar.addWidget(self.open_btn)
        root.addLayout(bar)
        self.refresh()

    def reset(self):
        self.keyword.clear()
        self.grade.setCurrentIndex(0)
        self.journal.setCurrentIndex(0)
        self.by_date.setChecked(False)
        self.start.setDate(QDate.currentDate().addDays(-29))
        self.end.setDate(QDate.currentDate())
        self.refresh()

    def refresh(self, *_):
        self.load_page(0)

    def load_page(self, page):
        self.page = max(0, page)
        def bound(w):
            return w.date().toString("yyyy-MM-dd") if self.by_date.isChecked() else ""

        start = self.page * self.PAGE_SIZE
        rows = self.repo.history(self.keyword.text(), self.journal.currentData(),
                                 bound(self.start), bound(self.end), *self.grade.currentData(),
                                 limit=self.PAGE_SIZE+1, offset=start)
        self.previous.setEnabled(bool(self.page))
        self.more.setEnabled(len(rows) > self.PAGE_SIZE)
        rows = rows[:self.PAGE_SIZE]
        if not rows:
            self.count.setText("没有匹配记录")
        elif not start and not self.more.isEnabled():
            self.count.setText(f"{len(rows)} 道题")
        else:
            self.count.setText(f"第 {start+1}–{start+len(rows)} 题")
        self.open_btn.setEnabled(bool(rows))
        self.table.setRowCount(len(rows))
        for i, record in enumerate(rows):
            score = f"{record['score']} · {record['grade']}  (第 {record['version']} 版)" if record["grade"] else "待评阅"
            for col, text in enumerate([local_time(record["updated_at"]), record["title"], record["journal"],
                                        score, "已完成" if record["archived"] else "练习中"]):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                item.setData(Qt.ItemDataRole.UserRole, record["id"])
                self.table.setItem(i, col, item)
        if rows:
            self.table.selectRow(0)

    def open_selected(self, *_):
        row = self.table.currentRow()
        if row >= 0:
            self.chosen = self.table.item(row, 0).data(Qt.ItemDataRole.UserRole)
            self.accept()


class FigureDialog(QDialog):
    def __init__(self, blob, title, parent):
        super().__init__(parent)
        self.setWindowTitle(title)
        _size(self, 1080, 800)
        layout = QVBoxLayout(self)
        scene = QGraphicsScene(self)
        scene.addPixmap(QPixmap.fromImage(decode_image(blob)))
        self.view = QGraphicsView(scene)
        self.view.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        self.view.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.view.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        layout.addWidget(self.view, 1)
        toolbar = QHBoxLayout()
        toolbar.addWidget(button("适应窗口", self.fit))
        toolbar.addWidget(button("缩小", lambda: self.zoom(0.8)))
        toolbar.addWidget(button("放大", lambda: self.zoom(1.25)))
        toolbar.addWidget(button("原始尺寸", self.view.resetTransform))
        toolbar.addStretch()
        toolbar.addWidget(button("关闭", self.accept))
        layout.addLayout(toolbar)
        QTimer.singleShot(0, self.fit)

    def fit(self):
        self.view.fitInView(self.view.sceneRect(), Qt.AspectRatioMode.KeepAspectRatio)

    def zoom(self, factor):
        if 0.06 <= self.view.transform().m11() * factor <= 12:
            self.view.scale(factor, factor)


class CorrectionDialog(QDialog):
    def __init__(self, repo, task, hint, parent):
        super().__init__(parent)
        self.setWindowTitle("标记题面问题与修正译文")
        _size(self, 720, 540)
        self.repo, self.task = repo, task
        root = QVBoxLayout(self)
        root.addWidget(label("修改后可用同一份英文稿重新评阅。旧版本保留当时的题面与得分。", "Subtle", True))
        self.issue = QLineEdit(task["issue"] or hint)
        self.issue.setPlaceholderText("问题说明，如温度单位有误")
        root.addWidget(self.issue)
        self.texts = []
        tabs = QTabWidget()
        for name, text in [("题面", task["chinese"]), *[(f["label"], f["chinese"]) for f in task["figures"]]]:
            edit = QPlainTextEdit(text)
            self.texts.append(edit)
            tabs.addTab(edit, name)
        root.addWidget(tabs, 1)
        controls = QHBoxLayout()
        controls.addStretch()
        controls.addWidget(button("取消", self.reject))
        controls.addWidget(button("保存修正", self.save, "primary"))
        root.addLayout(controls)

    def save(self):
        body, *captions = [w.toPlainText().strip() for w in self.texts]
        try:
            self.repo.correct(self.task["id"], body, captions, self.issue.text().strip() or "已人工校订")
        except Exception as exc:
            QMessageBox.warning(self, "未保存", error_text(exc))
            return
        self.accept()


def source_text(task):
    source = task["source"]
    authors = ", ".join(source.get("authors") or [])
    return "\n".join(filter(None, [
        task["title"], authors, task["journal"] + " · " + str(task["year"]) + " · " + task["section"],
        "https://doi.org/" + task["doi"], "https://pmc.ncbi.nlm.nih.gov/articles/" + task["pmcid"] + "/",
        source.get("credit"), source["license"] + " · " + source.get("license_url", ""),
        "正文及原图来自上述开放论文，参考文献标号已略去。中文题面和图注为译文，历史图片经过缩放。",
        "节选自连续完整原句。" if source.get("fragment") else "",
        "题面翻译模型  " + source["translation_model"] if source.get("translation_model") else "",
    ]))


class ComparisonDialog(QDialog):
    def __init__(self, repo, task, attempt, on_added, parent):
        super().__init__(parent)
        self.setWindowTitle(f"原文对照 · 第 {attempt['version']} 版")
        self.repo, self.task, self.attempt = repo, task, attempt
        self.runner = TaskRunner(self)
        self.on_added = on_added
        _size(self, 1320, 780)
        root = QVBoxLayout(self)
        title = label(task["title"], "SectionTitle", True)
        title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(title)
        self.pages = QTabWidget()
        root.addWidget(self.pages, 1)
        self.views = [QTextBrowser() for _ in range(3)]
        self.columns = QSplitter(Qt.Orientation.Horizontal)
        self.columns.setChildrenCollapsible(False)
        for widget in self.views:
            widget.setOpenExternalLinks(False)
            self.columns.addWidget(widget)
        self.pages.addTab(self.columns, "三版对照")
        self.accumulate = QScrollArea()
        self.accumulate.setWidgetResizable(True)
        self.pages.addTab(self.accumulate, "积累表达")
        details = QPlainTextEdit(source_text(task))
        details.setReadOnly(True)
        self.pages.addTab(details, "来源与授权")
        bar = QHBoxLayout()
        self.status = label("", "Subtle", True)
        bar.addWidget(self.status, 1)
        self.retry = button("重新请求对照", self.request)
        bar.addWidget(self.retry)
        bar.addWidget(button("关闭", self.accept))
        root.addLayout(bar)
        self.render(attempt.get("comparison"))
        if not attempt.get("comparison"):
            self.request()

    def request(self):
        cfg = load_config().copy()
        if not cfg.get("api_key"):
            self.status.setText("请先在设置中配置模型服务。原文可直接查看。")
            return
        self.status.setText("正在独立评析学员稿与期刊原文…")
        self.retry.hide()
        service = LLMService.from_config(cfg)
        task, attempt = self.task, self.attempt
        self.runner.run_latest(lambda: compare(service, task, attempt), self.save, self.failed)

    def failed(self, exc):
        self.status.setText(error_text(exc))
        self.retry.show()

    def save(self, result):
        try:
            self.repo.save_comparison(self.task["id"], self.attempt["id"], result)
            self.attempt["comparison"] = result
            self.render(result)
        except Exception as exc:
            self.failed(exc)

    def render(self, report):
        d = report or {}
        captions = "\n\n".join(f["label"] + "  " + f["original"] for f in self.task["figures"])
        columns = [
            ("我的版本", self.attempt["body"], d.get("student", ""), ""),
            ("期刊原文", self.task["original"], d.get("published", ""), captions),
            ("建议改写", d.get("rewrite", ""), d.get("notes", ""), d.get("prompt_issue", "")),
        ]
        for view, (title, content, note, extra) in zip(self.views, columns):
            view.setHtml(
                f'<h3 style="color:{PALETTE["primary"]}">{title}</h3>'
                f'<p style="font-size:15px;line-height:150%">{science_html(content)}</p>'
                + (f'<p style="color:{PALETTE["primary"]}"><b>评析</b></p>'
                   f'<p style="line-height:150%">{html_text(note)}</p>' if note else "")
                + (f'<hr><p style="line-height:145%">{science_html(extra)}</p>' if extra else "")
            )
        self.retry.setVisible(not report)
        self.pages.setTabEnabled(1, bool(d.get("vocabulary")))
        if not report:
            return
        self.status.setText((d.get("prompt_issue") or "采用独立评阅分数，原文对照不会改变得分。") +
                            "  ·  " + d["model"])
        box = QWidget()
        layout = QVBoxLayout(box)
        for entry in d.get("vocabulary", []):
            head = QHBoxLayout()
            head.addWidget(label(entry["term"] + "   " + entry["pos"] + "   " + entry["meaning"],
                                 "SectionTitle", True), 1)
            add = button("加入复习", lambda: None)
            add.clicked.connect(lambda _, item=entry, btn=add: self.collect(item, btn))
            head.addWidget(add)
            layout.addLayout(head)
            for text in (entry["sentence"], entry["translation"], entry["usage"]):
                layout.addWidget(label(text, "", True))
            layout.addWidget(label("学术论文 · " + entry["purpose"], "Subtle"))
            layout.addSpacing(18)
        layout.addStretch()
        self.accumulate.setWidget(box)

    def collect(self, item, btn):
        try:
            add_expression(self.repo.store, item)
            btn.setText("已加入")
            btn.setEnabled(False)
            self.on_added()
        except Exception as exc:
            self.failed(exc)

    def done(self, result):
        self.runner.cancel_pending()
        super().done(result)
