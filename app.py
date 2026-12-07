import ctypes
from ctypes import wintypes
import base64
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tempfile
from difflib import SequenceMatcher
from pathlib import Path, PureWindowsPath
from portable_config import portable_payload, prepare_import, valid_cloud_path

from PyQt5.QtCore import QEvent, QFileInfo, QPoint, QRect, QSize, QTimer, Qt
from windows_folder_picker import desktop_directory, pick_folder
from PyQt5.QtGui import QColor, QFont, QIcon, QPixmap
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFileIconProvider,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyledItemDelegate,
    QStyle,
    QStyleOptionViewItem,
    QTabWidget,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from config import load_config, save_config
from cloud_sync_service import (
    create_manual_snapshot,
    delete_automatic_save,
    delete_manual_snapshot,
    delete_local_manual_snapshot,
    download_game,
    get_remote_info,
    cloud_list_configs,
    list_platform_saves,
    manual_cooldown,
    manual_copy_lock,
    restore_manual_snapshot,
    rollback_game,
    upload_game,
)
from constants import APP_DATA_DIR_NAME, CONFIG_FILE_NAME, DEFAULT_GAME_ID, DEFAULT_MANUAL_HOTKEY
from providers import normalized_repo_name, provider_display_name, provider_type_from_config
import onedrive_client
from save_dir_detector import (
    SaveDirCandidate,
    build_change_candidates,
    build_deep_scan_candidates,
    build_game_keywords,
    build_reference_candidates,
    collect_scan_roots,
    diff_snapshots,
    expand_game_keywords,
    fixed_drive_roots,
    merge_candidates,
    take_snapshot,
)
from utils import (
    default_device_name,
    format_size,
    format_timestamp,
    now_text,
    parse_time_text,
    parse_transfer_status,
    remote_zip_path_from_game_name,
    remote_zip_path_from_input,
    resolve_windows_shortcut_target,
)

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
user32.EnumWindows.argtypes = [EnumWindowsProc, ctypes.c_void_p]
user32.EnumWindows.restype = ctypes.c_bool
user32.GetForegroundWindow.restype = ctypes.c_void_p
user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
user32.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
user32.IsWindowVisible.restype = ctypes.c_bool
user32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
user32.GetWindow.restype = ctypes.c_void_p
kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_ulong]
kernel32.OpenProcess.restype = ctypes.c_void_p
kernel32.QueryFullProcessImageNameW.argtypes = [
    ctypes.c_void_p,
    ctypes.c_ulong,
    ctypes.c_wchar_p,
    ctypes.POINTER(ctypes.c_ulong),
]
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

GW_OWNER = 4


def calculate_main_window_metrics(available_width: int, available_height: int, dpi_scale: float) -> dict[str, int | bool]:
    compact = dpi_scale >= 1.25 or available_width < 1500 or available_height < 1000
    ultra_compact = dpi_scale >= 1.5 or available_width < 1360 or available_height < 900

    target_width = 980 if ultra_compact else (1060 if compact else 1120)
    target_height = 455 if ultra_compact else (480 if compact else 505)
    width_limit_ratio = 0.92 if available_width < 1200 else 0.85
    height_limit_ratio = 0.90 if available_height < 700 else 0.85

    default_width = min(target_width, max(640, int(available_width * width_limit_ratio)))
    default_height = min(target_height, max(430, int(available_height * height_limit_ratio)))

    min_width_target = 760 if ultra_compact else (860 if compact else 920)
    min_height_target = 360 if ultra_compact else (390 if compact else 420)
    min_width = min(min_width_target, default_width)
    min_height = min(min_height_target, default_height)

    return {
        "compact": compact,
        "ultra_compact": ultra_compact,
        "default_width": default_width,
        "default_height": default_height,
        "min_width": min_width,
        "min_height": min_height,
    }


def sort_target_windows(candidates: list[dict], program_path: str) -> list[dict]:
    expected = PureWindowsPath(program_path.strip()).stem.casefold()
    if not expected:
        return candidates

    def priority(item: dict) -> tuple[int, float]:
        name = PureWindowsPath(str(item.get("process_name") or "")).stem.casefold()
        if name == expected:
            return 2, 1.0
        similarity = SequenceMatcher(None, expected, name).ratio()
        return (1, similarity) if similarity >= 0.6 else (0, 0.0)

    return sorted(candidates, key=priority, reverse=True)


class DwmThumbnailProperties(ctypes.Structure):
    _fields_ = [
        ("flags", wintypes.DWORD),
        ("destination", wintypes.RECT),
        ("source", wintypes.RECT),
        ("opacity", wintypes.BYTE),
        ("visible", wintypes.BOOL),
        ("client_only", wintypes.BOOL),
    ]


class TargetWindowSelectionDialog(QDialog):
    def __init__(self, parent: QWidget | None, window_items: list[dict]) -> None:
        super().__init__(parent)
        self.setWindowTitle("选择目标窗口")
        self.setModal(True)
        self.setMinimumSize(360, 230)
        available = self.screen().availableGeometry()
        self.resize(min(720, available.width() - 32), min(460, available.height() - 56))
        self._window_items = window_items
        self.selected_window: dict | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        intro = QLabel("请选择当前要监控关闭的游戏或程序窗口：")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.preview = QLabel()
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setWordWrap(True)
        self.preview.setMinimumHeight(120)
        self.preview.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self.preview.setStyleSheet("background: #f4f8fc; border: 1px solid #c5d6e6; border-radius: 8px;")
        self.thumbnail = ctypes.c_void_p()
        self.dwm = ctypes.windll.dwmapi
        layout.addWidget(self.preview, 1)

        window_row = QHBoxLayout()
        window_row.addWidget(QLabel("窗口"))
        self.window_combo = QComboBox()
        self.window_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.window_combo.setMinimumContentsLength(18)
        for item in window_items:
            self.window_combo.addItem(f"[{item['process_name']}] {item['title'] or '无标题窗口'}", item)
        window_row.addWidget(self.window_combo, 1)
        layout.addLayout(window_row)

        button_row = QHBoxLayout()
        button_row.addStretch(1)
        self.refresh_button = QPushButton("刷新列表")
        self.confirm_button = QPushButton("确定")
        self.cancel_button = QPushButton("取消")
        self.confirm_button.setEnabled(bool(window_items))
        button_row.addWidget(self.refresh_button)
        button_row.addWidget(self.confirm_button)
        button_row.addWidget(self.cancel_button)
        layout.addLayout(button_row)

        self.refresh_button.clicked.connect(lambda: self.done(2))
        self.confirm_button.clicked.connect(self._accept_selection)
        self.cancel_button.clicked.connect(self.reject)

        self.window_combo.currentIndexChanged.connect(self._refresh_preview)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._refresh_preview)

    def _release_preview(self) -> None:
        if self.thumbnail:
            self.dwm.DwmUnregisterThumbnail(self.thumbnail)
            self.thumbnail = ctypes.c_void_p()

    def hideEvent(self, event) -> None:
        self._release_preview()
        super().hideEvent(event)

    def _refresh_preview(self) -> None:
        self._release_preview()
        if not self.isVisible():
            return
        item = self.window_combo.currentData()
        hwnd = int(item.get("hwnd") or 0) if item else 0
        if hwnd and self.dwm.DwmRegisterThumbnail(
            ctypes.c_void_p(int(self.winId())), ctypes.c_void_p(hwnd), ctypes.byref(self.thumbnail)
        ) == 0:
            self._position_preview()
        else:
            self.preview.setText(
                "Windows 无法提供此窗口的预览。请恢复该窗口后重试。"
                if item else "没有可选窗口，请刷新列表。"
            )

    def _position_preview(self) -> None:
        if not self.thumbnail:
            return
        source = wintypes.SIZE()
        if self.dwm.DwmQueryThumbnailSourceSize(self.thumbnail, ctypes.byref(source)) == 0 and source.cx > 0 and source.cy > 0:
            origin = self.preview.mapTo(self, QPoint(0, 0))
            area = QRect(origin, self.preview.size()).adjusted(8, 8, -8, -8)
            scaled = QSize(source.cx, source.cy).scaled(area.size(), Qt.KeepAspectRatio)
            if scaled.width() > 0 and scaled.height() > 0:
                left = area.x() + (area.width() - scaled.width()) // 2
                top = area.y() + (area.height() - scaled.height()) // 2
                scale = self.devicePixelRatioF()
                rect = wintypes.RECT(*(round(value * scale) for value in
                                      (left, top, left + scaled.width(), top + scaled.height())))
                properties = DwmThumbnailProperties(0x01 | 0x04 | 0x08, rect, wintypes.RECT(), 255, True, False)
                if self.dwm.DwmUpdateThumbnailProperties(self.thumbnail, ctypes.byref(properties)) == 0:
                    self.preview.clear()
                    return
        self._release_preview()
        self.preview.setText("Windows 无法显示此窗口的预览。请恢复该窗口后重试。")

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "thumbnail"):
            self._position_preview()

    def _accept_selection(self) -> None:
        current = self.window_combo.currentData()
        if current is not None:
            self.selected_window = current
            self.accept()


class ManualSnapshotDialog(QDialog):
    def __init__(self, parent: QWidget | None) -> None:
        super().__init__(parent)
        self.setWindowTitle("创建手动存档")
        self.setModal(True)
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        layout.addWidget(QLabel("备注（可选）："))
        self.remark_edit = QLineEdit()
        self.remark_edit.setPlaceholderText("例如：BOSS 前、第一章结束")
        layout.addWidget(self.remark_edit)
        self.screenshot_check = QCheckBox("截取当前监听窗口快照")
        self.screenshot_check.setChecked(True)
        layout.addWidget(self.screenshot_check)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("取消")
        confirm = QPushButton("创建手动存档")
        buttons.addWidget(cancel)
        buttons.addWidget(confirm)
        layout.addLayout(buttons)
        cancel.clicked.connect(self.reject)
        confirm.clicked.connect(self.accept)

    def values(self) -> tuple[str, bool]:
        return self.remark_edit.text().strip(), self.screenshot_check.isChecked()


class SaveDirectoryDetectDialog(QDialog):
    def __init__(self, parent: QWidget | None, game: dict) -> None:
        super().__init__(parent)
        self.setWindowTitle("检测存档目录")
        self.setModal(True)
        self.setMinimumWidth(820)
        self.setMinimumHeight(520)
        self.game = game
        self.before_snapshot: dict | None = None
        self.reference_candidates: list[SaveDirCandidate] = []
        self.current_candidates: list[SaveDirCandidate] = []
        target_window = game.get("target_window") if isinstance(game.get("target_window"), dict) else {}
        self.game_keywords = build_game_keywords(
            str(game.get("name", "")),
            str(game.get("emulator_path", "")),
            str(game.get("game_root_path", "")),
            str(target_window.get("title_keyword", "")),
        )
        self.match_keywords = sorted(
            build_game_keywords(
                str(game.get("name", "")),
                str(game.get("emulator_path", "")),
                str(game.get("game_root_path", "")),
                str(target_window.get("title_keyword", "")),
                expand_equivalents=False,
            )
        )
        self.selected_directory = ""

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        self.tip_label = QLabel(
            "已根据当前模拟器/游戏路径列出常见可能的存档位置。\n"
            "如果不确定，可以点击“启动游戏并检测变化文件”。"
        )
        self.tip_label.setWordWrap(True)
        layout.addWidget(self.tip_label)

        warning_label = QLabel("预测存档位置仅供参考，请确认存档位置正确后再使用。")
        warning_label.setWordWrap(True)
        warning_label.setStyleSheet(
            "color: #9a4b00; background: #fff4dc; border: 1px solid #e0a84a;"
            " border-radius: 8px; padding: 8px 10px; font-weight: 700;"
        )
        layout.addWidget(warning_label)

        keyword_card = QWidget()
        keyword_layout = QVBoxLayout(keyword_card)
        keyword_layout.setContentsMargins(0, 0, 0, 0)
        keyword_layout.setSpacing(6)
        keyword_label = QLabel("游戏名匹配关键词（列表非空时，候选目录必须包含其中任意一个关键词）")
        keyword_label.setWordWrap(True)
        keyword_layout.addWidget(keyword_label)

        self.keyword_list = QListWidget()
        self.keyword_list.setFixedHeight(72)
        keyword_layout.addWidget(self.keyword_list)

        keyword_button_row = QHBoxLayout()
        self.keyword_edit = QLineEdit()
        self.keyword_edit.setPlaceholderText("输入要匹配的游戏关键词")
        self.add_keyword_button = QPushButton("新增关键词")
        self.delete_keyword_button = QPushButton("删除选中关键词")
        self.clear_keyword_button = QPushButton("清空关键词")
        keyword_button_row.addWidget(self.keyword_edit, 1)
        keyword_button_row.addWidget(self.add_keyword_button)
        keyword_button_row.addWidget(self.delete_keyword_button)
        keyword_button_row.addWidget(self.clear_keyword_button)
        keyword_layout.addLayout(keyword_button_row)
        layout.addWidget(keyword_card)

        self.candidate_list = QListWidget()
        self.candidate_list.setObjectName("SaveDirectoryCandidateList")
        self.candidate_list.itemDoubleClicked.connect(lambda _item: self.use_selected_directory())
        layout.addWidget(self.candidate_list, 1)

        button_row = QHBoxLayout()
        button_row.addStretch(1)
        self.detect_button = QPushButton("启动游戏并检测变化文件")
        self.analyze_button = QPushButton("分析变化文件")
        self.scan_location_button = QPushButton("选择位置扫描")
        self.scan_all_button = QPushButton("全盘扫描")
        self.browse_button = QPushButton("手动浏览")
        self.open_button = QPushButton("打开选中目录")
        self.use_button = QPushButton("使用选中目录")
        self.cancel_button = QPushButton("取消")
        self.analyze_button.setEnabled(False)
        button_row.addWidget(self.detect_button)
        button_row.addWidget(self.analyze_button)
        button_row.addWidget(self.scan_location_button)
        button_row.addWidget(self.scan_all_button)
        button_row.addWidget(self.browse_button)
        button_row.addWidget(self.open_button)
        button_row.addWidget(self.use_button)
        button_row.addWidget(self.cancel_button)
        layout.addLayout(button_row)

        self.detect_button.clicked.connect(self.start_game_change_detection)
        self.analyze_button.clicked.connect(self.analyze_file_changes)
        self.scan_location_button.clicked.connect(self.scan_selected_location)
        self.scan_all_button.clicked.connect(self.scan_all_drives)
        self.browse_button.clicked.connect(self.browse_directory)
        self.open_button.clicked.connect(self.open_selected_directory)
        self.use_button.clicked.connect(self.use_selected_directory)
        self.cancel_button.clicked.connect(self.reject)
        self.add_keyword_button.clicked.connect(self.add_match_keyword)
        self.delete_keyword_button.clicked.connect(self.delete_selected_match_keyword)
        self.clear_keyword_button.clicked.connect(self.clear_match_keywords)
        self.keyword_edit.returnPressed.connect(self.add_match_keyword)

        self._refresh_keyword_list()

    def set_reference_candidates(self, candidates: list[SaveDirCandidate]) -> None:
        self.reference_candidates = candidates
        self.refresh_candidates(candidates, "正在刷新候选项...")

    def _normalized_match_keywords(self) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for keyword in self.match_keywords:
            value = keyword.strip().casefold()
            if not value or value in seen:
                continue
            normalized.append(value)
            seen.add(value)
        return normalized

    def _expanded_match_keywords(self) -> list[str]:
        return sorted(expand_game_keywords(set(self._normalized_match_keywords())))

    def _refresh_keyword_list(self) -> None:
        self.keyword_list.clear()
        for keyword in self._normalized_match_keywords():
            self.keyword_list.addItem(keyword)

    def _candidate_matches_keywords(self, candidate: SaveDirCandidate) -> bool:
        keywords = self._expanded_match_keywords()
        if not keywords:
            return True
        path_text = str(candidate.folder).casefold()
        compact_path_text = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", path_text)
        return any(
            keyword in path_text or re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", keyword) in compact_path_text
            for keyword in keywords
        )

    def refresh_candidates(self, candidates: list[SaveDirCandidate] | None = None, loading_text: str = "正在刷新候选项...") -> None:
        if candidates is not None:
            self.current_candidates = candidates
        previous_tip = self.tip_label.text()
        self.tip_label.setText(loading_text)
        QApplication.setOverrideCursor(Qt.WaitCursor)
        QApplication.processEvents()
        try:
            self.show_candidates(self.current_candidates)
        finally:
            QApplication.restoreOverrideCursor()
        if self.tip_label.text() == loading_text:
            self.tip_label.setText(previous_tip)

    def add_match_keyword(self) -> None:
        keyword = self.keyword_edit.text().strip().casefold()
        if not keyword:
            return
        if keyword not in self._normalized_match_keywords():
            self.match_keywords.append(keyword)
            self._refresh_keyword_list()
            self.refresh_candidates(loading_text="正在刷新候选项...")
        self.keyword_edit.clear()

    def delete_selected_match_keyword(self) -> None:
        current = self.keyword_list.currentItem()
        if current is None:
            return
        keyword = current.text().strip().casefold()
        self.match_keywords = [item for item in self._normalized_match_keywords() if item != keyword]
        self._refresh_keyword_list()
        self.refresh_candidates(loading_text="正在刷新候选项...")

    def clear_match_keywords(self) -> None:
        if not self.match_keywords:
            return
        self.match_keywords = []
        self._refresh_keyword_list()
        self.refresh_candidates(loading_text="正在刷新候选项...")

    def show_candidates(self, candidates: list[SaveDirCandidate]) -> None:
        self.candidate_list.clear()
        visible_candidates = [
            candidate for candidate in candidates
            if candidate.exists and self._candidate_matches_keywords(candidate)
        ]
        if not visible_candidates:
            if self._normalized_match_keywords():
                message = "未找到包含当前关键词的候选目录。可以删除/清空关键词、启动检测或手动浏览。"
            else:
                message = "未找到可参考的候选目录。可以点击“启动游戏并检测变化文件”或“手动浏览”。"
            item = QListWidgetItem(message)
            item.setData(Qt.UserRole, "")
            self.candidate_list.addItem(item)
            self.use_button.setEnabled(False)
            return

        for candidate in visible_candidates[:50]:
            changed_preview = ""
            if candidate.changed_files:
                names = [item.path.name for item in candidate.changed_files[:6]]
                changed_preview = "\n变化文件：" + "、".join(names)
            text = (
                f"[{candidate.source}] 可能性评分：{candidate.score}\n"
                f"{candidate.folder}\n"
                f"原因：{candidate.reason}"
                f"{changed_preview}"
            )
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, str(candidate.folder))
            item.setToolTip(str(candidate.folder))
            self.candidate_list.addItem(item)

        self.candidate_list.setCurrentRow(0)
        self.use_button.setEnabled(True)

    def selected_save_dir(self) -> str:
        return self.selected_directory

    def start_game_change_detection(self) -> None:
        emulator_path = str(self.game.get("emulator_path", "")).strip()
        if not emulator_path or not Path(emulator_path).exists():
            QMessageBox.warning(self, "无法启动", "模拟器/游戏路径不存在，请先选择正确的启动路径。")
            return

        QMessageBox.information(
            self,
            "检测流程",
            "接下来会按以下流程检测：\n"
            "1. 先扫描启动前文件状态；\n"
            "2. 启动游戏；\n"
            "3. 用户手动保存一次并关闭游戏；\n"
            "4. 再扫描变化文件；\n"
            "5. 把最像存档目录的候选项排前面。",
        )

        roots = collect_scan_roots(
            str(self.game.get("game_root_path", "")),
            emulator_path,
        )
        if not roots:
            QMessageBox.warning(self, "无法检测", "没有找到可扫描的常见目录，请使用手动浏览。")
            return

        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self.before_snapshot = take_snapshot(roots)
        finally:
            QApplication.restoreOverrideCursor()

        try:
            if Path(emulator_path).suffix.lower() == ".lnk":
                os.startfile(emulator_path)
            else:
                subprocess.Popen([emulator_path], close_fds=True)
        except OSError as exc:
            QMessageBox.warning(self, "启动失败", f"无法启动游戏：\n{exc}")
            return

        self.analyze_button.setEnabled(True)
        self.tip_label.setText(
            "已完成启动前扫描并启动游戏。\n"
            "请到游戏中手动保存一次，然后关闭游戏。\n"
            "保存并关闭后，回到此窗口点击“分析变化文件”。"
        )

    def analyze_file_changes(self) -> None:
        if self.before_snapshot is None:
            QMessageBox.warning(self, "尚未开始", "请先点击“启动游戏并检测变化文件”。")
            return

        roots = collect_scan_roots(
            str(self.game.get("game_root_path", "")),
            str(self.game.get("emulator_path", "")),
        )
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            after_snapshot = take_snapshot(roots)
            changes = diff_snapshots(self.before_snapshot, after_snapshot)
            change_candidates = build_change_candidates(changes, self.game_keywords, roots)
            merged = merge_candidates(change_candidates, self.reference_candidates)
        finally:
            QApplication.restoreOverrideCursor()

        self.refresh_candidates(merged, "正在刷新候选项...")
        if change_candidates:
            self.tip_label.setText(
                "已分析变化文件，实际发生变化且最像存档目录的候选项已排在前面。\n"
                "预测存档位置仅供参考，请确认存档位置正确后再使用。"
            )
        else:
            self.tip_label.setText(
                "没有检测到明显文件变化。可以重新检测，或使用规则参考/手动浏览。\n"
                "预测存档位置仅供参考，请确认存档位置正确后再使用。"
            )

    def scan_selected_location(self) -> None:
        selected = QFileDialog.getExistingDirectory(self, "选择要扫描的磁盘或目录", str(Path.home()))
        if not selected:
            return
        self._scan_save_candidates([Path(selected)], "选择位置扫描")

    def scan_all_drives(self) -> None:
        result = QMessageBox.question(
            self,
            "确认全盘扫描",
            "全盘扫描可能需要较长时间，并可能让界面短暂卡顿。\n是否继续扫描所有固定磁盘？",
        )
        if result != QMessageBox.Yes:
            return
        self._scan_save_candidates(fixed_drive_roots(), "全盘扫描")

    def _scan_save_candidates(self, roots: list[Path], title: str) -> None:
        keywords = set(self._expanded_match_keywords())
        if not keywords:
            QMessageBox.warning(self, "缺少关键词", "请先添加至少一个游戏名匹配关键词，再进行磁盘扫描。")
            return
        if not roots:
            QMessageBox.warning(self, "无法扫描", "没有找到可扫描的位置。")
            return

        scan_dialog = QDialog(self)
        scan_dialog.setWindowTitle(title)
        scan_dialog.setWindowModality(Qt.ApplicationModal)
        scan_layout = QVBoxLayout(scan_dialog)
        scan_layout.setContentsMargins(18, 16, 18, 16)
        scan_layout.setSpacing(12)
        scan_label = QLabel("正在扫描中...")
        scan_label.setAlignment(Qt.AlignCenter)
        scan_layout.addWidget(scan_label)
        cancel_button = QPushButton("取消")
        cancel_row = QHBoxLayout()
        cancel_row.addStretch(1)
        cancel_row.addWidget(cancel_button)
        scan_layout.addLayout(cancel_row)
        scan_canceled = {"value": False}
        cancel_button.clicked.connect(lambda: scan_canceled.__setitem__("value", True))
        scan_dialog.rejected.connect(lambda: scan_canceled.__setitem__("value", True))
        scan_dialog.show()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        QApplication.processEvents()

        def update_progress(_scanned: int, _current_path: str) -> bool:
            QApplication.processEvents()
            return not scan_canceled["value"]

        try:
            scan_candidates = build_deep_scan_candidates(roots, keywords, update_progress)
        finally:
            QApplication.restoreOverrideCursor()
            scan_dialog.close()

        if not scan_candidates:
            QMessageBox.information(self, "未找到", "没有在所选位置找到匹配关键词和存档特征的候选目录。")
            return

        merged = merge_candidates(scan_candidates, self.current_candidates)
        self.refresh_candidates(merged, "正在刷新候选项...")
        self.tip_label.setText(
            "已完成磁盘扫描，并把匹配游戏关键词且包含存档特征的候选项加入列表。\n"
            "预测存档位置仅供参考，请确认存档位置正确后再使用。"
        )

    def browse_directory(self) -> None:
        selected = QFileDialog.getExistingDirectory(self, "选择存档文件夹", str(Path.home()))
        if not selected:
            return
        self.selected_directory = selected
        self.accept()

    def open_selected_directory(self) -> None:
        current = self.candidate_list.currentItem()
        if current is None:
            return
        selected = str(current.data(Qt.UserRole) or "").strip()
        if not selected:
            return
        path = Path(selected)
        if not path.exists() or not path.is_dir():
            QMessageBox.warning(self, "目录不存在", f"选中的目录不存在：\n{path}")
            return
        try:
            os.startfile(str(path))
        except OSError as exc:
            QMessageBox.warning(self, "打开失败", f"无法打开选中目录：\n{exc}")

    def use_selected_directory(self) -> None:
        current = self.candidate_list.currentItem()
        if current is None:
            return
        selected = str(current.data(Qt.UserRole) or "").strip()
        if not selected:
            return
        path = Path(selected)
        if not path.exists() or not path.is_dir():
            QMessageBox.warning(self, "目录不存在", f"选中的目录不存在，不能直接作为存档目录：\n{path}")
            return
        self.selected_directory = str(path)
        self.accept()


class GameLibraryDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index) -> None:
        if index.row() == 0:
            painter.save()
            painter.setPen(QColor("#c5d6e6"))
            painter.setBrush(QColor("#f8fbfe"))
            painter.drawRoundedRect(option.rect.adjusted(0, 0, -1, -1), 9, 9)
            painter.restore()
        super().paint(painter, option, index)


class GamesCloudSaveApp(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("游戏云存档")
        screen = QApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            dpi_scale = max(screen.logicalDotsPerInch() / 96.0, screen.devicePixelRatio())
            self.ui_scale_factor = dpi_scale
            metrics = calculate_main_window_metrics(available.width(), available.height(), dpi_scale)
            self.compact_dpi_layout = bool(metrics["compact"])
            self.ultra_compact_dpi_layout = bool(metrics["ultra_compact"])
            self.resize(int(metrics["default_width"]), int(metrics["default_height"]))
            self.setMinimumSize(int(metrics["min_width"]), int(metrics["min_height"]))
        else:
            self.ui_scale_factor = 1.0
            self.compact_dpi_layout = False
            self.ultra_compact_dpi_layout = False
            self.resize(1120, 580)
            self.setMinimumSize(920, 540)

        self.app_dir = self._resolve_app_dir()
        self.resource_dir = Path(getattr(sys, "_MEIPASS", self.app_dir))
        icon_path = self.resource_dir / "assets" / "game_cloud_save.ico"
        if icon_path.is_file():
            self.setWindowIcon(QIcon(str(icon_path)))
        self.data_dir = self._resolve_data_dir()
        self.config_path = self.data_dir / CONFIG_FILE_NAME
        self.script_dir = self.app_dir
        self.event_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self.worker_thread: threading.Thread | None = None
        self.is_busy = False
        self.progress_dialog: QDialog | None = None
        self.progress_dialog_status_label: QLabel | None = None
        self.progress_dialog_bar: QProgressBar | None = None
        self.progress_dialog_percent_label: QLabel | None = None
        self.progress_dialog_speed_label: QLabel | None = None
        self.progress_dialog_size_label: QLabel | None = None
        self.startup_remote_refresh = False
        self._provider_change_guard = False

        saved = self._normalize_config(self._load_saved_config())
        self.config_data = saved
        self._confirmed_provider_type = str(saved.get("provider_type", "github")).strip().lower() or "github"
        self.games: list[dict] = saved["games"]
        self.current_game_id = str(saved.get("current_game_id") or self.games[0]["id"])
        current_game = self._current_game()
        saved_game_root = str(current_game.get("game_root_path", ""))
        detected_path = str(current_game.get("save_path", ""))
        self.local_info_cache: dict | None = None
        self.remote_info_cache: dict | None = None
        self.manual_snapshots: list[dict] = []
        self.manual_operation: str = ""
        self.pending_restore_state = self._normalize_pending_restore_state(current_game.get("pending_restore"))

        self._build_ui(
            provider_type=str(saved.get("provider_type", "github")),
            token=str(saved.get("token", "")),
            repo=str(saved.get("repo", "")),
            emulator_path=str(current_game.get("emulator_path", "")),
            game_name=str(current_game.get("name", "未命名游戏")),
            games=self.games,
            current_game_id=self.current_game_id,
            game_root=saved_game_root or str(self.script_dir),
            save_path=str(current_game.get("save_path") or detected_path),
        )
        self._apply_styles()
        self._update_pending_restore_ui()

        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self._poll_events)
        self.poll_timer.start(100)

        QTimer.singleShot(200, self._refresh_on_startup)

    def _build_ui(
        self,
        provider_type: str,
        token: str,
        repo: str,
        emulator_path: str,
        game_name: str,
        games: list[dict],
        current_game_id: str,
        game_root: str,
        save_path: str,
    ) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)

        root_layout = QVBoxLayout(central)
        root_margin = 8 if self.ultra_compact_dpi_layout else 18
        root_spacing = 8 if self.ultra_compact_dpi_layout else 14
        root_layout.setContentsMargins(root_margin, root_margin, root_margin, root_margin)
        root_layout.setSpacing(root_spacing)

        header_card = self._card()
        header_layout = QVBoxLayout(header_card)
        header_margin_h = 10 if self.ultra_compact_dpi_layout else 18
        header_margin_v = 10 if self.ultra_compact_dpi_layout else 16
        header_layout.setContentsMargins(header_margin_h, header_margin_v, header_margin_h, header_margin_v)
        header_layout.setSpacing(4 if self.ultra_compact_dpi_layout else 6)

        title = QLabel("游戏云存档")
        title.setObjectName("TitleLabel")
        self.status_label = QLabel("选择游戏图标管理单独设置，在云存储页面管理云端方式。")
        self.status_label.setWordWrap(True)
        self.status_label.setObjectName("SecondaryLabel")
        header_layout.addWidget(title)
        header_layout.addWidget(self.status_label)

        root_layout.addWidget(header_card)

        self.notebook = QTabWidget()
        root_layout.addWidget(self.notebook, 1)

        self.overview_tab = QWidget()
        self.settings_tab = QWidget()
        self.notebook.addTab(self.overview_tab, "游戏")
        cloud_scroll = QScrollArea()
        cloud_scroll.setWidgetResizable(True)
        cloud_scroll.setFrameShape(QFrame.NoFrame)
        cloud_scroll.setWidget(self.settings_tab)
        self.notebook.addTab(cloud_scroll, "云存储")

        self._build_overview_tab()
        self._build_settings_tab(provider_type, token, repo, emulator_path, game_root, save_path)
        self._refresh_provider_ui()
        self._populate_game_selector(games, current_game_id)
        self._refresh_target_window_label()
        self.log_text = QPlainTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.hide()
        self._fit_window_to_content()

    def _build_overview_tab(self) -> None:
        layout = QVBoxLayout(self.overview_tab)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(14)
        layout.setAlignment(Qt.AlignTop)
        self.game_pages = QStackedWidget()
        layout.setAlignment(Qt.Alignment())
        layout.addWidget(self.game_pages)
        library = QWidget()
        library_layout = QVBoxLayout(library)
        self.game_library_label = QLabel("我的游戏")
        self.game_library_label.setObjectName("SectionTitle")
        library_layout.addWidget(self.game_library_label)
        self.game_library = QListWidget()
        self.game_library.setItemDelegate(GameLibraryDelegate(self.game_library))
        self.game_library.setStyleSheet("""
            QListWidget { background: #eef4fa; border: 1px solid #c5d6e6; border-radius: 10px; padding: 8px; }
            QListWidget::item { background: transparent; color: #233e58; border: none; border-radius: 9px; }
            QListWidget::item:hover, QListWidget::item:selected { background: #dceaf6; }
        """)
        self.game_library.setViewMode(QListWidget.IconMode)
        self.game_library.setMovement(QListWidget.Static)
        self.game_library.setResizeMode(QListWidget.Adjust)
        self.game_library.setGridSize(QSize(148, 116))
        self.game_library.setIconSize(QSize(52, 52))
        self.game_library.setWordWrap(True)
        self.game_library.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.game_library.itemClicked.connect(self._on_game_library_clicked)
        self.game_library.itemActivated.connect(self._on_game_library_clicked)
        library_layout.addWidget(self.game_library, 1)
        self.game_pages.addWidget(library)

        self.game_detail = QScrollArea()
        self.game_detail.setFrameShape(QFrame.NoFrame)
        self.game_detail.setWidgetResizable(True)
        detail = QWidget()
        self.game_detail.setWidget(detail)
        self.game_pages.addWidget(self.game_detail)
        layout = QVBoxLayout(detail)
        layout.setAlignment(Qt.AlignTop)
        self.overview_layout = layout
        heading = QHBoxLayout()
        back = QPushButton("返回游戏库")
        back.clicked.connect(self._show_game_library)
        heading.addWidget(back)
        self.detail_title = QLabel()
        self.detail_title.setObjectName("SectionTitle")
        self.detail_title.setWordWrap(True)
        heading.addWidget(self.detail_title, 1)
        manage = QPushButton("管理配置")
        menu = QMenu(manage)
        menu.addAction("重命名", self.rename_current_game)
        menu.addAction("删除游戏配置", self.delete_current_game)
        manage.setMenu(menu)
        heading.addWidget(manage)
        layout.addLayout(heading)
        self.rollback_notice = QWidget()
        rollback_row = QHBoxLayout(self.rollback_notice)
        rollback_row.setContentsMargins(0, 0, 0, 0)
        notice = QLabel("可恢复上次下载前的本地存档，不影响云端。")
        notice.setWordWrap(True)
        rollback_row.addWidget(notice, 1)
        self.rollback_backup_button = QPushButton("撤销上次下载")
        self.rollback_backup_button.clicked.connect(self.rollback_backup_result)
        rollback_row.addWidget(self.rollback_backup_button)
        layout.addWidget(self.rollback_notice)
        self.rollback_notice.hide()

        self.suggestion_label = None



    def _fit_window_to_content(self) -> None:
        QApplication.processEvents()
        page_heights = [
            self.notebook.widget(index).sizeHint().height()
            for index in range(self.notebook.count())
            if self.notebook.widget(index) is not None
        ]
        page_height = max(page_heights) if page_heights else 0
        tab_height = self.notebook.tabBar().sizeHint().height()
        pane_padding = 8 if self.ultra_compact_dpi_layout else 12
        self.notebook.setMinimumHeight(min(270, page_height + tab_height + pane_padding))

        QApplication.processEvents()
        screen = QApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            max_width = int(available.width() * (0.92 if available.width() < 1200 else 0.85))
            max_height = int(available.height() * (0.90 if available.height() < 700 else 0.85))
        else:
            max_width = 1120
            max_height = 580

        hint = self.centralWidget().sizeHint()
        width = min(max(self.minimumWidth(), hint.width()), max_width)
        height = min(max(self.minimumHeight(), hint.height()), max_height)
        self.resize(width, height)

    def _build_settings_tab(
        self,
        provider_type: str,
        token: str,
        repo: str,
        emulator_path: str,
        game_root: str,
        save_path: str,
    ) -> None:
        outer = QVBoxLayout(self.settings_tab)
        page_margin = 4 if self.ultra_compact_dpi_layout else 8
        page_spacing = 8 if self.ultra_compact_dpi_layout else 14
        outer.setContentsMargins(page_margin, page_margin, page_margin, page_margin)
        outer.setSpacing(page_spacing)
        outer.setAlignment(Qt.AlignTop)

        cloud_card = self._card()
        outer.addWidget(cloud_card, 0, Qt.AlignTop)
        grid = QGridLayout(cloud_card)
        spacing = 6 if self.ultra_compact_dpi_layout else (8 if self.compact_dpi_layout else 12)
        margin = 8 if self.ultra_compact_dpi_layout else (12 if self.compact_dpi_layout else 18)
        grid.setContentsMargins(margin, margin, margin, margin)
        grid.setHorizontalSpacing(spacing)
        grid.setVerticalSpacing(spacing)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)
        grid.setColumnMinimumWidth(0, self.fontMetrics().horizontalAdvance("模拟器/游戏路径") + 18)

        self.provider_combo = QComboBox()
        self.provider_combo.addItem("GitHub", "github")
        self.provider_combo.addItem("Gitee", "gitee")
        self.provider_combo.addItem("OneDrive", "onedrive")
        provider_index = self.provider_combo.findData(provider_type)
        self.provider_combo.setCurrentIndex(provider_index if provider_index >= 0 else 0)
        self.provider_combo.currentIndexChanged.connect(self._on_provider_changed)

        self.token_edit = QLineEdit(token)
        self.token_edit.setEchoMode(QLineEdit.Password)
        self.repo_edit = QLineEdit(repo)
        self.emulator_path_edit = QLineEdit(emulator_path)
        self.game_root_edit = QLineEdit(game_root)
        for edit in (
            self.token_edit,
            self.repo_edit,
            self.emulator_path_edit,
            self.game_root_edit,
        ):
            edit.editingFinished.connect(self.auto_save_settings)
        self.save_path_label = QLabel(save_path)
        self.save_path_label.setWordWrap(True)
        self.open_save_folder_button = QPushButton("打开存档文件夹")
        self.open_save_folder_button.clicked.connect(self.open_save_folder)
        self.detect_save_folder_button = QPushButton("检测存档目录")
        self.detect_save_folder_button.clicked.connect(self.detect_save_directory)
        self.view_config_button = QPushButton("打开配置文件所在位置")
        self.view_config_button.clicked.connect(self.open_config_file)
        self.target_window_label = QLabel("")
        self.target_window_label.setWordWrap(True)
        self.target_window_label.setObjectName("SecondaryLabel")
        self.capture_window_button = QPushButton("选择目标窗口")
        self.capture_window_button.clicked.connect(self.start_target_window_capture)

        self.game_selector = QComboBox()
        self.game_selector.setObjectName("GameSelector")
        self.game_selector.setToolTip("点击此处切换当前游戏")
        self.game_selector.setCursor(Qt.PointingHandCursor)
        self.game_selector.currentIndexChanged.connect(self._on_game_selection_changed)
        self.create_launcher_shortcut_button = QPushButton("创建此游戏云存档启动器至桌面")
        self.create_launcher_shortcut_button.clicked.connect(self.create_current_game_launcher_shortcut)
        self.manual_hotkey_edit = QLineEdit(DEFAULT_MANUAL_HOTKEY)
        self.manual_hotkey_edit.setPlaceholderText("例如 F10")
        self.manual_hotkey_edit.editingFinished.connect(self.auto_save_settings)
        self.quick_upload_check = QCheckBox("快速存档后自动上传")
        self.quick_upload_check.setChecked(bool(self._current_game().get("quick_upload", True)))
        self.quick_upload_check.clicked.connect(self.auto_save_settings)
        self.quick_remark_check = QCheckBox("快速存档时填写备注")
        self.quick_remark_check.setChecked(bool(self._current_game().get("quick_remark", False)))
        self.quick_remark_check.clicked.connect(self.auto_save_settings)

        self._add_labeled_entry(grid, 1, "云端方式", self.provider_combo)
        self.token_label = self._add_labeled_entry(grid, 2, "访问令牌", self.token_edit)
        self.repo_label = self._add_labeled_entry(grid, 3, "仓库名", self.repo_edit, hint="格式：用户名/仓库名")
        self.token_holder = grid.itemAtPosition(2, 2).widget()
        self.repo_holder = grid.itemAtPosition(3, 2).widget()
        self.onedrive_status_label = QLabel("")
        self.onedrive_status_label.setWordWrap(True)
        self.onedrive_status_label.setObjectName("SecondaryLabel")
        onedrive_row = QHBoxLayout()
        self.onedrive_refresh_button = QPushButton("重新检测")
        onedrive_row.addWidget(self.onedrive_refresh_button)
        onedrive_row.addStretch(1)
        onedrive_holder = self.onedrive_holder = QWidget()
        onedrive_holder.setLayout(onedrive_row)
        grid.addWidget(self.onedrive_status_label, 4, 0, 1, 3)
        grid.addWidget(onedrive_holder, 5, 0, 1, 3)
        self.onedrive_refresh_button.clicked.connect(self._refresh_onedrive_status)
        transfer_row = QHBoxLayout()
        self.import_config_button = QPushButton("导入配置")
        self.export_config_button = QPushButton("导出配置")
        self.import_config_button.clicked.connect(self.import_portable_config)
        self.export_config_button.clicked.connect(self.export_portable_config)
        transfer_row.addWidget(self.import_config_button)
        transfer_row.addWidget(self.export_config_button)
        transfer_row.addStretch()
        grid.addLayout(transfer_row, 6, 0, 1, 3)

        self.game_sections = []
        save_card = self._card()
        settings_content = QWidget()
        settings_layout = QVBoxLayout(settings_content)
        settings_layout.setContentsMargins(0, 0, 0, 0)
        settings_layout.addWidget(save_card)
        save_grid = QGridLayout(save_card)
        save_grid.setColumnStretch(1, 1)
        self.cloud_directory_edit = QLineEdit()
        self.cloud_directory_edit.setText(self._cloud_directory())
        self.cloud_directory_edit.editingFinished.connect(self._save_cloud_directory)
        self._add_labeled_entry(save_grid, 1, "云端存档目录", self.cloud_directory_edit)
        self._add_labeled_entry(
            save_grid, 0, "存档所在目录", self.game_root_edit,
            browse_callback=self.pick_directory,
            extra_buttons=[self.open_save_folder_button, self.detect_save_folder_button],
        )

        game_card = self._card()
        game_grid = QGridLayout(game_card)
        game_grid.setSpacing(spacing)
        game_grid.setColumnStretch(1, 1)
        game_grid.setColumnStretch(2, 1)
        self._add_labeled_entry(game_grid, 3, "模拟器/游戏路径", self.emulator_path_edit, browse_callback=self.pick_emulator)
        self._add_labeled_entry(
            game_grid,
            4,
            "目标窗口",
            self.target_window_label,
            hint="点击后从当前正在运行的窗口列表中选择要监控关闭的目标窗口",
            extra_button=self.capture_window_button,
        )
        launcher_row = QHBoxLayout()
        launcher_row.addWidget(self.create_launcher_shortcut_button)
        launcher_holder = QWidget()
        launcher_holder.setLayout(launcher_row)
        game_grid.addWidget(launcher_holder, 5, 0, 1, 3)
        self._add_labeled_entry(
            game_grid,
            6,
            "手动存档快捷键",
            self.manual_hotkey_edit,
            hint="启动器运行并监控目标窗口时生效",
        )

        game_grid.addWidget(self.quick_upload_check, 7, 0, 1, 3)
        game_grid.addWidget(self.quick_remark_check, 8, 0, 1, 3)
        settings_layout.addWidget(game_card)
        manual_card = self._card()
        manual_outer = QVBoxLayout(manual_card)
        manual_outer.setContentsMargins(margin, margin, margin, margin)
        manual_outer.setSpacing(6)
        manual_tip = QLabel()
        self.manual_save_tip = manual_tip
        self._refresh_manual_save_tip()
        manual_tip.setObjectName("SecondaryLabel")
        manual_tip.setWordWrap(True)
        manual_outer.addWidget(manual_tip)
        self.manual_snapshot_list = QListWidget()
        self.manual_snapshot_list.setStyleSheet(
            "QListWidget::item:selected { background: #c1dcf4; color: #173650; }"
        )
        self.manual_snapshot_list.setIconSize(QSize(72, 48))
        self.manual_snapshot_list.setWordWrap(True)
        self.manual_snapshot_list.viewport().installEventFilter(self)
        self.manual_snapshot_list.setMinimumHeight(84)
        self.manual_snapshot_list.setMaximumHeight(180)
        save_list_row = QHBoxLayout()
        save_list_row.addWidget(self.manual_snapshot_list, 1)
        local_actions = QVBoxLayout()
        self.upload_button = QPushButton("上传本地存档")
        self.upload_button.clicked.connect(self.start_upload)
        local_actions.addWidget(self.upload_button)
        local_actions.addStretch(1)
        save_list_row.addLayout(local_actions)
        manual_outer.addLayout(save_list_row)
        manual_buttons = QHBoxLayout()
        self.create_manual_snapshot_button = QPushButton("创建手动存档")
        self.restore_manual_snapshot_button = QPushButton("应用此存档")
        self.delete_manual_snapshot_button = QPushButton("删除")
        self.refresh_manual_snapshot_button = QPushButton("刷新存档")
        for button in (
            self.create_manual_snapshot_button,
            self.restore_manual_snapshot_button,
            self.delete_manual_snapshot_button,
        ):
            manual_buttons.addWidget(button)
        manual_buttons.addStretch(1)
        manual_outer.addLayout(manual_buttons)
        self.create_manual_snapshot_button.clicked.connect(self.create_manual_snapshot_from_ui)
        self.restore_manual_snapshot_button.clicked.connect(self.restore_selected_manual_snapshot)
        self.delete_manual_snapshot_button.clicked.connect(self.delete_selected_manual_snapshot)
        self.refresh_manual_snapshot_button.clicked.connect(self.refresh_all_info)
        self.manual_snapshot_list.itemSelectionChanged.connect(self._refresh_action_states)
        management_title = QLabel("存档管理")
        management_title.setObjectName("SectionTitle")
        management_heading = QHBoxLayout()
        management_heading.addWidget(management_title)
        self.save_list_status = QLabel()
        self.save_list_status.setObjectName("SecondaryLabel")
        self.save_list_status.setWordWrap(True)
        management_heading.addWidget(self.save_list_status, 1)
        self.all_cloud_check = QCheckBox("查看全部云端平台")
        self.all_cloud_check.setChecked(bool(self._current_game().get("all_cloud_platforms", False)))
        self.all_cloud_check.clicked.connect(self.refresh_all_info)
        management_heading.addWidget(self.all_cloud_check)
        management_heading.addWidget(self.refresh_manual_snapshot_button)
        self._reset_save_list()
        self.overview_layout.addLayout(management_heading)
        self.overview_layout.addWidget(manual_card)
        self.manual_window_timer = QTimer(self)
        self.manual_window_timer.timeout.connect(self._refresh_manual_creation_state)
        self.manual_window_timer.start(750)
        self._add_game_section("存档设置", settings_content)

    def _add_game_section(self, title: str, content: QWidget) -> None:
        toggle = QToolButton()
        toggle.setText(title)
        toggle.setCheckable(True)
        toggle.setArrowType(Qt.RightArrow)
        toggle.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        toggle.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        toggle.setMinimumHeight(30)
        toggle.setStyleSheet(
            "QToolButton { text-align: left; padding: 4px 10px; background: #f4f8fc;"
            "border: 1px solid #c5d6e6; border-radius: 7px; }"
            "QToolButton:hover, QToolButton:checked { background: #dceaf6; }"
        )
        toggle.toggled.connect(content.setVisible)
        toggle.toggled.connect(lambda checked: toggle.setArrowType(Qt.DownArrow if checked else Qt.RightArrow))
        self.overview_layout.addWidget(toggle)
        self.overview_layout.addWidget(content)
        content.hide()
        self.game_sections.append(toggle)

    def _show_game_library(self) -> None:
        self.game_pages.setCurrentIndex(0)

    def _show_game_detail(self) -> None:
        if self.game_pages.currentIndex() != 1:
            for section in self.game_sections:
                section.setChecked(False)
        self.detail_title.setText(self._current_game()["name"])
        self.game_pages.setCurrentIndex(1)
        self.overview_layout.activate()
        screen = self.screen()
        if screen is not None and not self.isMaximized():
            needed = self.overview_layout.sizeHint().height() - self.game_detail.viewport().height()
            available = screen.availableGeometry()
            frame_height = self.frameGeometry().height() - self.height()
            height_limit = max(self.height(), available.bottom() - self.frameGeometry().top() - frame_height + 1)
            if needed > 0:
                self.resize(self.width(), min(self.height() + needed + 4, height_limit))
        self.game_detail.verticalScrollBar().setValue(0)
        self._refresh_manual_creation_state()
        if not self.is_busy:
            self.refresh_manual_snapshots()

    def _add_labeled_entry(
        self,
        layout: QGridLayout,
        row: int,
        label: str,
        widget: QWidget,
        hint: str | None = None,
        browse_callback=None,
        extra_button: QPushButton | None = None,
        extra_buttons: list[QPushButton] | None = None,
    ) -> QLabel:
        label_widget = QLabel(label)
        layout.addWidget(label_widget, row, 0)
        layout.addWidget(widget, row, 1)

        stack_buttons = self.compact_dpi_layout
        right = QVBoxLayout() if stack_buttons else QHBoxLayout()
        right.setSpacing(6)
        if hint:
            hint_label = QLabel(hint)
            hint_label.setObjectName("SecondaryLabel")
            hint_label.setWordWrap(True)
            hint_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            right.addWidget(hint_label, 1)
        button_row = QHBoxLayout() if stack_buttons else right
        button_row.setSpacing(6)
        if browse_callback:
            button = QPushButton("浏览")
            button.clicked.connect(browse_callback)
            button_row.addWidget(button)
        if extra_button:
            button_row.addWidget(extra_button)
        for button in extra_buttons or []:
            button_row.addWidget(button)
        button_row.addStretch(1)
        if stack_buttons:
            right.addLayout(button_row)

        holder = QWidget()
        holder.setLayout(right)
        layout.addWidget(holder, row, 2)
        return label_widget

    def _build_launcher_tab(self) -> None:
        layout = QVBoxLayout(self.launcher_tab)
        page_margin = 4 if self.ultra_compact_dpi_layout else 8
        page_spacing = 8 if self.ultra_compact_dpi_layout else 14
        layout.setContentsMargins(page_margin, page_margin, page_margin, page_margin)
        layout.setSpacing(page_spacing)
        layout.setAlignment(Qt.AlignTop)

        card = self._card()
        layout.addWidget(card, 0, Qt.AlignTop)
        grid = QGridLayout(card)
        spacing = 6 if self.ultra_compact_dpi_layout else (8 if self.compact_dpi_layout else 12)
        margin = 8 if self.ultra_compact_dpi_layout else (12 if self.compact_dpi_layout else 18)
        grid.setContentsMargins(margin, margin, margin, margin)
        grid.setHorizontalSpacing(spacing)
        grid.setVerticalSpacing(spacing)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)
        grid.setColumnMinimumWidth(0, self.fontMetrics().horizontalAdvance("模拟器/游戏路径") + 18)

        intro = QLabel("快捷存档游戏启动器")
        intro.setWordWrap(True)
        intro.setObjectName("SecondaryLabel")
        grid.addWidget(intro, 0, 0, 1, 3)
        self._add_labeled_entry(grid, 1, "模拟器/游戏路径", self.emulator_path_edit, browse_callback=self.pick_emulator)
        self._add_labeled_entry(
            grid,
            2,
            "目标窗口",
            self.target_window_label,
            hint="点击后从当前正在运行的窗口列表中选择要监控关闭的目标窗口",
            extra_button=self.capture_window_button,
        )

        self.create_launcher_shortcut_button = QPushButton("创建此游戏云存档启动器至桌面")
        self.create_launcher_shortcut_button.clicked.connect(self.create_current_game_launcher_shortcut)
        layout.addWidget(self.create_launcher_shortcut_button, 0, Qt.AlignTop)
        layout.addSpacing(4 if self.ultra_compact_dpi_layout else 8)

        # Keep the existing logging calls functional without exposing a logs page.
        self.log_text = QPlainTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.hide()

    def _apply_styles(self) -> None:
        font = QFont("Microsoft YaHei UI", 7 if self.ultra_compact_dpi_layout else (8 if self.compact_dpi_layout else 10))
        QApplication.instance().setFont(font)
        combo_arrow_path = (self.resource_dir / "assets" / "combo_down_arrow.png").as_posix()
        base_style = (
            """
            QMainWindow, QWidget {
                background: #edf3fa;
                color: #17283b;
            }
            QWidget#Card, QGroupBox {
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ffffff, stop:1 #f7faff);
                border: 1px solid #c9d8e8;
                border-radius: 16px;
            }
            QGroupBox {
                margin-top: 14px;
                padding-top: 10px;
                font-weight: 700;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 16px;
                padding: 0 8px;
                color: #173e63;
                background: #edf3fa;
                border-radius: 6px;
            }
            QLabel#TitleLabel {
                font-size: 24px;
                font-weight: 700;
                color: #102f4d;
            }
            QLabel#SecondaryLabel {
                color: #617991;
            }
            QLabel#SuggestionLabel {
                color: #087f69;
                font-size: 15px;
                font-weight: 700;
            }
            QPushButton {
                min-height: 42px;
                border-radius: 12px;
                border: 1px solid #b6cbe0;
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #ffffff, stop:1 #edf4fb);
                color: #183f63;
                padding: 0 16px;
                font-weight: 700;
            }
            QPushButton:hover {
                color: #075f9c;
                border-color: #65aee2;
                background: qlineargradient(x1:0, y1:0, x2:0, y2:1, stop:0 #f9fdff, stop:1 #dcefff);
            }
            QPushButton:pressed {
                background: #d5e9f8;
                border-color: #398fc9;
            }
            QPushButton:disabled {
                color: #9aaaba;
                background: #e8eef4;
                border-color: #d3dde7;
            }
            QPushButton[text="上传本地存档"] {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #087f69, stop:1 #16a085);
                color: #ffffff;
                border-color: #087f69;
            }
            QPushButton[text="上传本地存档"]:hover {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #066d5b, stop:1 #11967d);
                border-color: #055f50;
            }
            QPushButton[text="下载云端存档"] {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #1769aa, stop:1 #268ee2);
                color: #ffffff;
                border-color: #1769aa;
            }
            QPushButton[text="下载云端存档"]:hover {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #125b94, stop:1 #197dca);
                border-color: #104f81;
            }
            QPushButton[text="回滚存档"] {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #c97812, stop:1 #e6a52d);
                color: #ffffff;
                border-color: #bd6e0b;
            }
            QPushButton[text="回滚存档"]:hover {
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #af6508, stop:1 #d28f18);
                border-color: #9d5905;
            }
            QLineEdit, QPlainTextEdit, QComboBox {
                background: #fbfdff;
                border: 1px solid #c4d4e5;
                border-radius: 12px;
                padding: 10px 12px;
                selection-background-color: #56a9dd;
                selection-color: #ffffff;
            }
            QLineEdit:hover, QPlainTextEdit:hover, QComboBox:hover {
                border-color: #83b8dc;
                background: #ffffff;
            }
            QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus {
                border: 2px solid #268cc7;
                background: #ffffff;
            }
            QComboBox::drop-down {
                width: 38px;
                subcontrol-origin: padding;
                subcontrol-position: top right;
                border-left: 1px solid #c4d4e5;
                border-top-right-radius: 12px;
                border-bottom-right-radius: 12px;
                background: #eef4fa;
            }
            QComboBox::down-arrow {
                image: url(COMBO_ARROW_PATH);
                width: 14px;
                height: 14px;
            }
            QComboBox:hover::drop-down {
                background: #e2edf6;
            }
            QComboBox#GameSelector {
                border: 1px solid #9aa8b5;
                border-radius: 2px;
                background: #ffffff;
                padding: 4px 8px;
            }
            QComboBox#GameSelector::drop-down {
                width: 32px;
                background: #eef2f6;
                border-left: 1px solid #9aa8b5;
            }
            QComboBox#GameSelector::down-arrow {
                image: url(COMBO_ARROW_PATH);
                width: 14px;
                height: 14px;
            }
            QComboBox#GameSelector:hover {
                border-color: #268cc7;
                background: #ffffff;
            }
            QComboBox#GameSelector:hover::drop-down {
                background: #e2edf6;
            }
            QComboBox#GameSelector QAbstractItemView {
                background: #ffffff;
                border: 1px solid #7f8c98;
                selection-background-color: #0878d1;
                selection-color: #ffffff;
            }
            QComboBox QAbstractItemView {
                background: #ffffff;
                color: #173e63;
                border: 1px solid #9fc2dd;
                selection-background-color: #d9effc;
                selection-color: #0b4f7d;
            }
            QTabWidget::pane {
                border: none;
                border-top: 1px solid #c9d8e8;
                border-radius: 0;
                background: #f9fbfe;
                top: -1px;
            }
            QTabBar::tab {
                background: #dfeaf5;
                color: #526d86;
                border: 1px solid #cad8e7;
                border-top-left-radius: 10px;
                border-top-right-radius: 10px;
                padding: 10px 18px;
                margin-right: 6px;
            }
            QTabBar::tab:hover {
                background: #eaf5fd;
                color: #17699f;
            }
            QTabBar::tab:selected {
                background: #f9fbfe;
                color: #0b5f94;
                border-bottom-color: #f9fbfe;
                font-weight: 700;
            }
            QProgressBar {
                background: #dce7f1;
                border: 1px solid #c4d4e2;
                border-radius: 8px;
                min-height: 16px;
                text-align: center;
                color: transparent;
            }
            QProgressBar::chunk {
                border-radius: 8px;
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #08a88a, stop:0.5 #279ed4, stop:1 #3568d4);
            }
            QScrollBar:vertical {
                background: #edf3f8;
                width: 11px;
                margin: 2px;
                border-radius: 5px;
            }
            QScrollBar::handle:vertical {
                background: #a8bfd3;
                min-height: 28px;
                border-radius: 5px;
            }
            QScrollBar::handle:vertical:hover {
                background: #6fa6c9;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0;
            }
            QSplitter::handle {
                background: transparent;
                height: 10px;
            }
            """
        ).replace("COMBO_ARROW_PATH", combo_arrow_path)
        compact_style = """
            QLabel#TitleLabel {
                font-size: TITLE_SIZEpx;
            }
            QLabel#SuggestionLabel {
                font-size: SUGGESTION_SIZEpx;
            }
            QPushButton {
                min-height: BUTTON_HEIGHTpx;
                border-radius: 8px;
                padding: 0 BUTTON_PADDINGpx;
            }
            QLineEdit, QPlainTextEdit, QComboBox {
                border-radius: 8px;
                padding: FIELD_PADDING_Ypx FIELD_PADDING_Xpx;
            }
            QTabBar::tab {
                padding: TAB_PADDING_Ypx TAB_PADDING_Xpx;
                margin-right: 3px;
            }
        """
        compact_style = (
            compact_style
            .replace("TITLE_SIZE", "16" if self.ultra_compact_dpi_layout else "18")
            .replace("SUGGESTION_SIZE", "10" if self.ultra_compact_dpi_layout else "11")
            .replace("BUTTON_HEIGHT", "24" if self.ultra_compact_dpi_layout else "28")
            .replace("BUTTON_PADDING", "6" if self.ultra_compact_dpi_layout else "8")
            .replace("FIELD_PADDING_Y", "3" if self.ultra_compact_dpi_layout else "4")
            .replace("FIELD_PADDING_X", "6" if self.ultra_compact_dpi_layout else "7")
            .replace("TAB_PADDING_Y", "4" if self.ultra_compact_dpi_layout else "5")
            .replace("TAB_PADDING_X", "8" if self.ultra_compact_dpi_layout else "10")
        )
        self.setStyleSheet(base_style + (compact_style if self.compact_dpi_layout else ""))

    def _card(self) -> QFrame:
        frame = QFrame()
        frame.setObjectName("Card")
        frame.setFrameShape(QFrame.NoFrame)
        frame.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        return frame

    def _resolve_app_dir(self) -> Path:
        if getattr(sys, "frozen", False):
            return Path(sys.executable).resolve().parent
        if sys.argv and sys.argv[0]:
            return Path(sys.argv[0]).resolve().parent
        return Path.cwd()

    def _resolve_data_dir(self) -> Path:
        candidates: list[Path] = []
        if os.name == "nt":
            local_app_data = os.getenv("LOCALAPPDATA")
            if local_app_data:
                candidates.append(Path(local_app_data) / APP_DATA_DIR_NAME)
            candidates.append(Path.home() / "AppData" / "Local" / APP_DATA_DIR_NAME)
        else:
            candidates.append(Path.home() / ".config" / APP_DATA_DIR_NAME)
        candidates.append(self.app_dir)

        for candidate in candidates:
            try:
                candidate.mkdir(parents=True, exist_ok=True)
                return candidate
            except OSError:
                continue
        return self.app_dir

    def _section_group(self, title: str) -> QGroupBox:
        box = QGroupBox(title)
        box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        return box

    def closeEvent(self, event) -> None:
        self._hide_progress_dialog()
        self._save_config()
        super().closeEvent(event)

    def _token(self) -> str:
        return self.token_edit.text().strip()

    def _provider_type(self) -> str:
        return str(self.provider_combo.currentData() or "github").strip().lower()

    def _provider_name(self) -> str:
        return provider_display_name(self._provider_type())

    def _repo(self) -> str:
        return self.repo_edit.text().strip()

    def _branch(self) -> str:
        return "main"

    def _emulator_path(self) -> str:
        return self.emulator_path_edit.text().strip()

    def _game_root(self) -> str:
        return self.game_root_edit.text().strip()

    def _save_path(self) -> str:
        return self.save_path_label.text().strip()

    def _remote_zip_path(self) -> str:
        return self._ensure_game_remote_zip_path(self._current_game())

    def _refresh_provider_ui(self) -> None:
        provider_name = self._provider_name()
        is_onedrive = self._provider_type() == "onedrive"
        self.token_edit.setPlaceholderText(f"填写 {provider_name} Token")
        self.repo_edit.setPlaceholderText("用户名/仓库名")
        self.provider_combo.setToolTip(f"当前云端方式：{provider_name}")
        self.token_label.setVisible(not is_onedrive)
        self.token_edit.setVisible(not is_onedrive)
        self.repo_label.setVisible(not is_onedrive)
        self.repo_edit.setVisible(not is_onedrive)
        self.token_holder.setVisible(not is_onedrive)
        self.repo_holder.setVisible(not is_onedrive)
        for widget in (
            self.onedrive_status_label,
            self.onedrive_holder,
        ):
            widget.setVisible(is_onedrive)
        if is_onedrive:
            self._refresh_onedrive_status()

    def _on_provider_changed(self, _index: int) -> None:
        if self._provider_change_guard:
            return
        new_provider_type = str(self.provider_combo.currentData() or "github").strip().lower()
        old_provider_type = self._confirmed_provider_type
        if new_provider_type == old_provider_type:
            self._refresh_provider_ui()
            return

        new_provider_name = provider_display_name(new_provider_type)
        message = (
            "切换后，所有游戏默认使用新平台同步。勾选「查看全部云端平台」的游戏仍会列出其他已配置平台的存档。\n\n"
            "这不会删除你原来平台上的存档，也不会自动帮你把原平台的存档迁移到新平台。\n\n"
            "如果新平台的仓库里还没有对应游戏的存档，下载时会显示未上传，上传后会从新平台开始保存。\n\n"
            f"确定要切换到 {new_provider_name} 吗？"
        )
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle("确认切换云端方式")
        box.setText(message)
        confirm_button = box.addButton("确认切换", QMessageBox.AcceptRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.exec_()
        if box.clickedButton() is not confirm_button:
            old_index = self.provider_combo.findData(old_provider_type)
            self._provider_change_guard = True
            try:
                self.provider_combo.setCurrentIndex(old_index if old_index >= 0 else 0)
            finally:
                self._provider_change_guard = False
            return

        profiles = self.config_data["cloud_profiles"]
        self._remember_cloud_profile(old_provider_type)
        profile = profiles.get(new_provider_type, {})
        self.token_edit.setText(profile.get("token", ""))
        self.repo_edit.setText(profile.get("repo", ""))
        self._confirmed_provider_type = new_provider_type
        self._reset_save_list()
        self._refresh_provider_ui()
        self.auto_save_settings()

    def _refresh_onedrive_status(self) -> None:
        try:
            directory = onedrive_client.sync_directory()
        except RuntimeError as exc:
            self.onedrive_status_label.setText(str(exc))
        else:
            self.onedrive_status_label.setText(
                f"OneDrive 同步目录：{directory}\n"
                "请在 Windows 的 OneDrive 客户端查看容量和同步状态。换设备前请确认同步完成。"
            )

    def _ensure_game_remote_zip_path(self, game: dict) -> str:
        remote_zip_path = str(game.get("remote_zip_path", "")).strip()
        if not remote_zip_path:
            remote_zip_path = remote_zip_path_from_game_name(str(game.get("name", "")))
            game["remote_zip_path"] = remote_zip_path
        return remote_zip_path

    def _normalize_config(self, saved: dict) -> dict:
        provider_type = provider_type_from_config(saved)
        token = str(saved.get("token", ""))
        repo = normalized_repo_name(saved)
        branch = "main"
        profiles = dict(saved.get("cloud_profiles") or {})
        if provider_type == "onedrive" and token and repo:
            profiles.setdefault("legacy_unassigned", {"token": token, "repo": repo})
            token, repo = "", ""
        profiles.setdefault(provider_type, {"token": token, "repo": repo} if provider_type != "onedrive" else {})

        games_raw = saved.get("games")
        games: list[dict] = []
        if isinstance(games_raw, list) and games_raw:
            for index, item in enumerate(games_raw, start=1):
                if not isinstance(item, dict):
                    continue
                game_id = str(item.get("id") or f"game_{index}")
                game_name = str(item.get("name") or f"游戏{index}")
                game_root = str(item.get("game_root_path", ""))
                save_path = str(item.get("save_path", ""))
                remote_zip_path = remote_zip_path_from_input(str(item.get("remote_zip_path", "")))
                if not remote_zip_path:
                    remote_zip_path = remote_zip_path_from_game_name(game_name)
                pending_restore = self._normalize_pending_restore_state(item.get("pending_restore"))
                last_uploaded_at = str(item.get("last_uploaded_at", ""))
                last_downloaded_zip_sha256 = str(item.get("last_downloaded_zip_sha256", "")).strip()
                games.append(
                    {
                        "id": game_id,
                        "name": game_name,
                        "game_root_path": game_root,
                        "save_path": save_path,
                        "remote_zip_path": remote_zip_path,
                        "emulator_path": str(item.get("emulator_path", "")),
                        "target_window": self._normalize_target_window(item.get("target_window")),
                        "manual_hotkey": str(item.get("manual_hotkey", DEFAULT_MANUAL_HOTKEY)) or DEFAULT_MANUAL_HOTKEY,
                        "quick_upload": bool(item.get("quick_upload", True)),
                        "all_cloud_platforms": bool(item.get("all_cloud_platforms", False)),
                        "quick_remark": bool(item.get("quick_remark", False)),
                        "pending_restore": pending_restore,
                        "last_uploaded_at": last_uploaded_at,
                        "last_downloaded_zip_sha256": last_downloaded_zip_sha256,
                    }
                )

        if not games:
            legacy_game_root = str(saved.get("game_root_path", ""))
            legacy_save_path = str(saved.get("save_path", ""))
            legacy_remote = remote_zip_path_from_input(str(saved.get("remote_zip_path", "")))
            if not legacy_remote:
                legacy_remote = remote_zip_path_from_game_name("你的游戏")
            legacy_pending = self._normalize_pending_restore_state(saved.get("pending_restore"))
            games = [
                {
                    "id": DEFAULT_GAME_ID,
                    "name": "你的游戏",
                    "game_root_path": legacy_game_root,
                    "save_path": legacy_save_path,
                    "remote_zip_path": legacy_remote,
                    "emulator_path": "",
                    "target_window": None,
                    "manual_hotkey": DEFAULT_MANUAL_HOTKEY,
                    "pending_restore": legacy_pending,
                    "last_uploaded_at": "",
                    "last_downloaded_zip_sha256": "",
                }
            ]

        current_game_id = str(saved.get("current_game_id") or games[0]["id"])
        if current_game_id not in {game["id"] for game in games}:
            current_game_id = games[0]["id"]

        return {
            "provider_type": provider_type,
            "cloud_profiles": profiles,
            "token": token,
            "repo": repo,
            "branch": branch,
            "device_name": default_device_name(),
            "games": games,
            "current_game_id": current_game_id,
        }

    def _current_game(self) -> dict:
        for game in self.games:
            if game["id"] == self.current_game_id:
                return game
        self.current_game_id = self.games[0]["id"]
        return self.games[0]

    def _populate_game_selector(self, games: list[dict], current_game_id: str) -> None:
        self.game_selector.blockSignals(True)
        self.game_selector.clear()
        current_index = 0
        for index, game in enumerate(games):
            self.game_selector.addItem(game["name"], game["id"])
            if game["id"] == current_game_id:
                current_index = index
        self.game_selector.setCurrentIndex(current_index)
        self.game_selector.blockSignals(False)
        self._refresh_game_library()

    def _on_game_library_clicked(self, item: QListWidgetItem) -> None:
        if self.is_busy or self.game_pages.currentIndex() != 0:
            return
        game_id = str(item.data(Qt.UserRole) or "")
        if not game_id:
            self.add_game()
            return
        index = self.game_selector.findData(game_id)
        if index >= 0:
            self.game_selector.setCurrentIndex(index)
            self._show_game_detail()

    def _refresh_game_library(self) -> None:
        if not hasattr(self, "game_library"):
            return
        self.game_library.clear()
        add_item = QListWidgetItem("＋ 新增游戏")
        add_item.setSizeHint(QSize(134, 102))
        add_item.setTextAlignment(Qt.AlignCenter)
        self.game_library.addItem(add_item)
        default_icon = QIcon(str(self.resource_dir / "assets" / "game_cloud_save.ico"))
        icon_provider = QFileIconProvider()
        for game in self.games:
            game_path = Path(str(game.get("emulator_path", "")).strip())
            icon = icon_provider.icon(QFileInfo(str(game_path))) if game_path.is_file() else default_icon
            item = QListWidgetItem(icon, str(game.get("name", "未命名游戏")))
            item.setSizeHint(QSize(134, 102))
            item.setData(Qt.UserRole, str(game.get("id", "")))
            item.setTextAlignment(Qt.AlignHCenter)
            self.game_library.addItem(item)

    def _update_current_game_from_ui(self) -> None:
        game = self._current_game()
        previous_save_path = str(game.get("save_path", ""))
        previous_remote_zip_path = str(game.get("remote_zip_path", ""))
        game["emulator_path"] = self._emulator_path()
        game["game_root_path"] = self._game_root()
        game["save_path"] = self._save_path()
        game["manual_hotkey"] = self.manual_hotkey_edit.text().strip() or DEFAULT_MANUAL_HOTKEY
        game["quick_upload"] = self.quick_upload_check.isChecked()
        game["all_cloud_platforms"] = self.all_cloud_check.isChecked()
        game["quick_remark"] = self.quick_remark_check.isChecked()
        self._ensure_game_remote_zip_path(game)
        game["pending_restore"] = self.pending_restore_state
        if previous_save_path != game["save_path"] or previous_remote_zip_path != game["remote_zip_path"]:
            game["last_downloaded_zip_sha256"] = ""

    def _load_current_game_into_ui(self) -> None:
        game = self._current_game()
        self.cloud_directory_edit.setText(self._cloud_directory())
        self.detail_title.setText(game["name"])
        self.manual_snapshots = []
        self._reset_save_list()
        self.emulator_path_edit.setText(str(game.get("emulator_path", "")))
        self.game_root_edit.setText(str(game.get("game_root_path", "")))
        self.save_path_label.setText(str(game.get("save_path", "")))
        self.manual_hotkey_edit.setText(str(game.get("manual_hotkey", DEFAULT_MANUAL_HOTKEY)) or DEFAULT_MANUAL_HOTKEY)
        self._refresh_manual_save_tip()
        self.quick_upload_check.setChecked(bool(game.get("quick_upload", True)))
        self.all_cloud_check.setChecked(bool(game.get("all_cloud_platforms", False)))
        self.quick_remark_check.setChecked(bool(game.get("quick_remark", False)))
        self._refresh_open_save_folder_button_state()
        self._ensure_game_remote_zip_path(game)
        self._refresh_target_window_label()
        self.pending_restore_state = self._normalize_pending_restore_state(game.get("pending_restore"))
        self._update_pending_restore_ui()

    def _refresh_current_game_overview(self) -> None:
        self.local_info_cache = None
        self.remote_info_cache = None
        self._refresh_suggestion()
        self.refresh_local_info()
        if self._validate_remote_inputs(show_message=False):
            self.refresh_remote_info()

    def _remember_cloud_profile(self, provider: str) -> None:
        if provider == "onedrive":
            try:
                onedrive_client.sync_directory()
            except RuntimeError:
                return
            self.config_data["cloud_profiles"][provider] = {}
        else:
            self.config_data["cloud_profiles"][provider] = {"token": self._token(), "repo": self._repo()}

    def _sync_global_config_from_ui(self) -> None:
        self._remember_cloud_profile(self._provider_type())
        self.config_data["provider_type"] = self._provider_type()
        self.config_data["token"] = self._token()
        self.config_data["repo"] = self._repo()
        self.config_data["branch"] = "main"
        self.config_data.pop("emulator_path", None)
        self.config_data["device_name"] = default_device_name()
        self.config_data["current_game_id"] = self.current_game_id

    def _on_game_selection_changed(self, index: int) -> None:
        if index < 0:
            return
        self._update_current_game_from_ui()
        game_id = self.game_selector.itemData(index)
        if not game_id:
            return
        self.current_game_id = str(game_id)
        self._load_current_game_into_ui()
        self._save_config()
        self._refresh_current_game_overview()

    def add_game(self) -> None:
        name, ok = QInputDialog.getText(self, "新增游戏配置", "输入游戏名称：")
        name = (name or "").strip()
        if not ok or not name:
            return
        self._update_current_game_from_ui()
        new_id = f"game_{int(time.time())}"
        self.games.append(
            {
                "id": new_id,
                "name": name,
                "game_root_path": "",
                "save_path": "",
                "remote_zip_path": remote_zip_path_from_game_name(name),
                "emulator_path": "",
                "target_window": None,
                "manual_hotkey": DEFAULT_MANUAL_HOTKEY,
                "pending_restore": None,
                "last_uploaded_at": "",
                "last_downloaded_zip_sha256": "",
            }
        )
        self.current_game_id = new_id
        self._populate_game_selector(self.games, self.current_game_id)
        self._load_current_game_into_ui()
        self._save_config()
        self._refresh_current_game_overview()

        self._show_game_detail()

    def rename_current_game(self) -> None:
        if self.is_busy:
            return
        game = self._current_game()
        name, ok = QInputDialog.getText(self, "重命名游戏", "输入新的游戏名称：", text=game["name"])
        name = (name or "").strip()
        if not ok or not name:
            return
        game["name"] = name
        self.detail_title.setText(name)
        self._populate_game_selector(self.games, self.current_game_id)
        self._save_config()

    def delete_current_game(self) -> None:
        if self.is_busy:
            return
        if len(self.games) <= 1:
            self._show_warning("无法删除", "至少需要保留一个游戏配置。")
            return
        game = self._current_game()
        result = QMessageBox.question(self, "删除游戏配置", f"确定删除“{game['name']}”的配置吗？")
        if result != QMessageBox.Yes:
            return
        self.games = [item for item in self.games if item["id"] != self.current_game_id]
        self._show_game_library()
        self.current_game_id = self.games[0]["id"]
        self.config_data["games"] = self.games
        self._populate_game_selector(self.games, self.current_game_id)
        self._load_current_game_into_ui()
        self._save_config()
        self._refresh_current_game_overview()

    def save_settings_and_notify(self) -> None:
        if not self._save_config():
            self._show_error("保存失败", f"无法保存配置到：\n{self.config_path}")
            return
        self.append_log("设置已保存。")
        self._show_info("已保存", f"设置已保存到：\n{self.config_path}")

    def _cloud_directory(self) -> str:
        return self._ensure_game_remote_zip_path(self._current_game()).rpartition("/")[0]

    def _save_cloud_directory(self) -> None:
        if self.is_busy:
            self.cloud_directory_edit.setText(self._cloud_directory())
            return
        game = self._current_game()
        previous = self._ensure_game_remote_zip_path(game)
        value = self.cloud_directory_edit.text().strip()
        if value == self._cloud_directory():
            return
        try:
            directory = valid_cloud_path(value)
        except ValueError as exc:
            self.cloud_directory_edit.setText(self._cloud_directory())
            self._show_warning("云端目录无效", str(exc))
            return
        new_path = f"{directory}/{previous.rsplit('/', 1)[-1]}"
        if any(other is not game and other["remote_zip_path"].casefold() == new_path.casefold() for other in self.games):
            self.cloud_directory_edit.setText(self._cloud_directory())
            self._show_warning("云端目录已使用", "已有游戏使用这个云端存档路径。")
            return
        game["remote_zip_path"] = new_path
        game["last_downloaded_zip_sha256"] = ""
        self.cloud_directory_edit.setText(directory)
        self._reset_save_list()
        self.remote_info_cache = None
        self.auto_save_settings()

    def export_portable_config(self) -> None:
        if self.is_busy:
            return
        path, _ = QFileDialog.getSaveFileName(self, "导出配置", "GamesCloudSave-portable.json", "JSON (*.json)")
        if not path:
            return
        if Path(path).resolve() == self.config_path.resolve():
            self._show_warning("不能覆盖运行配置", "请选择另一个导出位置。")
            return
        self._update_current_game_from_ui()
        self._sync_global_config_from_ui()
        try:
            Path(path).write_text(json.dumps(portable_payload(self.config_data), ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError as exc:
            self._show_error("导出失败", str(exc))
            return
        self._show_info("导出完成", "配置已导出。")

    def import_portable_config(self) -> None:
        if self.is_busy:
            return
        path, _ = QFileDialog.getOpenFileName(self, "导入配置", "", "JSON (*.json)")
        if not path:
            return
        self._update_current_game_from_ui()
        self._sync_global_config_from_ui()
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            added, profiles, provider = prepare_import(payload, self.config_data)
        except (OSError, ValueError) as exc:
            self._show_error("导入失败", str(exc))
            return
        if QMessageBox.question(
            self, "确认导入",
            f"将新增 {len(added)} 个游戏，保留已有游戏和平台凭据。"
            f"默认同步方式将设为 {provider_display_name(provider)}。不会自动同步存档。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        self.games.extend(added)
        self.config_data["cloud_profiles"] = profiles
        self._provider_change_guard = True
        try:
            self.provider_combo.setCurrentIndex(self.provider_combo.findData(provider))
            self._confirmed_provider_type = provider
            profile = profiles.get(provider, {})
            self.token_edit.setText(profile.get("token", ""))
            self.repo_edit.setText(profile.get("repo", ""))
        finally:
            self._provider_change_guard = False
        self._refresh_provider_ui()
        self._populate_game_selector(self.games, self.current_game_id)
        self._reset_save_list()
        self.remote_info_cache = None
        if self._save_config():
            self._show_info("导入完成", "请在这台设备上设置游戏的本地存档目录。")
        else:
            self._show_error("导入保存失败", "无法保存导入的配置。")

    def auto_save_settings(self) -> None:
        self._refresh_manual_save_tip()
        if self._save_config():
            self.status_label.setText("设置已自动保存。")

    def open_config_file(self) -> None:
        if not self.config_path.exists() and not self._save_config():
            self._show_error("打开失败", f"配置文件不存在且无法创建：\n{self.config_path}")
            return
        try:
            subprocess.run(
                ["explorer.exe", "/select,", str(self.config_path)],
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except OSError as exc:
            self._show_error("打开失败", f"无法打开配置文件所在位置：\n{exc}")

    def create_current_game_launcher_shortcut(self) -> None:
        if not self._save_config():
            self._show_error("保存失败", "当前游戏配置未能写入配置文件，无法创建快捷方式。")
            return
        latest = self._normalize_config(load_config(self.config_path))
        game = next(
            (item for item in latest["games"] if str(item.get("id", "")) == self.current_game_id),
            None,
        )
        if game is None:
            self._show_error("创建失败", "配置文件中找不到当前游戏，请保存后重试。")
            return
        missing: list[str] = []
        if self._provider_type() == "onedrive":
            try:
                onedrive_client.sync_directory()
            except RuntimeError:
                missing.append("Windows OneDrive 同步文件夹")
        else:
            if not self._token():
                missing.append(f"{self._provider_name()} Token")
            if not self._repo() or "/" not in self._repo():
                missing.append("仓库名")
        emulator_path = str(game.get("emulator_path", "")).strip()
        if not emulator_path or not Path(emulator_path).is_file():
            missing.append("模拟器/游戏路径")
        save_path = str(game.get("save_path", "")).strip()
        if not save_path or not Path(save_path).is_dir():
            missing.append("存档所在目录")
        if not str(game.get("remote_zip_path", "")).strip():
            missing.append("云端存档路径")
        if not self._normalize_target_window(game.get("target_window")):
            missing.append("目标窗口")
        if missing:
            self._show_warning("当前游戏信息未完成", "请先完成以下设置：\n" + "\n".join(f"- {item}" for item in missing))
            return

        safe_name = re.sub(r'[<>:"/\\|?*]+', "_", str(game["name"])).strip(" .") or "游戏"
        try:
            desktop = desktop_directory()
        except OSError as exc:
            self._show_error("创建失败", f"无法读取 Windows 桌面位置：\n{exc}")
            return
        if not desktop.is_dir():
            self._show_error("创建失败", f"未找到当前用户桌面目录：\n{desktop}")
            return
        shortcut_path = desktop / f"{safe_name} 云存档启动器.lnk"

        try:
            self._create_windows_shortcut(
                shortcut_path,
                str(game["id"]),
                Path(emulator_path),
            )
        except Exception as exc:
            self._show_error("创建失败", str(exc))
            return
        self.append_log(f"已创建游戏启动快捷方式：{shortcut_path}")
        self._show_info("创建完成", f"已创建“{game['name']}”的启动快捷方式：\n{shortcut_path}")

    def _create_windows_shortcut(
        self,
        shortcut_path: Path,
        game_id: str,
        icon_path: Path,
    ) -> None:
        def ps_quote(value: str) -> str:
            return value.replace("'", "''")

        shortcut_path.parent.mkdir(parents=True, exist_ok=True)
        if getattr(sys, "frozen", False):
            target_path = Path(sys.executable)
            arguments = f'--launch-game-id "{game_id}"'
            working_directory = target_path.parent
        else:
            python_executable = Path(sys.executable)
            pythonw_executable = python_executable.with_name("pythonw.exe")
            target_path = pythonw_executable if pythonw_executable.is_file() else python_executable
            main_script = self.app_dir / "main.py"
            arguments = f'"{main_script}" --launch-game-id "{game_id}"'
            working_directory = self.app_dir
        script = (
            "$shell = New-Object -ComObject WScript.Shell; "
            f"$shortcut = $shell.CreateShortcut('{ps_quote(str(shortcut_path))}'); "
            f"$shortcut.TargetPath = '{ps_quote(str(target_path))}'; "
            f"$shortcut.Arguments = '{ps_quote(arguments)}'; "
            f"$shortcut.WorkingDirectory = '{ps_quote(str(working_directory))}'; "
            f"$shortcut.IconLocation = '{ps_quote(str(icon_path))},0'; "
            "$shortcut.Save()"
        )
        creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        completed = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", script],
            capture_output=True,
            text=True,
            creationflags=creation_flags,
            timeout=30,
        )
        if completed.returncode != 0 or not shortcut_path.is_file():
            detail = completed.stderr.strip() or completed.stdout.strip() or "Windows 未生成快捷方式文件。"
            raise RuntimeError(f"创建快捷方式失败：{detail}")

    def pick_directory(self) -> None:
        try:
            selected = pick_folder(
                int(self.winId()), self._save_path() or self._game_root() or str(self.script_dir), "选择存档文件夹"
            )
        except OSError as exc:
            self._show_error("无法打开存档目录选择窗口", str(exc))
            return
        if not selected:
            return

        self.game_root_edit.setText(selected)
        self.save_path_label.setText(selected)
        self._refresh_open_save_folder_button_state()
        self._save_config()
        self.refresh_local_info()
        self._show_info("已选择", f"已选择存档文件夹：\n{selected}")

    def detect_save_directory(self) -> None:
        self._update_current_game_from_ui()
        emulator_path = self._emulator_path()
        if not emulator_path or not Path(emulator_path).is_file():
            self._show_warning("无法检测", "请先填写正确的“模拟器/游戏路径”，再检测存档目录。")
            return
        current_game = self._current_game()
        target_window = current_game.get("target_window") if isinstance(current_game.get("target_window"), dict) else {}
        progress = QProgressDialog("正在检测存档目录...", None, 0, 0, self)
        progress.setWindowTitle("请稍候")
        progress.setCancelButton(None)
        progress.setWindowModality(Qt.ApplicationModal)
        progress.setMinimumDuration(0)
        progress.show()
        QApplication.setOverrideCursor(Qt.WaitCursor)
        QApplication.processEvents()
        try:
            reference_candidates = build_reference_candidates(
                str(current_game.get("game_root_path", "")),
                str(current_game.get("emulator_path", "")),
                str(current_game.get("name", "")),
                str(target_window.get("title_keyword", "")),
            )
        finally:
            QApplication.restoreOverrideCursor()
            progress.close()

        dialog = SaveDirectoryDetectDialog(self, current_game)
        dialog.set_reference_candidates(reference_candidates)
        if dialog.exec_() != QDialog.Accepted:
            return
        selected = dialog.selected_save_dir()
        if not selected:
            return

        self.game_root_edit.setText(selected)
        self.save_path_label.setText(selected)
        self._refresh_open_save_folder_button_state()
        self._save_config()
        self.refresh_local_info()
        self._show_info("已选择", f"已选择存档文件夹：\n{selected}")

    def pick_emulator(self) -> None:
        selected, _ = QFileDialog.getOpenFileName(
            self,
            "选择模拟器或游戏程序",
            self._emulator_path() or str(self.script_dir),
            "程序或快捷方式 (*.exe *.lnk);;程序文件 (*.exe);;快捷方式 (*.lnk);;所有文件 (*)",
        )
        if not selected:
            return
        selected_path = Path(selected)
        if selected_path.suffix.lower() == ".lnk":
            shortcut_target = resolve_windows_shortcut_target(selected_path)
            if shortcut_target and Path(shortcut_target).suffix.lower() == ".exe" and Path(shortcut_target).is_file():
                selected = shortcut_target
        self.emulator_path_edit.setText(selected)
        self._save_config()
        self._refresh_game_library()

    def start_target_window_capture(self) -> None:
        while True:
            try:
                candidates = self._list_visible_windows()
            except Exception as exc:
                self.status_label.setText("窗口列表读取失败。")
                self._show_error("读取失败", str(exc))
                return

            if not candidates:
                self.status_label.setText("当前没有可选择的窗口。")
                self._show_warning("没有可选窗口", "当前没有检测到可选择的可见窗口，请先启动游戏或程序后再试。")
                return

            dialog = TargetWindowSelectionDialog(self, sort_target_windows(candidates, self._emulator_path()))
            result = dialog.exec_()
            if result == 2:
                continue
            if result != QDialog.Accepted or not dialog.selected_window:
                self.status_label.setText("已取消目标窗口选择。")
                return

            target_window = {
                "process_name": dialog.selected_window["process_name"],
                "class_name": dialog.selected_window["class_name"],
                "title_keyword": dialog.selected_window["title"],
            }
            self._current_game()["target_window"] = target_window
            self._refresh_target_window_label()
            self._save_config()
            self.status_label.setText("目标窗口已记录。")
            self._show_info(
                "记录完成",
                "已记录目标窗口：\n"
                f"标题：{target_window['title_keyword'] or '无标题窗口'}\n"
                f"进程：{target_window['process_name']}\n"
                f"类名：{target_window['class_name']}",
            )
            return

    def _window_text(self, hwnd: int) -> str:
        title_length = user32.GetWindowTextLengthW(hwnd)
        title_buffer = ctypes.create_unicode_buffer(title_length + 1)
        user32.GetWindowTextW(hwnd, title_buffer, len(title_buffer))
        return title_buffer.value.strip()

    def _window_class_name(self, hwnd: int) -> str:
        class_buffer = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, class_buffer, len(class_buffer))
        return class_buffer.value.strip()

    def _process_name_from_hwnd(self, hwnd: int) -> str:
        process_id = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
        process_handle = kernel32.OpenProcess(0x1000, False, process_id.value)
        if not process_handle:
            raise RuntimeError("无法读取目标窗口所属进程，请尝试以管理员身份运行主程序后重新记录。")
        try:
            path_buffer = ctypes.create_unicode_buffer(32768)
            path_size = ctypes.c_ulong(len(path_buffer))
            if not kernel32.QueryFullProcessImageNameW(process_handle, 0, path_buffer, ctypes.byref(path_size)):
                raise RuntimeError("无法读取目标窗口所属进程名称。")
            return Path(path_buffer.value).name
        finally:
            kernel32.CloseHandle(process_handle)

    def _list_visible_windows(self) -> list[dict]:
        items: list[dict] = []

        @EnumWindowsProc
        def enum_callback(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            if user32.GetWindow(hwnd, GW_OWNER):
                return True
            try:
                title = self._window_text(int(hwnd))
                class_name = self._window_class_name(int(hwnd))
                process_name = self._process_name_from_hwnd(int(hwnd))
            except Exception:
                return True
            if not title or not process_name or not class_name:
                return True
            items.append(
                {
                    "hwnd": int(hwnd),
                    "title": title,
                    "process_name": process_name,
                    "class_name": class_name,
                }
            )
            return True

        user32.EnumWindows(enum_callback, 0)
        items.sort(key=lambda item: (item["process_name"].casefold(), item["title"].casefold()))
        return items

    def _refresh_target_window_label(self) -> None:
        target = self._normalize_target_window(self._current_game().get("target_window"))
        if not target:
            self.target_window_label.setText("未记录")
            return
        title = target["title_keyword"] or "无标题窗口"
        self.target_window_label.setText(f"{title} ({target['process_name']})")

    def _refresh_open_save_folder_button_state(self) -> None:
        path_text = self._save_path()
        self.open_save_folder_button.setEnabled(bool(path_text and Path(path_text).exists()))

    def open_save_folder(self) -> None:
        path_text = self._save_path()
        if not path_text:
            return
        path = Path(path_text)
        if not path.exists():
            self._show_warning("路径不存在", f"存档文件夹不存在：\n{path}")
            self._refresh_open_save_folder_button_state()
            return
        os.startfile(str(path))

    def _current_target_hwnd(self) -> int:
        target = self._normalize_target_window(self._current_game().get("target_window"))
        if not target:
            return 0
        for item in self._list_visible_windows():
            if (
                item.get("process_name", "").casefold() == target["process_name"].casefold()
                and item.get("class_name", "").casefold() == target["class_name"].casefold()
                and (
                    not target["title_keyword"]
                    or target["title_keyword"].casefold() in item.get("title", "").casefold()
                )
            ):
                return int(item.get("hwnd", 0))
        return 0

    def _capture_current_window(self) -> str:
        hwnd = self._current_target_hwnd()
        screen = QApplication.primaryScreen()
        if not hwnd or screen is None:
            return ""
        pixmap = screen.grabWindow(hwnd)
        if pixmap.isNull():
            return ""
        fd, path = tempfile.mkstemp(prefix="games_manual_snapshot_", suffix=".png")
        os.close(fd)
        if not pixmap.save(path, "PNG"):
            try:
                os.remove(path)
            except OSError:
                pass
            return ""
        return path

    def create_manual_snapshot_from_ui(self) -> None:
        if self.is_busy or manual_cooldown(self.data_dir, self.current_game_id):
            return
        if not self._current_target_hwnd():
            self._refresh_manual_creation_state()
            return
        if self.worker_thread and self.worker_thread.is_alive():
            self._show_warning("正在运行", "当前已有任务正在执行，请等待完成。")
            return
        if not self._save_path() or not Path(self._save_path()).is_dir():
            self._show_warning("未设置存档目录", "请先设置有效的本地存档目录。")
            return
        self._save_config()
        dialog = ManualSnapshotDialog(self)
        if dialog.exec_() != QDialog.Accepted:
            return
        if not self._current_target_hwnd():
            self._show_warning("目标窗口已关闭", "请运行当前游戏后再创建手动存档。")
            return
        remark, include_screenshot = dialog.values()
        screenshot_path = self._capture_current_window() if include_screenshot else ""
        if include_screenshot and not screenshot_path:
            result = QMessageBox.question(
                self,
                "未能截取窗口",
                "当前没有找到可截取的目标窗口，是否继续创建不带截图的手动存档？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if result != QMessageBox.Yes:
                return
        if not self._current_target_hwnd():
            if screenshot_path:
                Path(screenshot_path).unlink(missing_ok=True)
            self._show_warning("目标窗口已关闭", "请运行当前游戏后再创建手动存档。")
            return
        self.manual_screenshot_temp = screenshot_path
        self.manual_operation = "create"
        self._show_progress_dialog("手动存档", "准备创建手动存档...")
        self.set_busy(True)
        self.worker_thread = threading.Thread(
            target=self._manual_snapshot_worker,
            args=(remark, screenshot_path),
            daemon=True,
        )
        self.worker_thread.start()

    def _manual_snapshot_worker(self, remark: str, screenshot_path: str) -> None:
        try:
            result = create_manual_snapshot(
                self.config_data,
                self.current_game_id,
                remark,
                screenshot_path,
                self._emit_progress,
                self._emit_log,
                data_dir=self.data_dir,
            )
            self.event_queue.put(("manual_done", result))
        except Exception as exc:
            self.event_queue.put(("manual_error", str(exc)))
        finally:
            if screenshot_path:
                try:
                    os.remove(screenshot_path)
                except OSError:
                    pass

    def refresh_manual_snapshots(self) -> None:
        if self.is_busy or (self.worker_thread and self.worker_thread.is_alive()):
            return
        self.manual_operation = "list"
        self.save_list_status.setText("正在读取云端存档…")
        self._reset_save_list()
        self.set_busy(True)
        self.worker_thread = threading.Thread(target=self._manual_list_worker, daemon=True)
        self.worker_thread.start()

    def _manual_list_worker(self) -> None:
        try:
            errors: list[str] = []
            snapshots = list_platform_saves(
                self.config_data, self.current_game_id, self.data_dir,
                bool(self._current_game().get("all_cloud_platforms")), errors.append,
            )
            self.event_queue.put(("manual_list", (snapshots, errors)))
        except Exception as exc:
            self.event_queue.put(("manual_error", str(exc)))

    def _render_manual_snapshots(self, snapshots: list[dict]) -> None:
        self.save_list_context = self._save_list_context()
        self.manual_snapshots = snapshots
        self._reset_save_list()
        default_icon = QIcon(str(self.resource_dir / "assets" / "game_cloud_save.ico"))
        for snapshot in snapshots:
            remark = str(snapshot.get("remark", "")).strip()
            created_at = str(snapshot.get("created_at", "未知"))
            device_name = str(snapshot.get("device_name", "未知"))
            text = "\n".join(
                [
                    f"自动存档 · {provider_display_name(snapshot['source_provider'])}" if snapshot.get("automatic") else (f"手动存档 · {remark}" if remark else "手动存档"),
                    f"{created_at}  ·  {device_name}",
                ]
            )
            icon = default_icon
            screenshot_data = str(snapshot.get("screenshot_data", ""))
            if screenshot_data:
                pixmap = self._save_screenshot_pixmap(screenshot_data)
                if not pixmap.isNull():
                    icon = QIcon(pixmap.scaled(72, 48, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            item = QListWidgetItem(icon, text)
            item.setSizeHint(QSize(0, max(56, (1 + len(snapshot.get("cloud_sources", {}))) * self.fontMetrics().lineSpacing() + 8)))
            item.setData(Qt.UserRole, snapshot)
            self.manual_snapshot_list.addItem(item)
            if not snapshot.get("automatic"):
                self._add_save_copy_badges(item, text, icon, snapshot)

    def _add_save_copy_badges(self, item, text, icon, snapshot) -> None:
        row = QWidget()
        row.setObjectName("SaveCopyRow")
        row.setAttribute(Qt.WA_StyledBackground)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(4, 0, 6, 0)
        thumbnail = QLabel()
        thumbnail.setFixedSize(72, 48)
        thumbnail.setAlignment(Qt.AlignCenter)
        thumbnail.setPixmap(icon.pixmap(72, 48))
        layout.addWidget(thumbnail)
        title = QLabel(text)
        title.setTextFormat(Qt.PlainText)
        layout.addWidget(title, 1)
        local = "yes" if snapshot.get("local_copy") else "no"
        marks = {"yes": ("&#10003;", "#207243"), "no": ("&#10007;", "#b32828"),
                 "pending": ("待同步确认", "#64542b"), "unknown": ("未确认", "#586a7a")}
        status = QLabel()
        lines = []
        for label, value in [("本地", local)] + [
            (provider_display_name(name), state) for name, state in snapshot.get("cloud_sources", {}).items()
        ]:
            mark, color = marks.get(value, marks["unknown"])
            lines.append(f'{label}：<span style="color:{color}">{mark}</span>')
        status.setText("<br>".join(lines))
        layout.addWidget(status)
        row.setAttribute(Qt.WA_TransparentForMouseEvents)
        item.setData(Qt.AccessibleTextRole, text)
        item.setText("")
        item.setIcon(QIcon())
        self.manual_snapshot_list.setItemWidget(item, row)
        self._update_save_row_highlights()

    def _update_save_row_highlights(self) -> None:
        view = self.manual_snapshot_list
        for index in range(view.count()):
            item = view.item(index)
            row = view.itemWidget(item)
            if row is not None:
                color = "#c1dcf4" if item.isSelected() else "transparent"
                row.setStyleSheet(
                    f"QWidget#SaveCopyRow {{ background: {color}; }}"
                    "QWidget#SaveCopyRow QLabel { background: transparent; }"
                )

    def _reset_save_list(self) -> None:
        self.manual_snapshot_list.clear()
        item = QListWidgetItem("游戏当前存档")
        item.setSizeHint(QSize(0, 42))
        item.setData(Qt.UserRole, {"local": True})
        self.manual_snapshot_list.addItem(item)
        self.manual_snapshot_list.setCurrentItem(item)

    def _local_save_selected(self) -> bool:
        item = self.manual_snapshot_list.currentItem()
        return bool(item is not None and (item.data(Qt.UserRole) or {}).get("local"))

    def eventFilter(self, watched, event) -> bool:
        save_list = getattr(self, "manual_snapshot_list", None)
        if save_list is not None and watched == save_list.viewport():
            if event.type() in (QEvent.ToolTip, QEvent.MouseButtonRelease):
                item = save_list.itemAt(event.pos())
                if item is not None:
                    option = QStyleOptionViewItem()
                    option.initFrom(save_list)
                    option.rect = save_list.visualItemRect(item)
                    option.decorationSize = save_list.iconSize()
                    option.features = QStyleOptionViewItem.HasDecoration | QStyleOptionViewItem.HasDisplay
                    option.decorationPosition = QStyleOptionViewItem.Left
                    icon_rect = save_list.style().subElementRect(QStyle.SE_ItemViewItemDecoration, option, save_list)
                    snapshot = item.data(Qt.UserRole)
                    data = snapshot.get("screenshot_data") if isinstance(snapshot, dict) else None
                    if save_list.itemWidget(item):
                        icon_rect = save_list.visualItemRect(item)
                        icon_rect.setWidth(76)
                    if data and icon_rect.contains(event.pos()):
                        if event.type() == QEvent.ToolTip:
                            pixmap = self._save_screenshot_pixmap(data)
                            if not pixmap.isNull():
                                limit = self.screen().availableGeometry().size() * .45
                                size = pixmap.size().scaled(limit.boundedTo(QSize(480, 320)), Qt.KeepAspectRatio)
                                QToolTip.showText(
                                    event.globalPos(),
                                    f'<img src="data:image/png;base64,{data}" width="{size.width()}" height="{size.height()}">',
                                    watched, icon_rect,
                                )
                            return True
                        if event.button() == Qt.LeftButton:
                            QToolTip.hideText()
                            self._preview_save_screenshot(data)
                            return True
        return super().eventFilter(watched, event)

    @staticmethod
    def _save_screenshot_pixmap(data: str) -> QPixmap:
        pixmap = QPixmap()
        try:
            pixmap.loadFromData(base64.b64decode(data, validate=True))
        except ValueError:
            pass
        return pixmap

    def _preview_save_screenshot(self, data: str) -> None:
        pixmap = self._save_screenshot_pixmap(data)
        if pixmap.isNull():
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("存档截图")
        layout = QVBoxLayout(dialog)
        image = QLabel()
        area = self.screen().availableGeometry()
        limit = QSize(int(area.width() * .85), int(area.height() * .80))
        image.setPixmap(pixmap.scaled(limit, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        layout.addWidget(image)
        dialog.exec_()

    def _confirm_save_action(self, action: str, snapshot: dict, warning: str) -> bool:
        kind = "自动存档" if snapshot.get("automatic") else "手动存档"
        if snapshot.get("source_provider"):
            kind += f"（{provider_display_name(snapshot['source_provider'])}）"
        detail = snapshot.get("created_at", "未知")
        return QMessageBox.question(
            self, f"确认{action}", f"{action}这份{kind}？\n时间：{detail}\n\n{warning}",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) == QMessageBox.Yes

    def _selected_manual_snapshot(self) -> dict | None:
        if getattr(self, "save_list_context", None) != self._save_list_context():
            return None
        item = self.manual_snapshot_list.currentItem()
        value = item.data(Qt.UserRole) if item else None
        return value if isinstance(value, dict) and not value.get("local") else None

    def _save_list_context(self) -> tuple:
        profiles = cloud_list_configs(self.config_data, self.all_cloud_check.isChecked())
        return (
            self.current_game_id, self._provider_type(), self._repo(), self._remote_zip_path(),
            tuple((name, settings.get("repo"), settings.get("token")) for name, settings in profiles.items()),
        )

    def _save_cloud_source(self, snapshot: dict, *, deleting: bool = False) -> str | None:
        if snapshot.get("source_provider"):
            return snapshot["source_provider"]
        names = [name for name, state in snapshot.get("cloud_sources", {}).items() if state in ("yes", "pending")]
        if len(names) <= 1:
            return next(iter(names), None)
        labels = [provider_display_name(name) for name in names]
        label, ok = QInputDialog.getItem(self, "选择云端来源", "删除哪个平台的副本？" if deleting else "从哪个平台应用？", labels, 0, False)
        return names[labels.index(label)] if ok else None

    def delete_selected_manual_snapshot(self) -> None:
        if self.is_busy:
            return
        snapshot = self._selected_manual_snapshot()
        if not snapshot:
            self._show_warning("未选择存档", "请先选择要删除的存档。")
            return
        local = bool(snapshot.get("local_copy"))
        cloud = bool(snapshot.get("automatic") or any(state in ("yes", "pending") for state in snapshot.get("cloud_sources", {}).values()))
        if local:
            box = QMessageBox(QMessageBox.Warning, "删除手动存档", "不会删除当前游戏正在使用的存档。", parent=self)
            local_only = box.addButton("仅删除本地副本", QMessageBox.DestructiveRole)
            both = box.addButton("删除本地及指定云端副本", QMessageBox.DestructiveRole) if cloud else None
            box.setDefaultButton(box.addButton(QMessageBox.Cancel))
            box.exec_()
            if box.clickedButton() == local_only:
                cloud = False
            elif both is None or box.clickedButton() != both:
                return
        elif not self._confirm_save_action("删除", snapshot, "这不会删除当前本地游戏存档。"):
            return
        source = self._save_cloud_source(snapshot, deleting=True) if cloud else None
        if cloud and not source:
            return
        if cloud and not snapshot.get("automatic") and not self._confirm_save_action(
            "删除", dict(snapshot, source_provider=source),
            "将删除该平台的副本" + ("及本地手动副本。" if local else "。"),
        ):
            return
        settings = cloud_list_configs(self.config_data, True).get(source) if source else self.config_data
        if settings is None:
            return
        self.manual_operation = "delete"
        self._show_progress_dialog("删除存档", "正在云端请求删除…请等待。" if cloud else "正在删除本地副本…")
        self.progress_dialog_bar.setRange(0, 0)
        self.progress_dialog_percent_label.hide()
        self.progress_dialog_speed_label.hide()
        self.progress_dialog_size_label.hide()
        self.set_busy(True)
        self.worker_thread = threading.Thread(target=self._manual_delete_worker, args=(snapshot, local, cloud, settings), daemon=True)
        self.worker_thread.start()

    def _manual_delete_worker(self, snapshot: dict, local: bool, cloud: bool, settings: dict) -> None:
        try:
            automatic = bool(snapshot.get("automatic"))
            if automatic:
                delete_automatic_save(settings, self.current_game_id, snapshot)
            else:
                with manual_copy_lock(self.data_dir, self.current_game_id, snapshot):
                    if cloud:
                        delete_manual_snapshot(settings, self.current_game_id, snapshot)
                    if local:
                        delete_local_manual_snapshot(self.data_dir, self.current_game_id, snapshot)
            self.event_queue.put(("manual_deleted", (automatic, cloud and provider_type_from_config(settings) == "onedrive")))
        except Exception as exc:
            self.event_queue.put(("manual_error", str(exc)))

    def restore_selected_manual_snapshot(self) -> None:
        if self.is_busy:
            return
        snapshot = self._selected_manual_snapshot()
        if not snapshot:
            self._show_warning("未选择存档", "请先选择要应用的存档。")
            return
        if not self._confirm_save_action("应用", snapshot, "应用后会覆盖当前本地存档，覆盖前会先备份。"):
            return
        if snapshot.get("automatic"):
            self.start_download(expected_sha256=str(snapshot.get("zip_sha256") or ""), source=snapshot["source_provider"])
            return
        source = self._save_cloud_source(snapshot) if not snapshot.get("local_copy") else None
        if not snapshot.get("local_copy") and not source:
            return
        settings = cloud_list_configs(self.config_data, True).get(source) if source else self.config_data
        if settings is None:
            return
        self.manual_operation = "restore"
        self._show_progress_dialog("恢复手动存档", "准备恢复手动存档...")
        self.set_busy(True)
        self.worker_thread = threading.Thread(target=self._manual_restore_worker, args=(snapshot, settings), daemon=True)
        self.worker_thread.start()

    def _manual_restore_worker(self, snapshot: dict, settings: dict) -> None:
        try:
            result = restore_manual_snapshot(
                settings,
                self.current_game_id,
                snapshot,
                self.data_dir,
                self._emit_progress,
            )
            self.event_queue.put(("manual_restored", result))
        except Exception as exc:
            self.event_queue.put(("manual_error", str(exc)))

    def clear_log(self) -> None:
        self.log_text.clear()

    def append_log(self, message: str) -> None:
        timestamp = time.strftime("%H:%M:%S")
        self.log_text.appendPlainText(f"[{timestamp}] {message}")

    def _set_text(self, widget: QPlainTextEdit, text: str) -> None:
        widget.setPlainText(text)
        self._resize_info_text_to_content(widget, text)
        self._fit_window_to_content()

    def _resize_info_text_to_content(self, widget: QPlainTextEdit, text: str) -> None:
        line_count = max(1, len((text or "").splitlines()))
        line_height = widget.fontMetrics().lineSpacing()
        padding = 42 if self.ultra_compact_dpi_layout else 50
        min_height = 92 if self.ultra_compact_dpi_layout else (104 if self.compact_dpi_layout else 116)
        max_height = 180 if self.ultra_compact_dpi_layout else (210 if self.compact_dpi_layout else 230)
        widget.setFixedHeight(max(min_height, min(max_height, line_count * line_height + padding)))
        widget.updateGeometry()

    def _save_config(self) -> bool:
        self._update_current_game_from_ui()
        self._sync_global_config_from_ui()
        data = self.config_data
        try:
            save_config(self.config_path, data)
            saved = load_config(self.config_path)
            if not saved or str(saved.get("current_game_id", "")) != self.current_game_id:
                raise OSError("保存后校验失败")
            saved_game = next(
                (game for game in saved.get("games", []) if str(game.get("id", "")) == self.current_game_id),
                None,
            )
            current_game = self._current_game()
            if not isinstance(saved_game, dict):
                raise OSError("保存后找不到当前游戏")
            for field in ("emulator_path", "save_path", "remote_zip_path", "target_window"):
                if saved_game.get(field) != current_game.get(field):
                    raise OSError(f"保存后字段校验失败：{field}")
            return True
        except OSError as exc:
            self.append_log(f"保存配置失败：{exc}")
            return False

    def _load_saved_config(self) -> dict:
        saved = load_config(self.config_path)
        if saved:
            return saved

        legacy_path = self.app_dir / CONFIG_FILE_NAME
        if legacy_path != self.config_path:
            legacy = load_config(legacy_path)
            if legacy:
                try:
                    save_config(self.config_path, legacy)
                except OSError:
                    pass
                return legacy
        return {}

    def set_progress(self, value: float, status: str | None = None) -> None:
        clamped_value = int(max(0.0, min(100.0, value)))
        if self.progress_dialog_bar is not None:
            self.progress_dialog_bar.setValue(clamped_value)
        if self.progress_dialog_percent_label is not None:
            self.progress_dialog_percent_label.setText(f"{clamped_value}%")
        if status:
            message, speed, file_size = parse_transfer_status(status)
            if self.progress_dialog_status_label is not None:
                self.progress_dialog_status_label.setText(message)
            if speed and self.progress_dialog_speed_label is not None:
                self.progress_dialog_speed_label.setText(f"网络速度：{speed}")
            if file_size and self.progress_dialog_size_label is not None:
                self.progress_dialog_size_label.setText(f"ZIP 文件大小：{file_size}")
            self.status_label.setText(message)

    def _show_progress_dialog(self, title: str, status: str) -> None:
        self._hide_progress_dialog()

        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.setModal(True)
        dialog.setMinimumWidth(460)

        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        status_label = QLabel(status)
        status_label.setWordWrap(True)
        layout.addWidget(status_label)

        progress_row = QHBoxLayout()
        progress_row.setSpacing(12)
        progress_bar = QProgressBar()
        progress_bar.setRange(0, 100)
        progress_bar.setValue(0)
        percent_label = QLabel("0%")
        percent_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        progress_row.addWidget(progress_bar, 1)
        progress_row.addWidget(percent_label)
        layout.addLayout(progress_row)

        transfer_row = QHBoxLayout()
        speed_label = QLabel("网络速度：--")
        size_label = QLabel("ZIP 文件大小：--")
        size_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        transfer_row.addWidget(speed_label)
        transfer_row.addWidget(size_label)
        layout.addLayout(transfer_row)

        self.progress_dialog = dialog
        self.progress_dialog_status_label = status_label
        self.progress_dialog_bar = progress_bar
        self.progress_dialog_percent_label = percent_label
        self.progress_dialog_speed_label = speed_label
        self.progress_dialog_size_label = size_label
        dialog.show()

    def _hide_progress_dialog(self) -> None:
        if self.progress_dialog is not None:
            self.progress_dialog.close()
        self.progress_dialog = None
        self.progress_dialog_status_label = None
        self.progress_dialog_bar = None
        self.progress_dialog_percent_label = None
        self.progress_dialog_speed_label = None
        self.progress_dialog_size_label = None

    def set_busy(self, busy: bool) -> None:
        self.is_busy = busy
        self._refresh_action_states()

    def refresh_all_info(self) -> None:
        if self.is_busy:
            return
        self._save_config()
        self.refresh_local_info()
        self._refresh_action_states()
        self.refresh_manual_snapshots()

    def _refresh_on_startup(self) -> None:
        self._save_config()
        self.refresh_local_info()
        if not self._validate_remote_inputs(show_message=False):
            return
        self.startup_remote_refresh = True
        self.refresh_remote_info()

    def refresh_local_info(self) -> None:
        try:
            save_dir = Path(self._save_path())
            if not save_dir.exists() or not save_dir.is_dir():
                self.local_info_cache = None
                self._refresh_suggestion()
                return

            info = self._build_local_info(save_dir)
            self.local_info_cache = info
            self.append_log("本地存档信息已刷新。")
            self._refresh_suggestion()
        except Exception as exc:
            if "404" in str(exc):
                self._emit_log("云端还没有这个游戏的存档，已按未上传处理。")
                self._emit_remote_info(self._build_empty_remote_info())
                self._emit_remote_done()
                return
            self.local_info_cache = None
            self.append_log(f"读取本地信息失败：{exc}")
            self._refresh_suggestion()

    def refresh_remote_info(self) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            self._show_warning("正在运行", "当前已有任务正在执行，请等待完成。")
            return
        if not self._validate_remote_inputs(show_message=True):
            return

        self._save_config()
        self.set_busy(True)
        self.set_progress(0, f"正在读取 {self._provider_name()} 云端存档信息...")
        self.append_log("开始读取云端存档信息。")
        self.worker_thread = threading.Thread(target=self._refresh_remote_worker, daemon=True)
        self.worker_thread.start()

    def start_upload(self) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            self._show_warning("正在运行", "当前已有任务正在执行，请等待完成。")
            return
        if not self._validate_all_inputs(show_message=True):
            return

        self._save_config()
        self.refresh_local_info()
        self._show_compare_popup("upload")

        self._show_progress_dialog("上传进度", f"准备上传本地存档到 {self._provider_name()}...")
        self.set_busy(True)
        self.set_progress(0, f"准备上传本地存档到 {self._provider_name()}...")
        self.append_log("开始上传流程。")
        self.worker_thread = threading.Thread(target=self._upload_worker, daemon=True)
        self.worker_thread.start()

    def start_download(self, *, expected_sha256: str = "", source: str | None = None) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            self._show_warning("正在运行", "当前已有任务正在执行，请等待完成。")
            return
        if source is None and not self._validate_all_inputs(show_message=True):
            return

        self._save_config()
        settings = cloud_list_configs(self.config_data, True).get(source) if source else self.config_data
        if settings is None:
            return
        name = provider_display_name(provider_type_from_config(settings))
        if source is None or source == self._provider_type():
            self._show_compare_popup("download")
        mode_text = "备份本地存档后覆盖"
        self._show_progress_dialog("下载进度", f"准备从 {name} 下载存档，当前模式：{mode_text}...")
        self.set_busy(True)
        self.set_progress(0, f"准备从 {name} 下载存档，当前模式：{mode_text}...")
        self.append_log(f"开始下载流程，模式：{mode_text}。")
        self.worker_thread = threading.Thread(target=self._download_worker, args=(expected_sha256, settings), daemon=True)
        self.worker_thread.start()

    def _validate_remote_inputs(self, show_message: bool) -> bool:
        if self._provider_type() == "onedrive":
            try:
                onedrive_client.sync_directory()
            except RuntimeError as exc:
                if show_message:
                    self._show_error("未找到 OneDrive 同步文件夹", str(exc))
                return False
            if not self._remote_zip_path():
                if show_message:
                    self._show_error("云端存档路径生成失败", "请先为当前游戏填写游戏名称。")
                return False
            return True
        token = self._token()
        repo = self._repo()
        remote_path = self._remote_zip_path()

        if not token:
            if show_message:
                self._show_error("缺少 Token", f"请先到设置页填写 {self._provider_name()} Token。")
            return False
        if not repo or "/" not in repo:
            if show_message:
                self._show_error("仓库名错误", "仓库名请填写成“用户名/仓库名”的格式。")
            return False
        if not remote_path:
            if show_message:
                self._show_error("云端存档路径生成失败", "请先为当前游戏填写游戏名称。")
            return False
        return True

    def _validate_all_inputs(self, show_message: bool) -> bool:
        if not self._validate_remote_inputs(show_message):
            return False
        save_dir = Path(self._save_path())
        if not save_dir.exists() or not save_dir.is_dir():
            if show_message:
                self._show_error("本地目录不存在", "本地存档目录不存在，请检查路径。")
            return False
        return True

    def _poll_events(self) -> None:
        try:
            while True:
                event_type, payload = self.event_queue.get_nowait()
                if event_type == "log":
                    self.append_log(str(payload))
                elif event_type == "manual_list":
                    snapshots, errors = payload
                    self.save_list_status.setText("云端读取失败，仍可查看本地存档。" if errors else "")
                    self._render_manual_snapshots(snapshots)
                    self.set_busy(False)
                    self.worker_thread = None
                    if errors:
                        self.status_label.setText(errors[0])
                elif event_type == "manual_done":
                    self.set_busy(False)
                    self.worker_thread = None
                    self._hide_progress_dialog()
                    QTimer.singleShot(150, self.refresh_manual_snapshots)
                    self._show_info("完成", "手动存档已保存到本地。")
                elif event_type == "manual_deleted":
                    self._hide_progress_dialog()
                    self.set_busy(False)
                    self.worker_thread = None
                    QTimer.singleShot(150, self.refresh_manual_snapshots)
                    automatic, onedrive = payload
                    if automatic:
                        self.remote_info_cache = None
                    message = "存档已删除。"
                    if onedrive:
                        message = "已从 OneDrive 同步文件夹移除，请等待客户端同步。"
                    self._show_info("完成", message)
                elif event_type == "manual_restored":
                    self.set_busy(False)
                    self.worker_thread = None
                    self._hide_progress_dialog()
                    self.refresh_local_info()
                    self._show_info("完成", "手动存档已恢复到本地。")
                elif event_type == "manual_error":
                    if self.manual_operation == "list":
                        self.save_list_status.setText("云端读取失败，仍可查看本地存档。")
                    self.set_busy(False)
                    self.worker_thread = None
                    self._hide_progress_dialog()
                    self._show_error("存档操作失败", str(payload))
                elif event_type == "progress":
                    percent, status = payload
                    self.set_progress(percent, status)
                elif event_type == "remote_info":
                    self.remote_info_cache = payload
                    self._refresh_suggestion()
                    self._show_compare_popup("auto")
                elif event_type == "remote_done":
                    self.set_busy(False)
                    self.set_progress(100, "云端存档信息读取完成。")
                    self.worker_thread = None
                    self.startup_remote_refresh = False
                    if self.game_pages.currentIndex() == 1:
                        self.refresh_manual_snapshots()
                elif event_type == "remote_error":
                    self.remote_info_cache = None
                    self._refresh_suggestion()
                    self.set_busy(False)
                    self.worker_thread = None
                    if self.game_pages.currentIndex() == 1:
                        self.refresh_manual_snapshots()
                    if self.startup_remote_refresh:
                        self._show_warning(
                            "自动刷新失败",
                            f"{payload}\n\n请检查网络连接和 {self._provider_name()} 配置后重试。",
                        )
                    self.startup_remote_refresh = False
                elif event_type == "done":
                    self.set_busy(False)
                    self.set_progress(100, str(payload))
                    self.worker_thread = None
                    self.refresh_local_info()
                    self.refresh_remote_info_after_task()
                    QTimer.singleShot(1000, self._hide_progress_dialog)
                    self._show_info("完成", str(payload))
                elif event_type == "pending_restore_state":
                    self._set_pending_restore_state(payload)
                elif event_type == "error":
                    self.set_busy(False)
                    self.status_label.setText("操作失败。")
                    self.worker_thread = None
                    self._show_error("出错了", str(payload))
        except queue.Empty:
            pass

    def refresh_remote_info_after_task(self) -> None:
        if self._validate_remote_inputs(show_message=False):
            self.worker_thread = None
            self.refresh_remote_info()
        else:
            self.worker_thread = None

    def _emit_log(self, message: str) -> None:
        self.event_queue.put(("log", message))

    def _emit_progress(self, percent: float, status: str) -> None:
        self.event_queue.put(("progress", (percent, status)))

    def _emit_remote_info(self, info: dict) -> None:
        self.event_queue.put(("remote_info", info))

    def _emit_remote_done(self) -> None:
        self.event_queue.put(("remote_done", None))

    def _emit_remote_error(self, message: str) -> None:
        self.event_queue.put(("remote_error", message))

    def _emit_done(self, message: str) -> None:
        self.event_queue.put(("done", message))

    def _emit_error(self, message: str) -> None:
        self.event_queue.put(("error", message))

    def _emit_pending_restore_state(self, state: dict | None) -> None:
        self.event_queue.put(("pending_restore_state", state))

    def _refresh_remote_worker(self) -> None:
        try:
            self._emit_progress(20, f"正在读取 {self._provider_name()} 云端元数据...")
            info = get_remote_info(self.config_data, self.current_game_id)
            self._emit_log("云端存档信息已刷新。")
            self._emit_remote_info(info)
            self._emit_remote_done()
        except Exception as exc:
            self._emit_log(f"读取云端信息失败：{exc}")
            self._emit_remote_error(f"读取云端信息失败：{exc}")

    def _upload_worker(self) -> None:
        try:
            result = upload_game(
                self.config_data,
                self.current_game_id,
                self.config_path,
                self._emit_progress,
                self._emit_log,
            )
            self._emit_done(str(result["message"]))
        except Exception as exc:
            self._emit_log(f"上传失败：{exc}")
            self._emit_error(str(exc))

    def _download_worker(self, expected_sha256: str, settings: dict) -> None:
        try:
            result = download_game(
                settings,
                self.current_game_id,
                self.config_path,
                self.data_dir,
                self._emit_progress,
                self._emit_log,
                expected_sha256=expected_sha256,
            )
            self._emit_pending_restore_state(result["pending_restore"])
            self._emit_done(str(result["message"]))
        except Exception as exc:
            self._emit_log(f"下载失败：{exc}")
            self._emit_error(str(exc))

    def _build_local_info(self, save_dir: Path) -> dict:
        game = self._current_game()
        return {
            "uploaded_at": str(game.get("last_uploaded_at", "")),
        }

    def _build_empty_remote_info(self) -> dict:
        return {
            "uploaded_at": "",
            "not_uploaded": True,
        }

    def _scan_slot_times(self, save_dir: Path) -> dict[str, str]:
        slots: dict[str, str] = {}
        for child in sorted(save_dir.iterdir(), key=lambda p: p.name):
            if not child.is_dir() or not child.name.isdigit():
                continue
            latest = 0.0
            for root, _, names in os.walk(child):
                for name in names:
                    file_path = Path(root) / name
                    try:
                        latest = max(latest, file_path.stat().st_mtime)
                    except OSError:
                        pass
            if latest > 0:
                slots[child.name] = self._format_timestamp(latest)
        return slots

    def _latest_slot_from_slots(self, slots: dict[str, str]) -> tuple[str, str]:
        if not slots:
            return "无", "无"
        latest_slot = max(slots.items(), key=lambda item: item[1])[0]
        return latest_slot, slots[latest_slot]

    def _path_mtime_text(self, path: Path) -> str:
        if not path.exists():
            return "未找到"
        try:
            return self._format_timestamp(path.stat().st_mtime)
        except OSError:
            return "读取失败"

    def _format_info_text(self, info: dict, side: str) -> str:
        if side == "remote" and info.get("not_uploaded"):
            return "尚未上传存档"

        uploaded_at = str(info.get("uploaded_at", "")).strip()
        if side == "local":
            lines = [f"最近一次上传到云端的时间：{uploaded_at}" if uploaded_at else "没有本地上传记录"]
            pending = self.pending_restore_state
            if pending:
                lines.extend(
                    [
                        "",
                        "覆盖错误时，可点击回滚存档按钮，将存档还原为此次下载云存档前的本地存档。",
                    ]
                )
            else:
                lines.extend(["", "当前没有可回退的下载前备份。"])
            return "\n".join(lines)

        if not uploaded_at:
            return "尚未上传存档"

        device_name = str(info.get("device_name", "")).strip() or "未知"
        return "\n".join(
            [
                f"最近一次上传到云端的时间：{uploaded_at}",
                f"最近一次上传设备：{device_name}",
            ]
        )

    def _refresh_suggestion(self) -> None:
        return

    def _show_compare_popup(self, context: str) -> None:
        _ = context
        return

    def _format_size(self, size: int) -> str:
        return format_size(size)

    def _now_text(self) -> str:
        return now_text()

    def _format_timestamp(self, timestamp: float) -> str:
        return format_timestamp(timestamp)

    def _parse_time_text(self, text: str) -> float | None:
        return parse_time_text(text)

    def _normalize_pending_restore_state(self, value: object) -> dict | None:
        if not isinstance(value, dict):
            return None
        backup_dir = str(value.get("backup_dir", "")).strip()
        source_save_dir = str(value.get("source_save_dir", "")).strip()
        created_at = str(value.get("created_at", "")).strip()
        if not backup_dir or not source_save_dir:
            return None
        return {
            "backup_dir": backup_dir,
            "source_save_dir": source_save_dir,
            "created_at": created_at or self._now_text(),
        }

    def _normalize_target_window(self, value: object) -> dict | None:
        if not isinstance(value, dict):
            return None
        process_name = str(value.get("process_name", "")).strip()
        class_name = str(value.get("class_name", "")).strip()
        title_keyword = str(value.get("title_keyword", "")).strip()
        if not process_name or not class_name:
            return None
        return {
            "process_name": process_name,
            "class_name": class_name,
            "title_keyword": title_keyword,
        }

    def _set_pending_restore_state(self, state: dict | None) -> None:
        self.pending_restore_state = self._normalize_pending_restore_state(state)
        self._update_pending_restore_ui()
        self._save_config()

    def _update_pending_restore_ui(self) -> None:
        self._refresh_action_states()

    def _refresh_action_states(self) -> None:
        self._update_save_row_highlights()
        upload_state = not self.is_busy
        self.upload_button.setEnabled(upload_state)
        self.provider_combo.setEnabled(not self.is_busy)
        self.all_cloud_check.setEnabled(not self.is_busy)
        local_selected = self._local_save_selected()
        self.upload_button.setVisible(local_selected)
        if hasattr(self, "create_manual_snapshot_button"):
            self._refresh_manual_creation_state()
            for button in (self.restore_manual_snapshot_button, self.delete_manual_snapshot_button):
                button.setVisible(not local_selected)
                button.setEnabled(upload_state and self._selected_manual_snapshot() is not None)
            self.refresh_manual_snapshot_button.setEnabled(upload_state)

    def _refresh_manual_save_tip(self) -> None:
        shortcut = self.manual_hotkey_edit.text().strip() or DEFAULT_MANUAL_HOTKEY
        self.manual_save_tip.setText(
            f"日常同步只需自动存档。如需保留多份进度，通过快捷启动器进入游戏后，按 {shortcut} 手动存档。"
            "\n手动存档，只备份游戏已保存的进度。请先在游戏内保存，或等游戏自动存档完成后再创建副本。"
        )

    def _refresh_manual_creation_state(self) -> None:
        self._refresh_rollback_button()
        button = self.create_manual_snapshot_button
        button.setVisible(self._local_save_selected())
        running = button.isVisible() and not self.is_busy and bool(self._current_target_hwnd())
        remaining = manual_cooldown(self.data_dir, self.current_game_id) if running else 0
        button.setText(f"创建手动存档（{remaining}秒）" if remaining else "创建手动存档")
        button.setEnabled(running and not remaining)
        button.setToolTip("" if running else "请运行当前游戏后再创建手动存档。")

    def _rollback_available(self) -> bool:
        pending = self.pending_restore_state
        path = self._save_path()
        if not pending or not path:
            return False
        try:
            return Path(pending["backup_dir"]).is_dir() and (
                Path(pending["source_save_dir"]).resolve() == Path(path).resolve()
            )
        except (OSError, ValueError, RuntimeError):
            return False

    def _refresh_rollback_button(self) -> None:
        available = self._rollback_available()
        self.rollback_notice.setVisible(available)
        self.rollback_backup_button.setEnabled(available and not self.is_busy)
        self.rollback_backup_button.setToolTip("" if available else "当前没有可回退的本地备份")

    def rollback_backup_result(self) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            self._show_warning("正在运行", "当前已有任务正在执行，请等待完成。")
            return
        if not self._rollback_available():
            self._refresh_rollback_button()
            return
        backup_time = self.pending_restore_state.get("created_at", "未知")
        if QMessageBox.question(
            self, "撤销上次下载", f"备份时间：{backup_time}\n\n此操作会覆盖当前本地存档，恢复为上次下载前的版本，不会修改云端。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes or not self._rollback_available():
            return
        self.set_busy(True)
        self.set_progress(0, "正在回退到下载前的本地副本存档...")
        self.append_log("开始回退到下载前的本地副本存档。")
        self.worker_thread = threading.Thread(target=self._rollback_backup_worker, daemon=True)
        self.worker_thread.start()

    def _rollback_backup_worker(self) -> None:
        try:
            result = rollback_game(
                self.config_data,
                self.current_game_id,
                self.config_path,
                self._emit_progress,
            )
            self._emit_pending_restore_state(None)
            self._emit_done(str(result["message"]))
        except Exception as exc:
            self._emit_log(f"回退存档失败：{exc}")
            self._emit_error(str(exc))

    def _show_info(self, title: str, message: str) -> None:
        box = QMessageBox(QMessageBox.Information, title, message, QMessageBox.NoButton, self)
        QTimer.singleShot(1000, box.accept)
        box.exec_()

    def _show_warning(self, title: str, message: str) -> None:
        QMessageBox.warning(self, title, message)

    def _show_error(self, title: str, message: str) -> None:
        QMessageBox.critical(self, title, message)


def main() -> None:
    if os.name == "nt":
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("PythonAI1.GameCloudSave.Main")
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv)
    resource_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    icon_path = resource_dir / "assets" / "game_cloud_save.ico"
    if icon_path.is_file():
        app.setWindowIcon(QIcon(str(icon_path)))
    window = GamesCloudSaveApp()
    window.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
