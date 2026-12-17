"""The reuse-age setting, as the window saves and reads it."""

from author_crawler import db
from tests.unit.test_window_api import Base


class Settings(Base):
    def setUp(self):
        super().setUp()
        db.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        db.init_db()

    def test_default_is_180(self):
        self.assertEqual(self.api().get_settings(), {"reuse_days": 180})

    def test_save_and_load(self):
        api = self.api()
        self.assertEqual(api.save_settings(30), {"reuse_days": 30})
        self.assertEqual(api.get_settings(), {"reuse_days": 30})
        self.assertEqual(api.save_settings("365"), {"reuse_days": 365})
        self.assertEqual(db.get_setting("reuse_days"), "365")

    def test_bad_values_are_refused_and_nothing_is_written(self):
        api = self.api()
        api.save_settings(90)
        for bad in (0, -5, 3651, 1.5, "abc", "", None, True, [30], "12.5"):
            reply = api.save_settings(bad)
            self.assertIn("error", reply, bad)
            self.assertIn("whole number", reply["error"])
        self.assertEqual(api.get_settings(), {"reuse_days": 90})

    def test_limits_are_allowed(self):
        api = self.api()
        self.assertEqual(api.save_settings(1), {"reuse_days": 1})
        self.assertEqual(api.save_settings(3650), {"reuse_days": 3650})

    def test_get_and_set_setting(self):
        self.assertEqual(db.get_setting("nope", "d"), "d")
        db.set_setting("k", 5)
        db.set_setting("k", 6)
        self.assertEqual(db.get_setting("k"), "6")
