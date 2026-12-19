"""Sharing one award by file: the round trip between two app homes, refusals, conflicts, the export guard, files."""

import json
import os
import stat
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from author_crawler import awards, collect, db, sharing, window_api
from author_crawler.awards import load_award
from author_crawler.collect import Collector
from author_crawler.scrapers import engine
from tests.fakes import FakeFetcher
from tests.unit.test_awards import SITE, award_dict, recipe_dict
from tests.unit.test_window_api import Base

JANE = "https://jane-doe-books.test/"


def template_award(award_id="mine", name="My Awards"):
    """Seven years times two seasons: fourteen editions."""
    seeds = {"template": SITE + "/{season}-{year}",
             "vars": {"season": {"values": ["spring", "fall"]}, "year": {"range": [2026, 2020]}}}
    return load_award(award_dict(id=award_id, name=name, recipe=recipe_dict(**seeds)))


def urls_award(award_id="mine", keys=("a", "b", "c"), name="My Awards", **extra):
    data = award_dict(id=award_id, name=name, editions=[{"key": k, "label": f"Year {k}", "urls": [f"{SITE}/{k}"]} for k in keys],
                      recipe=recipe_dict(urls=[f"{SITE}/{k}" for k in keys]))
    data.update(extra)
    return load_award(data)


def input_award(award_id="mine", pages=("p1", "p2"), name="Input Awards"):
    data = award_dict(id=award_id, name=name, recipe=recipe_dict(input=True))
    if pages:
        data["editions"] = [{"key": f"k{p}", "label": p, "urls": [f"{SITE}/{p}"]} for p in pages]
    return load_award(data)


class Homes(Base):
    """The app's two homes (two databases and two award folders) switched by patching."""

    def setUp(self):
        super().setUp()
        self.home = {"A": self.tmp / "homeA", "B": self.tmp / "homeB"}
        self.desk = self.tmp / "desk"
        self.exit = None
        self.use("A")

    def use(self, name):
        if self.exit:
            self.exit.close()
        from contextlib import ExitStack
        self.exit = ExitStack()
        self.addCleanup(self.exit.close)
        root = self.home[name]
        (root / "data").mkdir(parents=True, exist_ok=True)
        for p in (patch.object(db, "DB_PATH", root / "data" / "x.db"), patch.object(awards, "local_dir", lambda: root / "awards"),
                  patch.object(window_api, "OUTPUTS_DIR", root / "outputs")):
            self.exit.enter_context(p)
        db.init_db()
        self.root = root
        self.api_ = self.api()

    def put(self, award, home=None):
        folder = (self.home[home] if home else self.root) / "awards"
        awards.save_award(award, folder / f"{award.id}.award.json")

    def write(self, data, name="shared.award.json"):
        self.desk.mkdir(parents=True, exist_ok=True)
        path = self.desk / name
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return str(path)

    def listed(self):
        return {a.id: a for a in awards.library().awards}

    def local_files(self):
        folder = self.root / "awards"
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []

    def preview(self, path):
        reply = self.api_.preview_import(path)
        self.assertNotIn("error", reply, reply)
        return reply

    def exported(self, award_id):
        dest = self.desk / f"{award_id}.award.json"
        reply = self.api_.export_award(award_id, str(dest))
        self.assertEqual(reply, {"saved": str(dest)})
        return dest


class RoundTripTest(Homes):
    def test_an_award_with_history_travels_to_another_home_without_any_of_it(self):
        self.put(template_award())
        pages = {f"{SITE}/spring-2026": '<a href="https://jane-doe-books.test/">Website</a>'}
        with patch.object(engine, "make_fetcher", side_effect=lambda *a: FakeFetcher(pages)):
            job = Collector()
            job.start(self.listed()["mine"], ["spring-2026"])
            job.join(10)
        with db.get_conn() as conn:
            conn.execute("INSERT INTO award_meta (award_id, created_at, discovered_from, discovery_cost, discovery_tokens_in, "
                         "discovery_tokens_out) VALUES ('mine', '2026-01-01', ?, 0.42, 100, 20)", (f"{SITE}/start",))
        self.assertEqual(list(awards.history(["mine"])["mine"]), ["spring-2026"])
        shared = self.exported("mine")
        data = json.loads(shared.read_text())
        self.assertEqual(set(data), {"format", "version", "id", "name", "site", "recipe"})
        text = shared.read_text()
        for private in ("collection", "0.42", "discovery", "spring-2026-", str(self.home["A"]), str(self.tmp), "2026-01"):
            self.assertNotIn(private, text)
        self.assertEqual(load_award(shared).id, "mine")
        self.assertEqual(stat.S_IMODE(os.stat(shared).st_mode), 0o644)

        self.use("B")
        reply = self.preview(str(shared))
        self.assertEqual((reply["case"], reply["choices"]), ("new", ["save"]))
        self.assertEqual((reply["award"]["editions"], reply["award"]["first_labels"][:2]), (14, ["Spring 2026", "Fall 2026"]))
        self.assertEqual(len(reply["award"]["first_labels"]), 10)
        self.assertEqual(self.local_files(), [])                      # a preview writes nothing
        done = self.api_.confirm_import(reply["token"], "save")
        self.assertEqual(done, {"saved": {"id": "mine", "name": "My Awards", "origin": "yours"}})
        self.assertEqual(self.local_files(), ["mine.award.json"])
        got = self.listed()["mine"]
        self.assertEqual((got.origin, len(got.editions)), ("yours", 14))
        self.assertEqual(awards.history(["mine"]), {})
        listed = {a["id"]: a for a in self.api_.list_awards()["awards"]}["mine"]
        self.assertIsNone(listed["discovery_cost"])
        self.assertIsNone(listed["last_collected"])
        self.assertTrue(all(e["complete"] is None and e["attempt"] is None for e in listed["editions"]))


class RefusalsTest(Homes):
    def refused(self, content, name="bad.award.json", text=None):
        reply = self.api_.preview_import(self.write(content, name))
        self.assertIn("error", reply, content)
        if text:
            self.assertIn(text, reply["error"])
        self.assertTrue(reply["error"].startswith(name), reply["error"])        # the file name, never the folder
        self.assertNotIn(str(self.desk), reply["error"])
        self.assertEqual(self.local_files(), [])
        self.assertIsNone(self.api_._import_preview)
        return reply

    def good(self, **over):
        data = awards.award_to_dict(urls_award())
        data.update(over)
        return data

    def test_each_refusal_writes_nothing(self):
        self.refused("{nope", text="Not valid JSON")
        self.refused("[1]", text="Not an award file")
        self.refused(self.good(format="other"), text="not an award file")
        self.refused(self.good(version=2), text="newer version of the app")
        self.refused(self.good(colour="red"), text="unknown key")
        data = self.good()
        data["editions"][0]["urls"] = ["https://evil.test/a"]
        data["recipe"]["seeds"]["urls"][0] = "https://evil.test/a"
        self.refused(data, text="not on the award's site")
        data = self.good()
        data["recipe"]["discovery"] = {"note": "found"}
        self.refused(data, text="discovery")
        self.refused(self.good(id="library"), text="reserved")
        self.refused(self.good(id="Bad-Id"), text="id")
        blocked = self.good(site="https://www.amazon.com")
        blocked["recipe"]["site"] = "https://www.amazon.com"
        for e in blocked["editions"]:
            e["urls"] = ["https://www.amazon.com/" + e["key"]]
        blocked["recipe"]["seeds"]["urls"] = [e["urls"][0] for e in blocked["editions"]]
        self.refused(blocked, text="not an award site")

    def test_a_file_over_two_megabytes_is_refused_before_it_is_read(self):
        path = self.write(" " * (awards.MAX_FILE_BYTES + 1), "big.award.json")
        with patch.object(Path, "read_bytes", side_effect=AssertionError("read the whole file")):
            reply = self.api_.preview_import(path)
        self.assertEqual(reply["error"], "big.award.json: The file is too big to be an award.")

    def test_a_file_whose_json_is_a_path_or_a_list_is_not_an_award_and_the_other_file_is_not_read(self):
        other = self.write(awards.award_to_dict(urls_award(award_id="victim")), "other.award.json")
        for top in (json.dumps(other), "[1]", "7", "null", json.dumps(str(self.desk / "nothing.json"))):
            with self.subTest(top=top[:20]):
                path = self.write(top, "chosen.award.json")
                with patch.object(awards, "load_award", wraps=awards.load_award) as spy:
                    reply = self.api_.preview_import(path)
                self.assertEqual(reply, {"error": "chosen.award.json: Not an award file."})
                self.assertFalse(any(isinstance(call.args[0], (str, Path)) for call in spy.call_args_list))
        with self.assertRaises(awards.AwardError) as raised:
            sharing.read_award_file(Path(self.write(json.dumps(other), "chosen.award.json")))
        self.assertEqual(str(raised.exception), "chosen.award.json: Not an award file.")
        self.assertEqual(self.local_files(), [])

    def test_a_missing_file_and_a_cancelled_dialog(self):
        self.assertIn("cannot read", self.api_.preview_import(str(self.desk / "nope.award.json"))["error"])
        self.assertEqual(self.api_.preview_import(), {"cancelled": True})
        self.assertEqual(self.local_files(), [])


class ConflictTest(Homes):
    def test_the_same_award_as_a_builtin_has_nothing_to_import(self):
        builtin = self.listed()["bookfest"]
        shared = self.exported("bookfest")
        data = json.loads(shared.read_text())
        data["based_on"] = "f" * 64                      # a copy made earlier: set aside when comparing
        reply = self.preview(self.write(data))
        self.assertEqual((reply["case"], reply["choices"]), ("same_builtin", []))
        self.assertIn("already in the app as it is", reply["message"])
        again = self.preview(self.write(data))
        self.assertIn("Nothing to import", self.api_.confirm_import(again["token"], "save")["error"])
        self.assertEqual(self.local_files(), [])
        self.assertEqual(self.listed()["bookfest"], builtin)

    def test_a_different_builtin_becomes_a_local_copy_with_its_fingerprint(self):
        builtin = self.listed()["ibpa"]
        data = awards.award_to_dict(builtin)
        data["name"] = "IBPA, my way"
        reply = self.preview(self.write(data))
        self.assertEqual((reply["case"], reply["choices"], reply["award"]["origin"]), ("differs_builtin", ["save"], "local copy"))
        self.assertEqual(self.api_.confirm_import(reply["token"], "save")["saved"]["origin"], "local copy")
        got = self.listed()["ibpa"]
        self.assertEqual((got.origin, got.name, got.built_in_changed), ("local copy", "IBPA, my way", False))
        self.assertEqual(got.based_on, awards.fingerprint(builtin))
        self.assertEqual(self.local_files(), ["ibpa.award.json"])

    def test_a_file_made_from_an_older_builtin_is_flagged_as_changed(self):
        data = awards.award_to_dict(self.listed()["ibpa"])
        data.update(name="Older IBPA", based_on="0" * 64)
        reply = self.preview(self.write(data))
        self.api_.confirm_import(reply["token"], "save")
        got = self.listed()["ibpa"]
        self.assertEqual((got.based_on, got.built_in_changed), ("0" * 64, True))

    def test_the_same_as_yours_has_nothing_to_import(self):
        self.put(urls_award())
        reply = self.preview(self.write(awards.award_to_dict(urls_award())))
        self.assertEqual((reply["case"], reply["choices"]), ("same_local", []))
        self.assertIn("Nothing to import", self.api_.confirm_import(reply["token"], "save")["error"])

    def test_replace_keeps_the_history_of_editions_in_both_and_only_unlists_the_others(self):
        self.put(urls_award(keys=("a", "b", "c")))
        with db.get_conn() as conn:
            for key in ("a", "b"):
                conn.execute("INSERT INTO collections (award_id, edition_key, finished_at, state, sample, sites) "
                             "VALUES ('mine', ?, '2026-01-01T00:00:00', 'complete', 0, 3)", (key,))
        file = urls_award(keys=("b", "c", "d"), name="My Awards v2")
        reply = self.preview(self.write(awards.award_to_dict(file)))
        self.assertEqual((reply["case"], reply["choices"]), ("differs_local", ["replace", "keep_both", "cancel"]))
        comp = reply["comparison"]
        self.assertEqual((comp["only_in_file"], comp["only_here"], comp["in_both"]), (["Year d"], ["Year a"], ["Year b", "Year c"]))
        self.assertEqual((comp["recipe_same"], comp["name_same"]), (False, False))
        self.api_.confirm_import(reply["token"], "replace")
        got = self.listed()["mine"]
        self.assertEqual(([e.key for e in got.editions], got.name), (["b", "c", "d"], "My Awards v2"))
        self.assertEqual(set(awards.history(["mine"])["mine"]), {"a", "b"})                 # a is unlisted, not forgotten
        listed = {e["key"]: e for e in {a["id"]: a for a in self.api_.list_awards()["awards"]}["mine"]["editions"]}
        self.assertEqual(set(listed), {"b", "c", "d"})
        self.assertEqual(listed["b"]["complete"]["sites"], 3)
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM collections").fetchone()[0], 2)    # nothing deleted

    def test_keep_both_saves_under_a_new_id_and_never_reuses_a_taken_one(self):
        self.put(urls_award(keys=("a", "b", "c")))
        path = self.write(awards.award_to_dict(urls_award(keys=("a", "b"), name="My Awards")))
        first = self.preview(path)
        self.assertEqual(self.api_.confirm_import(first["token"], "keep_both")["saved"],
                         {"id": "mine_2", "name": "My Awards (imported)", "origin": "yours"})
        before = (self.root / "awards" / "mine_2.award.json").read_text()
        second = self.preview(path)
        self.assertEqual(self.api_.confirm_import(second["token"], "keep_both")["saved"]["id"], "mine_3")
        self.assertEqual((self.root / "awards" / "mine_2.award.json").read_text(), before)      # _2 was not overwritten
        self.assertEqual(self.local_files(), ["mine.award.json", "mine_2.award.json", "mine_3.award.json"])
        self.assertIsNone(self.listed()["mine_2"].based_on)
        self.assertEqual([e.key for e in self.listed()["mine"].editions], ["a", "b", "c"])       # the original is untouched

    def test_keep_both_skips_an_id_whose_file_is_unreadable_and_cuts_a_long_name(self):
        self.put(urls_award(name="x" * 200))
        (self.root / "awards" / "mine_2.award.json").write_text("{broken")
        reply = self.preview(self.write(awards.award_to_dict(urls_award(keys=("a",), name="x" * 200))))
        saved = self.api_.confirm_import(reply["token"], "keep_both")["saved"]
        self.assertEqual(saved["id"], "mine_3")
        self.assertEqual((len(saved["name"]), saved["name"].endswith(" (imported)")), (200, True))
        self.assertEqual((self.root / "awards" / "mine_2.award.json").read_text(), "{broken")

    def test_replace_on_an_input_award_keeps_the_local_start_pages_and_adds_the_files(self):
        self.put(input_award(pages=("p1", "p2")))
        file = input_award(pages=("p2", "p3"), name="Input v2")
        reply = self.preview(self.write(awards.award_to_dict(file)))
        self.assertEqual(reply["comparison"]["start_pages_kept"], True)
        self.api_.confirm_import(reply["token"], "replace")
        got = self.listed()["mine"]
        self.assertEqual([e.key for e in got.editions], ["kp1", "kp2", "kp3"])
        self.assertEqual(got.name, "Input v2")
        self.assertTrue(got.recipe.seeds.input)

    def test_replace_matches_start_pages_by_page_not_by_key(self):
        local = input_award(pages=("p1",))
        self.put(local)
        data = awards.award_to_dict(input_award(pages=("p1",), name="Same page"))
        data["editions"] = [{"key": "other-key", "label": "Same page again", "urls": [f"{SITE}/p1/"]}]   # same page, other spelling
        reply = self.preview(self.write(data))
        self.api_.confirm_import(reply["token"], "replace")
        self.assertEqual([e.key for e in self.listed()["mine"].editions], ["kp1"])

    def test_the_library_changing_between_preview_and_confirm_is_refused(self):
        self.put(urls_award(keys=("a", "b")))
        path = self.write(awards.award_to_dict(urls_award(keys=("b", "c"))))
        for change in ("edit", "delete"):
            with self.subTest(change=change):
                reply = self.preview(path)
                target = self.root / "awards" / "mine.award.json"
                if change == "edit":
                    self.put(urls_award(keys=("a", "b"), name="Edited meanwhile"))
                else:
                    target.unlink()
                before = {p.name: p.read_bytes() for p in (self.root / "awards").iterdir()}
                self.assertEqual(self.api_.confirm_import(reply["token"], "replace"), {"error": "The library changed; preview the file again."})
                self.assertEqual({p.name: p.read_bytes() for p in (self.root / "awards").iterdir()}, before)
                self.put(urls_award(keys=("a", "b")))

    def test_a_new_file_that_appeared_for_a_new_id_is_refused_too(self):
        reply = self.preview(self.write(awards.award_to_dict(urls_award())))
        self.put(urls_award(name="Someone got there first"))
        self.assertIn("library changed", self.api_.confirm_import(reply["token"], "save")["error"])
        self.assertEqual(load_award(self.root / "awards" / "mine.award.json").name, "Someone got there first")

    def test_a_used_wrong_or_cancelled_token_is_refused(self):
        path = self.write(awards.award_to_dict(urls_award()))
        reply = self.preview(path)
        self.assertEqual(self.api_.confirm_import("stale", "save"), {"error": "Choose the file again."})
        reply = self.preview(path)
        self.assertEqual(self.api_.confirm_import(reply["token"], "save")["saved"]["id"], "mine")
        self.assertEqual(self.api_.confirm_import(reply["token"], "save"), {"error": "Choose the file again."})
        reply = self.preview(self.write(awards.award_to_dict(urls_award(keys=("a",), name="Other"))))
        self.assertEqual(self.api_.confirm_import(reply["token"], "cancel"), {"cancelled": True})
        self.assertEqual(self.api_.confirm_import(reply["token"], "replace"), {"error": "Choose the file again."})
        again = self.preview(path)
        self.api_.cancel_import()
        self.assertEqual(self.api_.confirm_import(again["token"], "save"), {"error": "Choose the file again."})
        self.assertEqual(load_award(self.root / "awards" / "mine.award.json").name, "My Awards")

    def test_a_choice_that_does_not_fit_the_case_is_refused(self):
        self.put(urls_award(keys=("a", "b")))
        reply = self.preview(self.write(awards.award_to_dict(urls_award(keys=("b", "c")))))
        self.assertIn("Replace mine", self.api_.confirm_import(reply["token"], "save")["error"])
        reply = self.preview(self.write(awards.award_to_dict(urls_award(award_id="fresh"))))
        self.assertIn("Add to library", self.api_.confirm_import(reply["token"], "replace")["error"])

    def test_the_name_on_disk_is_the_id_whatever_the_file_was_called(self):
        reply = self.preview(self.write(awards.award_to_dict(urls_award(award_id="neat")), "Whatever (1).json"))
        self.api_.confirm_import(reply["token"], "save")
        self.assertEqual(self.local_files(), ["neat.award.json"])


class ConfirmKeepsThePreviewTest(Homes):
    def test_a_wrong_token_does_not_throw_the_current_preview_away(self):
        reply = self.preview(self.write(awards.award_to_dict(urls_award())))
        self.assertEqual(self.api_.confirm_import("stale", "save"), {"error": "Choose the file again."})
        self.assertEqual(self.api_.confirm_import(reply["token"], "save")["saved"]["id"], "mine")

    def test_a_choice_that_does_not_fit_keeps_the_preview_so_the_right_one_works(self):
        reply = self.preview(self.write(awards.award_to_dict(urls_award())))
        for wrong in ("replace", "keep_both", "nonsense", ""):
            self.assertIn("Add to library", self.api_.confirm_import(reply["token"], wrong)["error"])
        self.assertEqual(self.local_files(), [])
        self.assertEqual(self.api_.confirm_import(reply["token"], "save")["saved"]["id"], "mine")
        clash = self.preview(self.write(awards.award_to_dict(urls_award(keys=("b", "c")))))
        self.assertIn("Replace mine", self.api_.confirm_import(clash["token"], "save")["error"])
        self.assertEqual(self.api_.confirm_import(clash["token"], "replace")["saved"]["id"], "mine")

    def test_cancel_and_a_changed_library_still_use_the_preview_up(self):
        reply = self.preview(self.write(awards.award_to_dict(urls_award())))
        self.put(urls_award(name="There first"))
        self.assertIn("library changed", self.api_.confirm_import(reply["token"], "save")["error"])
        self.assertEqual(self.api_.confirm_import(reply["token"], "save"), {"error": "Choose the file again."})


class ExportGuardTest(Homes):
    def test_a_definition_with_something_private_is_refused_and_no_file_appears(self):
        home = str(Path.home())
        for name in ("Awards for jane.doe@example.com", f"Awards at {home}/books", "Awards sk-ant-abcdef123456",
                     "Awards ANTHROPIC_API_KEY", "Awards jane%40example.com"):
            with self.subTest(name=name):
                self.put(urls_award(name=name))
                reply = self.api_.export_award("mine", str(self.desk / "x.award.json"))
                self.assertIn("holds something private", reply["error"])
                self.assertFalse(self.desk.exists())

    def test_every_builtin_award_can_be_shared(self):
        for award_id in self.listed():
            with self.subTest(award=award_id):
                shared = self.exported(award_id)
                self.assertEqual(load_award(shared).id, award_id)


class FilesTest(Homes):
    def test_the_export_never_writes_into_the_apps_own_folders(self):
        self.put(urls_award())
        for folder in (self.root / "outputs" / "runs", self.root / "awards", self.root / "data"):
            folder.mkdir(parents=True, exist_ok=True)
            before = sorted(p.name for p in folder.iterdir())
            reply = self.api_.export_award("mine", str(folder / "mine.award.json"))
            self.assertIn("outside the app's own data", reply["error"])
            self.assertEqual(sorted(p.name for p in folder.iterdir()), before)

    def test_one_file_mode_0644_and_no_temp_file_left(self):
        self.put(urls_award())
        reply = self.api_.export_award("mine", str(self.desk / "mine"))      # no extension: .award.json is added
        self.assertEqual(reply, {"saved": str(self.desk / "mine.award.json")})
        self.assertEqual([p.name for p in self.desk.iterdir()], ["mine.award.json"])
        self.assertEqual(stat.S_IMODE(os.stat(self.desk / "mine.award.json").st_mode), 0o644)
        self.assertTrue((self.desk / "mine.award.json").read_text().endswith("\n"))

    def test_the_dialog_suggests_the_id_and_cancelling_writes_nothing(self):
        self.put(urls_award())
        asked = []
        api = self.api(pick_save=lambda name: asked.append(name) or None)
        self.assertEqual(api.export_award("mine"), {"cancelled": True})
        self.assertEqual(asked, ["mine.award.json"])
        self.assertFalse(self.desk.exists())
        self.assertIn("no longer in the library", api.export_award("nope", str(self.desk / "n.json"))["error"])

    def test_a_failed_move_leaves_nothing_behind(self):
        self.put(urls_award())
        with patch.object(os, "replace", side_effect=OSError("disk full")):
            reply = self.api_.export_award("mine", str(self.desk / "mine.award.json"))
        self.assertIn("could not be saved", reply["error"])
        self.assertEqual(list(self.desk.iterdir()), [])
