import ctypes
from ctypes import wintypes
from pathlib import Path
from uuid import UUID


def _guid(value):
    return (ctypes.c_byte * 16).from_buffer_copy(UUID(value).bytes_le)


def _call(interface, index, result, types, *args):
    vtable = ctypes.cast(interface, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    return ctypes.WINFUNCTYPE(result, ctypes.c_void_p, *types)(vtable[index])(interface, *args)


def _check(result):
    if result < 0:
        raise OSError(f"Windows folder dialog: 0x{result & 0xFFFFFFFF:08X}")


def desktop_directory() -> Path:
    desktop_id = _guid("B4BFCC3A-DB2C-424C-B029-7FE99A87C641")
    result = ctypes.c_void_p()
    try:
        status = ctypes.windll.shell32.SHGetKnownFolderPath(
            ctypes.byref(desktop_id), 0, None, ctypes.byref(result)
        )
        if status < 0 or not result:
            raise OSError(f"SHGetKnownFolderPath: 0x{status & 0xFFFFFFFF:08X}")
        return Path(ctypes.wstring_at(result))
    finally:
        if result:
            ctypes.windll.ole32.CoTaskMemFree(result)


def pick_folder(owner: int, start: str, title: str) -> str:
    ole = ctypes.windll.ole32
    shell = ctypes.windll.shell32
    initialized = ole.CoInitializeEx(None, 2)
    _check(initialized)
    dialog, folder, item, name = (ctypes.c_void_p() for _ in range(4))
    pointer = ctypes.POINTER(ctypes.c_void_p)
    item_id = _guid("43826D1E-E718-42EE-BC55-A1E261C37BFE")
    try:
        _check(ole.CoCreateInstance(
            ctypes.byref(_guid("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7")), None, 1,
            ctypes.byref(_guid("42F85136-DB7E-439C-85F1-E4075D135FC8")), ctypes.byref(dialog),
        ))
        options = wintypes.DWORD()
        _check(_call(dialog, 10, ctypes.c_long, [ctypes.POINTER(wintypes.DWORD)], ctypes.byref(options)))
        # Pick filesystem folders and show hidden items only in this dialog.
        _check(_call(dialog, 9, ctypes.c_long, [wintypes.DWORD], options.value | 0x20 | 0x40 | 0x10000000))
        _check(_call(dialog, 17, ctypes.c_long, [wintypes.LPCWSTR], title))
        if start and Path(start).is_dir() and shell.SHCreateItemFromParsingName(
            ctypes.c_wchar_p(start), None, ctypes.byref(item_id), ctypes.byref(folder)
        ) >= 0:
            _call(dialog, 12, ctypes.c_long, [ctypes.c_void_p], folder)
        result = _call(dialog, 3, ctypes.c_long, [wintypes.HWND], owner)
        if result & 0xFFFFFFFF == 0x800704C7:
            return ""
        _check(result)
        _check(_call(dialog, 20, ctypes.c_long, [pointer], ctypes.byref(item)))
        _check(_call(item, 5, ctypes.c_long, [wintypes.DWORD, pointer], 0x80058000, ctypes.byref(name)))
        return ctypes.wstring_at(name)
    finally:
        if name:
            ole.CoTaskMemFree(name)
        for interface in (item, folder, dialog):
            if interface:
                _call(interface, 2, wintypes.ULONG, [])
        ole.CoUninitialize()
