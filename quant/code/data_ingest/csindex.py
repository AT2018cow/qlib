"""Official CSIndex constituent and weight snapshots."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date
from io import BytesIO
from typing import Callable

import pandas as pd
import requests

from data_ingest.cache import IngestCache
from data_ingest.http_retry import permanent_client_error, retry_after_seconds
from data_ingest.manifest import sha256_bytes
from data_ingest.model import Membership
from data_ingest.symbols import normalize_code

CSINDEX_BASE = "https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/file/autofile"
MARKETS = {
    "csi300": ("000300", 300),
    "csi500": ("000905", 500),
    "csi1000": ("000852", 1000),
}


class CSIndexError(RuntimeError):
    """Raised when the official constituent file is missing or malformed."""


@dataclass
class CSIndexFetcher:
    """Share one retry sleep budget across sequential files in a provider build."""

    remaining_wait: float = 300

    def __call__(self, url: str) -> bytes:
        name = url.rsplit("/", 1)[-1]
        for attempt in range(1, 4):
            print(f"[csindex] fetching {name} attempt={attempt}/3", flush=True)
            try:
                response = requests.get(url, timeout=(10, 120))
                response.raise_for_status()
                return response.content
            except requests.RequestException as exc:
                response = exc.response
                status = response.status_code if response is not None else None
                hint = retry_after_seconds(response.headers.get("Retry-After")) if response is not None else None
                reason = f"HTTP {status}" if status else type(exc).__name__
                if attempt == 3 or permanent_client_error(status) or (hint is not None and hint > 60):
                    print(f"[csindex] {name} {reason}; no further retry", flush=True)
                    raise
                delay = max((15, 120)[attempt - 1], hint or 0)
                if delay > self.remaining_wait:
                    print(
                        f"[csindex] {name} {reason}; insufficient wait budget: "
                        f"need={delay:g}s remaining={self.remaining_wait:g}s; no further retry",
                        flush=True,
                    )
                    raise
                self.remaining_wait -= delay
                print(
                    f"[csindex] {name} {reason}; retry in {delay:g}s remaining={self.remaining_wait:g}s",
                    flush=True,
                )
                time.sleep(delay)


def _as_date(value) -> str:
    text = str(value).strip().replace("/", "-")
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text[:10]


def _as_code(value) -> str:
    text = str(value).strip()
    if text.endswith(".0"):
        text = text[:-2]
    digits = "".join(character for character in text if character.isdigit())
    if len(digits) > 6:
        digits = digits[-6:]
    return normalize_code(digits.zfill(6))


def _parse_cons(content: bytes) -> tuple[str, list[str]]:
    # The official XLS has a bilingual header row.  Read positionally rather
    # than depending on a localized column name.
    frame = pd.read_excel(BytesIO(content))
    if frame.shape[1] < 6:
        raise CSIndexError(f"constituent file has too few columns: {frame.shape[1]}")
    dates = sorted({_as_date(value) for value in frame.iloc[:, 0].tolist()})
    if len(dates) != 1:
        raise CSIndexError(f"constituent file must contain one date, got {dates[:5]}")
    members = sorted({_as_code(value) for value in frame.iloc[:, 4].tolist()})
    return dates[0], members


def _parse_weights(content: bytes, symbol: str, expected: int) -> str:
    frame = pd.read_excel(BytesIO(content))
    if frame.shape[1] < 10:
        raise CSIndexError(f"weight file has too few columns: {frame.shape[1]}")
    if len(frame) != expected:
        raise CSIndexError(f"weight file expected {expected} rows, got {len(frame)}")

    def digits(value):
        text = str(value).strip().removesuffix(".0")
        if not text.isdigit() or not 1 <= len(text) <= 6 or int(text) == 0:
            raise CSIndexError(f"invalid weight file code: {value!r}")
        return text.zfill(6)

    if any(digits(value) != symbol for value in frame.iloc[:, 1]):
        raise CSIndexError(f"weight file index mismatch: expected {symbol}")
    if len({normalize_code(digits(value)) for value in frame.iloc[:, 4]}) != expected:
        raise CSIndexError("duplicate weight file constituents")
    weights = pd.to_numeric(frame.iloc[:, 9], errors="coerce")
    if weights.isna().any() or not weights.between(0, 100).all() or not weights.sum() > 0:
        raise CSIndexError("invalid weight values")
    dates = sorted({_as_date(value) for value in frame.iloc[:, 0].tolist()})
    if len(dates) != 1:
        raise CSIndexError(f"weight file must contain one date, got {dates[:5]}")
    return dates[0]


def fetch_membership(
    market: str,
    *,
    fetch: Callable[[str], bytes] | None = None,
    require_weights: bool = True,
    cache: IngestCache | None = None,
) -> Membership:
    """Fetch one official index snapshot and its content hashes."""
    if market not in MARKETS:
        raise CSIndexError(f"unsupported market: {market}")
    symbol, expected = MARKETS[market]
    fetcher = fetch or CSIndexFetcher()

    def download(url, *, weights=False):
        name = url.rsplit("/", 1)[-1]
        started = time.monotonic()
        checkpoint = cache.load_csindex_file(url) if cache is not None else None

        def parse(content):
            if weights:
                asof, codes = _parse_weights(content, symbol, expected), []
            else:
                asof, codes = _parse_cons(content)
                if len(codes) != expected:
                    raise CSIndexError(f"{market} expected {expected} members, got {len(codes)}")
            date.fromisoformat(asof)
            if weights and cache is not None and asof > cache.trade_date:
                raise CSIndexError(f"future weight date {asof}")
            return asof, codes

        hit = False
        if checkpoint is not None:
            content, fetched = checkpoint
            try:
                asof, codes = parse(content)
                hit = weights or asof == cache.trade_date
            except Exception as exc:
                print(f"[csindex] invalid checkpoint {name}: {exc}; refetching", flush=True)
        if not hit:
            content = fetcher(url)
            fetched = time.time()
            try:
                asof, codes = parse(content)
            except Exception as exc:
                raise CSIndexError(f"invalid {name}: {exc}") from exc
            if cache is not None and (weights or asof == cache.trade_date):
                cache.save_csindex_file(url, content, fetched)
        print(f"[csindex] {name} asof={asof} cached={hit} elapsed={time.monotonic()-started:.1f}s", flush=True)
        return content, asof, codes, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(fetched))

    cons_url = f"{CSINDEX_BASE}/cons/{symbol}cons.xls"
    content, asof, members, fetched = download(cons_url)
    weights_url = f"{CSINDEX_BASE}/closeweight/{symbol}closeweight.xls"
    weights_date = None
    weights_sha = None
    weights_fetched = None
    if require_weights:
        weights_content, weights_date, _, weights_fetched = download(weights_url, weights=True)
        weights_sha = sha256_bytes(weights_content)
    return Membership(
        market=market,
        asof=asof,
        members=tuple(members),
        weights_date=weights_date,
        raw_sha256=sha256_bytes(content),
        weights_sha256=weights_sha,
        source_url=cons_url,
        weights_source_url=weights_url if require_weights else None,
        raw_bytes=len(content),
        weights_bytes=len(weights_content) if require_weights else None,
        fetched_at_utc=fetched,
        weights_fetched_at_utc=weights_fetched,
    )


def fetch_all_memberships(
    markets: tuple[str, ...] = ("csi300", "csi500", "csi1000"),
    *,
    fetch: Callable[[str], bytes] | None = None,
    require_weights: bool = True,
    cache: IngestCache | None = None,
) -> dict[str, Membership]:
    fetcher = fetch or CSIndexFetcher()
    return {
        market: fetch_membership(market, fetch=fetcher, require_weights=require_weights, cache=cache)
        for market in markets
    }
