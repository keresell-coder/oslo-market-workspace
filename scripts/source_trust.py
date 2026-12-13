"""Static publication checks and durable, date-keyed retrieval history.

Retrieval dates are not estimate dates, filing dates, or historical backtest
observations. A failed candidate only updates public health; its data is retained
in staging and the prior published bundle remains intact.
"""
from __future__ import annotations

import copy
import hashlib
import re
import json
import math
import os
import shutil
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


def timestamp(value):
    try:
        value = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return value.astimezone(timezone.utc) if value.tzinfo else None
    except (TypeError, ValueError):
        return None


def read_json(path):
    return json.loads(Path(path).read_text())


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n")
    os.replace(temporary, path)


def history_rows(server, rows, now=None):
    now = now or datetime.now(timezone.utc)
    keys = {m["key"] for m in server.BENCHMARK_METRICS} | {
        "symbol", "price", "currency", "financialCurrency", "source", "fetchedAt",
        "sourceFetchedAt", "priceObservedAt", "priceObservationStatus", "priceSourceField",
        "financialInputEvidence", "enterpriseToEbitdaInputs", "ttmEbitdaPeriodEnd",
        "multipleSourceMetadata", "quarterlyStatements", "primaryFinancials",
    }
    by_day = {}
    for row in sorted(rows, key=lambda r: r.get("fetched_at") or ""):
        observed = timestamp(row.get("fetched_at"))
        if not observed or observed > now:
            raise ValueError("History contains unknown/future retrieval date")
        symbol = row["symbol"]
        payload = row["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        if payload.get("symbol") != symbol or timestamp(payload.get("fetchedAt")) != observed:
            raise ValueError("History row identity/timestamp differs from its payload")
        from app.server import apply_financial_contracts
        payload = apply_financial_contracts(copy.deepcopy(payload), observed)
        day = observed.date().isoformat()
        if row.get("date", day) != day:
            raise ValueError("History date key differs from retrieval date")
        by_day[(symbol, day)] = {"symbol": symbol, "date": day,
                                "fetched_at": observed.isoformat(),
                                "payload": {k: v for k, v in payload.items() if k in keys}}
    return sorted(by_day.values(), key=lambda r: (r["symbol"], r["date"]))


# Keep well clear of GitHub's 100 MiB blob limit, including UTF-8 bytes.
HISTORY_MAX_BYTES = 80 * 1024 * 1024
HISTORY_INDEX = "fundamentals-history.json"
HISTORY_SHARD_PATTERN = re.compile(r"fundamentals-history/part-[0-9]{6,}\.json")


def compact_json(value):
    return (json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")


def write_history(output_dir, document, max_bytes=HISTORY_MAX_BYTES):
    """Write the old data contract when it fits; otherwise emit validated shards."""
    output_dir = Path(output_dir)
    index = output_dir / HISTORY_INDEX
    output_dir.mkdir(parents=True, exist_ok=True)
    # The caller builds in a clean candidate directory, never in the live tree.
    compact = compact_json(document)
    if len(compact) <= max_bytes:
        index.write_bytes(compact)
        return [HISTORY_INDEX]

    del compact
    shard_base = b'{"rows":['
    shard_end = b']}\n'
    shard_entries, items = [], []
    size = len(shard_base) + len(shard_end)

    def flush():
        nonlocal items, size
        name = f"fundamentals-history/part-{len(shard_entries) + 1:06}.json"
        content = shard_base + b",".join(items) + shard_end
        path = output_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        shard_entries.append({"path": name, "observation_count": len(items),
                              "sha256": hashlib.sha256(content).hexdigest()})
        items, size = [], len(shard_base) + len(shard_end)

    for row in document["rows"]:
        encoded = compact_json(row).removesuffix(b"\n")
        if len(shard_base) + len(encoded) + len(shard_end) > max_bytes:
            raise ValueError("One daily history observation exceeds the per-file byte budget")
        if size + bool(items) + len(encoded) > max_bytes:
            flush()
        size += bool(items) + len(encoded)
        items.append(encoded)
    if items:
        flush()

    manifest = {k: v for k, v in document.items() if k != "rows"}
    manifest.update(schema_version=2, observation_count=len(document["rows"]), shards=shard_entries)
    content = compact_json(manifest)
    if len(content) > max_bytes:
        raise ValueError("Daily history index exceeds the per-file byte budget")
    index.write_bytes(content)
    return [HISTORY_INDEX, *(s["path"] for s in shard_entries)]


def read_history(path):
    """Read a legacy file or reconstruct a complete, integrity-checked archive."""
    path = Path(path)
    document = read_json(path)
    if document.get("schema_version") == 1:
        if not isinstance(document.get("rows"), list):
            raise ValueError("Invalid legacy history rows")
        return document
    if document.get("schema_version") != 2:
        raise ValueError("Unrecognized daily history schema")
    entries = document["shards"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("Invalid daily history shard index")
    rows, paths, keys = [], set(), set()
    for entry in entries:
        name = entry["path"]
        if not isinstance(name, str) or not HISTORY_SHARD_PATTERN.fullmatch(name) or name in paths:
            raise ValueError("Invalid or repeated daily history shard path")
        paths.add(name)
        raw = (path.parent / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            raise ValueError(f"Daily history shard checksum mismatch: {name}")
        part = json.loads(raw)["rows"]
        if not isinstance(part, list) or not part or len(part) != entry["observation_count"]:
            raise ValueError(f"Daily history shard count mismatch: {name}")
        for row in part:
            key = (row["symbol"], row["date"])
            if key in keys:
                raise ValueError("Repeated symbol/date in daily history shards")
            keys.add(key)
        rows.extend(part)
    if len(rows) != document["observation_count"]:
        raise ValueError("Daily history total count mismatch")
    return {**{k: v for k, v in document.items() if k not in {"shards", "observation_count", "schema_version"}},
            "schema_version": 1, "rows": rows}


def validate_publish_file_sizes(output_dir):
    """Fail closed before promotion, rather than on the later Git push."""
    for path in Path(output_dir).rglob("*"):
        if path.is_file() and path.stat().st_size > HISTORY_MAX_BYTES:
            raise ValueError(f"Candidate file exceeds the publish byte budget: {path.relative_to(output_dir)}")


def restore_history(server, published_dir, now=None):
    path = Path(published_dir) / HISTORY_INDEX
    if path.exists():
        rows = read_history(path)["rows"]
    elif (Path(published_dir) / "fundamentals-history").exists():
        raise ValueError("Daily history shard directory exists without an index")
    else:
        # Bootstrap only the one genuinely stored previous retrieval. Never
        # backfill daily history from repeated builds or present-day prices.
        previous = Path(published_dir) / "fundamentals-watchlist.json"
        rows = [{"symbol": r["symbol"], "fetched_at": r.get("fetchedAt"), "payload": r}
                for r in read_json(previous).get("rows", [])] if previous.exists() else []
    rows = history_rows(server, rows, now)
    with server.connect() as con:
        for row in rows:
            con.execute("delete from fundamentals_snapshots where symbol=? and substr(fetched_at,1,10)=?",
                        (row["symbol"], row["date"]))
            con.execute("insert into fundamentals_snapshots(symbol,payload,fetched_at_epoch,fetched_at) values (?,?,?,?)",
                        (row["symbol"], json.dumps(row["payload"], allow_nan=False),
                         int(timestamp(row["fetched_at"]).timestamp()), row["fetched_at"]))
    return len(rows)


def export_history(server, output_dir, now=None, *, file_paths=None):
    with server.connect() as con:
        rows = [dict(r) for r in con.execute("select symbol,payload,fetched_at from fundamentals_snapshots")]
    rows = history_rows(server, rows, now)
    document = {"schema_version": 1, "date_basis": "UTC source retrieval date; latest retrieval per symbol/day",
                "limitations": "Prospective provider snapshots, not point-in-time backtest data. Estimate/filing dates remain separate.",
                "rows": rows}
    paths = write_history(output_dir, document)
    if file_paths is not None:
        file_paths.extend(paths)
    return document


def validate_bundle(output_dir, symbols, snapshot_id=None, now=None):
    now = now or datetime.now(timezone.utc)
    output_dir = Path(output_dir)
    errors, issues, observations, fetches, latest_periods = [], [], [], [], []
    expected = set(symbols)
    documents = {}
    for filename in ("fundamentals-watchlist.json", "watchlist-overview.json", "technical-indicators-watchlist.json"):
        document = read_json(output_dir / filename)
        if not snapshot_id or document.get("snapshotId") != snapshot_id:
            errors.append(f"{filename}: publication snapshot mismatch")
        documents[filename] = document
        rows = document.get("rows", [])
        identities = [r.get("symbol") for r in rows]
        if set(identities) != expected or len(identities) != len(expected):
            errors.append(f"{filename}: missing/duplicate/unexpected watchlist rows")
    fundamentals = documents["fundamentals-watchlist.json"]
    overview = documents["watchlist-overview.json"]
    technical = documents["technical-indicators-watchlist.json"]
    if fundamentals.get("errors"):
        errors.append("Fundamental source collection failed")
    missing_quotes = stale_quotes = invalid_quotes = missing_periods = aged_periods = period_count = reviewed = received = 0
    unvalidated_us_quotes = 0
    technical_health = technical.get("sourceHealth") or {}
    expected_session = technical_health.get("expected_session")
    for row in fundamentals.get("rows", []):
        symbol = row["symbol"]
        fetched = timestamp(row.get("sourceFetchedAt"))
        if not fetched or not timedelta(0) <= now - fetched <= timedelta(hours=24):
            errors.append(f"{symbol}: unknown/stale/future source retrieval time")
        else:
            fetches.append(fetched.isoformat())
        if row.get("sourceRefreshError") or row.get("cacheStatus") == "stale-after-error":
            errors.append(f"{symbol}: source refresh failed; retained cached data")
        price = row.get("price")
        if not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
            errors.append(f"{symbol}: missing/invalid price")
        else:
            received += 1
        quote = timestamp(row.get("priceObservedAt"))
        if not quote:
            missing_quotes += 1
        elif quote > now:
            errors.append(f"{symbol}: future quote observation")
            invalid_quotes += 1
        else:
            observations.append(quote.date().isoformat())
            if symbol == "VSAT":
                unvalidated_us_quotes += 1
            elif expected_session and quote.date().isoformat() < expected_session:
                stale_quotes += 1
        guarded = copy.deepcopy(row)
        from app.server import apply_financial_contracts
        apply_financial_contracts(guarded, now)
        for field in ("enterpriseToEbitda", "enterpriseToRevenue", "trailingPE", "priceToSalesTrailing12Months"):
            if guarded.get(field) is None and row.get(field) is not None:
                errors.append(f"{symbol}: financial input contract leaked {field}")
        coverage = guarded.get("financialFilingCoverage") or {}
        if coverage.get("status") == "behind-known-release":
            issues.append(f"{symbol}: provider statements behind known issuer release {coverage['issuer_release']['published_on']}")
        primary = row.get("primaryFinancials") or {}
        if primary.get("status") == "blocked":
            errors.append(f"{symbol}: configured primary ingestion failed: {primary.get('issues')}")
        statements = row.get("quarterlyStatements") or {}
        periods = statements.get("periods") or []
        dates = []
        for period in periods:
            try:
                end = date.fromisoformat(period["periodEnd"])
                if end > now.date():
                    raise ValueError("future")
                dates.append(end)
            except (KeyError, TypeError, ValueError):
                errors.append(f"{symbol}: invalid/future statement period")
        period_count += len(periods)
        reviewed += sum(bool(p.get("primaryReportReview", {}).get("isPrimaryReviewed")) for p in periods)
        if dates:
            latest = max(dates)
            latest_periods.append(latest.isoformat())
            if (now.date() - latest).days > 180:
                aged_periods += 1
        else:
            missing_periods += 1
    missing_peers = set()
    for row in overview.get("rows", []):
        symbol = row["symbol"]
        benchmark = read_json(output_dir / "benchmarks" / f"{symbol}.json")
        if benchmark.get("snapshotId") != snapshot_id:
            errors.append(f"{symbol}: benchmark snapshot mismatch")
        groups = benchmark.get("groups") or []
        context = row.get("peerContext") or {}
        if groups:
            peers = {p["symbol"] for p in groups[0].get("items", []) if p["symbol"] != symbol}
            if context.get("loadedPeerCount") != len(peers) or context.get("groupName") != groups[0].get("name"):
                errors.append(f"{symbol}: overview and benchmark peer coverage disagree")
            if any(g.get("errors") for g in groups):
                issues.append(f"{symbol}: peer source coverage incomplete")
                missing_peers.update(e.get("symbol") for g in groups for e in g.get("errors", []) if e.get("symbol"))
            for group in groups:
                for peer in group.get("items", []):
                    fetched = timestamp(peer.get("sourceFetchedAt"))
                    if not fetched or not timedelta(0) <= now - fetched <= timedelta(hours=24):
                        issues.append(f"{peer['symbol']}: peer source retrieval unknown/stale/future")
    if unvalidated_us_quotes:
        issues.append("VSAT: provider-observed USD quote date only; Nasdaq session freshness is not validated and Oslo technical coverage is unavailable")
    if missing_quotes:
        issues.append(f"{missing_quotes}/{len(expected)} quote observation timestamps unverified")
    if stale_quotes:
        issues.append(f"{stale_quotes}/{len(expected)} quote observations predate expected completed session")
    if missing_periods or aged_periods:
        issues.append(f"Statements: {missing_periods} companies missing, {aged_periods} latest periods older than 180 days")
    if reviewed < period_count:
        issues.append(f"Primary filing verification: {reviewed}/{period_count} statement periods reviewed; filing publication dates unverified")
    if technical_health.get("status") not in {"current", "degraded"} or not technical_health.get("actionable"):
        issues.append("Technical source blocked/unverified; signal and sizing labels withheld")
        if any(r.get("signal") not in {"WITHHELD", "MISSING"} for r in technical.get("rows", [])):
            errors.append("Blocked technical source still contains usable signal labels")
    events = read_json(output_dir / "events.json")
    if events.get("errors") or events.get("coverage", {}).get("newswebFetch", {}).get("errorSymbols"):
        issues.append("NewsWeb source coverage incomplete; absence of events is not verified")
    return {"schema": "oslo_workspace.health.v1", "snapshot_id": snapshot_id or uuid.uuid4().hex,
            "generated_at": now.isoformat(), "evaluated_at": now.isoformat(),
            "status": "blocked" if errors else "degraded" if issues else "current",
            "source_fetched_at": min(fetches) if fetches else None,
            "source_observation_start": min(observations) if observations else None,
            "source_observation_end": max(observations) if observations else None,
            "market_data_as_of": min(observations) if observations else None,
            "expected_session": expected_session, "expected_session_scope": "Euronext Oslo only; no Nasdaq session validation",
            "valid_until": technical_health.get("valid_until"),
            "coverage": {"expected": len(expected), "received": received, "refreshed": len(fetches),
                         "current": max(0, received - missing_quotes - stale_quotes - invalid_quotes - unvalidated_us_quotes),
                         "unvalidated_us_quote_sessions": unvalidated_us_quotes,
                         "missing": len(expected) - received,
                         "missing_quote_dates": missing_quotes, "stale_quote_dates": stale_quotes,
                         "invalid_quote_dates": invalid_quotes,
                         "statement_periods": period_count, "primary_reviewed_periods": reviewed,
                         "missing_statements": missing_periods, "aged_statements": aged_periods,
                         "missing_peer_companies": len(missing_peers),
                         "technical_current": technical.get("coverage", {}).get("coveredCount", 0),
                         "technical_missing": technical.get("coverage", {}).get("missingCount", len(expected)),
                         "technical_withheld": technical.get("coverage", {}).get("withheldCount", 0)},
            "statements": {"latest_period_start": min(latest_periods) if latest_periods else None,
                           "latest_period_end": max(latest_periods) if latest_periods else None,
                           "filing_publication_dates": "unverified"},
            "missing_peers": sorted(missing_peers),
            "issues": errors + issues, "reasons": errors + issues,
            "sources": {"technical": technical_health, "news": events.get("coverage", {})}}


def promote(candidate_dir, published_dir, health):
    candidate_dir, published_dir = Path(candidate_dir), Path(published_dir)
    health_path = published_dir.parent / "health.json"
    try:
        previous = read_json(health_path)
    except (OSError, ValueError):
        previous = {}
    if health.get("status") not in {"current", "degraded"}:
        health["status"] = "blocked"
        health.update(published_content_retained=True,
                      last_good_snapshot_id=previous.get("last_good_snapshot_id") or previous.get("snapshot_id"))
        write_json(health_path, health)
        return False
    # Directory promotion is reversible locally; Git publishes one complete
    # bundle commit. Failed builders must stage only health.json in Actions.
    replacement = published_dir.with_name(published_dir.name + ".candidate")
    backup = published_dir.with_name(published_dir.name + ".previous")
    shutil.copytree(candidate_dir, replacement)
    had_previous = published_dir.exists()
    try:
        if had_previous:
            os.replace(published_dir, backup)
        os.replace(replacement, published_dir)
        health.update(published_content_retained=False, last_good_snapshot_id=health["snapshot_id"])
        write_json(health_path, health)
    except Exception:
        if backup.exists():
            if published_dir.exists():
                shutil.rmtree(published_dir)
            os.replace(backup, published_dir)
        elif not had_previous and published_dir.exists():
            shutil.rmtree(published_dir)
        raise
    finally:
        if replacement.exists():
            shutil.rmtree(replacement)
    if backup.exists():
        shutil.rmtree(backup)
    return True
