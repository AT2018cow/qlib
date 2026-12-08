"""Prepare an isolated baseline and byte-preserving backup from a pinned Git tree."""

import argparse
import gzip
import io
import json
import re
import subprocess
import tarfile
from pathlib import Path

import publication_volume as store


def prepare(commit, session, usage, output):
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("supply a full immutable Git commit")
    prefix = "quant/data/signals/"
    original = subprocess.check_output(
        ["git", "archive", "--format=tar", commit, prefix.rstrip("/"), "quant/data/website_simulation"],
    )
    allowed = {}
    inventory = {}
    with tarfile.open(fileobj=io.BytesIO(original), mode="r:") as archive:
        for entry in archive:
            if entry.isdir():
                continue
            if not entry.isfile() or entry.name in inventory:
                raise ValueError(f"unexpected or duplicate historical file: {entry.name}")
            blob = archive.extractfile(entry).read()
            inventory[entry.name] = store.sha256(blob)
            name = entry.name.removeprefix(prefix)
            if entry.name.startswith(prefix) and (
                ("/" not in name and re.fullmatch(r"\d{4}-\d{2}-\d{2}_.*", name))
                or name == store.NAME_MAP
                or name in {f"{market}_website_performance.json" for market in store.MARKETS}
            ):
                allowed[name] = blob.decode("utf-8")
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    receipt = store.seed(output, allowed, commit, session, usage)
    backup = gzip.compress(original, mtime=0)
    backup_name = f"git-history-{commit}.tar.gz"
    (output / backup_name).write_bytes(backup)
    report = {
        "baseline": receipt,
        "baseline_file_sha256": store.sha256((output / "baseline.json").read_bytes()),
        "backup": backup_name,
        "backup_file_sha256": store.sha256(backup),
        "git_files": inventory,
    }
    (output / "inventory.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return {"baseline": receipt, "backup": backup_name, "git_files": len(inventory)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--session-date", required=True)
    parser.add_argument("--usage-date", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(prepare(args.commit, args.session_date, args.usage_date, args.output), indent=2))
