#!/usr/bin/env python3
"""Command-line entry point for MDL_Skill. Use --help for the available operations."""
from __future__ import annotations

import argparse
import getpass
import json
from pathlib import Path
import sys
import warnings

from moodle import Moodle, MoodleError, SERVICE, SITE_INFO, atomic_file, redact, site_root
from profiles import delete_profile, list_profiles, load_profile, save_profile, validate_name

# Some view calls record events. Even get_attempt_data, get_attempt_summary
# and get_attempt_access_information may process an expired quiz attempt.
READ = frozenset("""
core_webservice_get_site_info core_enrol_get_users_courses core_course_get_contents
core_course_get_courses_by_field core_course_get_course_module
core_completion_get_activities_completion_status core_completion_get_course_completion_status
gradereport_user_get_grade_items gradereport_overview_get_course_grades
core_calendar_get_calendar_upcoming_view core_calendar_get_action_events_by_timesort
core_calendar_get_action_events_by_course core_calendar_get_action_events_by_courses
core_calendar_get_calendar_events core_calendar_get_calendar_monthly_view
core_user_get_user_preferences core_user_get_private_files_info core_user_get_users_by_field
core_message_get_unread_conversation_counts core_message_get_unread_conversations_count
core_message_get_unread_notification_count core_message_get_conversations
core_group_get_course_user_groups core_files_get_files core_course_get_course_module_by_instance
mod_assign_get_assignments mod_assign_get_submission_status
mod_quiz_get_quizzes_by_courses mod_quiz_get_quiz_access_information
mod_quiz_get_user_attempts mod_quiz_get_user_best_grade mod_quiz_get_attempt_review
mod_resource_get_resources_by_courses mod_folder_get_folders_by_courses
mod_page_get_pages_by_courses mod_url_get_urls_by_courses mod_book_get_books_by_courses
mod_forum_get_forums_by_courses mod_forum_get_forum_discussions mod_forum_get_discussion_posts
mod_forum_can_add_discussion mod_forum_get_forum_access_information
mod_glossary_get_glossaries_by_courses mod_glossary_get_entries_by_letter
mod_h5pactivity_get_h5pactivities_by_courses mod_h5pactivity_get_attempts
mod_h5pactivity_get_user_attempts mod_h5pactivity_get_results
mod_scorm_get_scorms_by_courses mod_scorm_get_scorm_user_data mod_scorm_get_scorm_sco_tracks
mod_scorm_get_scorm_access_information mod_scorm_get_scorm_attempt_count mod_scorm_get_scorm_scoes
mod_lesson_get_lessons_by_courses mod_feedback_get_feedbacks_by_courses
""".split())


def summary(api):
    info = api.info
    return {"site": api.site, "userid": info["userid"], "release": info.get("release"),
            "version": info.get("version"), "functions": len(api.available),
            "downloadfiles": info.get("downloadfiles"), "uploadfiles": info.get("uploadfiles")}


def authenticate(args):
    name = validate_name(args.profile)
    if not sys.stdin.isatty():
        raise ValueError("Для входа нужен интерактивный терминал на компьютере пользователя.")
    site = site_root(args.site or input("Домен или корневой URL Moodle: "))
    print(f"Адрес входа — {site}", file=sys.stderr)
    print("Если адрес неверен, нажмите Ctrl+C.", file=sys.stderr)
    api = Moodle(site, mobile=not args.plain)
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        if args.token:
            api.token = getpass.getpass("Токен Moodle (скрытый ввод): ").strip()
            api.connect()
        else:
            username = input("Логин Moodle: ").strip()
            api.login(username, getpass.getpass("Пароль Moodle (скрытый ввод): "), args.service)
    save_profile(name, {"site": api.site, "token": api.token, "mobile": api.mobile,
                        "userid": api.info["userid"], "service": args.service})
    return {"profile": name, **summary(api)}


def read_json(path):
    try:
        text = sys.stdin.read() if str(path) == "-" else Path(path).read_text(encoding="utf-8-sig")
        value = json.loads(text)
    except (ValueError, UnicodeError):
        raise ValueError("Ожидается JSON в кодировке UTF-8.") from None
    if not isinstance(value, dict):
        raise ValueError("Параметры должны быть объектом JSON.")
    return value


def contents(api, courseid):
    def get(options):
        return api.call("core_course_get_contents", {"courseid": courseid, "options": options})
    try:
        return {"sections": get([]), "partial": False}
    except MoodleError as exc:
        if exc.code != "invalidresponse":
            raise
    sections = get([{"name": "excludecontents", "value": "1"}])
    issues = []
    for i, section in enumerate(sections):
        number = section.get("section")
        if number is None:
            issues.append({"sectionid": section.get("id"), "error": "missing_section_number"})
            continue
        try:
            full = get([{"name": "sectionnumber", "value": str(number)}])
            found = next((s for s in full if s.get("id") == section.get("id")), None)
            if found is not None:
                sections[i] = found
            else:
                issues.append({"section": number, "error": "missing_section"})
        except MoodleError as exc:
            if exc.code not in ("invalidresponse", "unavailable", "webservice_access_exception"):
                raise
            issues.append({"section": number, "error": exc.code})
    return {"sections": sections, "partial": bool(issues), "issues": issues}


def operation(api, args):
    command = args.command
    uid = api.info["userid"]
    if command == "status":
        return summary(api)
    if command == "functions":
        return sorted(f for f in api.available if args.filter.lower() in f.lower())
    if command == "courses":
        rows = api.call("core_enrol_get_users_courses", {"userid": uid})
        fields = ("id", "fullname", "shortname", "progress", "enablecompletion",
                  "completed", "startdate", "enddate", "hidden")
        return [{k: row.get(k) for k in fields} for row in rows
                if args.filter.casefold() in (row["fullname"] + " " + row.get("shortname", "")).casefold()]
    if command == "course":
        return contents(api, args.courseid)
    if command == "grades":
        if args.courseid is None:
            return api.call("gradereport_overview_get_course_grades", {"userid": uid})
        return api.call("gradereport_user_get_grade_items", {"courseid": args.courseid, "userid": uid})
    if command == "progress":
        result = {}
        for label, func in (("activities", "core_completion_get_activities_completion_status"),
                            ("course", "core_completion_get_course_completion_status")):
            try:
                result[label] = api.call(func, {"courseid": args.courseid, "userid": uid})
            except MoodleError as exc:
                if exc.code in ("invalidtoken", "network", "redirect"):
                    raise
                result[label] = {"unavailable": exc.code}
        return result
    if command == "upcoming":
        return api.call("core_calendar_get_calendar_upcoming_view")
    if command in ("assignments", "quizzes"):
        func = "mod_assign_get_assignments" if command == "assignments" else "mod_quiz_get_quizzes_by_courses"
        return api.call(func, {"courseids": [args.courseid]})
    if command == "submission":
        return api.call("mod_assign_get_submission_status", {"assignid": args.assignid, "userid": uid})
    if command == "attempts":
        return api.call("mod_quiz_get_user_attempts",
                        {"quizid": args.quizid, "userid": uid, "status": "all", "includepreviews": 0})
    if command == "download":
        url = args.url_file.read_text(encoding="utf-8-sig").strip()
        if args.dest.exists() and not args.replace:
            raise ValueError("Файл существует. Выберите другое имя или укажите --replace.")
        return api.download(url, args.dest, args.size)
    if command == "upload":
        return api.upload(args.file, args.itemid)
    if command == "call":
        if args.function == SITE_INFO:
            return api.info
        return api.call(args.function, read_json(args.params_file) if args.params_file else {})
    raise ValueError("Неизвестная операция.")


def run(args):
    name = validate_name(args.profile)
    if args.command == "login":
        return authenticate(args)
    if args.command == "profiles":
        return list_profiles()
    if args.command == "logout":
        delete_profile(name)
        return {"removed_local_profile": name}
    if args.command == "upload" or (args.command == "call" and args.function not in READ):
        if not args.write:
            raise ValueError("Операция вне списка чтения. Проверьте её назначение и разрешение до --write.")
    profile = load_profile(name)
    api = Moodle(profile["site"], profile["token"], profile["mobile"])
    api.connect(profile["userid"])
    return redact(operation(api, args), api.token)


def parser():
    cli = argparse.ArgumentParser(description="MDL_Skill — Moodle Mobile REST")
    cli.add_argument("--profile", default="default", help="имя локального профиля")
    sub = cli.add_subparsers(dest="command", required=True)
    login = sub.add_parser("login", help="интерактивный вход или обновление профиля")
    login.add_argument("--site", help="домен или корень Moodle с подпапкой")
    login.add_argument("--service", default=SERVICE, help="имя сервиса для входа по паролю")
    login.add_argument("--token", action="store_true", help="спросить готовый токен скрытым вводом")
    login.add_argument("--plain", action="store_true", help="без заголовков мобильного приложения")
    sub.add_parser("profiles", help="имена локальных профилей")
    sub.add_parser("logout", help="удалить только выбранный локальный профиль")

    def query(command, help_text):
        child = sub.add_parser(command, help=help_text, allow_abbrev=False)
        child.add_argument("--output", type=Path, help="сохранить JSON в UTF-8")
        return child

    query("status", "проверить подключение и текущего пользователя")
    query("functions", "найти доступные функции").add_argument("filter", nargs="?", default="")
    query("courses", "мои курсы и прогресс").add_argument("filter", nargs="?", default="")
    query("upcoming", "ближайшие события календаря")
    query("grades", "оценки в курсе или итоговые по всем").add_argument("courseid", nargs="?", type=int)
    for cmd, help_text in (("course", "разделы и материалы"), ("progress", "условия и прогресс"),
                           ("assignments", "задания и сроки"), ("quizzes", "тесты и ограничения")):
        query(cmd, help_text).add_argument("courseid", type=int)
    query("submission", "состояние задания").add_argument("assignid", type=int)
    query("attempts", "мои попытки теста").add_argument("quizid", type=int)
    dl = sub.add_parser("download", help="скачать файл Moodle")
    dl.add_argument("--url-file", required=True, type=Path)
    dl.add_argument("--output", required=True, type=Path, dest="dest")
    dl.add_argument("--size", type=int, help="размер в байтах из метаданных")
    dl.add_argument("--replace", action="store_true")
    upload = query("upload", "загрузить в область черновиков")
    upload.add_argument("file", type=Path)
    upload.add_argument("--itemid", type=int, default=0)
    call = query("call", "функция сервиса с JSON-параметрами")
    call.add_argument("function")
    call.add_argument("--params-file", help="путь к JSON или - для stdin")
    for child in (upload, call):
        child.add_argument("--write", action="store_true", help="разрешить этот вызов вне списка чтения")
    return cli


def main():
    args = parser().parse_args()
    try:
        result = run(args)
        output = getattr(args, "output", None)
        if output:
            with atomic_file(output) as f:
                f.write((json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode())
            result = {"saved": str(output)}
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (KeyboardInterrupt, EOFError, getpass.GetPassWarning):
        print("Ввод прерван или скрытый ввод недоступен.", file=sys.stderr)
        return 1
    except (OSError, KeyError, TypeError, UnicodeError):
        print("Проверьте доступ к файлу, формат ответа и локальный профиль.", file=sys.stderr)
        return 1
    except (MoodleError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())
