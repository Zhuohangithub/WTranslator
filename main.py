import importlib.machinery
import importlib.util
import os
from pathlib import Path
import sys


def _enable_hot_reload_from_app_dir() -> None:
    """
    在 PyInstaller 打包后的 .exe 运行时，若安装目录下存在通过『在线更新』拉取的最新 .py 模块，
    优先加载安装目录中的最新代码，从而实现免下载大体积 EXE 的秒级热更新。
    """
    if not getattr(sys, "frozen", False):
        return
    app_dir = Path(sys.executable).resolve().parent
    # 新增基础模块必须排在使用者之前；ui_theme / async_tasks 均位于仓库根目录，
    # 兼容旧版 updater 直接写入 APP_DIR 的 OTA 路径。
    hot_modules = (
        "ui_theme",
        "async_tasks",
        "config",
        "storage",
        "extractor",
        "llm_service",
        "updater",
        "ui_floating",
        "ui_review",
    )
    for mod_name in hot_modules:
        py_file = app_dir / f"{mod_name}.py"
        if py_file.exists():
            try:
                loader = importlib.machinery.SourceFileLoader(mod_name, str(py_file))
                spec = importlib.util.spec_from_loader(mod_name, loader)
                if spec is not None:
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules[mod_name] = mod
                    loader.exec_module(mod)
            except Exception:
                sys.modules.pop(mod_name, None)


_enable_hot_reload_from_app_dir()

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QAction, QColor, QCursor, QFont, QIcon, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from config import (
    create_desktop_shortcut,
    load_config,
    save_config,
    subscribe_config_changed,
)
from extractor import SelectionContext
from storage import VocabStorage
from ui_floating import SelectionCoordinator
from ui_review import ReviewMainWindow
from ui_theme import PALETTE, build_main_stylesheet


def create_app_icon() -> QIcon:
    """动态绘制应用与托盘的 'T' 字图标，无需外部图片资源。"""
    pix = QPixmap(64, 64)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    path = QPainterPath()
    path.addRoundedRect(QRect(4, 4, 56, 56), 14, 14)
    painter.fillPath(path, QColor(PALETTE["primary"]))

    painter.setPen(QColor(168, 184, 200, 210))
    painter.drawPath(path)

    painter.setPen(QColor(PALETTE["on_primary"]))
    font = QFont("Georgia", 34, QFont.Weight.Bold)
    painter.setFont(font)
    painter.drawText(QRect(4, 4, 56, 56), Qt.AlignmentFlag.AlignCenter, "T")
    painter.end()
    return QIcon(pix)


class WTranslatorApp:
    """组装划词监听、悬浮 T 图标、翻译气泡弹窗、复习主窗口与系统托盘。"""

    def __init__(self) -> None:
        self.app = QApplication(sys.argv)
        self.app.setStyleSheet(build_main_stylesheet())
        self.app.setQuitOnLastWindowClosed(False)
        self.app.aboutToQuit.connect(self.fast_quit)
        self.icon = create_app_icon()
        self.app.setWindowIcon(self.icon)

        self.storage = VocabStorage()
        self.coordinator = SelectionCoordinator(
            storage=self.storage,
            # 弹窗按钮 clicked(bool) 会附带 checked 参数，显式丢弃。
            on_open_review=lambda: self.show_review_window(),
        )
        self.review_window = ReviewMainWindow(
            storage=self.storage,
            on_manual_test=self.trigger_context_popup,
        )

        # 当悬浮窗收录新词或增量更新句子时，实时刷新复习面板
        self.coordinator.popup.vocab_updated.connect(self.review_window.reload_cards)
        # 未配置 API Key 时，气泡窗可原地唤起设置并聚焦 API Key。
        self.coordinator.popup.open_settings_requested.connect(
            lambda: self.open_settings_dialog(focus_api_key=True)
        )

        self._unsubscribe_config = subscribe_config_changed(
            self._on_config_changed
        )
        self._setup_tray()

    def _setup_tray(self) -> None:
        self.tray = QSystemTrayIcon(self.icon, self.app)
        self.tray.setToolTip("WTranslator - Word 划词翻译与英语复习助手")

        menu = QMenu()
        open_act = QAction("打开英语复习卡片库", menu)
        # triggered(bool) 会携带 checked 参数，这里显式丢弃，避免被当成 refresh。
        open_act.triggered.connect(lambda: self.show_review_window())
        menu.addAction(open_act)

        self.global_act = QAction("开启全局划词模式", menu)
        self.global_act.setCheckable(True)
        self.global_act.setChecked(bool(load_config().get("global_mode", False)))
        self.global_act.triggered.connect(self._toggle_global_mode)
        menu.addAction(self.global_act)

        settings_act = QAction("设置", menu)
        settings_act.triggered.connect(self.review_window.open_settings)
        menu.addAction(settings_act)

        update_act = QAction("检查在线更新", menu)
        update_act.triggered.connect(self.review_window.open_update_dialog)
        menu.addAction(update_act)

        menu.addSeparator()
        shortcut_act = QAction("在桌面创建快捷方式", menu)
        shortcut_act.triggered.connect(lambda: create_desktop_shortcut())
        menu.addAction(shortcut_act)

        quit_act = QAction("退出程序", menu)
        quit_act.triggered.connect(self.fast_quit)
        menu.addAction(quit_act)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _on_config_changed(self, cfg: dict) -> None:
        """配置保存后同步托盘勾选框等跨入口状态。"""
        try:
            self.global_act.setChecked(bool(cfg.get("global_mode", False)))
        except Exception:
            pass

    def open_settings_dialog(self, focus_api_key: bool = False) -> None:
        """无论主窗口是否已打开，都能原地弹出设置并聚焦 API Key。"""
        self.review_window.open_settings_dialog(focus_api_key=focus_api_key)

    def fast_quit(self) -> None:
        """零延迟快速退出（立即停止轮询、异步任务与持久连接，规避 COM 析构阻塞）。"""
        try:
            self.coordinator.shutdown()
        except Exception:
            pass
        try:
            self.storage.close()
        except Exception:
            pass
        try:
            self._unsubscribe_config()
        except Exception:
            pass
        try:
            self.tray.hide()
        except Exception:
            pass
        os._exit(0)

    def _toggle_global_mode(self, checked: bool) -> None:
        cfg = load_config()
        cfg["global_mode"] = checked
        save_config(cfg)

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_review_window()

    def show_review_window(self, refresh: bool = True) -> None:
        # 首轮加载已在 ReviewMainWindow.__init__ 完成，run() 首次显示不再重复查库。
        if refresh:
            self.review_window.reload_cards()
        self.review_window.showNormal()
        self.review_window.raise_()
        self.review_window.activateWindow()

    def trigger_context_popup(
        self, ctx: SelectionContext, mode: str = "translate"
    ) -> None:
        """供『模拟划词』直接调用悬浮翻译或纠错弹窗。"""
        pos = QCursor.pos() - QPoint(180, 40)
        self.coordinator.process_context(ctx, mode=mode, pos=pos)

    def run(self) -> int:
        self.show_review_window(refresh=False)
        return self.app.exec()


if __name__ == "__main__":
    instance = WTranslatorApp()
    sys.exit(instance.run())
