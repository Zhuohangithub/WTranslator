"""本地与 GitHub 共用的干净目录构建，不把已安装的词库或配置打进 ZIP。"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent


def verify_shortcut(output):
    """在暂存目录运行安装脚本并读回快捷方式，不触碰桌面或启动应用。"""
    import config

    output = output.resolve()
    link = output / "WTranslator.lnk"
    if link.exists():
        raise FileExistsError(link)
    subprocess.run([os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", "install.bat",
                    "--verify-shortcut"], cwd=output, check=True, timeout=60)
    if not link.is_file():
        raise RuntimeError("安装脚本未能创建快捷方式。")
    try:
        shortcut = config.windows_com_client().Dispatch("WScript.Shell").CreateShortcut(str(link))
        if (Path(shortcut.TargetPath) != output / "WTranslator.exe"
                or Path(shortcut.WorkingDirectory) != output
                or Path(shortcut.IconLocation.rsplit(",", 1)[0]) != output / "app.ico"):
            raise RuntimeError("快捷方式的目标、工作目录或图标与安装包不匹配。")
    finally:
        link.unlink()


def build(target, archive):
    import config

    config.ensure_app_ico()
    from updater import DEFAULT_SYNC_FILES
    manifest = json.loads((ROOT / "version.json").read_text("utf-8"))
    if manifest["files"] != DEFAULT_SYNC_FILES or any(
        not (ROOT / name).is_file() for name in DEFAULT_SYNC_FILES
    ):
        raise RuntimeError("版号清单与 OTA 模块不一致。")
    (ROOT / "build").mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="stage-", dir=ROOT / "build") as temp:
        stage = Path(temp)
        args = [
            sys.executable, "-m", "PyInstaller", "--onedir", "--windowed",
            "--name", "WTranslator", "--icon", "app.ico", "--distpath", str(stage),
            "--specpath", str(ROOT), "--add-data", "version.json;.", "--add-data", "app.ico;.",
        ]
        for module in ("win32com.client", "pythoncom", "win32clipboard", "comtypes.client",
                       "comtypes.gen", "comtypes.automation", "comtypes.tools.codegenerator",
                       "comtypes.persist", "comtypes.typeinfo"):
            args.extend(("--hidden-import", module))
        for module in ("numpy", "scipy", "matplotlib", "pandas", "PIL", "IPython", "jupyter", "zmq",
                       "tornado", "openpyxl", "pypdf", "fitz", "h5py", "psutil", "pytest", "comtypes.test",
                       "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtPdfWidgets"):
            args.extend(("--exclude-module", module))
        subprocess.run([*args, "main.py"], cwd=ROOT, check=True)
        output = stage / "WTranslator"
        for name in ("version.json", "app.ico", "install.bat"):
            shutil.copy2(ROOT / name, output / name)
        verify_shortcut(output)
        # 此检查用隔离的临时库，无需用户配置、网络或真实桌面。
        subprocess.run([str(output / "WTranslator.exe"), "--verify-bundle"],
                       cwd=output, timeout=60, check=True)
        for path in output.rglob("*"):
            if path.name.lower().startswith("config.json") or ".db" in path.suffix.lower():
                raise RuntimeError("暂存目录包含本地数据，已停止打包。")
        if archive:
            archive.parent.mkdir(exist_ok=True, parents=True)
            temporary = stage / "WTranslator.zip"
            with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=6) as package:
                for path in sorted(output.rglob("*")):
                    if path.is_file() and "comtypes_cache" not in path.parts:
                        package.write(path, path.relative_to(output))
            shutil.copyfile(temporary, archive)
            print("ZIP", archive)
        if target.exists():
            target = target.with_name(target.name + "-" + manifest["version"])
            if target.exists():
                target = target.with_name(target.name + "-" + stage.name.removeprefix("stage-"))
        target.parent.mkdir(exist_ok=True, parents=True)
        # 让成品继承目的地权限，避免携带 Windows 临时目录的所有者专用 ACL。
        shutil.copytree(output, target, ignore=shutil.ignore_patterns("comtypes_cache"))
        print("EXE", target / "WTranslator.exe")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", type=Path, default=ROOT / "dist" / "WTranslator")
    parser.add_argument("--no-zip", action="store_true")
    args = parser.parse_args()
    build(args.target.resolve(), None if args.no_zip else ROOT / "dist" / "WTranslator-Windows-Setup.zip")
