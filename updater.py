from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Dict, List, Optional, Tuple

import httpx

from config import APP_DIR, get_current_version, load_config

# OTA 兼容：旧版入口热加载本模块时，先把安装目录加入 sys.path。
_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

from ui_theme import format_user_error

DEFAULT_SYNC_FILES: List[str] = [
    "ui_theme.py",
    "async_tasks.py",
    "config.py",
    "study_schema.py",
    "storage.py",
    "extractor.py",
    "windows_selection.py",
    "llm_service.py",
    "learning.py",
    "updater.py",
    "ui_floating.py",
    "ui_learning.py",
    "papers.py",
    "training.py",
    "training_store.py",
    "ui_training_dialogs.py",
    "ui_training.py",
    "ui_review.py",
    "main.py",
    "version.json",
]

_UPDATE_HEADERS = {"User-Agent": "WTranslator-Updater/1.2"}
_SAFE_UPDATE_SUFFIXES = {".py", ".json"}


@dataclass
class UpdateInfo:
    has_update: bool
    local_version: str
    remote_version: str
    changelog: str = ""
    exe_url: str = ""
    files: List[str] = field(default_factory=list)
    error: str = ""


def _parse_version_tuple(v: str) -> Tuple[int, ...]:
    cleaned = v.strip().lstrip("vV")
    parts = []
    for p in cleaned.split("."):
        digits = "".join(ch for ch in p if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts or [0])


def is_newer_version(remote_ver: str, local_ver: str) -> bool:
    return _parse_version_tuple(remote_ver) > _parse_version_tuple(local_ver)


def _fetch_url_bytes(urls: List[str], timeout: float = 15.0) -> bytes:
    """依次尝试直连与镜像地址下载字节流。"""
    with httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers=_UPDATE_HEADERS,
    ) as client:
        return _fetch_with_client(client, urls, timeout)


def _fetch_with_client(
    client: httpx.Client,
    urls: List[str],
    timeout: float = 15.0,
) -> bytes:
    error: Optional[Exception] = None
    for url in urls:
        try:
            resp = client.get(url, timeout=timeout)
            resp.raise_for_status()
            if resp.status_code != 200 or not resp.content:
                raise ValueError("Invalid update response")
            return resp.content
        except (httpx.HTTPError, ValueError) as exc:
            # 镜像失败时保留直连的 HTTP 状态，便于定位权限和文件缺失。
            if error is None or (
                isinstance(exc, httpx.HTTPStatusError)
                and not isinstance(error, httpx.HTTPStatusError)
            ):
                error = exc
    if error is not None:
        raise error
    raise ValueError("No update URLs")


def check_for_updates(
    repo: Optional[str] = None, branch: Optional[str] = None
) -> UpdateInfo:
    """检查 GitHub 仓库的 version.json 最新版本。"""
    cfg = load_config()
    repo = (repo or cfg.get("github_repo") or "Zhuohangithub/WTranslator").strip("/")
    branch = (branch or cfg.get("github_branch") or "main").strip()
    local_ver = get_current_version()

    raw_urls = [
        f"https://raw.githubusercontent.com/{repo}/{branch}/version.json",
        f"https://fastly.jsdelivr.net/gh/{repo}@{branch}/version.json",
    ]

    try:
        raw_bytes = _fetch_url_bytes(raw_urls, timeout=10.0)
        data = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Invalid update manifest")
        remote_ver = str(data.get("version") or local_ver)
        changelog = str(data.get("changelog") or "")
        files = data.get("files") or []
        if not isinstance(files, list):
            raise ValueError("Invalid update file list")

        has_upd = is_newer_version(remote_ver, local_ver)
        return UpdateInfo(
            has_update=has_upd,
            local_version=local_ver,
            remote_version=remote_ver,
            changelog=changelog,
            files=files,
        )
    except Exception as exc:
        return UpdateInfo(
            has_update=False,
            local_version=local_ver,
            remote_version=local_ver,
            error=format_user_error(exc, context="update"),
        )


def _safe_update_name(fname: str) -> bool:
    """只允许安装目录下的简单 .py/.json 文件名，拒绝路径穿越与可执行文件。"""
    if not isinstance(fname, str) or not fname or fname != fname.strip():
        return False
    path = Path(fname)
    return (
        path.name == fname
        and not path.is_absolute()
        and ".." not in path.parts
        and fname.casefold() != "config.json"
        and path.suffix.lower() in _SAFE_UPDATE_SUFFIXES
    )


def _download_one(
    client: httpx.Client,
    repo: str,
    branch: str,
    fname: str,
) -> Tuple[str, bytes]:
    urls = [
        f"https://raw.githubusercontent.com/{repo}/{branch}/{fname}",
        f"https://fastly.jsdelivr.net/gh/{repo}@{branch}/{fname}",
    ]
    return fname, _fetch_with_client(client, urls, timeout=15.0)


def apply_online_update(
    info: Optional[UpdateInfo] = None,
    repo: Optional[str] = None,
    branch: Optional[str] = None,
) -> Tuple[bool, str]:
    """
    秒级在线热更新（兼容打包后的 WTranslator.exe 与源码环境）：
    复用单个 httpx.Client 并发预下载全部目标文件到内存，只有全部成功且非空后
    才通过临时文件 + os.replace() 原子写入安装目录，避免网络中断造成半更新。
    """
    cfg = load_config()
    repo = (repo or cfg.get("github_repo") or "Zhuohangithub/WTranslator").strip("/")
    branch = (branch or cfg.get("github_branch") or "main").strip()

    if info is None:
        info = check_for_updates(repo, branch)
        if info.error:
            return False, info.error

    files_to_sync: List[str] = []
    seen = set()
    for fname in (info.files or DEFAULT_SYNC_FILES):
        if not _safe_update_name(fname):
            return False, "更新清单包含不允许同步的文件，请检查更新源。"
        if fname in seen:
            continue
        seen.add(fname)
        files_to_sync.append(fname)
    if not files_to_sync:
        return False, "更新清单为空，未执行任何写入。"

    payload: Dict[str, bytes] = {}
    temp_files: List[Tuple[Path, Path]] = []
    try:
        with httpx.Client(
            timeout=15.0,
            follow_redirects=True,
            headers=_UPDATE_HEADERS,
        ) as client:
            with ThreadPoolExecutor(max_workers=4) as executor:
                futures = [
                    executor.submit(_download_one, client, repo, branch, fname)
                    for fname in files_to_sync
                ]
                for future in futures:
                    fname, content = future.result()
                    payload[fname] = content

        if len(payload) != len(files_to_sync):
            missing = [f for f in files_to_sync if f not in payload]
            return False, f"部分更新文件下载失败：{', '.join(missing)}"

        # 在任何文件生效前排除 CDN 错误页、残缺文件或跨版本清单。
        for fname, content in payload.items():
            if fname.endswith(".py"):
                compile(content, fname, "exec")
            elif fname == "version.json":
                manifest = json.loads(content)
                if manifest.get("version") != info.remote_version:
                    return False, "更新源的版本已变化，请重新检查更新。"

        # 先全部写入同目录临时文件，再统一原子替换，缩短目标文件处于半写状态的时间。
        pid = os.getpid()
        for fname, content in payload.items():
            target = APP_DIR / fname
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.{pid}.tmp")
            temp_files.append((tmp, target))
            tmp.write_bytes(content)

        installed = []
        try:
            # 版本信息最后提交。替换失败时按相反顺序恢复本次已经改动的文件。
            for tmp, target in sorted(temp_files, key=lambda pair: pair[1].name == "version.json"):
                old_content = target.read_bytes() if target.exists() else None
                os.replace(tmp, target)
                installed.append((tmp, target, old_content))
        except OSError:
            failed = False
            for tmp, target, previous in reversed(installed):
                try:
                    if previous is None:
                        target.unlink(missing_ok=True)
                    else:
                        tmp.write_bytes(previous)
                        os.replace(tmp, target)
                except OSError:
                    failed = True
            if failed:
                return False, "更新中断且有文件未能恢复，请关闭程序后使用完整安装包。"
            return False, "写入更新失败，已恢复原有版本。请检查目录权限或文件占用。"
        temp_files.clear()

        return True, f"已从 GitHub ({repo}) 同步最新版本 (v{info.remote_version})！"
    except Exception as exc:
        return False, format_user_error(exc, context="update")
    finally:
        for tmp, _target in temp_files:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass


def restart_application() -> None:
    """零延迟重启当前桌面端进程。"""
    if getattr(sys, "frozen", False):
        subprocess.Popen([sys.executable], cwd=str(APP_DIR))
    else:
        main_script = str(APP_DIR / "main.py")
        subprocess.Popen([sys.executable, main_script], cwd=str(APP_DIR))
    os._exit(0)
