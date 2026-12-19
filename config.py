from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple


def get_app_dir() -> Path:
    """获取程序安装目录（兼容 PyInstaller 打包环境与源码运行环境）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_resource_dir() -> Path:
    """获取内置资源目录。"""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(getattr(sys, "_MEIPASS")).resolve()
    return Path(__file__).resolve().parent


APP_DIR = get_app_dir()
if getattr(sys, "frozen", False) and str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
CONFIG_PATH = APP_DIR / "config.json"

DEFAULT_CONFIG: Dict[str, Any] = {
    "api_key": "",
    "base_url": "https://api.deepseek.com/v1",
    "model": "deepseek-chat",
    "sentence_word_limit": 50,
    "global_mode": False,  # False: 仅在 Microsoft Word 中生效; True: 全局划词生效
    "icon_opacity": 0.78,
    "selection_hotkey": "Ctrl+Alt+T",
    "training_vision": "auto",
    "github_repo": "Zhuohangithub/WTranslator",
    "github_branch": "main",
    "data_dir": "",  # 为空代表默认存储在程序安装目录 (APP_DIR)
}

PROVIDER_PRESETS = {
    "DeepSeek (推荐)": {
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
    },
    "硅基流动 (SiliconFlow)": {
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen2.5-7B-Instruct",
    },
    "通义千问 (DashScope)": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
    },
    "智谱清言 (GLM)": {
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4-flash",
    },
    "OpenAI Official": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
    },
}

# 内存级配置缓存，避免高频读取磁盘影响响应速度
_CONFIG_CACHE: Optional[Dict[str, Any]] = None
_CONFIG_LISTENERS: List[Callable[[Dict[str, Any]], None]] = []
_CONFIG_LISTENERS_LOCK = threading.Lock()


def get_current_version() -> str:
    """读取本地当前版本号。"""
    for base in (APP_DIR, get_resource_dir()):
        v_file = base / "version.json"
        if v_file.exists():
            try:
                data = json.loads(v_file.read_text(encoding="utf-8"))
                return str(data.get("version", "1.2.0"))
            except Exception:
                pass
    return "1.2.0"


def subscribe_config_changed(
    callback: Callable[[Dict[str, Any]], None],
) -> Callable[[], None]:
    """订阅配置保存事件，返回取消订阅函数。

    托盘勾选框、主窗口等跨入口状态通过该通知保持同步；单个订阅者抛出
    异常不会影响其他订阅者，也不会阻断配置落盘。
    """
    with _CONFIG_LISTENERS_LOCK:
        _CONFIG_LISTENERS.append(callback)

    def _unsubscribe() -> None:
        with _CONFIG_LISTENERS_LOCK:
            try:
                _CONFIG_LISTENERS.remove(callback)
            except ValueError:
                pass

    return _unsubscribe


def _notify_config_changed(cfg: Dict[str, Any]) -> None:
    with _CONFIG_LISTENERS_LOCK:
        listeners = list(_CONFIG_LISTENERS)
    for listener in listeners:
        try:
            listener(dict(cfg))
        except Exception:
            # 界面同步失败不应影响配置保存本身。
            pass


def load_config(force_reload: bool = False) -> Dict[str, Any]:
    """加载配置（带内存缓存，零磁盘延迟）。"""
    global _CONFIG_CACHE
    if _CONFIG_CACHE is not None and not force_reload:
        return _CONFIG_CACHE

    cfg = DEFAULT_CONFIG.copy()
    if CONFIG_PATH.exists():
        try:
            user_cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(user_cfg, dict):
                cfg.update(user_cfg)
        except Exception:
            pass
    else:
        save_config(cfg)
    _CONFIG_CACHE = cfg
    return cfg


def save_config(cfg: Dict[str, Any]) -> None:
    """保存配置到安装目录下的 config.json、更新缓存并广播变更。"""
    global _CONFIG_CACHE
    merged = DEFAULT_CONFIG.copy()
    merged.update(cfg)
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(merged, ensure_ascii=False, indent=2)
    tmp_path = CONFIG_PATH.with_name(CONFIG_PATH.name + ".tmp")
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, CONFIG_PATH)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    _CONFIG_CACHE = merged
    _notify_config_changed(merged)


def get_data_dir() -> Path:
    """
    获取生词数据库存储目录：
    - 若用户在设置中指定了自定义目录，则使用该目录；
    - 否则默认使用程序安装目录 (APP_DIR)。
    """
    cfg = load_config()
    custom = (cfg.get("data_dir") or "").strip()
    if custom:
        p = Path(custom)
        try:
            p.mkdir(parents=True, exist_ok=True)
            return p.resolve()
        except Exception:
            pass
    return APP_DIR


def get_db_path() -> Path:
    """获取 SQLite 数据库文件 (wtranslator.db) 的完整路径。"""
    return get_data_dir() / "wtranslator.db"


def _restore_empty_db(source: Path, target: Path) -> None:
    """在同一事务中确认目标词库为空并复制记录，保留目标库的表结构。"""
    from study_schema import DATA_TABLES, STUDY_SCHEMA

    with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True)) as conn, conn:
        conn.execute("ATTACH DATABASE ? AS previous", (source.as_uri() + "?mode=ro",))
        conn.execute("BEGIN IMMEDIATE")

        def tables(db):
            return {r[0] for r in conn.execute(
                f"SELECT name FROM {db}.sqlite_master WHERE type='table'"
            )}

        existing, previous = tables("main"), tables("previous")
        if not {"vocab", "sentences"} <= existing:
            return
        # 即使只存过写作训练，目标库也不再是空库。
        for name in DATA_TABLES:
            if name in existing and conn.execute(f"SELECT 1 FROM main.{name} LIMIT 1").fetchone():
                return
        for statement in STUDY_SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        for name in DATA_TABLES:
            if name in previous:
                conn.execute(f"INSERT INTO main.{name} SELECT * FROM previous.{name}")


def _copy_vocab_db(source: Path, target: Path, *, migrate: bool = True) -> None:
    if target.exists():
        if not migrate:
            raise FileExistsError(target)
        _restore_empty_db(source, target)
        return

    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".db", delete=False) as tmp:
        staged_db = Path(tmp.name)
    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
            with closing(sqlite3.connect(staged_db)) as dst:
                src.backup(dst)
        try:
            # 安装目录在备份期间可能已有词库，发布时要求目标路径仍为空。
            if os.name == "nt":
                staged_db.rename(target)
            else:
                target.hardlink_to(staged_db)
        except FileExistsError:
            if not migrate:
                raise
            _restore_empty_db(source, target)
    finally:
        staged_db.unlink(missing_ok=True)


def backup_library(source: Path, target: Path) -> None:
    """生成包含在用 WAL 记录的一致快照，不覆盖文件，不复制模型配置。"""
    _copy_vocab_db(source.resolve(), target.resolve(), migrate=False)


class MigrationBlocked(RuntimeError):
    """当前有未保存的数据，目录切换需等待。"""


def migrate_data_dir(
    new_dir_str: str,
    before_migrate: Optional[Callable[[], None]] = None,
    *,
    config_updates: Optional[Dict[str, Any]] = None,
) -> Path:
    """
    将数据库安全迁移至新的存储目录。

    - 传入空字符串、全空白或与 APP_DIR 相同的路径时，恢复到程序安装目录，
      并把配置中的 data_dir 归一化为 ""；
    - 切换数据库前调用可选钩子，允许存储层关闭当前线程的连接；
    - 备份到新文件，或在目标是空初始化词库时回填记录；
    - 将数据目录与同批设置一次性保存并广播。
    """
    cleaned = (new_dir_str or "").strip()
    app_dir = APP_DIR.resolve()
    if cleaned:
        target_dir = Path(cleaned).expanduser()
        try:
            target_dir = target_dir.resolve()
        except OSError:
            target_dir = Path(cleaned).absolute()
    else:
        target_dir = app_dir

    new_db = target_dir / "wtranslator.db"
    old_db = get_db_path().resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    if old_db != new_db.resolve():
        if before_migrate is not None:
            before_migrate()
        if old_db.is_file():
            _copy_vocab_db(old_db, new_db)

    cfg = load_config().copy()
    if config_updates is not None:
        cfg.update(config_updates)
    cfg["data_dir"] = "" if target_dir == app_dir else str(target_dir)
    save_config(cfg)
    return new_db


def ensure_app_ico() -> Path:
    """确保安装目录下存在高清 Windows 图标文件 app.ico（若不存在则用 Qt 矢量绘制生成）。"""
    import struct
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QRect, Qt
    from PySide6.QtGui import QColor, QFont, QGuiApplication, QImage, QPainter, QPainterPath, QPen

    ico_path = APP_DIR / "app.ico"
    if ico_path.exists() and ico_path.stat().st_size > 100:
        return ico_path

    if QGuiApplication.instance() is None:
        _app = QGuiApplication(sys.argv[:1])

    size = 256
    img = QImage(size, size, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)

    painter = QPainter(img)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

    rect = QRect(16, 16, 224, 224)
    path = QPainterPath()
    path.addRoundedRect(rect, 52, 52)
    painter.fillPath(path, QColor(63, 85, 107))

    pen = QPen(QColor(168, 184, 200, 200), 6)
    painter.setPen(pen)
    painter.drawPath(path)

    painter.setPen(QColor(248, 250, 252))
    font = QFont("Georgia", 136, QFont.Weight.Bold)
    painter.setFont(font)
    painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, "T")
    painter.end()

    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    png_bytes = bytes(ba.data())

    # 封装为标准 Windows Vista+ PNG-ICO 格式（22字节头 + PNG 数据）
    ico_header = struct.pack("<HHH", 0, 1, 1)
    ico_entry = struct.pack(
        "<BBBBHHII",
        0,  # 0 表示 256px 宽度
        0,  # 0 表示 256px 高度
        0,
        0,
        1,
        32,
        len(png_bytes),
        22,
    )
    ico_path.write_bytes(ico_header + ico_entry + png_bytes)
    return ico_path


def windows_com_client():
    """仅在使用 Word 或快捷方式时加载。共享的 gen_py 缓存可能属于另一账户。"""
    import importlib
    import win32com

    try:
        return importlib.import_module("win32com.client")
    except PermissionError:
        cache = (Path(tempfile.gettempdir()) / "WTranslator" / "gen_py"
                 / f"{sys.version_info.major}.{sys.version_info.minor}")
        cache.mkdir(parents=True, exist_ok=True)
        win32com.__gen_path__ = str(cache)
        win32com.gen_py.__path__ = [str(cache)]
        return importlib.import_module("win32com.client")


def create_desktop_shortcut() -> Tuple[bool, str]:
    """在系统桌面创建带专属 T 字图标的 WTranslator 快捷方式 (.lnk)。"""
    try:
        import ctypes
        import pythoncom

        ico_path = ensure_app_ico()
        pythoncom.CoInitialize()
        shell = windows_com_client().Dispatch("WScript.Shell")
        desktop = Path(shell.SpecialFolders("Desktop"))
        lnk_path = desktop / "WTranslator.lnk"

        # 先删除旧的无图标快捷方式，确保 Windows 重新加载图标缓存
        if lnk_path.exists():
            try:
                lnk_path.unlink()
            except Exception:
                pass

        shortcut = shell.CreateShortCut(str(lnk_path))
        if getattr(sys, "frozen", False):
            shortcut.TargetPath = str(Path(sys.executable).resolve())
        else:
            pyw = Path(sys.executable).with_name("pythonw.exe")
            target_py = pyw if pyw.exists() else Path(sys.executable)
            shortcut.TargetPath = str(target_py)
            shortcut.Arguments = f'"{APP_DIR / "main.py"}"'
        shortcut.IconLocation = f"{ico_path.resolve()},0"
        shortcut.WorkingDirectory = str(APP_DIR)
        shortcut.Description = "WTranslator - 全局划词、复习与学术写作"
        shortcut.save()

        # 通知 Windows 资源管理器立即刷新桌面图标缓存
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x0000, None, None)
        return True, str(lnk_path)
    except Exception as exc:
        return False, str(exc)
