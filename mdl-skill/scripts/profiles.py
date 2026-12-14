"""Локальные профили Moodle; данные авторизации не хранятся в проекте."""

from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import re
import stat
import tempfile

DEFAULT_PROFILE = "default"
_WINDOWS = os.name == "nt"
_SOURCE_ROOT = Path(__file__).resolve().parents[2]
_SUFFIX = ".profile"
_MAX_BYTES = 4 * 1024 * 1024
_RESERVED = {"con", "prn", "aux", "nul", "conin$", "conout$"}
_RESERVED.update(f"{prefix}{number}" for prefix in ("com", "lpt") for number in range(1, 10))


def validate_name(name: str) -> str:
    """Проверить имя и вернуть его в нижнем регистре."""
    if not isinstance(name, str) or not re.fullmatch(
        r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,62}[A-Za-z0-9_-])?", name
    ):
        raise ValueError(
            "Имя профиля: от 1 до 64 латинских букв, цифр, точек, дефисов "
            "или подчёркиваний; первый символ — буква или цифра, последний — не точка."
        )
    name = name.lower()
    if name.split(".", 1)[0] in _RESERVED:
        raise ValueError("Это имя профиля зарезервировано системой. Выберите другое.")
    return name


def _storage_root() -> Path:
    base = os.environ.get("LOCALAPPDATA" if _WINDOWS else "XDG_CONFIG_HOME")
    if _WINDOWS and not base:
        raise ValueError("Не задан LOCALAPPDATA: невозможно найти каталог профилей.")
    try:
        if _WINDOWS:
            root = Path(base) / "MDL_Skill"
        else:
            root = (Path(base) if base else Path.home() / ".config") / "mdl-skill"
    except (OSError, RuntimeError, ValueError):
        raise ValueError("Не удалось определить каталог профилей.") from None
    if not root.is_absolute():
        raise ValueError("Каталог профилей должен иметь абсолютный путь.")
    try:
        resolved = root.resolve()
    except (OSError, RuntimeError, ValueError):
        raise ValueError("Не удалось определить каталог профилей.") from None
    if resolved == _SOURCE_ROOT or _SOURCE_ROOT in resolved.parents:
        raise ValueError("Каталог профилей должен находиться вне репозитория.")
    return root


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & 0x400
    )


def _directory(create: bool = False) -> Path:
    root = _storage_root()
    try:
        if create:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            info = root.lstat()
        except FileNotFoundError:
            return root
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("Каталог профилей должен быть обычным каталогом, без ссылки.")
        if not _WINDOWS:
            root.chmod(0o700)
    except OSError:
        raise ValueError("Не удалось открыть каталог профилей. Проверьте права доступа.") from None
    return root


def _regular_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if _is_link(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Файл профиля должен быть обычным файлом, без ссылок.")
    return True


def _dpapi(data: bytes, decrypt: bool = False) -> bytes:
    """DPAPI текущего пользователя, без флага CRYPTPROTECT_LOCAL_MACHINE."""
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    output = Blob()
    kernel = None
    try:
        crypt = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        buffer = ctypes.create_string_buffer(data)
        source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
        function = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
        function.argtypes = [
            ctypes.POINTER(Blob), ctypes.c_void_p if decrypt else wintypes.LPCWSTR,
            ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
            wintypes.DWORD, ctypes.POINTER(Blob),
        ]
        function.restype = wintypes.BOOL
        description = None if decrypt else "MDL Skill profile"
        if not function(ctypes.byref(source), description, None, None, None, 1, ctypes.byref(output)):
            raise OSError("DPAPI")
        return ctypes.string_at(output.data, output.size)
    except (OSError, AttributeError, ctypes.ArgumentError):
        action = "расшифровать" if decrypt else "зашифровать"
        raise ValueError(
            f"Не удалось {action} профиль через DPAPI текущего пользователя. "
            "Для восстановления доступа выполните вход заново."
        ) from None
    finally:
        if output.data and kernel is not None:
            kernel.LocalFree(ctypes.cast(output.data, ctypes.c_void_p))


def _serialize(data: dict) -> bytes:
    if not isinstance(data, dict):
        raise ValueError("Данные профиля должны быть словарём.")
    try:
        def check_keys(value):
            if isinstance(value, dict):
                if not all(isinstance(key, str) for key in value):
                    raise ValueError
                for item in value.values():
                    check_keys(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    check_keys(item)

        check_keys(data)
        payload = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(payload) > _MAX_BYTES:
            raise ValueError
        return payload
    except (ValueError, TypeError, RecursionError, UnicodeError, OverflowError):
        raise ValueError("Данные профиля не подходят для сохранения в JSON или слишком велики.") from None


def load_profile(name: str = DEFAULT_PROFILE) -> dict:
    name = validate_name(name)
    path = _directory() / (name + _SUFFIX)
    try:
        if not _regular_file(path):
            raise ValueError("Профиль не найден. Сначала выполните вход и сохраните профиль.")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("Файл профиля должен быть обычным файлом, без ссылок.")
            if not _WINDOWS:
                os.fchmod(stream.fileno(), 0o600)
            payload = stream.read(_MAX_BYTES + 65537)
        if len(payload) > _MAX_BYTES + 65536:
            raise ValueError("Файл профиля слишком велик. Выполните вход заново.")
    except OSError:
        raise ValueError("Не удалось прочитать профиль. Проверьте права доступа.") from None
    if _WINDOWS:
        payload = _dpapi(payload, decrypt=True)
    try:
        def reject_constant(_):
            raise ValueError

        data = json.loads(payload.decode("utf-8"), parse_constant=reject_constant)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("Файл профиля повреждён. Выполните вход заново.") from None


def save_profile(name: str, data: dict) -> None:
    name = validate_name(name)
    payload = _serialize(data)
    if _WINDOWS:
        payload = _dpapi(payload)
    root = _directory(create=True)
    path = root / (name + _SUFFIX)
    temporary = None
    try:
        _regular_file(path)
        descriptor, filename = tempfile.mkstemp(prefix=".profile-", suffix=".tmp", dir=root)
        temporary = Path(filename)
        with os.fdopen(descriptor, "wb") as stream:
            if not _WINDOWS:
                os.fchmod(stream.fileno(), 0o600)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    except OSError:
        raise ValueError("Не удалось сохранить профиль. Проверьте права доступа и свободное место.") from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def delete_profile(name: str) -> None:
    name = validate_name(name)
    path = _directory() / (name + _SUFFIX)
    try:
        if not _regular_file(path):
            raise ValueError("Профиль не найден. Удалять нечего.")
        path.unlink()
    except OSError:
        raise ValueError("Не удалось удалить локальный профиль. Проверьте права доступа.") from None


def list_profiles() -> list[str]:
    root = _directory()
    try:
        if not root.exists():
            return []
        result = []
        for path in root.iterdir():
            if path.suffix != _SUFFIX:
                continue
            try:
                name = validate_name(path.stem)
                if name == path.stem and _regular_file(path):
                    result.append(name)
            except ValueError:
                continue
        return sorted(result)
    except OSError:
        raise ValueError("Не удалось получить список локальных профилей.") from None
