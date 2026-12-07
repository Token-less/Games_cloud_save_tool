import base64
import hashlib
import json
import msvcrt
import os
import shutil
import tempfile
import time
import zipfile
from contextlib import contextmanager
from uuid import uuid4
from pathlib import Path
from typing import Callable

from config import update_game_fields
from constants import DEFAULT_REMOTE_ZIP_PATH, PENDING_BACKUP_DIR_NAME
from providers import create_provider, normalized_repo_name, provider_display_name, provider_type_from_config
from providers.base import metadata_path_for_zip
from save_manager import (
    collect_files,
    copy_directory_snapshot,
    extract_zip_with_timestamps,
    read_and_encode_file,
    replace_directory_contents,
    sha256_of_file,
    validate_zip_members,
    zip_save_directory,
)
from utils import default_device_name, format_size, now_text, remote_zip_path_from_input, transfer_status


ProgressCallback = Callable[[float, str], None]
LogCallback = Callable[[str], None]


def _ignore_log(_message: str) -> None:
    return


def get_game_by_id(config_data: dict, game_id: str) -> dict:
    for game in config_data.get("games", []):
        if str(game.get("id", "")) == game_id:
            return game
    raise RuntimeError(f"找不到游戏配置：{game_id}")


def validate_sync_inputs(
    config_data: dict, game_id: str, *, require_local: bool = True
) -> tuple[dict, str, str, str, Path, str]:
    game = get_game_by_id(config_data, game_id)
    token = str(config_data.get("token", "")).strip()
    repo = normalized_repo_name(config_data).strip()
    branch = str(config_data.get("branch", "main") or "main").strip() or "main"
    save_path = str(game.get("save_path", "")).strip()
    remote_zip_path = remote_zip_path_from_input(str(game.get("remote_zip_path", DEFAULT_REMOTE_ZIP_PATH)))
    provider_name = provider_display_name(provider_type_from_config(config_data))

    provider_type = provider_type_from_config(config_data)
    if provider_type != "onedrive" and not token:
        raise RuntimeError(f"缺少 {provider_name} Token。请先在 GameCloudSave 中保存配置。")
    if provider_type != "onedrive" and not repo:
        raise RuntimeError(f"缺少 {provider_name} 仓库名。请先在 GameCloudSave 中保存配置。")
    if require_local and not save_path:
        raise RuntimeError("缺少本地存档目录。请先在 GameCloudSave 中保存配置。")
    if not remote_zip_path:
        raise RuntimeError("云端存档路径生成失败。请先在 GameCloudSave 中保存配置。")

    save_dir = Path(save_path)
    if require_local and not save_dir.is_dir():
        raise RuntimeError(f"本地存档目录不存在：\n{save_path}")
    return game, token, repo, branch, save_dir, remote_zip_path


def _manual_snapshot_prefix(zip_path: str) -> str:
    parent = str(Path(zip_path).parent).replace("\\", "/")
    return f"{parent}/manual_saves" if parent not in {"", "."} else "manual_saves"


def _manual_snapshot_paths(zip_path: str, snapshot_id: str) -> dict[str, str]:
    prefix = _manual_snapshot_prefix(zip_path)
    base = f"{prefix}/{snapshot_id}"
    return {"zip": f"{base}.zip", "metadata": f"{base}.json", "screenshot": f"{base}.png"}


def _manual_root(data_dir: Path, game_id: str) -> Path:
    return data_dir.resolve() / "manual_saves" / hashlib.sha256(game_id.encode()).hexdigest()


def manual_cooldown(data_dir: Path, game_id: str) -> int:
    try:
        saved_at = (_manual_root(data_dir, game_id) / ".last_saved").stat().st_mtime
    except FileNotFoundError:
        return 0
    return max(0, min(10, int(10.999 - (time.time() - saved_at))))


def _local_snapshot_dir(data_dir: Path, game_id: str, snapshot_id: str) -> Path:
    if not snapshot_id or not all(ch.isascii() and (ch.isalnum() or ch in "_-") for ch in snapshot_id):
        raise ValueError("无效的手动存档编号。")
    path = _manual_root(data_dir, game_id) / snapshot_id
    if path.resolve() != path:
        raise ValueError("无效的本地手动存档目录。")
    return path


@contextmanager
def manual_copy_lock(data_dir: Path, game_id: str, snapshot: dict):
    snapshot_dir = _local_snapshot_dir(data_dir, game_id, snapshot["snapshot_id"])
    snapshot_dir.parent.mkdir(parents=True, exist_ok=True)
    with (snapshot_dir.parent / f".{snapshot_dir.name}.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("这份存档正在传输，请稍后重试。") from exc
        yield


def create_manual_snapshot(
    config_data: dict, game_id: str, remark: str, screenshot_path: str = "",
    emit_progress: ProgressCallback = lambda *_args: None,
    emit_log: LogCallback = _ignore_log, *, data_dir: Path,
) -> dict:
    game = get_game_by_id(config_data, game_id)
    save_path = str(game.get("save_path") or "").strip()
    save_dir = Path(save_path)
    if not save_path or not save_dir.is_dir():
        raise RuntimeError("请先设置有效的本地存档目录。")
    root = _manual_root(data_dir, game_id)
    if root.resolve().is_relative_to(save_dir.resolve()):
        raise RuntimeError("手动存档副本不能保存在游戏存档目录内。")
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("该游戏已有手动存档正在保存。") from exc
        remaining = manual_cooldown(data_dir, game_id)
        if remaining:
            raise RuntimeError(f"请等待 {remaining} 秒后再存档。")
        files, total_bytes = collect_files(save_dir)
        if not files:
            raise RuntimeError("本地存档目录里没有可保存的文件。")
        snapshot_id = uuid4().hex
        with tempfile.TemporaryDirectory(prefix=".saving-", dir=root) as staging:
            folder = Path(staging)
            temp_zip = folder / "save.zip"
            with zipfile.ZipFile(temp_zip, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                written = 0
                for path in files:
                    archive.write(path, arcname=str(path.relative_to(save_dir.parent)))
                    written += path.stat().st_size
                    emit_progress(min(90, written * 90 / max(1, total_bytes)), "正在保存本地副本…")
            has_screenshot = False
            if screenshot_path:
                try:
                    shutil.copyfile(screenshot_path, folder / "preview.png")
                    has_screenshot = True
                except OSError:
                    pass
            metadata = {
                "snapshot_id": snapshot_id, "remark": remark.strip(), "created_at": now_text(),
                "device_name": default_device_name(), "zip_sha256": sha256_of_file(temp_zip),
                "zip_size": temp_zip.stat().st_size, "has_screenshot": has_screenshot,
                "save_folder": save_dir.name,
            }
            (folder / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
            folder.rename(root / snapshot_id)
        (root / ".last_saved").touch()
    emit_log(f"手动存档已保存到本地：{snapshot_id}")
    emit_progress(100, "本地手动存档完成")
    return metadata


def upload_manual_snapshot(config_data: dict, game_id: str, data_dir: Path, snapshot: dict) -> None:
    with manual_copy_lock(data_dir, game_id, snapshot):
        _upload_manual_snapshot(config_data, game_id, data_dir, snapshot)


def _upload_manual_snapshot(config_data: dict, game_id: str, data_dir: Path, snapshot: dict) -> None:
    provider = create_provider(config_data)
    _, token, repo, branch, _, zip_path = validate_sync_inputs(config_data, game_id, require_local=False)
    snapshot_id = snapshot["snapshot_id"]
    folder = _local_snapshot_dir(data_dir, game_id, snapshot_id)
    paths = _manual_snapshot_paths(zip_path, snapshot_id)
    metadata = dict(snapshot, zip_path=paths["zip"], metadata_path=paths["metadata"],
                    screenshot_path=paths["screenshot"] if snapshot["has_screenshot"] else "")
    # Publish the listing entry only after its archive and optional screenshot are available.
    for key, source in (("zip", "save.zip"), ("screenshot", "preview.png"), ("metadata", None)):
        if key == "screenshot" and not snapshot["has_screenshot"]:
            continue
        data = (folder / source).read_bytes() if source else json.dumps(metadata, ensure_ascii=False).encode()
        provider.upload_file(token, repo, paths[key], branch, base64.b64encode(data).decode("ascii"),
                             "Create manual game save", provider.get_existing_file_sha(token, repo, paths[key], branch))


def delete_local_manual_snapshot(data_dir: Path, game_id: str, snapshot: dict) -> None:
    shutil.rmtree(_local_snapshot_dir(data_dir, game_id, snapshot["snapshot_id"]))


def list_manual_snapshots(config_data: dict, game_id: str) -> list[dict]:
    provider = create_provider(config_data)
    game, token, repo, branch, _save_dir, zip_path = validate_sync_inputs(config_data, game_id, require_local=False)
    _ = game
    try:
        items = provider.list_files(token, repo, _manual_snapshot_prefix(zip_path), branch)
    except RuntimeError as exc:
        if "404" in str(exc):
            return []
        raise
    snapshots: list[dict] = []
    for item in items:
        name = str(item.get("name", ""))
        if not name.lower().endswith(".json"):
            continue
        remote_path = str(item.get("path", "")).strip("/") or f"{_manual_snapshot_prefix(zip_path)}/{name}"
        temp_path = provider.download_file(token, repo, remote_path, branch, lambda *_args: None)
        try:
            with open(temp_path, "r", encoding="utf-8") as handle:
                metadata = json.load(handle)
            if isinstance(metadata, dict):
                screenshot_path = str(metadata.get("screenshot_path", "")).strip()
                if screenshot_path:
                    try:
                        screenshot_temp = provider.download_file(token, repo, screenshot_path, branch, lambda *_args: None)
                    except (OSError, RuntimeError):
                        snapshots.append(metadata)
                        continue
                    try:
                        with open(screenshot_temp, "rb") as screenshot_handle:
                            metadata["screenshot_data"] = base64.b64encode(screenshot_handle.read()).decode("ascii")
                    finally:
                        try:
                            os.remove(screenshot_temp)
                        except OSError:
                            pass
                snapshots.append(metadata)
        finally:
            try:
                os.remove(temp_path)
            except OSError:
                pass
    snapshots.sort(key=lambda item: str(item.get("created_at", "")), reverse=True)
    return snapshots


def delete_manual_snapshot(config_data: dict, game_id: str, snapshot: dict) -> None:
    provider = create_provider(config_data)
    game, token, repo, branch, _save_dir, zip_path = validate_sync_inputs(config_data, game_id, require_local=False)
    _ = game
    paths = _manual_snapshot_paths(zip_path, str(snapshot.get("snapshot_id", "")).strip())
    for key in ("screenshot", "zip", "metadata"):
        if key == "screenshot" and not snapshot.get("has_screenshot"):
            continue
        provider.delete_file(token, repo, paths[key], branch)


def restore_manual_snapshot(
    config_data: dict,
    game_id: str,
    snapshot: dict,
    data_dir: Path,
    emit_progress: ProgressCallback = lambda *_args: None,
) -> dict:
    temp_zip: str | None = None
    temp_extract_dir: str | None = None
    try:
        game = get_game_by_id(config_data, game_id)
        save_path = str(game.get("save_path") or "").strip()
        save_dir = Path(save_path)
        if not save_path or not save_dir.is_dir():
            raise RuntimeError("请先设置有效的本地存档目录。")
        if snapshot.get("local_copy"):
            archive_path = _local_snapshot_dir(data_dir, game_id, snapshot["snapshot_id"]) / "save.zip"
        else:
            provider = create_provider(config_data)
            _, token, repo, branch, _, zip_path = validate_sync_inputs(config_data, game_id)
            remote_path = _manual_snapshot_paths(zip_path, snapshot["snapshot_id"])["zip"]
            emit_progress(10, "正在下载手动存档...")
            temp_zip = provider.download_file(token, repo, remote_path, branch, emit_progress)
            archive_path = Path(temp_zip)
        if snapshot.get("zip_sha256") and sha256_of_file(archive_path) != snapshot["zip_sha256"]:
            raise RuntimeError("手动存档校验失败，本地游戏存档未改变。")
        validate_zip_members(archive_path)
        temp_extract_dir = tempfile.mkdtemp(prefix="games_manual_extract_")
        with zipfile.ZipFile(archive_path, "r") as archive:
            extract_zip_with_timestamps(archive, Path(temp_extract_dir))
        folder_name = str(snapshot.get("save_folder") or save_dir.name)
        extracted_root = Path(temp_extract_dir) / (folder_name if Path(folder_name).name == folder_name else save_dir.name)
        if not extracted_root.exists():
            extracted_root = Path(temp_extract_dir)
        backup_dir = data_dir / "manual_restore_backup" / str(game_id)
        copy_directory_snapshot(save_dir, backup_dir)
        replace_directory_contents(extracted_root, save_dir)
        emit_progress(100, "手动存档已恢复")
        return {"message": "手动存档已恢复到本地。", "backup_dir": str(backup_dir)}
    finally:
        if temp_zip and os.path.exists(temp_zip):
            try:
                os.remove(temp_zip)
            except OSError:
                pass
        if temp_extract_dir and os.path.exists(temp_extract_dir):
            shutil.rmtree(temp_extract_dir, ignore_errors=True)


def get_remote_info(config_data: dict, game_id: str) -> dict:
    game = get_game_by_id(config_data, game_id)
    provider = create_provider(config_data)
    token = str(config_data.get("token", "")).strip()
    repo = normalized_repo_name(config_data).strip()
    branch = str(config_data.get("branch", "main") or "main").strip() or "main"
    zip_path = remote_zip_path_from_input(str(game.get("remote_zip_path", DEFAULT_REMOTE_ZIP_PATH)))
    if not zip_path:
        raise RuntimeError("云端存档路径生成失败。请先在 GameCloudSave 中保存配置。")
    try:
        return provider.get_remote_metadata(token, repo, metadata_path_for_zip(zip_path), branch)
    except RuntimeError as exc:
        if "404" in str(exc) or "找不到文件" in str(exc):
            return {"uploaded_at": "", "not_uploaded": True}
        raise


def list_game_saves(
    config_data: dict, game_id: str, data_dir: Path | None = None, *, on_cloud_error: LogCallback = _ignore_log
) -> list[dict]:
    try:
        validate_sync_inputs(config_data, game_id, require_local=False)
        automatic = get_remote_info(config_data, game_id)
        saves = list_manual_snapshots(config_data, game_id)
        cloud_known = True
    except (OSError, RuntimeError, ValueError) as exc:
        if data_dir is None:
            raise
        on_cloud_error("云端存档列表读取失败" + ("：链接编码错误。" if isinstance(exc, UnicodeError) else "。请检查网络及云存储配置。"))
        automatic, saves, cloud_known = {}, [], False
    if data_dir is not None:
        cloud_state = "pending" if provider_type_from_config(config_data) == "onedrive" else "yes"
        by_id = {entry["snapshot_id"]: dict(entry, cloud_copy=cloud_state)
                 for entry in saves if entry.get("snapshot_id")}
        for metadata_path in _manual_root(data_dir, game_id).glob("*/metadata.json"):
            if metadata_path.parent.name.startswith("."):
                continue
            try:
                entry = json.loads(metadata_path.read_text(encoding="utf-8"))
                if not isinstance(entry, dict) or entry.get("snapshot_id") != metadata_path.parent.name:
                    continue
                folder = _local_snapshot_dir(data_dir, game_id, entry["snapshot_id"])
                if not (folder / "save.zip").is_file():
                    continue
                entry["local_copy"] = True
                remote = by_id.get(entry["snapshot_id"], {})
                missing_state = "no" if cloud_known else "unknown"
                entry["cloud_copy"] = remote.get("cloud_copy", missing_state)
                if (folder / "preview.png").is_file():
                    entry["screenshot_data"] = base64.b64encode((folder / "preview.png").read_bytes()).decode()
                by_id[entry["snapshot_id"]] = {**remote, **entry}
            except (OSError, ValueError):
                continue
        saves = list(by_id.values())
    if automatic.get("uploaded_at") and not automatic.get("not_uploaded"):
        saves.append({**automatic, "automatic": True, "created_at": automatic["uploaded_at"]})
    return sorted(saves, key=lambda save: str(save.get("created_at") or ""), reverse=True)


def cloud_list_configs(config: dict, all_platforms: bool) -> dict:
    current = provider_type_from_config(config)
    result = {current: config}
    if all_platforms:
        for name, profile in config.get("cloud_profiles", {}).items():
            if name in ("github", "gitee", "onedrive") and name not in result:
                if name == "onedrive" or (profile.get("repo") and profile.get("token")):
                    result[name] = {
                        **config, "token": profile.get("token", ""), "repo": normalized_repo_name(profile),
                        "provider_type": name,
                    }
    return result


def list_platform_saves(config: dict, game_id: str, data_dir: Path, all_platforms: bool, on_error) -> list[dict]:
    merged, automatic = {}, []
    for name, settings in cloud_list_configs(config, all_platforms).items():
        def report_error(message: str) -> None:
            on_error(f"{provider_display_name(name)}：{message}")

        for row in list_game_saves(settings, game_id, data_dir, on_cloud_error=report_error):
            if row.get("automatic"):
                automatic.append(dict(row, source_provider=name))
                continue
            entry = merged.setdefault(row["snapshot_id"], dict(row, cloud_sources={}))
            entry["cloud_sources"][name] = row["cloud_copy"]
            if not entry.get("screenshot_data") and row.get("screenshot_data"):
                entry["screenshot_data"] = row["screenshot_data"]
    return sorted([*automatic, *merged.values()], key=lambda row: row.get("created_at") or "", reverse=True)


def delete_automatic_save(config_data: dict, game_id: str, selected: dict) -> None:
    provider = create_provider(config_data)
    _, token, repo, branch, _, zip_path = validate_sync_inputs(config_data, game_id, require_local=False)
    current = get_remote_info(config_data, game_id)
    if any(current.get(key) != selected.get(key) for key in ("uploaded_at", "zip_sha256", "device_name")):
        raise RuntimeError("自动存档已变化，请刷新列表后重新选择。")
    provider.delete_file(token, repo, zip_path, branch)
    provider.delete_file(token, repo, metadata_path_for_zip(zip_path), branch)


def build_upload_metadata(device_name: str, zip_sha256: str, zip_size: int) -> dict:
    return {
        "uploaded_at": now_text(),
        "device_name": device_name,
        "zip_sha256": zip_sha256,
        "zip_size": zip_size,
    }


def upload_game_archive(
    config_data: dict,
    game_id: str,
    emit_progress: ProgressCallback,
    emit_log: LogCallback = _ignore_log,
) -> dict:
    temp_zip: str | None = None
    try:
        provider = create_provider(config_data)
        game, token, repo, branch, save_dir, zip_path = validate_sync_inputs(config_data, game_id)

        emit_progress(5, "正在扫描本地存档文件...")
        files, total_bytes = collect_files(save_dir)
        if not files:
            raise RuntimeError("本地存档目录里没有可上传的文件。")
        emit_log(f"准备打包 {len(files)} 个文件，总大小约 {format_size(total_bytes)}。")

        emit_progress(10, "正在打包存档...")
        temp_zip = zip_save_directory(save_dir, files, total_bytes, emit_progress)
        zip_sha256 = sha256_of_file(temp_zip)
        zip_size = os.path.getsize(temp_zip)
        emit_log(f"压缩包已生成：{format_size(zip_size)}，SHA256={zip_sha256[:16]}...")

        emit_progress(52, transfer_status("正在读取压缩包内容...", file_size=format_size(zip_size)))
        zip_encoded = read_and_encode_file(
            temp_zip,
            start_percent=52,
            end_percent=68,
            status="正在编码 zip 压缩包...",
            emit_progress=emit_progress,
        )

        emit_progress(74, f"正在检查 {provider.display_name} 上是否已有旧备份...")
        existing_zip_sha = provider.get_existing_file_sha(token, repo, zip_path, branch)

        emit_progress(82, transfer_status("正在上传 zip 存档包...", file_size=format_size(zip_size)))
        upload_speed = provider.upload_file(
            token,
            repo,
            zip_path,
            branch,
            zip_encoded,
            f"Update Games cloud save zip {time.strftime('%Y-%m-%d %H:%M:%S')}",
            existing_zip_sha,
        )
        emit_log(f"上传完成：{repo}/{zip_path}")
        return {
            "repo": repo,
            "branch": branch,
            "zip_path": zip_path,
            "upload_speed": upload_speed,
            "zip_size": zip_size,
            "metadata": build_upload_metadata(default_device_name(), zip_sha256, zip_size),
        }
    finally:
        if temp_zip and os.path.exists(temp_zip):
            try:
                os.remove(temp_zip)
            except OSError:
                pass


def update_game_metadata(
    config_data: dict,
    game_id: str,
    config_path: Path,
    metadata: dict,
    emit_progress: ProgressCallback,
    emit_log: LogCallback = _ignore_log,
    upload_speed: float | None = None,
) -> dict:
    provider = create_provider(config_data)
    game, token, repo, branch, _save_dir, zip_path = validate_sync_inputs(config_data, game_id)
    json_path = metadata_path_for_zip(zip_path)
    emit_progress(
        92,
        transfer_status(
            "正在上传元数据 json...",
            speed=f"{format_size(int(upload_speed or 0))}/s" if upload_speed else None,
            file_size=format_size(int(metadata.get("zip_size", 0))) if metadata.get("zip_size") else None,
        ),
    )
    json_encoded = base64.b64encode(
        json.dumps(metadata, ensure_ascii=False, indent=2).encode("utf-8")
    ).decode("ascii")
    existing_json_sha = provider.get_existing_file_sha(token, repo, json_path, branch)
    provider.upload_file(
        token,
        repo,
        json_path,
        branch,
        json_encoded,
        f"Update Games cloud save metadata {time.strftime('%Y-%m-%d %H:%M:%S')}",
        existing_json_sha,
    )

    game["last_uploaded_at"] = str(metadata["uploaded_at"])
    update_game_fields(
        config_path,
        game_id,
        {
            "last_uploaded_at": str(metadata["uploaded_at"]),
            "last_downloaded_zip_sha256": str(metadata.get("zip_sha256", "")).strip(),
        },
    )
    emit_log(f"元数据已更新：{repo}/{json_path}")
    message = "上传完成，云端存档和元数据都已更新。"
    if provider.provider_type == "onedrive":
        message = "存档已写入 OneDrive 文件夹，请等待 OneDrive 客户端同步完成。"
    emit_progress(100, message if provider.provider_type == "onedrive" else "上传完成")
    return {
        "message": message,
        "metadata": metadata,
    }


def upload_game(
    config_data: dict,
    game_id: str,
    config_path: Path,
    emit_progress: ProgressCallback,
    emit_log: LogCallback = _ignore_log,
) -> dict:
    archive_result = upload_game_archive(config_data, game_id, emit_progress, emit_log)
    return update_game_metadata(
        config_data,
        game_id,
        config_path,
        archive_result["metadata"],
        emit_progress,
        emit_log,
        archive_result["upload_speed"],
    )


def download_game(
    config_data: dict,
    game_id: str,
    config_path: Path,
    data_dir: Path,
    emit_progress: ProgressCallback,
    emit_log: LogCallback = _ignore_log,
    *,
    expected_sha256: str = "",
) -> dict:
    temp_zip: str | None = None
    temp_extract_dir: str | None = None
    pending_state: dict | None = None
    try:
        provider = create_provider(config_data)
        game, token, repo, branch, save_dir, zip_path = validate_sync_inputs(config_data, game_id)
        emit_progress(8, "正在读取云端下载信息...")
        emit_progress(18, "正在下载云端 zip 压缩包...")
        temp_zip = provider.download_file(token, repo, zip_path, branch, emit_progress)
        zip_size = os.path.getsize(temp_zip)
        zip_sha256 = sha256_of_file(temp_zip)
        if expected_sha256 and zip_sha256 != expected_sha256:
            raise RuntimeError("自动存档已变化或尚未同步完成，请刷新列表后重新选择。")
        emit_log(f"云端压缩包下载完成：{format_size(zip_size)}，SHA256={zip_sha256[:16]}...")

        emit_progress(60, "正在校验压缩包结构...")
        validate_zip_members(temp_zip)
        emit_progress(72, "正在解压云端存档...")
        temp_extract_dir = tempfile.mkdtemp(prefix="games_save_extract_")
        with zipfile.ZipFile(temp_zip, "r") as archive:
            extract_zip_with_timestamps(archive, Path(temp_extract_dir))

        extracted_root = Path(temp_extract_dir) / save_dir.name
        if not extracted_root.exists():
            extracted_root = Path(temp_extract_dir)

        destination_dir = save_dir
        emit_progress(78, "正在备份当前本地存档...")
        pending_root = data_dir / PENDING_BACKUP_DIR_NAME / game_id
        snapshot_dir = pending_root / "save_data"
        if pending_root.exists():
            shutil.rmtree(pending_root, ignore_errors=True)
        pending_root.mkdir(parents=True, exist_ok=True)
        copy_directory_snapshot(save_dir, snapshot_dir)
        pending_state = {
            "backup_dir": str(snapshot_dir),
            "source_save_dir": str(save_dir),
            "created_at": now_text(),
        }
        game["pending_restore"] = pending_state
        update_game_fields(
            config_path,
            game_id,
            {
                "pending_restore": pending_state,
                "last_downloaded_zip_sha256": zip_sha256,
            },
        )
        emit_log(f"已生成最近一次下载前备份：{snapshot_dir}")
        emit_log(f"下载模式：备份后覆盖本地存档 -> {destination_dir}")

        emit_progress(82, "正在用云端存档覆盖本地存档...")
        replace_directory_contents(extracted_root, destination_dir)
        emit_progress(98, "本地存档覆盖完成")
        emit_log(f"已用云端存档完整覆盖本地目录：{destination_dir}")

        game["pending_restore"] = pending_state
        update_game_fields(
            config_path,
            game_id,
            {
                "pending_restore": pending_state,
                "last_downloaded_zip_sha256": zip_sha256,
            },
        )
        message = (
            f"下载完成，已备份原本地存档并用云端存档覆盖：\n{destination_dir}"
            "\n\n最近一次下载前备份可随时在主程序中回退。"
        )
        emit_progress(100, "下载完成")
        return {
            "message": message,
            "pending_restore": pending_state,
            "zip_sha256": zip_sha256,
        }
    finally:
        if temp_zip and os.path.exists(temp_zip):
            try:
                os.remove(temp_zip)
            except OSError:
                pass
        if temp_extract_dir and os.path.exists(temp_extract_dir):
            shutil.rmtree(temp_extract_dir, ignore_errors=True)


def rollback_game(
    config_data: dict,
    game_id: str,
    config_path: Path,
    emit_progress: ProgressCallback,
) -> dict:
    game = get_game_by_id(config_data, game_id)
    pending_state = game.get("pending_restore")
    if not isinstance(pending_state, dict):
        raise RuntimeError("当前没有可回退的本地副本。")
    backup_dir = Path(str(pending_state.get("backup_dir", "")))
    save_dir = Path(str(pending_state.get("source_save_dir", "")))
    if not backup_dir.exists():
        raise RuntimeError("本地副本已不存在，无法回退。")

    emit_progress(10, "正在回退到下载前的本地副本...")
    replace_directory_contents(backup_dir, save_dir)
    emit_progress(90, "正在清理本地副本...")
    pending_root = backup_dir.parent
    if pending_root.exists():
        shutil.rmtree(pending_root, ignore_errors=True)
    game["pending_restore"] = None
    update_game_fields(config_path, game_id, {"pending_restore": None, "last_downloaded_zip_sha256": ""})
    emit_progress(100, "回退完成")
    return {"message": "已回退到最近一次下载前的本地备份，该备份已删除。"}
