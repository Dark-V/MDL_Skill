"""Проверки хранилища профилей только в отдельном временном каталоге."""

import importlib.util
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock


_SCRIPT = Path(__file__).resolve().parents[1] / "mdl-skill" / "scripts" / "profiles.py"
_SPEC = importlib.util.spec_from_file_location("mdl_profile_storage_tests", _SCRIPT)
profiles = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(profiles)


class ProfileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="mdl-profiles-test-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.root = self.directory / "profiles"
        patcher = mock.patch.object(profiles, "_storage_root", return_value=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sample = {
            "site": "https://example.invalid",
            "token": "test-only-value",
            "userid": 17,
            "service": "test-service",
            "mobile": True,
            "extra": {"label": "Проверка", "items": [1, False, None]},
        }

    def test_round_trip_preserves_all_fields_and_default_name(self):
        profiles.save_profile("default", self.sample)
        self.assertEqual(profiles.load_profile(), self.sample)
        self.assertEqual(profiles.list_profiles(), ["default"])

    def test_normalizes_case_and_keeps_one_current_file(self):
        profiles.save_profile("Work", self.sample)
        changed = dict(self.sample, userid=18)
        profiles.save_profile("WORK", changed)
        self.assertEqual(profiles.load_profile("work"), changed)
        self.assertEqual([path.name for path in self.root.iterdir()], ["work.profile"])

    def test_missing_profile_explains_first_login_without_creating_directory(self):
        with self.assertRaisesRegex(ValueError, "Сначала выполните вход"):
            profiles.load_profile("default")
        self.assertFalse(self.root.exists())
        self.assertEqual(profiles.list_profiles(), [])
        self.assertFalse(self.root.exists())

    def test_delete_removes_only_selected_local_profile(self):
        profiles.save_profile("one", self.sample)
        profiles.save_profile("two", self.sample)
        unrelated = self.root / "unrelated.txt"
        unrelated.write_text("keep", encoding="utf-8")
        profiles.delete_profile("ONE")
        self.assertEqual(profiles.list_profiles(), ["two"])
        self.assertEqual(profiles.load_profile("two"), self.sample)
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "keep")
        with self.assertRaisesRegex(ValueError, "Удалять нечего"):
            profiles.delete_profile("one")

    def test_listing_ignores_temporary_and_invalid_files(self):
        profiles.save_profile("z", self.sample)
        profiles.save_profile("a", self.sample)
        for name in (".profile-test.tmp", "con.profile", "UPPER.profile", "other.json"):
            (self.root / name).write_bytes(b"not a profile")
        (self.root / "directory.profile").mkdir()
        self.assertEqual(profiles.list_profiles(), ["a", "z"])

    def test_failed_atomic_replace_preserves_previous_file_and_cleans_temporary(self):
        profiles.save_profile("default", self.sample)
        before = (self.root / "default.profile").read_bytes()
        with mock.patch.object(profiles.os, "replace", side_effect=OSError(self.sample["token"])):
            with self.assertRaises(ValueError) as caught:
                profiles.save_profile("default", dict(self.sample, userid=99))
        self.assertNotIn(self.sample["token"], str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertEqual((self.root / "default.profile").read_bytes(), before)
        self.assertEqual(profiles.load_profile(), self.sample)
        self.assertEqual([path.name for path in self.root.iterdir()], ["default.profile"])

    def test_invalid_data_does_not_create_files_or_expose_values(self):
        cycle = {}
        cycle["cycle"] = cycle
        for data in ([], {"value": object()}, {"value": float("nan")}, {17: "value"}, cycle):
            with self.subTest(data_type=type(data).__name__):
                with self.assertRaises(ValueError):
                    profiles.save_profile("default", data)
        self.assertFalse(self.root.exists())

    def test_corrupt_profile_error_does_not_expose_file_content(self):
        self.root.mkdir()
        (self.root / "default.profile").write_bytes(self.sample["token"].encode())
        with self.assertRaises(ValueError) as caught:
            profiles.load_profile()
        self.assertNotIn(self.sample["token"], str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    def test_invalid_json_shape_and_constants_are_rejected(self):
        self.root.mkdir()
        for data in (b"[]", b'{"value": NaN}', b'{"value": Infinity}'):
            encoded = profiles._dpapi(data) if profiles._WINDOWS else data
            (self.root / "default.profile").write_bytes(encoded)
            with self.assertRaisesRegex(ValueError, "повреждён"):
                profiles.load_profile()

    def test_directory_must_be_a_directory(self):
        self.root.write_bytes(b"not a directory")
        with self.assertRaises(ValueError):
            profiles.save_profile("default", self.sample)
        self.assertEqual(self.root.read_bytes(), b"not a directory")

    def test_profile_symlink_cannot_read_overwrite_or_delete_target(self):
        target = self.directory / "target.txt"
        target.write_bytes(b"keep")
        self.root.mkdir()
        link = self.root / "default.profile"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("Создание символических ссылок недоступно.")
        for action in (profiles.load_profile, profiles.delete_profile):
            with self.assertRaises(ValueError):
                action("default")
        with self.assertRaises(ValueError):
            profiles.save_profile("default", self.sample)
        self.assertEqual(profiles.list_profiles(), [])
        self.assertEqual(target.read_bytes(), b"keep")

    def test_profile_hard_link_is_rejected(self):
        target = self.directory / "target.txt"
        target.write_bytes(b"keep")
        self.root.mkdir()
        try:
            os.link(target, self.root / "default.profile")
        except (OSError, NotImplementedError):
            self.skipTest("Создание жёстких ссылок недоступно.")
        with self.assertRaises(ValueError):
            profiles.load_profile()
        with self.assertRaises(ValueError):
            profiles.save_profile("default", self.sample)
        self.assertEqual(target.read_bytes(), b"keep")

    @unittest.skipUnless(os.name == "nt", "DPAPI доступен в Windows.")
    def test_windows_encrypts_entire_profile_and_dpapi_round_trips(self):
        profiles.save_profile("default", self.sample)
        ciphertext = (self.root / "default.profile").read_bytes()
        for field in ("site", "token", self.sample["token"], self.sample["site"]):
            self.assertNotIn(field.encode(), ciphertext)
        self.assertEqual(json.loads(profiles._dpapi(ciphertext, decrypt=True)), self.sample)

    @unittest.skipIf(os.name == "nt", "Права POSIX проверяются на POSIX.")
    def test_posix_permissions_and_existing_permissions_are_tightened(self):
        profiles.save_profile("default", self.sample)
        path = self.root / "default.profile"
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.root.chmod(0o755)
        path.chmod(0o644)
        self.assertEqual(profiles.load_profile(), self.sample)
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


class NameTests(unittest.TestCase):
    def test_supported_names(self):
        for name in ("default", "A", "work-2", "some_profile", "first.second", "a" * 64):
            self.assertEqual(profiles.validate_name(name), name.lower())

    def test_invalid_and_reserved_names_are_rejected(self):
        for name in (None, 42, "", ".", "..", "../a", "a/b", "a\\b", "a:b", "a\x00b",
                     " white", "white ", "name.", "\u0438\u043c\u044f", "a" * 65, "CON", "con.txt", "LPT9", "com1.ext"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    profiles.validate_name(name)


class StorageLocationTests(unittest.TestCase):
    def test_windows_uses_local_app_data(self):
        with tempfile.TemporaryDirectory(prefix="mdl-location-test-") as temporary:
            with mock.patch.object(profiles, "_WINDOWS", True), mock.patch.dict(os.environ, {"LOCALAPPDATA": temporary}):
                self.assertEqual(profiles._storage_root(), Path(temporary) / "MDL_Skill")

    def test_missing_local_app_data_is_an_error(self):
        with mock.patch.object(profiles, "_WINDOWS", True), mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "LOCALAPPDATA"):
                profiles._storage_root()

    def test_posix_uses_xdg_and_falls_back_to_home(self):
        with tempfile.TemporaryDirectory(prefix="mdl-location-test-") as temporary:
            with mock.patch.object(profiles, "_WINDOWS", False), mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": temporary}):
                self.assertEqual(profiles._storage_root(), Path(temporary) / "mdl-skill")
            with mock.patch.object(profiles, "_WINDOWS", False), mock.patch.dict(os.environ, {}, clear=True):
                with mock.patch.object(profiles.Path, "home", return_value=Path(temporary)):
                    self.assertEqual(profiles._storage_root(), Path(temporary) / ".config" / "mdl-skill")

    def test_relative_or_repository_storage_is_rejected(self):
        with mock.patch.object(profiles, "_WINDOWS", False):
            for location in ("relative", str(profiles._SOURCE_ROOT / "private")):
                with self.subTest(location=location), mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": location}):
                    with self.assertRaises(ValueError):
                        profiles._storage_root()

    def test_unavailable_home_reports_a_russian_error_without_details(self):
        with mock.patch.object(profiles, "_WINDOWS", False), mock.patch.dict(os.environ, {}, clear=True):
            with mock.patch.object(profiles.Path, "home", side_effect=RuntimeError("private-detail")):
                with self.assertRaisesRegex(ValueError, "Не удалось определить каталог") as caught:
                    profiles._storage_root()
                self.assertNotIn("private-detail", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
