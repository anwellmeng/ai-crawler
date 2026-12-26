"""The award library: bundled definitions, editions, the award file, local awards, history."""

import copy
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from author_crawler import awards, config, db
from author_crawler.awards import Award, AwardError, load_award, save_award
from author_crawler.config import RECIPES_DIR, bundled_recipes_dir

ROOT = Path(config.__file__).resolve().parents[2]
BUILT_IN = ["bookfest", "ibpa", "indie_excellence", "mca_store", "naiwe"]
SITE = "https://awards.example.com"


def recipe_dict(**seeds):
    return {
        "name": "demo", "site": SITE, "seeds": seeds or {"urls": [f"{SITE}/2024", f"{SITE}/2025"]},
        "extract": {"per_page": "one", "rule": {"type": "link_text", "text": "Website"}},
    }


def award_dict(**over):
    data = {"format": "author-crawler-award", "version": 1, "id": "demo", "name": "Demo Awards",
            "site": SITE, "recipe": recipe_dict()}
    data.update(over)
    return data


TEMPLATE = {"template": SITE + "/{season}-{year}", "vars": {"season": {"values": ["spring", "fall"]},
                                                           "year": {"range": [2025, 2024]}}}


class BundledTest(unittest.TestCase):
    def test_all_load_from_the_source_tree(self):
        found = awards.library()
        self.assertEqual([a.id for a in found.awards], BUILT_IN)
        self.assertEqual(found.problems, ())
        self.assertTrue(all(a.origin == "built in" for a in found.awards))
        self.assertTrue(all(a.recipe.discovery is None for a in found.awards))

    def test_all_load_from_a_faked_frozen_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "author_crawler" / "recipes"
            target.mkdir(parents=True)
            for f in RECIPES_DIR.glob("*.json"):
                (target / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
            # An empty source tree would make the library fail if the frozen path were ignored.
            with patch.object(sys, "frozen", True, create=True), patch.object(sys, "_MEIPASS", tmp, create=True), \
                    patch.object(config, "RECIPES_DIR", Path(tmp) / "nowhere"):
                self.assertEqual(bundled_recipes_dir(), target)
                self.assertEqual([a.id for a in awards.library().awards], BUILT_IN)

    def test_not_frozen_uses_the_source_recipes(self):
        self.assertEqual(bundled_recipes_dir(), RECIPES_DIR)

    def test_the_spec_file_bundles_the_recipes(self):
        spec = (ROOT / "packaging" / "author_crawler.spec").read_text(encoding="utf-8")
        self.assertRegex(spec, r'\(str\(ROOT / "recipes"\), "author_crawler/recipes"\)')

    def test_manifest_and_recipe_files_agree(self):
        manifest = json.loads((RECIPES_DIR / "library.json").read_text(encoding="utf-8"))
        files = sorted(p.stem for p in RECIPES_DIR.glob("*.json") if p.name != "library.json")
        self.assertEqual(sorted(manifest["awards"]), files)

    def _bundle(self, tmp, edit):
        for f in RECIPES_DIR.glob("*.json"):
            (Path(tmp) / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
        manifest = json.loads((Path(tmp) / "library.json").read_text(encoding="utf-8"))
        edit(manifest, Path(tmp))
        (Path(tmp) / "library.json").write_text(json.dumps(manifest), encoding="utf-8")

    def test_a_recipe_without_an_entry_is_listed_under_its_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._bundle(tmp, lambda m, d: (d / "fresh.json").write_text(
                json.dumps(recipe_dict(urls=[f"{SITE}/x"]) | {"name": "fresh"}), encoding="utf-8"))
            with self.assertLogs("author_crawler.awards", "WARNING") as logged:
                found = awards.library(bundled=Path(tmp), local=Path(tmp) / "none")
            self.assertEqual([a.id for a in found.awards], BUILT_IN + ["fresh"])
            fresh = found.awards[-1]
            self.assertEqual((fresh.name, fresh.verified, fresh.origin), ("fresh", None, "built in"))
            self.assertEqual(len([m for m in logged.output if "fresh" in m]), 1)

    def test_an_entry_without_a_recipe_still_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._bundle(tmp, lambda m, d: m["awards"].update(ghost={"name": "Ghost"}))
            with self.assertRaisesRegex(AwardError, "no recipe file"):
                awards.library(bundled=Path(tmp))

    def test_every_shipped_recipe_has_a_manifest_entry(self):
        manifest = json.loads((RECIPES_DIR / "library.json").read_text(encoding="utf-8"))
        shipped = sorted(p.stem for p in RECIPES_DIR.glob("*.json") if p.name != "library.json")
        self.assertEqual(sorted(manifest["awards"]), shipped)

    def test_a_manifest_with_an_unknown_key_or_bad_editions_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._bundle(tmp, lambda m, d: m["awards"]["ibpa"].update(colour="red"))
            with self.assertRaisesRegex(AwardError, "unknown key"):
                awards.library(bundled=Path(tmp))
        with tempfile.TemporaryDirectory() as tmp:   # editions that don't cover the seeds
            def short(m, d):
                (d / "years.json").write_text(json.dumps(recipe_dict() | {"name": "years"}), encoding="utf-8")
                m["awards"]["years"] = {"name": "Years", "editions": [{"key": "2024", "label": "2024", "urls": [f"{SITE}/2024"]}]}
            self._bundle(tmp, short)
            with self.assertRaisesRegex(AwardError, "exactly the recipe's seeds"):
                awards.library(bundled=Path(tmp))
        with tempfile.TemporaryDirectory() as tmp:
            self._bundle(tmp, lambda m, d: m["awards"]["bookfest"].update(
                editions=[{"key": "a", "label": "A", "urls": ["https://www.thebookfest.com/x"]}]))
            with self.assertRaisesRegex(AwardError, "only a recipe whose seeds are"):
                awards.library(bundled=Path(tmp))


class EditionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.by_id = {a.id: a for a in awards.library().awards}

    def keys(self, award_id):
        return [e.key for e in self.by_id[award_id].editions]

    def test_bookfest_has_fourteen_in_expand_seeds_order(self):
        award = self.by_id["bookfest"]
        self.assertEqual(len(award.editions), 14)
        self.assertEqual(self.keys("bookfest")[:5], ["spring-2026", "fall-2026", "spring-2025", "fall-2025", "spring-2024"])
        self.assertEqual(self.keys("bookfest")[-1], "fall-2020")
        self.assertEqual(award.editions[0].label, "Spring 2026")
        self.assertEqual(award.editions[0].urls, ("https://www.thebookfest.com/pavillion/books-spring-2026/",))
        self.assertIn("fall-2026", self.keys("bookfest"))
        from author_crawler.scrapers.engine import expand_seeds
        self.assertEqual(sorted(e.urls[0] for e in award.editions), sorted(expand_seeds(award.recipe.seeds)))

    def test_indie_excellence_is_ordinals(self):
        self.assertEqual(self.keys("indie_excellence"), ["19th", "18th", "17th", "16th", "15th", "14th", "13th"])
        self.assertEqual(self.by_id["indie_excellence"].editions[0].label, "19th")

    def years(self):
        """Declared editions, the last with two pages."""
        pages = {"2022": ["a"], "2023": ["b"], "2024": ["c"], "2025": ["d", "e"]}
        return load_award(award_dict(recipe=recipe_dict(urls=[f"{SITE}/{p}" for found in pages.values() for p in found]),
                                     editions=[{"key": k, "label": k, "urls": [f"{SITE}/{p}" for p in found]} for k, found in pages.items()]))

    def test_declared_editions_can_hold_several_pages(self):
        award = self.years()
        self.assertEqual([(e.key, len(e.urls)) for e in award.editions], [("2022", 1), ("2023", 1), ("2024", 1), ("2025", 2)])
        self.assertEqual(sum(len(e.urls) for e in award.editions), len(award.recipe.seeds.urls))

    def test_mca_store_has_one_edition_all(self):
        award = self.by_id["mca_store"]
        self.assertEqual([(e.key, e.label) for e in award.editions], [("all", "All pages")])
        self.assertEqual(award.editions[0].urls, award.recipe.seeds.urls)

    def test_ibpa_and_naiwe_need_start_pages(self):
        for award_id in ("ibpa", "naiwe"):
            self.assertTrue(self.by_id[award_id].needs_start_pages)
            self.assertEqual(self.by_id[award_id].editions, ())
        self.assertFalse(self.by_id["bookfest"].needs_start_pages)

    def test_verified_is_sample_for_the_two_sampled_awards_only(self):
        self.assertEqual({k for k, a in self.by_id.items() if a.verified}, {"bookfest", "mca_store"})

    def test_edition_urls_keep_edition_order_and_drop_repeats(self):
        award = self.years()
        urls = award.edition_urls(["2025", "2022"])      # asked out of order
        self.assertEqual(urls[0], f"{SITE}/a")
        self.assertEqual(len(urls), 3)
        self.assertEqual(award.edition_urls(["2022", "2022"]), urls[:1])
        with self.assertRaisesRegex(AwardError, "no edition 'nope'"):
            award.edition_urls(["nope"])

    def test_edition_urls_dedupe_by_page_key(self):
        data = award_dict(recipe=recipe_dict(urls=[f"{SITE}/a", f"{SITE}/a/"]))
        data["editions"] = [{"key": "x", "label": "X", "urls": [f"{SITE}/a"]},
                            {"key": "y", "label": "Y", "urls": [f"{SITE}/a/"]}]
        with self.assertRaisesRegex(AwardError, "more than once"):   # also refused when loading
            load_award(data)
        award = load_award(award_dict(recipe=recipe_dict(urls=[f"{SITE}/a", f"{SITE}/b"])))
        self.assertEqual(award.edition_urls(["all"]), [f"{SITE}/a", f"{SITE}/b"])

    def test_a_template_award_gets_its_editions_from_the_variables(self):
        award = load_award(award_dict(recipe=recipe_dict(**TEMPLATE)))
        self.assertEqual([e.key for e in award.editions],
                         ["spring-2025", "fall-2025", "spring-2024", "fall-2024"])   # year slowest
        self.assertEqual(award.editions[1].label, "Fall 2025")
        self.assertEqual(award.edition_urls(["fall-2024"]), [SITE + "/fall-2024"])


class StrictLoadingTest(unittest.TestCase):
    def refuses(self, pattern, **over):
        with self.assertRaisesRegex(AwardError, pattern):
            load_award(award_dict(**over))

    def test_a_good_award_loads_and_round_trips(self):
        award = load_award(award_dict())
        self.assertEqual(load_award(awards.award_to_dict(award)), award)
        self.assertEqual([e.key for e in award.editions], ["all"])

    def test_unknown_keys_and_wrong_format(self):
        self.refuses("colour: unknown key", colour="red")
        self.refuses("not an award file", format="something-else")
        with self.assertRaisesRegex(AwardError, "not an award file"):
            load_award([1, 2])
        data = award_dict()
        del data["format"]
        with self.assertRaisesRegex(AwardError, "not an award file"):
            load_award(data)

    def test_a_newer_version_is_refused_with_its_message(self):
        self.refuses("made by a newer version of the app", version=2)
        self.refuses("made by a newer version of the app", version=2, future_field=1)  # before the key check
        self.refuses("version", version=0)
        self.refuses("version", version="1")
        self.refuses("version", version=True)

    def test_discovery_in_the_recipe_is_refused(self):
        data = award_dict()
        data["recipe"]["discovery"] = {"note": "found by hand"}
        with self.assertRaisesRegex(AwardError, "recipe.discovery"):
            load_award(data)

    def test_the_id_must_be_a_plain_name(self):
        for bad in ("Demo", "a-b", "../x", "a b", "", "é", 5):
            with self.subTest(bad=bad):
                self.refuses("id", id=bad)

    def test_a_bad_recipe_is_reported_with_its_path(self):
        data = award_dict()
        data["recipe"]["extract"]["rule"]["type"] = "foo"
        with self.assertRaisesRegex(AwardError, r"recipe: .*unknown rule type"):
            load_award(data)

    def test_editions_on_a_template_award_are_refused(self):
        self.refuses("editions: not allowed", recipe=recipe_dict(**TEMPLATE),
                     editions=[{"key": "x", "label": "X", "urls": [SITE + "/x"]}])

    def test_off_site_edition_url_is_refused(self):
        data = award_dict(editions=[{"key": "a", "label": "A", "urls": ["https://evil.test/2024"]},
                                    {"key": "b", "label": "B", "urls": [f"{SITE}/2025"]}],
                          recipe=recipe_dict(urls=["https://evil.test/2024", f"{SITE}/2025"]))
        with self.assertRaisesRegex(AwardError, r"not on the award's site"):
            load_award(data)

    def test_a_template_that_leaves_the_site_is_refused(self):
        tmpl = {"template": "https://{host}.evil.test/{year}",
                "vars": {"host": {"values": ["a"]}, "year": {"range": [1, 2]}}}
        with self.assertRaisesRegex(AwardError, "not on the award's site"):
            load_award(award_dict(recipe=recipe_dict(**tmpl)))

    def test_subdomains_and_www_are_on_the_site(self):
        data = award_dict(site="https://www.example.com", recipe={**recipe_dict(urls=["https://www.example.com/a", "https://x.example.com/b"]), "site": "https://example.com"})
        data["editions"] = [{"key": "a", "label": "A", "urls": ["https://www.example.com/a", "https://x.example.com/b"]}]
        self.assertEqual(len(load_award(data).editions[0].urls), 2)
        data["editions"][0]["urls"][1] = "https://notexample.com/b"
        data["recipe"]["seeds"]["urls"][1] = "https://notexample.com/b"
        with self.assertRaisesRegex(AwardError, "not on the award's site"):
            load_award(data)

    def test_duplicate_edition_key_is_refused(self):
        data = award_dict(editions=[{"key": "a", "label": "A", "urls": [f"{SITE}/2024"]},
                                    {"key": "a", "label": "B", "urls": [f"{SITE}/2025"]}])
        with self.assertRaisesRegex(AwardError, "same key"):
            load_award(data)

    def test_edition_urls_must_match_the_seeds(self):
        with self.assertRaisesRegex(AwardError, "exactly the recipe's seeds.urls"):
            load_award(award_dict(editions=[{"key": "a", "label": "A", "urls": [f"{SITE}/2024"]}]))
        with self.assertRaisesRegex(AwardError, "exactly the recipe's seeds.urls"):
            load_award(award_dict(editions=[
                {"key": "a", "label": "A", "urls": [f"{SITE}/2024", f"{SITE}/2025", f"{SITE}/2026"]}]))

    def test_bad_edition_shapes_are_refused(self):
        for bad in ([], [{"key": "a"}], [{"key": "a", "label": "A", "urls": []}], "x",
                    [{"key": "a", "label": "A", "urls": ["ftp://x.test/"], "extra": 1}],
                    [{"key": "a", "label": "A", "urls": ["javascript:alert(1)"]}]):
            with self.subTest(bad=bad):
                with self.assertRaises(AwardError):
                    load_award(award_dict(editions=bad))

    def test_input_awards_take_editions_as_start_pages(self):
        data = award_dict(recipe=recipe_dict(input=True))
        self.assertTrue(load_award(data).needs_start_pages)
        data["editions"] = [{"key": "p1", "label": "Page 1", "urls": [f"{SITE}/list"]}]
        award = load_award(data)
        self.assertFalse(award.needs_start_pages)
        self.assertEqual(award.edition_urls(["p1"]), [f"{SITE}/list"])
        data["editions"][0]["urls"] = ["https://other.test/list"]
        with self.assertRaisesRegex(AwardError, "not on the award's site"):
            load_award(data)

    def test_a_huge_template_is_refused_without_being_expanded(self):
        huge = {"template": SITE + "/{n}", "vars": {"n": {"range": [1, 10 ** 12]}}}
        with self.assertRaisesRegex(AwardError, "editions"):
            load_award(award_dict(recipe=recipe_dict(**huge)))

    def test_based_on_must_be_a_fingerprint(self):
        self.refuses("based_on", based_on="abc")

    def test_files_that_cannot_be_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "x.award.json"
            with self.assertRaisesRegex(AwardError, "Cannot read"):
                load_award(bad)
            bad.write_text("{nope", encoding="utf-8")
            with self.assertRaisesRegex(AwardError, "Not valid JSON"):
                load_award(bad)
            bad.write_bytes(b"\xff\xfe")
            with self.assertRaisesRegex(AwardError, "Not valid JSON"):
                load_award(bad)
            bad.write_text("[" * 100000, encoding="utf-8")
            with self.assertRaises(AwardError):
                load_award(bad)

    def test_save_is_atomic_and_round_trips(self):
        award = load_award(award_dict(editions=[{"key": "a", "label": "A", "urls": [f"{SITE}/2024"]},
                                                {"key": "b", "label": "B", "urls": [f"{SITE}/2025"]}]))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "deep" / "demo.award.json"
            save_award(award, path)
            self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["demo.award.json"])
            self.assertEqual(load_award(path), award)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["format"], "author-crawler-award")
            self.assertNotIn("based_on", data)
            with patch.object(awards.os, "replace", side_effect=OSError("disk")):
                with self.assertRaises(OSError):
                    save_award(award, path)
            self.assertEqual(load_award(path), award)   # the old file survived


class LibraryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.local = Path(tmp.name)

    def write(self, name, data):
        (self.local / name).write_text(json.dumps(data), encoding="utf-8")

    def builtin(self, award_id):
        return {a.id: a for a in awards.library(local=self.local / "none").awards}[award_id]

    def copy_of(self, award_id, **over):
        data = awards.award_to_dict(self.builtin(award_id))
        data.update(over)
        return data

    def test_nothing_local_lists_the_built_ins(self):
        found = awards.library(local=self.local)
        self.assertEqual([a.id for a in found.awards], BUILT_IN)

    def test_a_local_copy_replaces_the_built_in_in_place(self):
        data = self.copy_of("mca_store", name="My Mom's Choice")
        self.write("mca_store.award.json", data)
        found = awards.library(local=self.local)
        self.assertEqual([a.id for a in found.awards], BUILT_IN)
        mine = [a for a in found.awards if a.id == "mca_store"][0]
        self.assertEqual((mine.name, mine.origin, mine.built_in_changed), ("My Mom's Choice", "local copy", False))

    def test_a_copy_made_from_the_current_built_in_is_not_flagged(self):
        data = self.copy_of("mca_store", based_on=awards.fingerprint(self.builtin("mca_store")))
        self.write("mca_store.award.json", data)
        mine = [a for a in awards.library(local=self.local).awards if a.id == "mca_store"][0]
        self.assertFalse(mine.built_in_changed)

    def test_a_copy_of_an_older_built_in_is_flagged_and_kept(self):
        data = self.copy_of("mca_store", name="Mine", based_on="0" * 64)
        self.write("mca_store.award.json", data)
        mine = [a for a in awards.library(local=self.local).awards if a.id == "mca_store"][0]
        self.assertTrue(mine.built_in_changed)
        self.assertEqual(mine.name, "Mine")

    def test_fingerprint_ignores_based_on_and_follows_content(self):
        base = self.builtin("mca_store")
        self.assertEqual(awards.fingerprint(base), awards.fingerprint(awards.replace(base, based_on="1" * 64)))
        self.assertNotEqual(awards.fingerprint(base), awards.fingerprint(awards.replace(base, name="Other")))
        self.assertRegex(awards.fingerprint(base), r"^[0-9a-f]{64}$")

    def test_your_own_award_is_listed_after_the_built_ins(self):
        self.write("demo.award.json", award_dict())
        found = awards.library(local=self.local)
        self.assertEqual([a.id for a in found.awards], BUILT_IN + ["demo"])
        self.assertEqual(found.awards[-1].origin, "yours")

    def test_a_broken_local_file_goes_to_problems_and_the_others_still_list(self):
        self.write("demo.award.json", award_dict())
        self.write("bad.award.json", award_dict(version=2))
        (self.local / "junk.award.json").write_text("{", encoding="utf-8")
        (self.local / "notes.txt").write_text("ignored", encoding="utf-8")
        found = awards.library(local=self.local)
        self.assertEqual([a.id for a in found.awards], BUILT_IN + ["demo"])
        self.assertEqual([p["file"] for p in found.problems], ["bad.award.json", "junk.award.json"])
        self.assertIn("newer version", found.problems[0]["message"])
        self.assertTrue(all("/" not in p["file"] for p in found.problems))

    def test_two_local_files_with_one_id_list_the_first_only(self):
        self.write("a.award.json", award_dict())
        self.write("b.award.json", award_dict(name="Second"))
        found = awards.library(local=self.local)
        self.assertEqual([a.name for a in found.awards if a.id == "demo"], ["Demo Awards"])
        self.assertEqual(found.problems[0]["file"], "b.award.json")

    def test_a_missing_local_folder_is_fine(self):
        self.assertEqual(awards.library(local=self.local / "nope").problems, ())

    def test_local_dir_follows_data_dir_and_library_never_writes_there(self):
        with patch.object(config, "DATA_DIR", self.local / "data"):
            self.assertEqual(awards.local_dir(), self.local / "data" / "awards")
            awards.library()
            self.assertFalse((self.local / "data").exists())


class HistoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(db, "DB_PATH", Path(tmp.name) / "x.db")
        p.start()
        self.addCleanup(p.stop)
        db.init_db()

    def add(self, award="a", edition="2024", state="complete", sample=0, finished="2026-01-01T10:00:00",
            sites=5, urls=()):
        with db.get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO collections (award_id, edition_key, started_at, finished_at, state, sample, sites) "
                "VALUES (?,?,?,?,?,?,?)", (award, edition, finished, finished, state, sample, sites))
            for i, url in enumerate(urls):
                conn.execute("INSERT INTO collection_sites (collection_id, url, source_url, position) VALUES (?,?,?,?)",
                             (cur.lastrowid, url, f"https://src.test/{i}", i))
        return cur.lastrowid

    def test_nothing_collected_is_empty(self):
        self.assertEqual(awards.history(["a"]), {})
        self.assertEqual(awards.history([]), {})

    def test_the_latest_complete_collection_per_edition_wins(self):
        self.add(finished="2026-01-01T10:00:00", sites=3)
        self.add(finished="2026-02-01T10:00:00", sites=9)
        self.add(edition="2025", finished="2026-01-05T10:00:00", sites=4)
        self.add(award="b", sites=1)
        got = awards.history(["a"])
        self.assertEqual(got, {"a": {"2024": {"collected_at": "2026-02-01T10:00:00", "sites": 9},
                                     "2025": {"collected_at": "2026-01-05T10:00:00", "sites": 4}}})

    def test_sample_partial_failed_stopped_and_running_never_count(self):
        self.add(finished="2026-01-01T10:00:00", sites=3)           # the only one that counts
        for state in ("partial", "failed", "stopped", "running"):
            self.add(state=state, finished="2026-03-01T10:00:00", sites=99)
        self.add(sample=1, finished="2026-03-02T10:00:00", sites=98)
        self.assertEqual(awards.history(["a"])["a"]["2024"], {"collected_at": "2026-01-01T10:00:00", "sites": 3})

    def test_only_unusable_collections_leave_the_edition_out(self):
        self.add(sample=1)
        self.add(state="partial")
        self.assertEqual(awards.history(["a"]), {})

    def test_sites_falls_back_to_the_unique_urls_listed(self):
        self.add(sites=None, urls=["https://x.test/1", "https://x.test/2"])
        self.assertEqual(awards.history(["a"])["a"]["2024"]["sites"], 2)
