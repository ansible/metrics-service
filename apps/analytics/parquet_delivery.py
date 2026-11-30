"""Explicit egress of prepared exports. A transport receipt is not a processing receipt."""

import json
import os
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.db import connections
from metrics_utility.library.storage.segment import StorageSegment

from apps.analytics.parquet_exports import prepare
from apps.analytics.parquet_generation import load_manifest
from apps.analytics.parquet_pilot import _digest
from apps.analytics.persist import _get_cluster_id
from apps.tasks.task_groups import get_feature_enabled_from_db


def _live_eligibility(destination, manifest):
    db = connections["awx"]
    if _get_cluster_id(db) != manifest["source"]:
        raise ValueError("Configured Controller does not match the stored source")
    if destination == "segment":
        if not get_feature_enabled_from_db("ANONYMIZED_DATA_COLLECTION", raise_errors=True):
            raise ValueError("Anonymized data collection is disabled")
        return
    with db.cursor() as cursor:
        cursor.execute("SELECT key, value::text FROM conf_setting WHERE key IN ('INSIGHTS_TRACKING_STATE', 'LICENSE')")
        current = {key: json.loads(value) for key, value in cursor}
    if (
        current.get("INSIGHTS_TRACKING_STATE") is not True
        or (current.get("LICENSE") or {}).get("valid_key") is not True
    ):
        raise ValueError("Controller has not confirmed Insights opt-in and valid license")


def _hcc_sender():
    url = os.environ.get("POC_HCC_URL", "https://console.redhat.com/api/ingress/v1/upload")
    parsed = urlsplit(url)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1"}):
        raise ValueError("HCC requires HTTPS (or a loopback fixture)")
    token = os.environ.get("POC_HCC_BEARER_TOKEN")
    cert, key = os.environ.get("POC_HCC_CERT"), os.environ.get("POC_HCC_KEY")
    if not token and not (cert and key):
        raise ValueError("Supply an HCC bearer token or the mTLS certificate and key paths")

    def post(file):
        with file.open("rb") as f:
            response = requests.post(
                url,
                files={"file": (file.name, f, "application/vnd.redhat.tower.analytics+tgz")},
                headers={"Authorization": f"Bearer {token}"} if token else {},
                cert=(cert, key) if cert and key else None,
                verify=os.environ.get("POC_HCC_CA") or True,
                timeout=(10, 90),
                allow_redirects=False,
            )
        if not 200 <= response.status_code < 300:
            raise ValueError(f"HCC returned HTTP {response.status_code}")
        return {"http": response.status_code, "request_id": response.headers.get("x-rh-insights-request-id")}

    return post


def _segment_sender(index, manifest):
    if not getattr(settings, "SEGMENT_WRITE_KEY", ""):
        raise ValueError("SEGMENT_WRITE_KEY is not configured")
    storage = StorageSegment(write_key=settings.SEGMENT_WRITE_KEY, host=getattr(settings, "SEGMENT_URL", None))

    def post(file):
        chunks = storage.put(
            "controller_window_rollup",
            dict=json.loads(file.read_bytes()),
            event_name="Controller Metrics Window Rollup POC",
            anonymous_id=index["anonymous_id"],
            segment_meta={"timestamp": manifest["until"], "message_id": index["anonymous_id"]},
        )
        if not chunks:
            raise ValueError("No Segment chunks accepted")
        return {"chunks": len(chunks)}

    return post


def deliver(path, destination):
    manifest = load_manifest(path)
    _live_eligibility(destination, manifest)
    out = prepare(path, destination)
    index = json.loads((out / "index.json").read_text())
    if index["generation"] != manifest["generation"]:
        raise ValueError("Outbox does not match the requested generation")
    send = _hcc_sender() if destination == "hcc" else _segment_sender(index, manifest)
    receipts = {}
    for name, checksum in index["files"].items():
        if (name == "segment.json") != (destination == "segment"):
            continue
        artifact = out / name
        if _digest(artifact) != checksum:
            raise ValueError(f"Outbox checksum mismatch for {name}")
        receipt = out / f"{name}.receipt"
        if receipt.exists():
            receipts[name] = json.loads(receipt.read_text())
            continue
        # Reserve before POST. A crash/timeout cannot safely be treated as a failed send.
        attempt = out / f"{name}.attempt"
        try:
            attempt.touch(exist_ok=False)
        except FileExistsError as exc:
            raise ValueError(f"Unreconciled delivery attempt for {name}; check receiver before replay") from exc
        result = {"state": "transport_accepted", **send(artifact)}
        pending = out / f"{name}.receipt.tmp"
        pending.write_text(json.dumps(result))
        pending.replace(receipt)
        receipts[name] = result
    return receipts
