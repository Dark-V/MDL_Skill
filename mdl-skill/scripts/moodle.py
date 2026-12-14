"""Moodle Mobile REST client using only Python's standard library."""
from __future__ import annotations

import http.client
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import ssl
import tempfile
from contextlib import contextmanager
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

SITE_INFO = "core_webservice_get_site_info"
SERVICE = "moodle_mobile_app"
HIDDEN = "[hidden]"
PRIVATE = {"token", "wstoken", "privatetoken", "password", "sesskey", "autologin",
           "key", "access_token", "refresh_token", "userkey", "secret", "auth"}
PARAM = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
MOBILE_HEADERS = {
    "Origin": "http://localhost", "Referer": "http://localhost/",
    "X-Requested-With": "com.moodle.moodlemobile",
    "User-Agent": "MoodleMobile 5.1.1 (51100)",
}


class MoodleError(Exception):
    def __init__(self, code, message):
        super().__init__(f"{code} — {message}")
        self.code = code


def check_url(raw):
    if not raw or any(c.isspace() or ord(c) < 32 or c == "\\" for c in raw):
        raise ValueError("Проверьте адрес Moodle.")
    u = urlsplit(raw)
    if (u.scheme != "https" or not u.hostname or u.username is not None
            or u.password is not None or u.fragment or u.port == 0):
        raise ValueError("Нужен точный HTTPS-адрес Moodle без логина и фрагмента.")
    host = u.hostname.encode("idna").decode("ascii").lower()
    if not re.fullmatch(r"[a-z0-9.:-]+", host):
        raise ValueError("Проверьте домен Moodle.")
    if ":" in host:
        host = f"[{host}]"
    if u.port and u.port != 443:
        host += f":{u.port}"
    return "https://" + host, u


def site_root(raw):
    raw = raw.strip()
    origin, u = check_url(raw if "://" in raw else "https://" + raw)
    path = u.path.rstrip("/")
    for suffix in ("/login/index.php", "/my/index.php", "/index.php", "/my", "/login"):
        if path.lower().endswith(suffix):
            path = path[:-len(suffix)]
            break
    if (u.query or "?" in raw or "#" in raw
            or not re.fullmatch(r"(?:/[a-zA-Z0-9_~.-]+)*", path)
            or any(p in (".", "..") or p.lower().endswith(".php") for p in path.split("/"))):
        raise ValueError("Введите корень сайта, например campus.example.org/moodle.")
    return origin + path


def flatten(value, name=""):
    """Build PHP form keys for nested parameters, preserving zero and false."""
    if isinstance(value, (dict, list)):
        entries = value.items() if isinstance(value, dict) else enumerate(value)
        for key, child in entries:
            if not PARAM.fullmatch(str(key)) or (not name and "." in str(key)):
                raise ValueError("Недопустимое имя параметра.")
            yield from flatten(child, f"{name}[{key}]" if name else str(key))
    elif value is None:
        raise ValueError("Уберите необязательные параметры со значением null.")
    else:
        yield name, str(int(value) if isinstance(value, bool) else value)


def redact(value, token=""):
    if isinstance(value, dict):
        return {redact(k, token): HIDDEN if k.lower() in PRIVATE else redact(v, token)
                for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, token) for v in value]
    if isinstance(value, str):
        if token:
            value = value.replace(token, HIDDEN)
        value = re.sub(r"(?i)([?&](?:amp;)?(?:" + "|".join(PRIVATE) + r")=)[^&#\s<>\"']+",
                       r"\1" + HIDDEN, value)
        return re.sub(r"(?i)(/tokenpluginfile\.php/)[^/?\s]+", r"\1" + HIDDEN, value)
    return value


def file_target(site, raw_url, token):
    origin, u = check_url(raw_url.strip())
    if origin != "https://" + urlsplit(site).netloc:
        raise ValueError("Файл находится на другом сервере.")
    prefix = urlsplit(site).path
    path = u.path
    for part in (path, *(v for k, v in parse_qsl(u.query) if k == "file")):
        for _ in range(4):
            if "\\" in part or any(p in (".", "..") for p in part.split("/")):
                raise ValueError("Недопустимый путь к файлу.")
            decoded = unquote(part)
            if decoded == part:
                break
            part = decoded
        else:
            raise ValueError("Неоднозначный путь к файлу.")
    for suffix in ("/pluginfile.php", "/webservice/pluginfile.php"):
        base = prefix + suffix
        if path == base or path.startswith(base + "/"):
            path = prefix + "/webservice/pluginfile.php" + path[len(base):]
            break
    else:
        raise ValueError("Нужна ссылка pluginfile из выбранного Moodle.")
    params = [(k, v) for k, v in parse_qsl(u.query, keep_blank_values=True)
              if k.lower() not in PRIVATE]
    return quote(path, safe="/%:@!$&'()*+,;=-._~") + "?" + urlencode(params + [("token", token)])


@contextmanager
def atomic_file(path):
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            yield stream
        os.replace(temp, dest)
    finally:
        Path(temp).unlink(missing_ok=True)


class Moodle:
    def __init__(self, site, token="", mobile=True):
        self.site = site_root(site)
        self.token = token
        self.mobile = mobile
        self.info = None
        self.available = set()

    @contextmanager
    def request(self, target, body=None, content_type="application/x-www-form-urlencoded"):
        u = urlsplit(self.site)
        headers = {"Accept": "*/*", "User-Agent": "MDL-Skill/1"}
        if self.mobile:
            headers.update(MOBILE_HEADERS)
        if body is not None:
            headers["Content-Type"] = content_type
        conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=60,
                                           context=ssl.create_default_context())
        try:
            conn.request("GET" if body is None else "POST", target, body, headers)
            response = conn.getresponse()
            if 300 <= response.status < 400:
                raise MoodleError("redirect", "Проверьте конечный адрес Moodle в браузере.")
            if response.status != 200:
                raise MoodleError(f"HTTP {response.status}", "Проверьте адрес и права доступа.")
            yield response
        except (OSError, http.client.HTTPException):
            raise MoodleError("network", "Сбой соединения или TLS. Перед повтором записи проверьте состояние.") from None
        finally:
            conn.close()

    def decode(self, response):
        try:
            value = json.loads(response.read())
        except (ValueError, UnicodeError):
            raise MoodleError("invalidjson", "Сервер не вернул JSON. Проверьте адрес и способ входа.") from None
        if isinstance(value, dict) and (value.get("exception") or value.get("error") or value.get("errorcode")):
            code = str(value.get("errorcode", "moodle_error"))
            if not re.fullmatch(r"[a-zA-Z0-9_/-]{1,80}", code) or (self.token and self.token in code):
                code = "moodle_error"
            hint = {
                "invalidtoken": "Выполните login заново в локальном терминале.",
                "invalidlogin": "Проверьте логин и пароль на официальной странице Moodle.",
                "servicenotavailable": "Уточните доступ к мобильному сервису у администратора.",
                "webservice_access_exception": "Проверьте права пользователя и доступность функции.",
                "invalidparameter": "Сверьте поля со схемой функции на этом сервере.",
            }.get(code, "Сервер отклонил запрос. Проверьте условия и права доступа.")
            raise MoodleError(code, hint)
        return value

    def post(self, endpoint, data):
        target = urlsplit(self.site).path + endpoint
        with self.request(target, urlencode(list(flatten(data))).encode("ascii")) as r:
            return self.decode(r)

    def login(self, username, password, service=SERVICE):
        if not username or not password or not re.fullmatch(r"[a-zA-Z0-9_-]+", service):
            raise ValueError("Укажите логин, пароль и корректный идентификатор сервиса.")
        result = self.post("/login/token.php", {
            "username": username, "password": password, "service": service,
        })
        self.token = result.get("token") if isinstance(result, dict) else None
        return self.connect()

    def connect(self, expected_user=None):
        if not isinstance(self.token, str) or not self.token or any(c.isspace() for c in self.token):
            raise ValueError("Нет действительного токена. Повторите вход.")
        info = self.call(SITE_INFO)
        if not isinstance(info, dict) or not info.get("userid") or not info.get("siteurl"):
            raise ValueError("Moodle не подтвердил сайт и пользователя.")
        if site_root(info["siteurl"]) != self.site:
            raise ValueError("Адрес Moodle отличается от адреса профиля. Проверьте корневой URL.")
        if expected_user is not None and int(info["userid"]) != int(expected_user):
            raise ValueError("Другой пользователь Moodle. Повторите вход в нужный профиль.")
        self.info = info
        self.available = {f["name"] for f in info.get("functions", []) if f.get("name")}
        return info

    def call(self, function, params=None):
        if function != SITE_INFO and function not in self.available:
            raise MoodleError("unavailable", "Функция не объявлена для текущего пользователя.")
        if params is None:
            params = {}
        if not isinstance(params, dict) or any(
                k.lower() in {"wstoken", "wsfunction", "moodlewsrestformat", "wsusername", "wspassword"}
                or k.lower().startswith("moodlewssetting") for k in params):
            raise ValueError("Проверьте JSON. Параметры авторизации и маршрутизации задаёт клиент.")
        return self.post("/webservice/rest/server.php", {
            "wstoken": self.token, "wsfunction": function, "moodlewsrestformat": "json",
            "moodlewssettingfilter": True, "moodlewssettingfileurl": True, **params,
        })

    def download(self, url, dest, expected_size=None):
        if self.info is None or self.info.get("downloadfiles") == 0:
            raise ValueError("Скачивание файлов недоступно.")
        target = file_target(self.site, url, self.token)
        with self.request(target) as response:
            mime = response.getheader("Content-Type", "").split(";")[0].lower()
            if "json" in mime and not urlsplit(url).path.lower().endswith(".json"):
                self.decode(response)
                raise ValueError("Получен JSON вместо файла.")
            if mime == "text/html" and not urlsplit(url).path.lower().endswith((".htm", ".html")):
                raise ValueError("Получен HTML вместо файла. Проверьте вход и адрес.")
            total = 0
            limit = response.getheader("Content-Length")
            with atomic_file(dest) as target_file:
                while chunk := response.read(65536):
                    total += target_file.write(chunk)
                if (expected_size is not None and expected_size != total) or (limit and int(limit) != total):
                    raise ValueError("Размер файла отличается от ожидаемого.")
        return {"saved": str(dest), "bytes": total, "content_type": mime}

    def upload(self, path, itemid=0):
        if self.info is None or self.info.get("uploadfiles") == 0:
            raise ValueError("Загрузка файлов недоступна.")
        path = Path(path)
        if itemid < 0 or any(c in path.name for c in '"\r\n\\'):
            raise ValueError("Проверьте имя файла и номер черновика.")
        boundary = secrets.token_hex(24)
        parts = []
        for field, value in (("token", self.token), ("itemid", itemid), ("filepath", "/")):
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'.encode())
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="file_1"; '
                      f'filename="{path.name}"\r\nContent-Type: {mime}\r\n\r\n').encode())
        parts.extend((path.read_bytes(), f"\r\n--{boundary}--\r\n".encode()))
        with self.request(urlsplit(self.site).path + "/webservice/upload.php", b"".join(parts),
                          f"multipart/form-data; boundary={boundary}") as r:
            files = self.decode(r)
        if not isinstance(files, list) or not files or any(
                not isinstance(f, dict) or f.get("error") or f.get("errortype") or not f.get("itemid") for f in files):
            raise MoodleError("upload", "Проверьте ограничения и состояние черновика на сайте.")
        return files
