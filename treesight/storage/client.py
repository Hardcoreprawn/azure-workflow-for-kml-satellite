"""Blob storage client wrapper (§6)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import Any, ClassVar, cast

from azure.core import MatchConditions
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError
from azure.storage.blob import BlobServiceClient, ContentSettings, StorageStreamDownloader

from treesight.config import STORAGE_ACCOUNT_NAME, STORAGE_CONNECTION_STRING
from treesight.log import log_phase

_client: BlobServiceClient | None = None


def _safe_blob_path(blob_path: str) -> str:
    """Canonicalise a blob path and reject path-traversal attempts.

    Raises ``ValueError`` if the path contains ``..`` segments or is
    absolute — preventing directory traversal attacks.
    """
    normalised = str(PurePosixPath(blob_path))
    if ".." in normalised.split("/") or normalised.startswith("/"):
        raise ValueError(f"Invalid blob path: {blob_path!r}")
    return normalised


def get_blob_service_client() -> BlobServiceClient:
    """Return a module-level singleton ``BlobServiceClient``.

    Uses a connection string when ``AzureWebJobsStorage`` is set, otherwise
    falls back to managed identity via ``AzureWebJobsStorage__accountName``.
    """
    global _client
    if _client is None:
        if STORAGE_CONNECTION_STRING:
            _client = BlobServiceClient.from_connection_string(STORAGE_CONNECTION_STRING)
        elif STORAGE_ACCOUNT_NAME:
            from azure.identity import DefaultAzureCredential

            account_url = f"https://{STORAGE_ACCOUNT_NAME}.blob.core.windows.net"
            _client = BlobServiceClient(account_url, credential=DefaultAzureCredential())
        else:
            raise RuntimeError("Storage is not configured: set AzureWebJobsStorage or AzureWebJobsStorage__accountName")
    return _client


class BlobStorageClient:
    """Thin wrapper around Azure Blob SDK for pipeline operations."""

    _known_containers: ClassVar[set[str]] = set()

    def __init__(self, connection_string: str | None = None) -> None:
        if connection_string:
            self._client = BlobServiceClient.from_connection_string(connection_string)
        else:
            self._client = get_blob_service_client()

    def ensure_container(self, container_name: str) -> None:
        """Create the container if it does not already exist.

        Skips the HTTP HEAD check when the container has already been
        confirmed this process lifetime.
        """
        if container_name in self._known_containers:
            return
        container = self._client.get_container_client(container_name)
        if not container.exists():
            try:
                container.create_container()
            except ResourceExistsError as error:
                if getattr(error, "error_code", None) != "ContainerAlreadyExists":
                    raise
        self._known_containers.add(container_name)

    def upload_bytes(
        self,
        container: str,
        blob_path: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        overwrite: bool = True,
    ) -> str:
        """Upload raw bytes and return the blob URL."""
        blob_path = _safe_blob_path(blob_path)
        self.ensure_container(container)
        blob = self._client.get_blob_client(container, blob_path)
        blob.upload_blob(
            data,
            overwrite=overwrite,
            content_settings=ContentSettings(content_type=content_type),
        )
        log_phase("storage", "upload", blob_path=blob_path, container=container, size=len(data))
        return blob.url

    def upload_json(self, container: str, blob_path: str, data: dict[str, Any]) -> str:
        """Serialise *data* as JSON and upload it."""
        payload = json.dumps(data, indent=2, default=str).encode("utf-8")
        return self.upload_bytes(container, blob_path, payload, content_type="application/json")

    def create_json_if_absent(self, container: str, blob_path: str, data: dict[str, Any]) -> bool:
        """Create a JSON blob once; return false when another writer won."""
        payload = json.dumps(data, indent=2, default=str).encode("utf-8")
        try:
            self.upload_bytes(container, blob_path, payload, content_type="application/json", overwrite=False)
        except ResourceExistsError:
            return False
        return True

    def delete_blob(self, container: str, blob_path: str) -> None:
        """Delete a blob used by a failed create-if-absent operation."""
        blob_path = _safe_blob_path(blob_path)
        self._client.get_blob_client(container, blob_path).delete_blob()

    def delete_blob_if_older_than(self, container: str, blob_path: str, max_age_seconds: float) -> bool:
        """Conditionally delete an expired marker; return whether this call won."""
        blob_path = _safe_blob_path(blob_path)
        blob = self._client.get_blob_client(container, blob_path)
        try:
            properties = blob.get_blob_properties()
            last_modified = properties.last_modified
            if last_modified is None or datetime.now(UTC) - last_modified < timedelta(seconds=max_age_seconds):
                return False
            blob.delete_blob(etag=properties.etag, match_condition=MatchConditions.IfNotModified)
        except (ResourceModifiedError, ResourceNotFoundError):
            return False
        return True

    def replace_json_if_older_than(
        self,
        container: str,
        blob_path: str,
        max_age_seconds: float,
        data: dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Atomically replace an expired JSON marker and return its prior value."""
        blob_path = _safe_blob_path(blob_path)
        blob = self._client.get_blob_client(container, blob_path)
        try:
            properties = blob.get_blob_properties()
            last_modified = properties.last_modified
            if last_modified is None or datetime.now(UTC) - last_modified < timedelta(seconds=max_age_seconds):
                return None
            raw = blob.download_blob(
                etag=properties.etag,
                match_condition=MatchConditions.IfNotModified,
            ).readall()
            prior_value = json.loads(raw)
            if not isinstance(prior_value, dict):
                return None
            replacement = data(prior_value) if callable(data) else data
            payload = json.dumps(replacement, indent=2, default=str).encode("utf-8")
            blob.upload_blob(
                payload,
                overwrite=True,
                content_settings=ContentSettings(content_type="application/json"),
                etag=properties.etag,
                match_condition=MatchConditions.IfNotModified,
            )
        except (ResourceModifiedError, ResourceNotFoundError):
            return None
        return cast(dict[str, Any], prior_value)

    def delete_json_if_owner(self, container: str, blob_path: str, *, claim_id: str) -> bool:
        """Delete a JSON marker only when its current claim ID matches, using ETag protection."""
        blob_path = _safe_blob_path(blob_path)
        blob = self._client.get_blob_client(container, blob_path)
        try:
            properties = blob.get_blob_properties()
            raw = blob.download_blob(
                etag=properties.etag,
                match_condition=MatchConditions.IfNotModified,
            ).readall()
            value = json.loads(raw)
            if not isinstance(value, dict) or value.get("claim_id") != claim_id:
                return False
            blob.delete_blob(etag=properties.etag, match_condition=MatchConditions.IfNotModified)
        except (ResourceModifiedError, ResourceNotFoundError):
            return False
        return True

    def download_bytes(self, container: str, blob_path: str) -> bytes:
        """Download a blob and return its raw bytes."""
        blob_path = _safe_blob_path(blob_path)
        blob = self._client.get_blob_client(container, blob_path)
        return blob.download_blob().readall()

    def download_json(self, container: str, blob_path: str) -> dict[str, Any]:
        """Download and deserialise a JSON blob as a dict."""
        raw = json.loads(self.download_bytes(container, blob_path))
        if not isinstance(raw, dict):
            msg = f"Expected JSON object in {container}/{blob_path}, got {type(raw).__name__}"
            raise TypeError(msg)
        return cast(dict[str, Any], raw)

    def download_json_list(self, container: str, blob_path: str) -> list[dict[str, Any]]:
        """Download and deserialise a JSON blob as a list of dicts."""
        raw = json.loads(self.download_bytes(container, blob_path))
        if not isinstance(raw, list):
            msg = f"Expected JSON array in {container}/{blob_path}, got {type(raw).__name__}"
            raise TypeError(msg)
        return cast(list[dict[str, Any]], raw)

    def blob_exists(self, container: str, blob_path: str) -> bool:
        """Return ``True`` if the blob exists."""
        blob_path = _safe_blob_path(blob_path)
        blob = self._client.get_blob_client(container, blob_path)
        return blob.exists()

    def get_blob_properties(self, container: str, blob_path: str) -> dict[str, Any]:
        """Return a dict of basic blob metadata."""
        blob_path = _safe_blob_path(blob_path)
        blob = self._client.get_blob_client(container, blob_path)
        props = blob.get_blob_properties()
        return {
            "name": props.name,
            "size": props.size,
            "content_type": props.content_settings.content_type,
            "last_modified": props.last_modified.isoformat() if props.last_modified else "",
        }

    def stream_blob(self, container: str, blob_path: str) -> StorageStreamDownloader[bytes]:
        """Return a ``StorageStreamDownloader`` for streaming responses."""
        blob_path = _safe_blob_path(blob_path)
        blob = self._client.get_blob_client(container, blob_path)
        return blob.download_blob()

    def list_blobs(self, container: str, prefix: str = "") -> list[str]:
        """Return blob names in *container* matching the optional *prefix*."""
        if prefix:
            prefix = _safe_blob_path(prefix)
        cc = self._client.get_container_client(container)
        return [b.name for b in cc.list_blobs(name_starts_with=prefix or None)]
