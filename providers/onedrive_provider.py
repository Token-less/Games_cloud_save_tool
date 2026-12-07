from __future__ import annotations

import base64
import json
import os

import onedrive_client

from .base import ProgressCallback, StorageProvider


class OneDriveProvider(StorageProvider):
    provider_type = "onedrive"
    display_name = "OneDrive"

    def get_remote_metadata(self, token: str, repo: str, json_path: str, branch: str) -> dict:
        try:
            temp_path = onedrive_client.download_file(json_path, lambda *_args: None)
        except FileNotFoundError as exc:
            raise RuntimeError("OneDrive 同步文件夹中找不到文件。") from exc
        try:
            with open(temp_path, "r", encoding="utf-8") as handle:
                return json.load(handle)
        finally:
            try:
                os.remove(temp_path)
            except OSError:
                pass

    def get_existing_file_sha(self, token: str, repo: str, remote_path: str, branch: str) -> str | None:
        return onedrive_client.get_item(remote_path).get("id")

    def upload_file(
        self,
        token: str,
        repo: str,
        remote_path: str,
        branch: str,
        encoded_content: str,
        commit_message: str,
        existing_sha: str | None,
    ) -> float:
        return onedrive_client.upload_file(remote_path, base64.b64decode(encoded_content))

    def download_file(self, token: str, repo: str, remote_path: str, branch: str, emit_progress: ProgressCallback) -> str:
        return onedrive_client.download_file(remote_path, emit_progress)

    def list_files(self, token: str, repo: str, remote_prefix: str, branch: str) -> list[dict]:
        return onedrive_client.list_children(remote_prefix)

    def delete_file(self, token: str, repo: str, remote_path: str, branch: str) -> None:
        onedrive_client.delete_file(remote_path)
