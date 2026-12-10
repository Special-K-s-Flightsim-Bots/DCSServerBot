"""The Settings area's file listing is MEMOISED, and the memo cannot go stale.

Pins the two halves of the discovery memo, on the real helpers and a real config tree:

* REPEATED DISCOVERY OVER AN UNCHANGED TREE WALKS THE FILESYSTEM ONCE — every ``Path.glob`` /
  ``Path.rglob`` call is counted, and only the first of N readings may spend any;
* A CHANGE TO THE TREE ANSWERS ON THE VERY NEXT CALL — a service file added, a service file removed
  and a schema file dropped beside a service's own schema all move the answer immediately, with no
  restart and nothing to invalidate by hand. The memo is verified against the entry NAMES of the
  directories it read, never against a timestamp, so this holds even inside one clock tick.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from services.webservice.pages import settings as settings_page

REPO_ROOT = Path(__file__).resolve().parents[1]
SAMPLES = REPO_ROOT / "samples"

MAIN_YAML = """\
guild_id: 112233445566
guild_name: My Server
language: en
plugins:
  - mission
"""


def _config_tree(path: Path) -> Path:
    """A config tree carrying two REAL service files, so discovery reads real schema directories."""
    (path / "services").mkdir(parents=True)
    (path / "main.yaml").write_text(MAIN_YAML, encoding="utf-8")
    for name in ("dashboard", "monitoring"):
        path.joinpath("services", f"{name}.yaml").write_text(
            (SAMPLES / "services" / f"{name}.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    return path


@pytest.fixture
def walk_counter(monkeypatch):
    """Count every ``Path.glob`` / ``Path.rglob`` the discovery does."""
    counts = {"glob": 0, "rglob": 0}
    original_glob, original_rglob = Path.glob, Path.rglob

    def counting_glob(self, pattern, **kwargs):
        counts["glob"] += 1
        return original_glob(self, pattern, **kwargs)

    def counting_rglob(self, pattern, **kwargs):
        counts["rglob"] += 1
        return original_rglob(self, pattern, **kwargs)

    monkeypatch.setattr(Path, "glob", counting_glob)
    monkeypatch.setattr(Path, "rglob", counting_rglob)
    return counts


def test_repeated_discovery_walks_the_tree_once(tmp_path, walk_counter):
    config = _config_tree(tmp_path)
    first = settings_page.discover_files(config)
    walked = dict(walk_counter)
    assert walked["glob"] > 0, "the first reading did not walk the tree at all"

    for _ in range(5):
        again = settings_page.discover_files(config)
        assert [(e.kind, e.name, e.primary_schema) for e in again] == \
               [(e.kind, e.name, e.primary_schema) for e in first]
    assert walk_counter == walked, f"a repeat reading re-walked the tree: {walk_counter} vs {walked}"


def test_adding_a_config_file_answers_on_the_next_call(tmp_path):
    config = _config_tree(tmp_path)
    before = {e.name for e in settings_page.discover_files(config) if e.kind == settings_page.KIND_SERVICE}
    (config / "services" / "brandnew.yaml").write_text("DEFAULT: {}\n", encoding="utf-8")
    after = {e.name for e in settings_page.discover_files(config) if e.kind == settings_page.KIND_SERVICE}
    assert after - before == {"brandnew"}, "a new service file did not answer after the memo"


def test_removing_a_config_file_answers_on_the_next_call(tmp_path):
    config = _config_tree(tmp_path)
    before = {e.name for e in settings_page.discover_files(config) if e.kind == settings_page.KIND_SERVICE}
    (config / "services" / "monitoring.yaml").unlink()
    after = {e.name for e in settings_page.discover_files(config) if e.kind == settings_page.KIND_SERVICE}
    assert before - after == {"monitoring"}, "a removed service file was still listed by the memo"


def test_a_schema_file_beside_a_service_answers_on_the_next_call(tmp_path, monkeypatch):
    """The repo half of the listing: a partial dropped into a service's ``schemas/`` is seen at once."""
    repo = tmp_path / "repo"
    (repo / "services" / "dashboard" / "schemas").mkdir(parents=True)
    (repo / "schemas").mkdir()
    monkeypatch.setattr(settings_page, "_REPO_ROOT", repo)
    config = _config_tree(tmp_path / "config")

    entries = {e.name: e for e in settings_page.discover_files(config)}
    assert entries["dashboard"].primary_schema is None, "a service with no schema file is read-only"

    (repo / "services" / "dashboard" / "schemas" / "dashboard_schema.yaml").write_text(
        "type: map\n", encoding="utf-8")
    entries = {e.name: e for e in settings_page.discover_files(config)}
    assert entries["dashboard"].primary_schema is not None
    assert entries["dashboard"].primary_schema.endswith("dashboard_schema.yaml")
