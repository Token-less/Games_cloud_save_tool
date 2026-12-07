from __future__ import annotations

import errno
import os
import shutil
import tempfile
from pathlib import Path, PureWindowsPath


def sync_directory() -> Path:
    for variable in ("OneDriveConsumer", "OneDrive", "OneDriveCommercial"):
        value = os.environ.get(variable)
        if value:
            root = Path(value)
            if root.is_absolute() and root.is_dir():
                return root.resolve() / "GamesCloudSave"
    raise RuntimeError("未找到 OneDrive 同步文件夹。请先在 Windows 的 OneDrive 客户端登录并完成设置，再重新打开本工具。")


def _file(path: str) -> Path:
    root = sync_directory()
    relative = PureWindowsPath(path)
    if relative.anchor or not relative.parts or any(
        part == ".." or ":" in part or part.rstrip(" .") != part
        for part in relative.parts
    ):
        raise ValueError("无效的 OneDrive 存档路径。")
    target = root.joinpath(*relative.parts)
    if not target.resolve().is_relative_to(root.resolve()) or root.is_symlink() or root.resolve() != root:
        raise ValueError("OneDrive 存档路径超出了同步目录。")
    return target


def get_item(path: str) -> dict:
    try:
        info = _file(path).stat()
    except FileNotFoundError:
        return {}
    return {"id": str(info.st_mtime_ns)}


def upload_file(path: str, data: bytes) -> float:
    target = _file(path)
    temp_path = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as handle:
            temp_path = Path(handle.name)
            handle.write(data)
        os.replace(temp_path, target)
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise RuntimeError("本地磁盘空间不足，无法写入 OneDrive 同步文件夹。") from exc
        raise
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return 0.0


def download_file(path: str, emit_progress) -> str:
    source = _file(path)
    with tempfile.NamedTemporaryFile(suffix=source.suffix, delete=False) as handle:
        temp_path = Path(handle.name)
    try:
        emit_progress(50, "正在读取 OneDrive 同步文件夹中的存档……")
        shutil.copyfile(source, temp_path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return str(temp_path)


def list_children(path: str) -> list[dict]:
    try:
        return [
            {"name": child.name, "path": f"{path.rstrip('/')}/{child.name}"}
            for child in _file(path).iterdir()
            if child.is_file()
        ]
    except FileNotFoundError:
        return []


def delete_file(path: str) -> None:
    _file(path).unlink(missing_ok=True)
