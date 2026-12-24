import json
import tempfile
import unittest
from pathlib import Path

from author_crawler.config import RECIPES_DIR
from author_crawler.scrapers.recipe import (
    RecipeError, load_recipe, recipe_to_dict, save_recipe,
)


def _recipe(**overrides):
    data = {
        "name": "demo",
        "site": "https://award.test",
        "seeds": {"urls": ["https://award.test/winners"]},
        "extract": {"per_page": "one", "rule": {"type": "link_text", "text": "website"}},
    }
    data.update(overrides)
    return data


def _bad(**overrides):
    """The RecipeError message for _recipe(**overrides)."""
    try:
        load_recipe(_recipe(**overrides))
    except RecipeError as exc:
        return str(exc)
    raise AssertionError("recipe was accepted")


FULL = _recipe(
    fetcher="browser", concurrency=3, delay=0.5,
    seeds={"template": "https://award.test/{n}-annual/books-{season}-{year}/",
           "vars": {"n": {"range": [19, 13], "format": "ordinal"},
                    "season": {"values": ["spring", "fall"]},
                    "year": {"range": [2020, 2026]}}},
    layers=[
        {"pagination": {"type": "query", "param": "page", "start": 1, "step": 1,
                        "extra": {"limit": "50"}, "first_bare": True},
         "follow": [{"type": "css", "selector": "div.card a", "scope": "main",
                     "exclude_urls": ["https://award.test/about"]},
                    {"type": "wraps_img", "url_regex": "/book/"}],
         "max_pages": 7},
        {"pagination": {"type": "next", "rule": {"type": "link_text", "text": "next", "match": "contains"}},
         "follow": {"type": "url", "url_regex": "/author/", "exclude_regex": "/tag/"}},
        {"pagination": {"type": "path", "template": "{url}page/{n}/"},
         "follow": {"type": "label", "label": "Website"}},
    ],
    extract={"per_page": "many", "rule": [{"type": "first_external"}, {"type": "link_text", "text": "x"}],
             "pagination": {"type": "path", "template": "{url}page/{n}/"}, "max_pages": 9},
    discovery={"note": "anything", "nested": {"a": 1}},
)


class TestLoad(unittest.TestCase):
    def test_minimal_recipe_gets_defaults(self):
        recipe = load_recipe(_recipe())
        self.assertEqual(recipe.fetcher, "requests")
        self.assertEqual(recipe.concurrency, 5)
        self.assertEqual(recipe.delay, 0.0)
        self.assertEqual(recipe.layers, ())
        self.assertEqual(recipe.seeds.urls, ("https://award.test/winners",))

    def test_full_recipe_round_trips_through_dict(self):
        recipe = load_recipe(FULL)
        self.assertEqual(load_recipe(recipe_to_dict(recipe)), recipe)

    def test_round_trips_through_file_with_indent_and_newline(self):
        recipe = load_recipe(FULL)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "demo.json"
            save_recipe(recipe, path)
            text = path.read_text(encoding="utf-8")
            self.assertTrue(text.endswith("}\n"))
            self.assertIn('\n  "name": "demo"', text)
            self.assertEqual(load_recipe(path), recipe)

    def test_template_vars_are_ordered_as_in_template(self):
        recipe = load_recipe(FULL)
        self.assertEqual([n for n, _ in recipe.seeds.vars], ["n", "season", "year"])

    def test_single_rule_and_list_forms_both_load(self):
        one = load_recipe(_recipe(layers=[{"follow": {"type": "wraps_img"}}]))
        many = load_recipe(_recipe(layers=[{"follow": [{"type": "wraps_img"}, {"type": "url"}]}]))
        self.assertEqual(len(one.layers[0].follow), 1)
        self.assertEqual(len(many.layers[0].follow), 2)

    def test_input_seeds(self):
        self.assertTrue(load_recipe(_recipe(seeds={"input": True})).seeds.input)

    def test_discovery_is_free_form(self):
        self.assertEqual(load_recipe(_recipe(discovery={"zzz": [1, 2]})).discovery, {"zzz": [1, 2]})

    def test_all_shipped_recipes_load(self):
        files = sorted(p for p in RECIPES_DIR.glob("*.json") if p.name != "library.json")  # library.json is the award manifest
        self.assertEqual(
            [f.stem for f in files],
            ["bookfest", "ibpa", "indie_excellence", "mca_store", "naiwe", "pageturner"],
        )
        for path in files:
            with self.subTest(recipe=path.name):
                recipe = load_recipe(path)
                self.assertEqual(recipe.name, path.stem)
                self.assertIn("hand-written from", recipe.discovery["note"])
                self.assertEqual(load_recipe(recipe_to_dict(recipe)), recipe)

    def test_missing_file_and_bad_json_are_recipe_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RecipeError, "cannot read"):
                load_recipe(Path(tmp) / "nope.json")
            bad = Path(tmp) / "bad.json"
            bad.write_text("{not json", encoding="utf-8")
            with self.assertRaisesRegex(RecipeError, "bad.json.*not valid JSON"):
                load_recipe(bad)

    def test_file_errors_name_the_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.json"
            path.write_text(json.dumps(_recipe(bogus=1)), encoding="utf-8")
            with self.assertRaisesRegex(RecipeError, r"r\.json: bogus"):
                load_recipe(path)


class TestInvalid(unittest.TestCase):
    def test_unknown_top_level_key(self):
        self.assertIn("bogus: unknown key", _bad(bogus=1))

    def test_unknown_key_in_nested_objects(self):
        self.assertIn("layers[0].bogus", _bad(layers=[{"follow": {"type": "url"}, "bogus": 1}]))
        self.assertIn("extract.rule.url_regx", _bad(extract={"per_page": "one", "rule": {"type": "url", "url_regx": "x"}}))
        self.assertIn("seeds.bogus", _bad(seeds={"urls": ["https://award.test/"], "bogus": 1}))

    def test_rule_key_of_another_type_is_unknown(self):
        self.assertIn("selector: unknown key", _bad(extract={"per_page": "one", "rule": {"type": "wraps_img", "selector": "a"}}))

    def test_unknown_rule_type_names_the_field(self):
        msg = _bad(layers=[{"follow": [{"type": "url"}, {"type": "foo"}]}])
        self.assertIn("layers[0].follow[1].type: unknown rule type 'foo'", msg)

    def test_missing_rule_type(self):
        self.assertIn("extract.rule.type: is required", _bad(extract={"per_page": "one", "rule": {}}))

    def test_unknown_pagination_type(self):
        self.assertIn("layers[0].pagination.type: unknown pagination type 'cursor'",
                      _bad(layers=[{"follow": {"type": "url"}, "pagination": {"type": "cursor"}}]))

    def test_bad_regex(self):
        msg = _bad(extract={"per_page": "one", "rule": {"type": "url", "url_regex": "(unclosed"}})
        self.assertIn("extract.rule.url_regex: bad regular expression", msg)
        msg = _bad(layers=[{"follow": {"type": "url", "exclude_regex": "[a-"}}])
        self.assertIn("layers[0].follow.exclude_regex", msg)

    def test_bad_css(self):
        msg = _bad(extract={"per_page": "one", "rule": {"type": "css", "selector": "div[["}})
        self.assertIn("extract.rule.selector: bad CSS selector", msg)
        msg = _bad(extract={"per_page": "one", "rule": {"type": "url", "scope": ">>"}})
        self.assertIn("extract.rule.scope: bad CSS selector", msg)

    def test_template_var_mismatch(self):
        seeds = {"template": "https://award.test/{year}/{season}", "vars": {"year": {"range": [1, 2]}}}
        self.assertIn("template uses {season}", _bad(seeds=seeds))
        seeds = {"template": "https://award.test/{year}", "vars": {"year": {"range": [1, 2]}, "extra": {"values": ["a"]}}}
        self.assertIn("seeds.vars.extra: is not used in the template", _bad(seeds=seeds))

    def test_template_without_vars(self):
        self.assertIn("seeds.vars", _bad(seeds={"template": "https://award.test/{year}"}))

    def test_var_needs_exactly_one_of_range_or_values(self):
        seeds = {"template": "https://award.test/{y}", "vars": {"y": {"range": [1, 2], "values": ["a"]}}}
        self.assertIn("seeds.vars.y: needs exactly one", _bad(seeds=seeds))
        seeds = {"template": "https://award.test/{y}", "vars": {"y": {}}}
        self.assertIn("seeds.vars.y: needs exactly one", _bad(seeds=seeds))

    def test_ordinal_format_only_for_ranges(self):
        seeds = {"template": "https://award.test/{y}", "vars": {"y": {"values": ["a"], "format": "ordinal"}}}
        self.assertIn("seeds.vars.y.format", _bad(seeds=seeds))

    def test_first_external_in_follow_is_rejected(self):
        msg = _bad(layers=[{"follow": {"type": "first_external"}}])
        self.assertIn("layers[0].follow.type: first_external can only be used in extract", msg)

    def test_first_external_in_next_pagination_is_rejected(self):
        msg = _bad(layers=[{"follow": {"type": "url"},
                            "pagination": {"type": "next", "rule": {"type": "first_external"}}}])
        self.assertIn("layers[0].pagination.rule.type", msg)

    def test_no_seed_form(self):
        self.assertIn("seeds: needs exactly one of 'urls', 'template' or 'input' (found: none)", _bad(seeds={}))

    def test_two_seed_forms(self):
        msg = _bad(seeds={"urls": ["https://award.test/"], "input": True})
        self.assertIn("seeds: needs exactly one", msg)
        self.assertIn("urls, input", msg)

    def test_seed_urls_must_be_http(self):
        self.assertIn("seeds.urls[0]", _bad(seeds={"urls": ["ftp://award.test/"]}))
        self.assertIn("seeds.urls", _bad(seeds={"urls": []}))

    def test_site_must_be_http(self):
        self.assertIn("site: must be an http(s) URL", _bad(site="award.test"))
        self.assertIn("site: must be an http(s) URL", _bad(site="ftp://award.test"))

    def test_bad_scalars(self):
        self.assertIn("fetcher: must be one of", _bad(fetcher="curl"))
        self.assertIn("concurrency: must be at least 1", _bad(concurrency=0))
        self.assertIn("concurrency: must be an integer", _bad(concurrency=True))
        self.assertIn("delay:", _bad(delay=-1))
        self.assertIn("name: may only contain", _bad(name="a/b"))
        self.assertIn("extract.per_page", _bad(extract={"per_page": "few", "rule": {"type": "url"}}))

    def test_missing_required_keys(self):
        for key in ("name", "site", "seeds", "extract"):
            data = _recipe()
            del data[key]
            with self.subTest(key=key), self.assertRaisesRegex(RecipeError, f"{key}: is required"):
                load_recipe(data)

    def test_rule_missing_its_parameter(self):
        self.assertIn("extract.rule.label: is required", _bad(extract={"per_page": "one", "rule": {"type": "label"}}))

    def test_path_pagination_template_needs_url_and_n(self):
        for template in ("page/{n}/", "{url}page/", "{url}{n}/{x}"):
            with self.subTest(template=template):
                msg = _bad(layers=[{"follow": {"type": "url"}, "pagination": {"type": "path", "template": template}}])
                self.assertIn("layers[0].pagination.template", msg)

    def test_extract_pagination_loads_with_defaults(self):
        ext = load_recipe(_recipe(extract={"per_page": "many", "rule": {"type": "url"},
                                           "pagination": {"type": "query", "param": "page"}})).extract
        self.assertEqual((ext.pagination.type, ext.max_pages), ("query", 200))
        self.assertEqual(load_recipe(_recipe()).extract.pagination.type, "none")

    def test_extract_pagination_round_trips(self):
        recipe = load_recipe(FULL)
        self.assertEqual(recipe.extract.max_pages, 9)
        self.assertEqual(recipe_to_dict(recipe)["extract"]["pagination"]["type"], "path")
        self.assertNotIn("pagination", recipe_to_dict(load_recipe(_recipe()))["extract"])

    def test_extract_pagination_rejected_with_per_page_one(self):
        rule = {"type": "url"}
        msg = _bad(extract={"per_page": "one", "rule": rule, "pagination": {"type": "query", "param": "p"}})
        self.assertIn("extract.pagination: only goes with per_page 'many'", msg)
        self.assertIn("extract.max_pages: only goes with", _bad(extract={"per_page": "one", "rule": rule, "max_pages": 3}))

    def test_extract_pagination_is_validated_like_layer_pagination(self):
        rule = {"type": "url"}
        self.assertIn("extract.pagination.type: unknown pagination type",
                      _bad(extract={"per_page": "many", "rule": rule, "pagination": {"type": "x"}}))
        self.assertIn("extract.max_pages: must be at least 1",
                      _bad(extract={"per_page": "many", "rule": rule, "max_pages": 0}))

    def test_skip_publishers_round_trips(self):
        data = _recipe(extract={"per_page": "one", "rule": {"type": "url"},
                                "skip_publishers": {"authors": "a.author"}})
        recipe = load_recipe(data)
        self.assertEqual(recipe.extract.skip_publishers_authors, "a.author")
        self.assertEqual(recipe_to_dict(recipe)["extract"]["skip_publishers"], {"authors": "a.author"})
        self.assertEqual(load_recipe(recipe_to_dict(recipe)), recipe)
        self.assertNotIn("skip_publishers", recipe_to_dict(load_recipe(_recipe()))["extract"])

    def test_skip_publishers_is_validated(self):
        def bad(block, per_page="one"):
            return _bad(extract={"per_page": per_page, "rule": {"type": "url"}, "skip_publishers": block})

        self.assertIn("extract.skip_publishers: only goes with per_page 'one'", bad({"authors": "a"}, "many"))
        self.assertIn("extract.skip_publishers: must be an object", bad(True))
        self.assertIn("extract.skip_publishers: must be an object", bad(None))
        self.assertIn("extract.skip_publishers.authors: is required", bad({}))
        self.assertIn("extract.skip_publishers.author: unknown key", bad({"author": "a"}))
        self.assertIn("extract.skip_publishers.authors: bad CSS selector", bad({"authors": "a[["}))
        self.assertIn("extract.skip_publishers.authors: must be a non-empty string", bad({"authors": ""}))

    def test_query_pagination_needs_param(self):
        msg = _bad(layers=[{"follow": {"type": "url"}, "pagination": {"type": "query"}}])
        self.assertIn("layers[0].pagination.param: is required", msg)

    def test_empty_rule_list(self):
        self.assertIn("layers[0].follow: must not be an empty list", _bad(layers=[{"follow": []}]))


if __name__ == "__main__":
    unittest.main()
