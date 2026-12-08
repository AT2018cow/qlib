"""Seal the three public NAV series from immutable private replay evidence."""

import json
from pathlib import Path

from publication_volume import sha256
from website_budget import MARKETS, receipt_path, validate_publication_receipt


def series_bytes(series):
    return (json.dumps(series, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()


def publish_nav(results, source, asset, *, simulation_root, commit_fn):
    from research_identity import (
        verify_account_contract,
        verify_source_manifest,
        verify_website_semantic_manifest,
    )
    from website_simulation import account_contract_for_market, validate_website_series, write_immutable

    source_sha = verify_source_manifest(source, "training")
    if len(results) != len(MARKETS) or {item["market"] for item in results} != set(MARKETS):
        raise ValueError("all three simulation accounts must succeed together")
    semantic = verify_website_semantic_manifest(results[0]["semantic_manifest"])
    path = receipt_path(simulation_root, source_sha, asset["digest"])
    provider = asset["digest"].removeprefix("sha256:")
    latest = results[0]["series"]["latest_date"]
    accounts, releases, bindings = {}, {}, {}
    for result in results:
        market = result["market"]
        if (
            result["status"] != "COMPLETED"
            or result["asset_digest"] != asset["digest"]
            or result["website_semantic_sha256"] != semantic
            or result["semantic_manifest"] != results[0]["semantic_manifest"]
        ):
            raise ValueError("website publication source/provider/semantic mismatch")
        accounts[market] = verify_account_contract(result["account_contract"], account_contract_for_market(market))
        if result["account_contract_sha256"] != accounts[market]:
            raise ValueError("website publication account mismatch")
        series = validate_website_series(result["series"], market=market)
        releases[market] = result["source_sha256"]
        cache = result["cache_sha256"]
        ledger = result["ledger_file_sha256"]
        if (
            not isinstance(cache, str)
            or len(cache) != 64
            or any(char not in "0123456789abcdef" for char in cache)
            or not isinstance(ledger, dict)
            or series["latest_date"] != latest
        ):
            raise ValueError("website result binding or valuation date mismatch")
        result_file = Path(simulation_root) / cache / provider / market / "full" / "result.json"
        bindings[market] = {
            "cache_sha256": cache,
            "series_sha256": sha256(series_bytes(series)),
            "result_sha256": sha256(result_file.read_bytes()),
            "ledger_file_sha256": ledger,
            "final_state_sha256": ledger.get("final_state.json"),
        }
    receipt = {
        "schema_version": 2,
        "status": "PUBLISHED",
        "storage": "VOLUME",
        "source_sha256": source_sha,
        "website_semantic_sha256": semantic,
        "account_contract_sha256": accounts,
        "market_release_sha256": releases,
        "asset_digest": asset["digest"],
        "latest_date": latest,
        "markets": bindings,
        # Legacy receipt readers require 12 logical publication views.
        "files": 12,
    }
    validate_publication_receipt(
        receipt,
        simulation_root=simulation_root,
        expected_source_sha256=source_sha,
        expected_semantic_sha256=semantic,
        expected_accounts=accounts,
        expected_asset_digest=asset["digest"],
        expected_latest_date=latest,
    )
    write_immutable(path, json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    commit_fn()
    return receipt


def public_nav(root, receipt, asset_digest):
    """Called only after the receipt and its private ledger bindings were validated."""
    if receipt.get("storage") != "VOLUME":
        raise ValueError("public archive requires a Volume-only website receipt")
    payload = {}
    for market, binding in receipt["markets"].items():
        path = Path(root) / binding["cache_sha256"] / asset_digest.removeprefix("sha256:") / market / "full"
        series = json.loads((path / "result.json").read_bytes())["series"]
        content = series_bytes(series)
        if sha256(content) != binding["series_sha256"]:
            raise ValueError("public NAV payload differs from the validated receipt")
        payload[market] = content.decode()
    return payload
