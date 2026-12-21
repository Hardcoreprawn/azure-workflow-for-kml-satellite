"""Cosmos DB for NoSQL persistence layer (§6 storage).

Authentication: Uses DefaultAzureCredential (Managed Identity) in every
real deployment — no keys are stored or transmitted there. The Function
App's system-assigned MI is granted the Cosmos DB Built-in Data
Contributor role via OpenTofu. Local dev against the Cosmos DB Emulator
(#1269) is the one exception: the emulator has no managed-identity
backend at all, so it uses a master key (``COSMOS_KEY``) instead — see
``_get_client()``.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from typing import Any

from azure.core import MatchConditions
from azure.cosmos import CosmosClient
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,
    CosmosResourceNotFoundError,
)
from azure.identity import DefaultAzureCredential

from treesight import config

logger = logging.getLogger("treesight.storage.cosmos")


def cosmos_available() -> bool:
    """Return True when a Cosmos DB endpoint is configured."""
    from treesight import config

    return bool(config.COSMOS_ENDPOINT)


_lock = threading.RLock()
_client: CosmosClient | None = None
_database: Any = None
_credential: DefaultAzureCredential | None = None


def _get_client() -> CosmosClient:
    """Lazily initialise a singleton CosmosClient.

    Uses a master key (``COSMOS_KEY``) when one is configured — local dev
    against the Cosmos DB Emulator only, which has no managed-identity
    backend at all (#1269). Real deployments never set ``COSMOS_KEY``
    (see ``infra/tofu/main.tf``), so production always falls through to
    ``DefaultAzureCredential`` below.
    """
    global _client, _credential
    if _client is None:
        with _lock:
            if _client is None:
                endpoint = config.COSMOS_ENDPOINT
                if not endpoint:
                    raise RuntimeError("COSMOS_ENDPOINT is not configured")
                if config.COSMOS_KEY:
                    _client = CosmosClient(endpoint, credential=config.COSMOS_KEY)
                else:
                    _credential = DefaultAzureCredential()
                    _client = CosmosClient(endpoint, credential=_credential)
    return _client


def _get_database() -> Any:
    """Return the default database proxy."""
    global _database
    if _database is None:
        with _lock:
            if _database is None:
                db_name = config.COSMOS_DATABASE_NAME
                _database = _get_client().get_database_client(db_name)
    return _database


def get_container(name: str) -> Any:
    """Return a container proxy by name."""
    return _get_database().get_container_client(name)


def upsert_item(container_name: str, item: dict[str, Any]) -> dict[str, Any]:
    """Upsert a document into the specified container."""
    container = get_container(container_name)
    return container.upsert_item(item)


def read_item(container_name: str, item_id: str, partition_key: str) -> dict[str, Any] | None:
    """Read a single document by id and partition key. Returns None if not found."""
    container = get_container(container_name)
    try:
        return container.read_item(item=item_id, partition_key=partition_key)
    except CosmosResourceNotFoundError:
        return None


def query_items(
    container_name: str,
    query: str,
    parameters: list[dict[str, Any]] | None = None,
    partition_key: str | None = None,
) -> list[Any]:
    """Query documents. Returns a list of matching items."""
    container = get_container(container_name)
    kwargs: dict[str, Any] = {
        "query": query,
        "enable_cross_partition_query": partition_key is None,
    }
    if parameters:
        kwargs["parameters"] = parameters
    if partition_key is not None:
        kwargs["partition_key"] = partition_key
    return list(container.query_items(**kwargs))


def query_items_page(
    container_name: str,
    query: str,
    *,
    continuation_token: str | None,
    max_item_count: int,
    parameters: list[dict[str, Any]] | None = None,
) -> tuple[list[Any], str | None]:
    """Fetch one bounded cross-partition page and its continuation token."""
    if max_item_count <= 0:
        raise ValueError("max_item_count must be positive")
    container = get_container(container_name)
    kwargs: dict[str, Any] = {
        "query": query,
        "enable_cross_partition_query": True,
        "max_item_count": max_item_count,
    }
    if parameters:
        kwargs["parameters"] = parameters
    pager = container.query_items(**kwargs).by_page(continuation_token=continuation_token)
    try:
        page = list(next(pager))
    except StopIteration:
        return [], None
    return page, pager.continuation_token


def delete_item(container_name: str, item_id: str, partition_key: str) -> None:
    """Delete a document. No-op if not found."""
    container = get_container(container_name)
    with contextlib.suppress(CosmosResourceNotFoundError):
        container.delete_item(item=item_id, partition_key=partition_key)


def read_item_with_etag(container_name: str, item_id: str, partition_key: str) -> tuple[dict[str, Any], str] | None:
    """Read a document and return ``(item, etag)`` or ``None`` if not found.

    The returned etag must be passed to :func:`replace_item_with_etag` to
    perform optimistic-concurrency updates without overwriting concurrent
    writers.
    """
    container = get_container(container_name)
    try:
        item = container.read_item(item=item_id, partition_key=partition_key)
    except CosmosResourceNotFoundError:
        return None
    etag = item.get("_etag", "")
    return item, etag


class EtagPreconditionFailedError(Exception):
    """Raised when a conditional replace fails because the etag changed."""


def replace_item_with_etag(
    container_name: str,
    item: dict[str, Any],
    *,
    etag: str,
) -> dict[str, Any]:
    """Replace a document only if its server-side etag still matches *etag*.

    Raises :class:`EtagPreconditionFailedError` on conflict so callers can
    retry the read-modify-write loop. Other Cosmos errors propagate
    unchanged.
    """
    container = get_container(container_name)
    try:
        return container.replace_item(
            item=item["id"],
            body=item,
            etag=etag,
            match_condition=MatchConditions.IfNotModified,
        )
    except CosmosAccessConditionFailedError as exc:
        raise EtagPreconditionFailedError(str(exc)) from exc


def reset_client() -> None:
    """Reset singleton state (for testing)."""
    global _client, _database, _credential
    with _lock:
        if _client is not None:
            with contextlib.suppress(Exception):
                _client.__exit__(None, None, None)  # CosmosClient lacks .close()
        if _credential is not None:
            with contextlib.suppress(Exception):
                _credential.close()
        _client = None
        _database = None
        _credential = None
