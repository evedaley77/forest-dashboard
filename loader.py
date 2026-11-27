"""Parse Forest2 nightly result exports (CSV) into one summary row per test artifact.

The big exports carry a multi-line JSON PAYLOAD and a huge NETWORK_LOGS column per row. We stream
the CSV, keep only the small summary fields, and cache the result on disk so a 700MB+ file is only
parsed once. Slim exports that only have WORKFLOW_NAME and SOURCE_FILE are supported too (date and
test name come from the file name, status is "unknown").
"""

from __future__ import annotations

import csv
import json
import re
import sys
from pathlib import Path

import pandas as pd

csv.field_size_limit(sys.maxsize)

HERE = Path(__file__).parent
IMPORT_DIR = HERE / "imports"
CACHE_DIR = HERE / ".cache"
FILE_GLOB = "Forest2_Results*.csv"

COLUMNS = [
    "source_file", "export_file", "artifact_name", "workflow", "brand", "test_name", "platform", "browser",
    "environment", "status", "passed", "run_date", "started_at", "ended_at", "duration_s",
    "steps_total", "steps_failed", "validations_total", "validations_failed", "error",
    "first_failure", "head_branch", "build_name", "run_id",
]

_FILE_TS = re.compile(r"(\d{4}-\d{2}-\d{2})T(\d{2})-(\d{2})-(\d{2})-(\d{3})Z")


def _file_timestamp(source_file: str):
    m = _FILE_TS.search(source_file or "")
    if not m:
        return pd.NaT
    d, hh, mm, ss, ms = m.groups()
    return pd.Timestamp(f"{d}T{hh}:{mm}:{ss}.{ms}", tz="UTC")


def _test_name_from_file(source_file: str) -> str:
    name = re.sub(r"^results-", "", source_file or "")
    name = _FILE_TS.sub("", name).rstrip("-.json").removesuffix(".json").strip("-")
    return name


def _first_failure(payload: dict) -> str | None:
    items = (payload.get("validations") or {}).get("items") or []
    for item in items:
        if item.get("outcome") == "failed":
            fails = item.get("failures") or (item.get("validationSummary") or {}).get("failures") or []
            detail = ""
            if fails:
                f = fails[0]
                detail = f" ({f.get('path')}: expected {f.get('expected')}, got {f.get('actual')})"
            return f"{item.get('testName') or item.get('tag')}{detail}"
    return None


def _row_from_payload(row: dict, payload: dict) -> dict:
    steps = payload.get("steps") or {}
    vals = payload.get("validations") or {}
    summary = payload.get("summary") or {}
    if summary and not steps:  # nightly scan rows report per-site totals instead of steps
        steps = {"total": summary.get("sites"), "failed": summary.get("failed")}
    bs = payload.get("browserstack") or {}
    gh = payload.get("github") or {}
    passed = payload.get("passed")
    started = pd.to_datetime(payload.get("startedAt"), utc=True, errors="coerce")
    ended = pd.to_datetime(payload.get("endedAt"), utc=True, errors="coerce")
    browser = payload.get("browserString")
    if not browser and isinstance(payload.get("browser"), dict):
        b = payload["browser"]
        browser = f"{b.get('os', '')} {b.get('browser', '')}".strip() or None
    err = payload.get("error")
    return {
        "source_file": row.get("SOURCE_FILE"),
        "artifact_name": row.get("ARTIFACT_NAME") or None,
        "workflow": row.get("WORKFLOW_NAME") or payload.get("workflow"),
        "brand": payload.get("brand"),
        "test_name": payload.get("testName") or payload.get("workflow") or row.get("WORKFLOW_NAME"),
        "platform": payload.get("platform"),
        "browser": browser,
        "environment": payload.get("environment"),
        "passed": passed,
        "started_at": started,
        "ended_at": ended,
        "duration_s": (ended - started).total_seconds() if pd.notna(started) and pd.notna(ended) else None,
        "steps_total": steps.get("total"),
        "steps_failed": steps.get("failed"),
        "validations_total": vals.get("total"),
        "validations_failed": vals.get("failed"),
        "error": err if isinstance(err, str) else (json.dumps(err) if err else None),
        "first_failure": _first_failure(payload),
        "head_branch": row.get("HEAD_BRANCH") or gh.get("ref"),
        "build_name": bs.get("buildName"),
        "run_id": row.get("WORKFLOW_RUN_ID") or payload.get("runId"),
        "_created": row.get("ARTIFACT_CREATED_AT"),
    }


def _parse_event_export(path: Path) -> pd.DataFrame:
    """Snowflake export with one row per validation beacon (QA_* columns, 100+ columns).

    There is no per-run summary, so beacons are rolled up to one row per QA_SOURCE_FILE: a run is
    Failed if any of its validations failed. Only the QA_* columns are read; the user, IP and geo
    columns in this export are ignored and never stored.
    """
    runs: dict[str, dict] = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            src = row.get("QA_SOURCE_FILE")
            if not src:
                continue
            r = runs.get(src)
            if r is None:
                exec_id = row.get("QA_TEST_EXECUTION_ID") or ""
                parts = exec_id.split(":")
                r = runs[src] = {
                    "source_file": src, "artifact_name": row.get("QA_ARTIFACT_NAME") or None,
                    "workflow": parts[2] if len(parts) > 2 else None, "brand": row.get("QA_BRAND") or None,
                    "test_name": row.get("QA_TEST_NAME") or None, "platform": row.get("QA_TEST_PLATFORM") or None,
                    "browser": None, "environment": row.get("QA_ENVIRONMENT") or None,
                    "beacons": [], "total": 0, "failed": 0, "first_failure": None,
                    "head_branch": row.get("QA_HEAD_BRANCH") or None, "build_name": None,
                    "run_id": row.get("QA_GH_RUN_ID") or None, "loaded": row.get("QA_LOADED_AT"),
                }
            r["total"] += 1
            if row.get("QA_BEACON_SENT_AT"):
                r["beacons"].append(row["QA_BEACON_SENT_AT"])
            if (row.get("QA_VALIDATION_OUTCOME") or "").lower() == "failed":
                r["failed"] += 1
                r["first_failure"] = r["first_failure"] or row.get("QA_VALIDATION_NAME")

    records = []
    for r in runs.values():
        beacons = pd.to_datetime(pd.Series(r.pop("beacons"), dtype="object"), utc=True, errors="coerce").dropna()
        started = beacons.min() if len(beacons) else pd.NaT
        ended = beacons.max() if len(beacons) else pd.NaT
        loaded = pd.to_datetime(r.pop("loaded"), utc=True, errors="coerce")
        r.update({
            "started_at": started, "ended_at": ended,
            "duration_s": (ended - started).total_seconds() if pd.notna(started) else None,
            "steps_total": None, "steps_failed": None,
            "validations_total": r.pop("total"), "validations_failed": r.pop("failed"),
            "error": None, "passed": r["first_failure"] is None, "_created": loaded,
        })
        records.append(r)
    return _finalize(pd.DataFrame(records), path)


def _finalize(df: pd.DataFrame, path: Path) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame(columns=COLUMNS)
    for col in ("started_at", "ended_at"):  # all-empty columns (slim exports) arrive as object dtype
        df[col] = pd.to_datetime(df[col], utc=True, errors="coerce")
    created = pd.to_datetime(df.pop("_created"), utc=True, errors="coerce")
    from_name = df["source_file"].map(_file_timestamp)
    when = df["started_at"].fillna(created).fillna(from_name)
    df["run_date"] = when.dt.tz_convert("America/New_York").dt.date
    df["status"] = df["passed"].map({True: "Passed", False: "Failed"}).fillna("Unknown")
    df["passed"] = df["passed"].astype("boolean")
    df["export_file"] = path.name
    return df[COLUMNS]


def _header(path: Path) -> list[str]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        return next(csv.reader(f), [])


def parse_export(path: Path) -> pd.DataFrame:
    header = _header(path)
    if "QA_SOURCE_FILE" in header and "PAYLOAD" not in header:
        return _parse_event_export(path)
    records = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            raw = row.get("PAYLOAD")
            payload = {}
            if raw:
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    payload = {}
            rec = _row_from_payload(row, payload)
            if not raw:
                rec["test_name"] = _test_name_from_file(row.get("SOURCE_FILE", ""))
            records.append(rec)

    return _finalize(pd.DataFrame(records), path)


def list_exports(*folders: Path) -> list[Path]:
    seen: dict[str, Path] = {}
    for folder in folders:
        if folder.is_dir():
            for p in folder.glob(FILE_GLOB):
                if p.suffix.lower() == ".csv":
                    seen.setdefault(str(p.resolve()), p)
    return sorted(seen.values(), key=lambda p: p.stat().st_mtime, reverse=True)


def load_export(path: Path) -> pd.DataFrame:
    """Parse once, then reuse an on-disk cache keyed by file name, size, and mtime."""
    st = path.stat()
    CACHE_DIR.mkdir(exist_ok=True)
    cache = CACHE_DIR / f"{path.stem}__{st.st_size}_{int(st.st_mtime)}__v3.pkl"  # bump v when COLUMNS change
    if cache.exists():
        return pd.read_pickle(cache)
    df = parse_export(path)
    df.to_pickle(cache)
    return df
