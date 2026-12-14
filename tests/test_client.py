"""Offline tests for the CLI and the Moodle Mobile REST transport."""

import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit


with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "mdl-skill" / "scripts"), *sys.path]):
    import mdl
    import moodle


SITE = "https://example.org/campus"
TOKEN = "sample-value"
INFO = {"userid": 7, "siteurl": SITE, "functions": [{"name": "core_course_get_contents"}]}


def response(data, status=200):
    stream = io.BytesIO(data if isinstance(data, bytes) else json.dumps(data).encode())
    stream.status = status
    stream.getheader = lambda key, default=None: default
    return stream


class ParametersTests(unittest.TestCase):
    def test_normalize_site_and_preserve_installation_directory(self):
        for site in ("example.org/campus/", "https://EXAMPLE.org:443/campus/my/",
                     SITE + "/login/index.php", SITE + "/my/index.php"):
            self.assertEqual(moodle.site_root(site), SITE)
        self.assertEqual(moodle.site_root("example.org:8443"), "https://example.org:8443")
        for site in ("http://example.org", "https://student@example.org", SITE + "/../other",
                     SITE + "/course/view.php?id=2", SITE + "#fragment"):
            with self.subTest(site=site), self.assertRaises(ValueError):
                moodle.site_root(site)

    def test_only_site_files_receive_current_token(self):
        for endpoint in ("/pluginfile.php", "/webservice/pluginfile.php"):
            url = SITE + endpoint + "/1/notes%20A.pdf?token=old&forcedownload=1&wstoken=old"
            target = urlsplit(moodle.file_target(SITE, url, TOKEN))
            self.assertEqual(target.path, "/campus/webservice/pluginfile.php/1/notes%20A.pdf")
            self.assertEqual(parse_qs(target.query), {"forcedownload": ["1"], "token": [TOKEN]})
        for url in ("https://other.example.org/campus/pluginfile.php/1",
                    "https://example.org:8443/campus/pluginfile.php/1",
                    "https://example.org/pluginfile.php/1", SITE + "/index.php",
                    SITE + "/pluginfile.php/%252e%252e/other",
                    SITE + "/pluginfile.php?file=%2F..%2Fother"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                moodle.file_target(SITE, url, TOKEN)

    def test_redact_nested_values_urls_and_html(self):
        data = {"notes": [TOKEN, {"PrivateToken": "first"}, SITE + "/?token=second&amp;sesskey=third",
                          SITE + "/tokenpluginfile.php/fourth/path"], "title": "Sample"}
        clean = moodle.redact(data, TOKEN)
        self.assertEqual(clean["title"], "Sample")
        for secret in (TOKEN, "first", "second", "third", "fourth"):
            self.assertNotIn(secret, json.dumps(clean))

    def test_non_ascii_file_names_and_existing_percent_escapes(self):
        target = moodle.file_target(SITE, SITE + "/pluginfile.php/1/А%20Б.pdf", TOKEN)
        self.assertIn("/1/%D0%90%20%D0%91.pdf?", target)


class ClientTests(unittest.TestCase):
    def setUp(self):
        def replace(obj, name):
            patcher = patch.object(obj, name)
            self.addCleanup(patcher.stop)
            return patcher.start()

        self.connection = replace(moodle.http.client, "HTTPSConnection").return_value
        replace(moodle.ssl, "create_default_context")
        self.load = replace(mdl, "load_profile")
        self.save = replace(mdl, "save_profile")
        self.api = moodle.Moodle(SITE, TOKEN)
        self.cli = mdl.parser()

    def test_post_nested_php_parameters(self):
        self.connection.getresponse.side_effect = [response(INFO), response([])]
        self.api.connect(7)
        self.api.call("core_course_get_contents", {"courseid": 3, "options": [
            {"name": "sectionnumber", "value": 0}, {"name": "excludecontents", "value": False}]})
        method, target, body, headers = self.connection.request.call_args.args
        self.assertEqual((method, target), ("POST", "/campus/webservice/rest/server.php"))
        self.assertEqual(headers["Content-Type"], "application/x-www-form-urlencoded")
        fields = parse_qs(body.decode())
        self.assertEqual(fields["wstoken"], [TOKEN])
        self.assertEqual(fields["wsfunction"], ["core_course_get_contents"])
        self.assertEqual(fields["moodlewsrestformat"], ["json"])
        self.assertEqual(fields["options[0][value]"], ["0"])
        self.assertEqual(fields["options[1][value]"], ["0"])

    def test_reject_route_overrides_and_undeclared_functions(self):
        for key in ("wstoken", "wsfunction", "moodlewssettingfileurl", "options[0]"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.api.call(moodle.SITE_INFO, {key: "x"})
        with self.assertRaisesRegex(moodle.MoodleError, "unavailable"):
            self.api.call("unknown_function")
        self.connection.request.assert_not_called()

    def test_redirect_is_not_followed(self):
        self.connection.getresponse.return_value = response({}, 307)
        with self.assertRaisesRegex(moodle.MoodleError, "redirect"):
            self.api.connect()
        self.connection.request.assert_called_once()
        self.connection.close.assert_called_once()

    def test_wrong_user_or_site_stops_before_operation(self):
        self.load.return_value = {"site": SITE, "token": TOKEN, "mobile": True, "userid": 7}
        for change in ({"userid": 8}, {"siteurl": "https://other.example.org"}):
            self.connection.request.reset_mock()
            self.connection.getresponse.return_value = response({**INFO, **change})
            with self.assertRaises(ValueError):
                mdl.run(self.cli.parse_args(["course", "3"]))
            self.connection.request.assert_called_once()

    def login(self):
        with patch.object(sys, "stdin"), patch.object(sys, "stderr", io.StringIO()), \
                patch("builtins.input", return_value="sample"), patch.object(mdl.getpass, "getpass", return_value="demo"):
            return mdl.run(self.cli.parse_args(["--profile", "demo", "login", "--site", SITE]))

    def test_login_saves_only_validated_token_and_no_password(self):
        self.connection.getresponse.side_effect = [response({"token": TOKEN}), response(INFO)]
        result = self.login()
        self.assertNotIn(TOKEN, json.dumps(result))
        self.save.assert_called_once_with("demo", {"site": SITE, "token": TOKEN, "userid": 7,
                                                  "service": "moodle_mobile_app", "mobile": True})
        method, target, body, _ = self.connection.request.call_args_list[0].args
        self.assertEqual((method, target), ("POST", "/campus/login/token.php"))
        self.assertEqual(parse_qs(body.decode()), {"username": ["sample"], "password": ["demo"],
                                                  "service": ["moodle_mobile_app"]})

    def test_failed_validation_preserves_existing_profile_and_hides_server_message(self):
        self.connection.getresponse.side_effect = [
            response({"token": TOKEN}), response({"errorcode": "invalidtoken", "message": TOKEN})]
        with self.assertRaisesRegex(moodle.MoodleError, "invalidtoken") as error:
            self.login()
        self.assertNotIn(TOKEN, str(error.exception))
        self.save.assert_not_called()

    def test_unapproved_actions_stop_before_loading_profile(self):
        for args in (["upload", "notes.pdf"], ["call", "mod_quiz_start_attempt"],
                     ["call", "mod_quiz_get_attempt_access_information"],
                     ["call", "mod_quiz_get_attempt_data"], ["call", "mod_quiz_get_attempt_summary"],
                     ["call", "mod_page_view_page"], ["call", "unknown_function"]):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "--write"):
                mdl.run(self.cli.parse_args(args))
        self.load.assert_not_called()
        self.connection.request.assert_not_called()

    def test_invalidresponse_keeps_overview_for_missing_section(self):
        api = Mock()
        sections = [{"id": 11, "section": 0}, {"id": 15, "section": 2}]
        complete = {**sections[0], "modules": [{"id": 31}]}
        failure = moodle.MoodleError("invalidresponse", "sample")
        api.call.side_effect = [failure, sections, [complete], failure]
        result = mdl.contents(api, 3)
        self.assertEqual(result["sections"], [complete, {"id": 15, "section": 2}])
        self.assertTrue(result["partial"])
        self.assertEqual(result["issues"], [{"section": 2, "error": "invalidresponse"}])
        self.assertEqual(api.call.call_args.args[1]["options"], [{"name": "sectionnumber", "value": "2"}])

    def test_incomplete_download_preserves_existing_file(self):
        self.api.info = INFO
        self.connection.getresponse.return_value = response(b"short")
        with tempfile.TemporaryDirectory() as folder:
            dest = Path(folder) / "notes.pdf"
            dest.write_bytes(b"original")
            with self.assertRaises(ValueError):
                self.api.download(SITE + "/pluginfile.php/1/notes.pdf", dest, 10)
            self.assertEqual(dest.read_bytes(), b"original")
            self.assertEqual(list(dest.parent.iterdir()), [dest])

    def test_upload_sends_a_draft_once_and_does_not_submit(self):
        self.load.return_value = {"site": SITE, "token": TOKEN, "mobile": True, "userid": 7}
        self.connection.getresponse.side_effect = [
            response({**INFO, "uploadfiles": 1}),
            response([{"itemid": 81, "filename": "notes.txt"}]),
        ]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "notes.txt"
            path.write_bytes(b"test document")
            result = mdl.run(self.cli.parse_args(["upload", str(path), "--write"]))
        self.assertEqual(result[0]["itemid"], 81)
        self.assertEqual(self.connection.request.call_count, 2)
        method, target, body, headers = self.connection.request.call_args.args
        self.assertEqual((method, target), ("POST", "/campus/webservice/upload.php"))
        self.assertIn("multipart/form-data", headers["Content-Type"])
        self.assertIn(b'filename="notes.txt"', body)
        self.assertIn(b"test document", body)

    def test_no_retry_after_uncertain_write(self):
        self.load.return_value = {"site": SITE, "token": TOKEN, "mobile": True, "userid": 7}
        func = "mod_page_view_page"
        self.connection.getresponse.side_effect = [
            response({**INFO, "functions": [{"name": func}]}), TimeoutError(),
        ]
        with patch.object(sys, "stdin", io.StringIO('{"pageid": 4}')):
            with self.assertRaisesRegex(moodle.MoodleError, "network"):
                mdl.run(self.cli.parse_args(["call", func, "--params-file", "-", "--write"]))
        self.assertEqual(self.connection.request.call_count, 2)


if __name__ == "__main__":
    unittest.main()
