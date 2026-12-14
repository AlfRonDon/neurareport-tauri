import json
import shutil

import pytest

from backend.app.repositories.state.store import StateStore
from backend.app.services.templates import bundled_seed as bs


@pytest.fixture()
def store(tmp_path):
    return StateStore(base_dir=tmp_path / "state")


def _names(store):
    return sorted(t["name"] for t in store.list_templates())


def test_first_run_installs_all_five(tmp_path, store):
    ids = bs.seed_bundled_templates(tmp_path / "uploads", state=store)
    assert len(ids) == 5
    assert _names(store) == [
        "Amps Report", "Batch Report", "Consolidate Report", "Consumption Report", "Run Hours Report",
    ]
    for tid in ids:
        rec = store.get_template_record(tid)
        assert rec["status"] == "approved"
        tdir = tmp_path / "uploads" / tid
        assert (tdir / "report_final.html").is_file()
        json.loads((tdir / "contract.json").read_text(encoding="utf-8"))


def test_second_run_is_noop(tmp_path, store):
    bs.seed_bundled_templates(tmp_path / "uploads", state=store)
    assert bs.seed_bundled_templates(tmp_path / "uploads", state=store) == []
    assert len(store.list_templates()) == 5


def test_deleted_template_stays_deleted_until_content_changes(tmp_path, store):
    ids = bs.seed_bundled_templates(tmp_path / "uploads", state=store)
    with store.transaction() as st:
        st["templates"].pop(ids[0])
    assert bs.seed_bundled_templates(tmp_path / "uploads", state=store) == []
    assert len(store.list_templates()) == 4


def test_changed_content_reinstalls_that_template_only(tmp_path, store):
    bundle = tmp_path / "bundle"
    shutil.copytree(bs.BUNDLED_DIR, bundle)
    bs.seed_bundled_templates(tmp_path / "uploads", state=store, bundled_dir=bundle)
    target = next(bundle.iterdir())
    (target / "report_final.html").write_text("<html>v2</html>", encoding="utf-8")
    ids = bs.seed_bundled_templates(tmp_path / "uploads", state=store, bundled_dir=bundle)
    assert ids == [bs._template_id(target.name)]
    assert (tmp_path / "uploads" / ids[0] / "report_final.html").read_text(encoding="utf-8") == "<html>v2</html>"
    assert len(store.list_templates()) == 5


def test_missing_bundle_and_bad_folder_do_not_raise(tmp_path, store):
    assert bs.seed_bundled_templates(tmp_path / "u", state=store, bundled_dir=tmp_path / "none") == []
    bundle = tmp_path / "bundle"
    (bundle / "01-Bad").mkdir(parents=True)
    (bundle / "01-Bad" / "mapping_keys.json").write_text("{not json", encoding="utf-8")
    assert bs.seed_bundled_templates(tmp_path / "u", state=store, bundled_dir=bundle) == []


def test_mapping_keys_reach_template_record(tmp_path, store):
    ids = bs.seed_bundled_templates(tmp_path / "uploads", state=store)
    batch = next(i for i in ids if "batch-report" in i)
    assert store.get_template_record(batch)["mapping_keys"] == ["recipe_code", "shift_filter"]
