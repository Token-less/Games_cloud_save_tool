from pathlib import PureWindowsPath
from uuid import uuid4

from constants import DEFAULT_MANUAL_HOTKEY


PROVIDERS = ("github", "gitee", "onedrive")


def valid_cloud_path(value: str) -> str:
    path = value.strip().replace("\\", "/")
    if not path or any(
        not part or part in (".", "..") or part.rstrip(" .") != part
        or PureWindowsPath(part).is_reserved()
        or any(ord(ch) < 32 or ch in '<>:"|?*' for ch in part)
        for part in path.split("/")
    ):
        raise ValueError("云端目录必须是有效的相对路径。")
    return path


def portable_payload(config: dict) -> dict:
    profiles = config.get("cloud_profiles", {})
    return {
        "format": "GamesCloudSave-portable-v1",
        "provider_type": config.get("provider_type", "github"),
        "cloud_profiles": {
            name: {key: profiles[name].get(key, "") for key in ("repo", "token")}
            if name != "onedrive" else {}
            for name in PROVIDERS if name in profiles
        },
        "games": [
            {key: game[key] for key in (
                "name", "remote_zip_path", "manual_hotkey", "quick_upload",
                "quick_remark", "all_cloud_platforms",
            ) if key in game}
            for game in config["games"]
        ],
    }


def prepare_import(payload: dict, current: dict) -> tuple[list[dict], dict, str]:
    if not isinstance(payload, dict) or payload.get("format") != "GamesCloudSave-portable-v1":
        raise ValueError("不是受支持的游戏云存档配置文件。")
    provider = payload.get("provider_type")
    profiles = payload.get("cloud_profiles")
    games = payload.get("games")
    if provider not in PROVIDERS or not isinstance(profiles, dict) or not isinstance(games, list):
        raise ValueError("导入配置格式不正确。")
    incoming = {}
    for name in PROVIDERS:
        if name not in profiles:
            continue
        profile = profiles[name]
        if not isinstance(profile, dict) or any(not isinstance(profile.get(k, ""), str) for k in ("repo", "token")):
            raise ValueError("云端配置格式不正确。")
        incoming[name] = {} if name == "onedrive" else {k: profile.get(k, "").strip() for k in ("repo", "token")}
        if name != "onedrive" and ":" in incoming[name]["repo"]:
            raise ValueError("仓库名应为用户名/仓库名。")
    merged = dict(current.get("cloud_profiles", {}))
    for name, profile in incoming.items():
        existing = merged.get(name) or {}
        if not (existing.get("repo") or existing.get("token")):
            merged[name] = profile
    paths = {game["remote_zip_path"].casefold() for game in current["games"]}
    added = []
    for entry in games:
        if not isinstance(entry, dict) or any(not isinstance(entry.get(k), str) for k in ("name", "remote_zip_path")):
            raise ValueError("游戏配置格式不正确。")
        path = valid_cloud_path(entry["remote_zip_path"])
        if not entry["name"].strip() or not path.lower().endswith(".zip"):
            raise ValueError("游戏名称或云端存档路径无效。")
        if path.casefold() in paths:
            continue
        paths.add(path.casefold())
        added.append({
            "id": "game_" + uuid4().hex, "name": entry["name"].strip(), "remote_zip_path": path,
            "game_root_path": "", "save_path": "", "emulator_path": "", "target_window": None,
            "manual_hotkey": entry.get("manual_hotkey") if isinstance(entry.get("manual_hotkey"), str) and entry["manual_hotkey"].strip() else DEFAULT_MANUAL_HOTKEY,
            "quick_upload": entry.get("quick_upload", True) is True,
            "quick_remark": entry.get("quick_remark", False) is True,
            "all_cloud_platforms": entry.get("all_cloud_platforms", False) is True,
        })
    return added, merged, provider
