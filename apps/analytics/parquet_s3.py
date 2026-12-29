"""Customer-managed S3 storage for the Controller Parquet pilot."""

import json
import os
from contextlib import closing
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from django.conf import settings

from apps.analytics.parquet_pilot import _digest


def enabled() -> bool:
    """Never treat an unknown backend as permission to publish locally."""
    backend = getattr(settings, "POC_PARQUET_BACKEND", "file")
    if backend not in ("file", "s3"):
        raise ValueError("POC_PARQUET_BACKEND must be file or s3")
    return backend == "s3"


class S3Store:
    """Only a conditionally created manifest makes a writer's objects visible."""

    def __init__(self):
        self.source = str(UUID(str(settings.POC_ANALYTICS_SOURCE_UUID)))
        self.bucket = settings.POC_S3_BUCKET
        prefix = str(getattr(settings, "POC_S3_PREFIX", "metrics")).strip("/")
        self.root = f"{prefix}/controller/{self.source}"
        self.index = f"{self.root}/manifests/"
        endpoint = getattr(settings, "POC_S3_ENDPOINT", None) or None
        if endpoint:
            url = urlsplit(endpoint)
            if url.scheme != "https" and not (url.scheme == "http" and url.hostname in {"127.0.0.1", "::1"}):
                raise ValueError("S3 requires HTTPS except for loopback fixtures")
        self.client = boto3.client(
            "s3",
            region_name=settings.POC_S3_REGION,
            endpoint_url=endpoint,
            aws_access_key_id=os.environ["POC_S3_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["POC_S3_SECRET_ACCESS_KEY"],
            verify=os.environ.get("POC_S3_CA_BUNDLE") or True,
            config=Config(signature_version="s3v4", s3={"addressing_style": "path" if endpoint else "auto"}),
        )

    def _commit(self, key: str, body: bytes) -> None:
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=body, IfNoneMatch="*")
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise

    def probe(self) -> None:
        """Exercise the configured prefix without deleting customer objects."""
        key = f"{self.root}/_probe"
        self._commit(key, self.source.encode())
        try:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=self.source.encode(), IfNoneMatch="*")
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 412:
                raise
        else:
            raise ValueError("S3 endpoint does not enforce conditional publication")
        with closing(self.client.get_object(Bucket=self.bucket, Key=key)["Body"]) as stream:
            if stream.read() != self.source.encode():
                raise ValueError("S3 probe source mismatch")
        self.client.list_objects_v2(Bucket=self.bucket, Prefix=self.index, MaxKeys=1)

    def manifest(self, generation: str) -> dict:
        """Resolve a committed generation, never a prefix of uncommitted uploads."""
        key = f"{self.index}{UUID(generation)}.json"
        try:
            response = self.client.get_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "NoSuchKey":
                raise FileNotFoundError(key) from exc
            raise
        with closing(response["Body"]) as stream:
            manifest = json.load(stream)
        if manifest["generation"] != generation or manifest["source"] != self.source:
            raise ValueError("S3 manifest identity mismatch")
        return manifest

    def generations(self):
        """Enumerate only manifests scoped to this Controller."""
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=self.index):
            for obj in page.get("Contents", []):
                name = obj["Key"].removeprefix(self.index)
                if name.endswith(".json") and "/" not in name:
                    yield str(UUID(name[:-5]))

    def _key(self, manifest: dict, dataset: str) -> str:
        hour = datetime.fromisoformat(manifest["since"]).strftime("%Y/%m/%d/%H")
        return f"{self.root}/hourly/{hour}/{UUID(manifest['generation'])}/{UUID(manifest['attempt'])}/{dataset}.parquet"

    def publish(self, stage: Path, manifest: dict) -> dict:
        """Upload each attempt separately so concurrent writers cannot mix files."""
        if manifest["source"] != self.source:
            raise ValueError("S3 source mismatch")
        manifest = {**manifest, "attempt": str(uuid4())}
        for name, entry in manifest["datasets"].items():
            path = stage / f"{name}.parquet"
            key = self._key(manifest, name)
            self.client.upload_file(str(path), self.bucket, key, ExtraArgs={"Metadata": {"sha256": entry["sha256"]}})
            head = self.client.head_object(Bucket=self.bucket, Key=key)
            if head["ContentLength"] != path.stat().st_size or head["Metadata"].get("sha256") != entry["sha256"]:
                raise ValueError(f"S3 upload verification failed for {name}")
        self._commit(f"{self.index}{manifest['generation']}.json", json.dumps(manifest).encode())
        return self.manifest(manifest["generation"])

    def download(self, manifest: dict, name: str, destination: Path) -> None:
        """Fetch one referenced dataset into private scratch space and verify its contents."""
        key = self._key(manifest, name)
        self.client.download_file(self.bucket, key, str(destination))
        if _digest(destination) != manifest["datasets"][name]["sha256"]:
            raise ValueError(f"Checksum mismatch for {name}")
