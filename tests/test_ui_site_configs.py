"""Check the L1 config editor (ui/app.py) against every live site config.

Exercises the editor's own Python paths, not the browser: loading a site,
building the input-variables table, the Validate button's two checks, and
the cell-edit handler. Catches a config-schema change the UI hasn't
followed (e.g. input_variables becoming a list).

The raw-header check also catches a working copy whose raw data doesn't
match its site configs: every configured column must be in the headers of
its file group (master + .backup files). It is skipped for a site whose
raw-data directory doesn't exist, so a checkout without data still runs
the rest.
"""

import copy
import unittest
from unittest.mock import patch

import ui.app as app


def _inputs(cfg: dict):
    for var_name, var_data in cfg.get("variables", {}).items():
        for attrs in var_data.get("input_variables", []):
            yield var_name, attrs


def _significant(inputs: list[dict]) -> list[dict]:
    """Drop blank fields: the edit handler writes absent begin/end as None."""
    return [{k: v for k, v in d.items() if v not in ("", None)} for d in inputs]


class UISiteConfigsTestCase(unittest.TestCase):
    def setUp(self):
        self.sites = app._site_names()
        self.assertTrue(self.sites, f"no site configs in {app.SITES_DIR}")
        notify = patch.object(app.ui, "notify")
        self.notify = notify.start()
        self.addCleanup(notify.stop)

    def test_configs_pass_editor_validation(self):
        for site in self.sites:
            with self.subTest(site=site):
                app.load_site(site)
                ok, errors = app.validate_all(app.state["cfg"])
                self.assertTrue(ok, errors[:3])
                app.build_runtime_config(app.SiteConfig(**app.state["cfg"]))

    def test_table_rows_build_for_every_variable(self):
        for site in self.sites:
            with self.subTest(site=site):
                app.load_site(site)
                for var_name, var_data in app.state["cfg"]["variables"].items():
                    rows = app._build_rows(var_name)
                    self.assertEqual(
                        len(rows), len(var_data["input_variables"]), var_name
                    )

    def test_unchanged_edit_leaves_config_unchanged(self):
        for site in self.sites:
            with self.subTest(site=site):
                app.load_site(site)
                variables = app.state["cfg"]["variables"]
                for var_name in variables:
                    before = copy.deepcopy(variables[var_name]["input_variables"])
                    handler = app._make_table_edit_handler(var_name, lambda: None)
                    for row in app._build_rows(var_name):
                        handler(dict(row))
                    self.assertEqual(
                        _significant(variables[var_name]["input_variables"]),
                        _significant(before),
                        var_name,
                    )
                self.notify.assert_not_called()

    def test_configured_columns_exist_in_raw_headers(self):
        for site in self.sites:
            with self.subTest(site=site):
                app.load_site(site)
                if not app.state["base_path"].is_dir():
                    self.skipTest(f"no raw data at {app.state['base_path']}")
                missing = []
                for var_name, attrs in _inputs(app.state["cfg"]):
                    file_stem = attrs.get("file")
                    if not file_stem:
                        continue
                    fmt = app.state["file_formats"].get(file_stem)
                    if fmt is None or attrs.get("name") not in app._get_file_vars(
                        file_stem, fmt
                    ):
                        missing.append(f"{var_name}: {file_stem}/{attrs.get('name')}")
                self.assertFalse(
                    missing,
                    f"{len(missing)} configured column(s) not in the raw file "
                    f"headers under {app.state['base_path']} (missing or stale "
                    f"raw data?): {missing[:5]}",
                )


if __name__ == "__main__":
    unittest.main()
