"""Exercise sequential CSIndex recovery without contacting the provider."""

import json
import time

import pandas as pd
import pytest
import requests

from data_ingest import csindex
from data_ingest.cache import IngestCache
from data_ingest.pipeline import OverlayPipeline


@pytest.fixture
def files(monkeypatch):
    # Stub only the Excel decoder; exercise date, code and universe checks.
    def decode(stream):
        day, size = stream.read().decode().split(":")
        size = int(size)
        code = {count: symbol for symbol, count in csindex.MARKETS.values()}.get(size, "000300")
        return pd.DataFrame([[day, code, "", "", 600000 + i, "", "", "", "", 100 / size] for i in range(size)])

    monkeypatch.setattr(pd, "read_excel", decode)
    return {
        f"{code}{kind}.xls": f"{day}:{size}".encode()
        for code, size in csindex.MARKETS.values()
        for kind, day in (("cons", "20261215"), ("closeweight", "20261130"))
    }


@pytest.mark.parametrize("existing", [False, True])
def test_last_file_failure_resumes_across_workers(tmp_path, files, existing):
    day = "2026-12-15"
    calls = []
    last = "000852closeweight.xls"

    def fetch(url):
        name = url.rsplit("/", 1)[-1]
        calls.append(name)
        if name == last and calls.count(last) == 1:
            raise requests.Timeout()
        return files[name]

    def run(refresh):
        pipeline = OverlayPipeline(cache=IngestCache(tmp_path, day), csindex_fetch=fetch, require_weights=True)
        return pipeline._load_memberships(tuple(csindex.MARKETS), day, refresh)

    if existing:
        OverlayPipeline(
            cache=IngestCache(tmp_path, day), csindex_fetch=lambda url: files[url.split("/")[-1]]
        )._load_memberships(tuple(csindex.MARKETS), day, False)
    with pytest.raises(requests.Timeout):
        run(existing)
    assert (IngestCache(tmp_path, day).directory / "memberships.json").exists() == existing
    resumed = run(True)
    assert calls == [*files, last]
    fresh = run(True)
    assert calls == [*files, last, *files]
    for market, snapshot in resumed.items():
        assert snapshot.members == fresh[market].members
        assert snapshot.raw_sha256 == fresh[market].raw_sha256
        assert snapshot.weights_sha256 == fresh[market].weights_sha256


def test_resume_preserves_file_times_and_oldest_ttl(tmp_path, files, monkeypatch):
    from data_ingest.pipeline import _membership_payload

    cache = IngestCache(tmp_path, "2026-12-15")
    start = 1797338400
    now = start
    monkeypatch.setattr(time, "time", lambda: now)

    def fetch(url):
        if "closeweight" in url and now == start:
            raise requests.Timeout()
        return files[url.split("/")[-1]]

    def load():
        return OverlayPipeline(cache=cache, csindex_fetch=fetch)._load_memberships(("csi300",), cache.trade_date, True)

    with pytest.raises(requests.Timeout):
        load()
    now += 3500
    saved = load()
    evidence = _membership_payload(cache.load_memberships()["parsed"])["csi300"]
    assert evidence["fetched_at_utc"] == time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start))
    assert evidence["weights_fetched_at_utc"] == time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    now += 101
    assert cache.load_memberships() is None
    assert cache.load_memberships(max_age_seconds=None)["parsed"] == saved


@pytest.mark.parametrize("defect", ["short", "duplicate", "missing", "index", "weight", "empty", "future"])
def test_invalid_weights_never_checkpointed(tmp_path, files, monkeypatch, defect):
    cache = IngestCache(tmp_path, "2026-12-15")
    decode = pd.read_excel

    def damaged(stream):
        frame = decode(stream)
        if frame.iloc[0, 0] == "20261130":
            if defect == "short":
                return frame.iloc[:1]
            if defect == "duplicate":
                frame.iloc[1, 4] = frame.iloc[0, 4]
            if defect == "missing":
                frame.iloc[1, 4] = None
            if defect == "index":
                frame[1] = "000905"
            if defect == "weight":
                frame.iloc[1, 9] = float("inf")
            if defect == "empty":
                frame[9] = 0
            if defect == "future":
                frame[0] = "20261231"
        return frame

    monkeypatch.setattr(pd, "read_excel", damaged)
    with pytest.raises(csindex.CSIndexError, match="closeweight"):
        csindex.fetch_membership("csi300", cache=cache, fetch=lambda url: files[url.split("/")[-1]])
    paths = list(cache.directory.glob("csindex-*.json"))
    assert len(paths) == 1 and json.loads(paths[0].read_text())["url"].endswith("cons.xls")


def test_reject_partial_stale_corrupt_and_expired_checkpoints(tmp_path, files):
    cache = IngestCache(tmp_path, "2026-12-15")
    replies = iter([b"20261215:1", b"20261214:300", files["000300cons.xls"], b"20261215:300", b"20261215:300"])

    def read():
        return csindex.fetch_membership("csi300", fetch=lambda url: next(replies), require_weights=False, cache=cache)

    with pytest.raises(csindex.CSIndexError, match="expected 300"):
        read()
    assert read().asof == "2026-12-14"
    assert read().asof == "2026-12-15"
    (path,) = cache.directory.glob("csindex-*.json")
    for key, value in [("sha256", "bad"), ("fetched", 0)]:
        payload = json.loads(path.read_text())
        payload[key] = value
        path.write_text(json.dumps(payload))
        assert read().asof == "2026-12-15"
    assert list(replies) == []


@pytest.mark.parametrize(
    "status,hint,waits",
    [(403, None, []), (429, "90", []), (429, "12", [15]), (429, "60", [60]), (503, None, [15])],
)
def test_csindex_retry_policy(monkeypatch, status, hint, waits):
    sleeps, calls = [], []

    def get(url, **kwargs):
        calls.append(url)
        response = requests.Response()
        response.status_code = status if len(calls) == 1 else 200
        response._content = b"ok"
        if hint:
            response.headers["Retry-After"] = hint
        return response

    monkeypatch.setattr(csindex.requests, "get", get)
    monkeypatch.setattr(csindex.time, "sleep", sleeps.append)
    if waits:
        assert csindex.CSIndexFetcher()("example.xls") == b"ok"
    else:
        with pytest.raises(requests.HTTPError):
            csindex.CSIndexFetcher()("example.xls")
    assert sleeps == waits
    assert len(calls) == len(waits) + 1


def test_connection_outage_stops_at_three_attempts(monkeypatch):
    waits, calls = [], []

    def get(url, *, timeout):
        calls.append(timeout)
        raise requests.ConnectTimeout(str(len(calls)))

    monkeypatch.setattr(csindex.requests, "get", get)
    monkeypatch.setattr(csindex.time, "sleep", waits.append)
    with pytest.raises(requests.ConnectTimeout, match="^3$"):
        csindex.fetch_all_memberships()
    assert calls == [(10, 120)] * 3
    assert waits == [15, 120]


def test_wait_budget_shared_across_markets_and_reentry(files, monkeypatch, capsys):
    waits, calls = [], []

    def get(url, **kwargs):
        name = url.rsplit("/", 1)[-1]
        calls.append(name)
        if calls.count(name) <= (2 if name.startswith("000300") else 1):
            raise requests.ConnectionError(name)
        response = requests.Response()
        response.status_code = 200
        response._content = files[name]
        return response

    monkeypatch.setattr(csindex.requests, "get", get)
    monkeypatch.setattr(csindex.time, "sleep", waits.append)
    pipeline = OverlayPipeline(require_weights=True)
    pipeline._load_memberships(("csi300", "csi500"), "2026-12-15", True)
    assert waits == [15, 120, 15, 120, 15, 15]
    with pytest.raises(requests.ConnectionError, match="000852cons"):
        pipeline._load_memberships(("csi1000",), "2026-12-15", True)
    assert calls.count("000852cons.xls") == 1 and sum(waits) == 300
    assert "insufficient wait budget" in capsys.readouterr().out
    # A new recovery worker gets its own budget.
    calls.clear()
    OverlayPipeline()._load_memberships(("csi1000",), "2026-12-15", True)
    assert calls.count("000852cons.xls") == 2


def test_retry_after_cannot_be_shortened_to_fit_budget(monkeypatch):
    response = requests.Response()
    response.status_code = 429
    response.headers["Retry-After"] = "45"
    monkeypatch.setattr(csindex.requests, "get", lambda *a, **kw: response)
    monkeypatch.setattr(csindex.time, "sleep", lambda delay: pytest.fail("unexpected retry"))
    with pytest.raises(requests.HTTPError):
        csindex.CSIndexFetcher(remaining_wait=30)("example.xls")
