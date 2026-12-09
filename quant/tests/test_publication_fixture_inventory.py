"""The retained fixtures must be byte-identical to the inventory's archived inputs."""

import csv
import hashlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INVENTORY = ROOT / "quant/data/publication_archive/20261208-inventory.csv"
FIXTURES = ROOT / "quant/tests/fixtures/publication"


def test_retained_publication_fixtures_match_frozen_inventory():
    with INVENTORY.open(encoding="utf-8", newline="") as stream:
        entries = {row["legacy_path"]: row for row in csv.DictReader(stream)}
    assert len(entries) == 794

    retained = set()
    for row in entries.values():
        disposition = row["disposition"]
        target = row["replacement_path"]
        if disposition == "archive_only":
            assert not target
            continue
        assert disposition in {"website_fixture", "paper_nav_fixture"}
        path = ROOT / target
        assert FIXTURES in path.parents
        assert path not in retained
        payload = path.read_bytes()
        assert len(payload) == int(row["bytes"]), target
        assert hashlib.sha256(payload).hexdigest() == row["sha256"], target
        retained.add(path)
    assert retained == {path for path in FIXTURES.rglob("*") if path.is_file()}
