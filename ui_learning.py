"""词卡的场景校订与批量整理。"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel,
    QListWidget, QProgressBar, QPushButton, QVBoxLayout,
)
from learning import DOMAINS, PURPOSES, estimate, failures, job_status, reclassify, scene_rows, set_scene
from ui_theme import format_user_error


class SceneDialog(QDialog):
    def __init__(self, store, card, parent):
        super().__init__(parent)
        self.setWindowTitle("使用场景 · " + card["term"])
        self.setMinimumWidth(470)
        self.resize(550, 420)
        self.store, self.vid = store, card["id"]
        self.rows = scene_rows(store, self.vid)
        root = QVBoxLayout(self)
        root.addWidget(QLabel("选择一条例句，校订它的使用场景。"))
        self.list = QListWidget()
        for entry in self.rows:
            self.list.addItem(entry["sentence"])
            self.list.item(self.list.count()-1).setToolTip(entry["sentence"])
        root.addWidget(self.list, 1)
        self.text = QLabel()
        self.text.setWordWrap(True)
        self.text.setTextFormat(Qt.TextFormat.PlainText)
        root.addWidget(self.text)
        form = QFormLayout()
        self.domain, self.purpose = QComboBox(), QComboBox()
        self.domain.addItems(["请选择", *DOMAINS])
        self.purpose.addItems(["请选择", *PURPOSES])
        form.addRow("使用领域", self.domain)
        form.addRow("表达功能", self.purpose)
        self.lock = QCheckBox("锁定分类，防止重新整理")
        form.addRow("", self.lock)
        root.addLayout(form)
        self.automatic = QPushButton("恢复自动分类 · 将重新请求模型")
        self.automatic.clicked.connect(self.reset_scene)
        self.lock.toggled.connect(self.automatic.setDisabled)
        form.addRow("", self.automatic)
        bar = QHBoxLayout()
        self.result = QLabel()
        bar.addWidget(self.result, 1)
        save = QPushButton("保存本条")
        save.setProperty("variant", "primary")
        save.clicked.connect(self.save)
        bar.addWidget(save)
        close = QPushButton("完成")
        close.clicked.connect(self.accept)
        bar.addWidget(close)
        root.addLayout(bar)
        self.list.currentRowChanged.connect(self.select)
        self.list.setCurrentRow(0)

    def select(self, index):
        if index < 0:
            return
        row = self.rows[index]
        self.text.setText(row["sentence"])
        self.domain.setCurrentText(row.get("domain") or "请选择")
        self.purpose.setCurrentText(row.get("purpose") or "请选择")
        self.lock.setChecked(bool(row.get("locked")) or row.get("origin") != "manual")
        self.automatic.setVisible(bool(row["id"]))
        self.automatic.setEnabled(not self.lock.isChecked())
        self.result.clear()

    def reset_scene(self):
        if self.lock.isChecked():
            return
        try:
            reclassify(self.store, self.vid, self.rows[self.list.currentRow()]["id"])
        except Exception as exc:
            self.result.setText(format_user_error(exc))
            return
        self.accept()

    def save(self):
        row = self.rows[self.list.currentRow()]
        domain, purpose = self.domain.currentText(), self.purpose.currentText()
        try:
            set_scene(self.store, self.vid, row["id"], domain, purpose, self.lock.isChecked())
        except ValueError as exc:
            self.result.setText(str(exc))
            return
        except Exception as exc:
            self.result.setText(format_user_error(exc))
            return
        row.update(domain=domain, purpose=purpose, locked=self.lock.isChecked(), origin="manual")
        self.result.setText("已保存 · " + domain + " · " + purpose)


class BatchDialog(QDialog):
    def __init__(self, runner, parent):
        super().__init__(parent)
        self.setWindowTitle("批量智能整理")
        self.resize(580, 370)
        self.runner = runner
        root = QVBoxLayout(self)
        intro = QLabel("按例句补齐场景、词族和近反义词。每个任务向当前模型发送一个词条、释义和必要例句，会使用 API 额度。自动跳过已完成任务，保留人工分类。")
        intro.setWordWrap(True)
        root.addWidget(intro)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        root.addWidget(self.summary)
        self.bar = QProgressBar()
        root.addWidget(self.bar)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self.failed = QListWidget()
        self.failed.setWordWrap(True)
        root.addWidget(self.failed, 1)
        row = QHBoxLayout()
        self.start = QPushButton()
        self.start.setProperty("variant", "primary")
        self.start.clicked.connect(runner.start_batch)
        self.pause = QPushButton("暂停批量")
        self.pause.clicked.connect(runner.pause)
        self.retry = QPushButton("重试失败项")
        self.retry.clicked.connect(runner.retry)
        for button in (self.start, self.pause, self.retry):
            row.addWidget(button)
        row.addStretch()
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        row.addWidget(close)
        root.addLayout(row)
        runner.progress.connect(self.refresh)
        self.refresh()

    def refresh(self):
        r = self.runner
        counts = job_status(r.store)
        new = estimate(r.store)
        done, failed, left = [counts.get(("batch", s), 0) for s in ("done", "failed", "pending")]
        auto = counts.get(("auto", "pending"), 0)
        self.summary.setText(f"待补齐 {new + left} 项，预计 {new + left} 次模型请求 · 新词队列 {auto} 项\n"
                             f"历史批量任务已完成 {done} 项 · 失败 {failed} 项")
        self.bar.setMaximum(max(1, done + failed + left + new))
        self.bar.setValue(done + failed)
        self.failed.clear()
        errors = failures(r.store)
        for item in errors:
            self.failed.addItem(f"{item['term']}  ·  {item['failure']}\n{item['sentence'] or '无上下文'}")
        status = "批量已暂停，已完成的结果会保留。" if left else "可关闭本窗口，整理会在后台继续。"
        if r.current:
            status = f"正在整理 {r.current['term']}"
            if r.current["origin"] == "batch" and not r.batch:
                status += "，完成本条后暂停批量任务。"
        self.status.setText(r.message or status)
        self.start.setText("继续整理" if left else "开始整理")
        self.start.setEnabled(not r.batch and new + left > 0)
        self.pause.setEnabled(r.batch)
        self.retry.setEnabled(bool(errors) and not r.current)

    def done(self, result):
        self.runner.progress.disconnect(self.refresh)
        super().done(result)
