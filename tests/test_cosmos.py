"""Tests for the Cosmos DB persistence layer (treesight.storage.cosmos)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from treesight.storage import cosmos


@pytest.fixture(autouse=True)
def _reset_cosmos_singletons():
    """Reset module-level singletons before and after each test."""
    cosmos.reset_client()
    yield
    cosmos.reset_client()


@pytest.fixture()
def mock_cosmos_env(monkeypatch):
    """Set minimal Cosmos config env vars."""
    monkeypatch.setattr("treesight.config.COSMOS_ENDPOINT", "https://cosmos-test.documents.azure.com:443/")
    monkeypatch.setattr("treesight.config.COSMOS_DATABASE_NAME", "treesight")
    # Explicit: no key configured — real deployments never set COSMOS_KEY
    # (see infra/tofu/main.tf), so this is the managed-identity/cloud case.
    monkeypatch.setattr("treesight.config.COSMOS_KEY", "")


# --- Client initialisation ---


class TestGetClient:
    def test_raises_when_endpoint_missing(self, monkeypatch):
        monkeypatch.setattr("treesight.config.COSMOS_ENDPOINT", "")
        with pytest.raises(RuntimeError, match="COSMOS_ENDPOINT is not configured"):
            cosmos._get_client()

    @patch("treesight.storage.cosmos.DefaultAzureCredential")
    @patch("treesight.storage.cosmos.CosmosClient")
    def test_creates_client_with_default_credential(self, mock_client_cls, mock_cred_cls, mock_cosmos_env):
        mock_cred = MagicMock()
        mock_cred_cls.return_value = mock_cred

        cosmos._get_client()

        mock_cred_cls.assert_called_once()
        mock_client_cls.assert_called_once_with(
            "https://cosmos-test.documents.azure.com:443/",
            credential=mock_cred,
        )

    @patch("treesight.storage.cosmos.DefaultAzureCredential")
    @patch("treesight.storage.cosmos.CosmosClient")
    def test_singleton_returns_same_client(self, mock_client_cls, mock_cred_cls, mock_cosmos_env):
        client1 = cosmos._get_client()
        client2 = cosmos._get_client()
        assert client1 is client2
        assert mock_client_cls.call_count == 1

    @patch("treesight.storage.cosmos.CosmosClient")
    def test_uses_key_credential_when_cosmos_key_set(self, mock_client_cls, mock_cosmos_env, monkeypatch):
        """The Cosmos DB Emulator (used by make dev-all, #1269) has no
        managed-identity backend at all -- it only supports a master key.
        COSMOS_KEY opts into that, but only ever locally: real deployments
        (infra/tofu/main.tf) never set it, so production always falls
        through to DefaultAzureCredential below.
        """
        emulator_key = "C2y6yDjf5/R+ob0N8A7Cgv30VRDJIWEHLM+4QDU5DE2nQ9nDuVTqobD4b8mGGyPMbIZnqyMsEcaGQy67XIw/Jw=="  # pragma: allowlist secret  # noqa: E501
        monkeypatch.setattr("treesight.config.COSMOS_KEY", emulator_key)

        cosmos._get_client()

        mock_client_cls.assert_called_once_with(
            "https://cosmos-test.documents.azure.com:443/",
            credential=emulator_key,
        )

    @patch("treesight.storage.cosmos.DefaultAzureCredential")
    @patch("treesight.storage.cosmos.CosmosClient")
    def test_ignores_default_credential_when_cosmos_key_set(
        self, mock_client_cls, mock_cred_cls, mock_cosmos_env, monkeypatch
    ):
        monkeypatch.setattr("treesight.config.COSMOS_KEY", "fake-emulator-key")

        cosmos._get_client()

        mock_cred_cls.assert_not_called()


# --- CRUD operations ---


class TestUpsertItem:
    @patch("treesight.storage.cosmos.get_container")
    def test_upserts_document(self, mock_get_container):
        mock_container = MagicMock()
        mock_container.upsert_item.return_value = {"id": "doc1", "user_id": "u1"}
        mock_get_container.return_value = mock_container

        result = cosmos.upsert_item("runs", {"id": "doc1", "user_id": "u1"})

        mock_container.upsert_item.assert_called_once_with({"id": "doc1", "user_id": "u1"})
        assert result["id"] == "doc1"


class TestReadItem:
    @patch("treesight.storage.cosmos.get_container")
    def test_reads_existing_item(self, mock_get_container):
        mock_container = MagicMock()
        mock_container.read_item.return_value = {"id": "doc1", "user_id": "u1"}
        mock_get_container.return_value = mock_container

        result = cosmos.read_item("runs", "doc1", "u1")

        mock_container.read_item.assert_called_once_with(item="doc1", partition_key="u1")
        assert result is not None
        assert result["id"] == "doc1"

    @patch("treesight.storage.cosmos.get_container")
    def test_returns_none_for_missing_item(self, mock_get_container):
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        mock_container = MagicMock()
        mock_container.read_item.side_effect = CosmosResourceNotFoundError(status_code=404, message="Not found")
        mock_get_container.return_value = mock_container

        result = cosmos.read_item("runs", "missing", "u1")
        assert result is None


class TestQueryItems:
    @patch("treesight.storage.cosmos.get_container")
    def test_query_with_partition_key(self, mock_get_container):
        mock_container = MagicMock()
        mock_container.query_items.return_value = iter([{"id": "d1"}, {"id": "d2"}])
        mock_get_container.return_value = mock_container

        results = cosmos.query_items(
            "runs",
            "SELECT * FROM c WHERE c.status = @status",
            parameters=[{"name": "@status", "value": "completed"}],
            partition_key="u1",
        )

        assert len(results) == 2
        call_kwargs = mock_container.query_items.call_args[1]
        assert call_kwargs["partition_key"] == "u1"
        assert call_kwargs["enable_cross_partition_query"] is False

    @patch("treesight.storage.cosmos.get_container")
    def test_cross_partition_query(self, mock_get_container):
        mock_container = MagicMock()
        mock_container.query_items.return_value = iter([])
        mock_get_container.return_value = mock_container

        cosmos.query_items("runs", "SELECT * FROM c")

        call_kwargs = mock_container.query_items.call_args[1]
        assert call_kwargs["enable_cross_partition_query"] is True


class TestQueryItemsPage:
    @patch("treesight.storage.cosmos.get_container")
    def test_reads_one_page_and_returns_durable_continuation(self, mock_get_container):
        class _PageIterator:
            continuation_token = "cursor-next"

            def __iter__(self):
                return self

            def __next__(self):
                return [{"id": "org-1"}]

        pager = _PageIterator()
        query = MagicMock()
        query.by_page.return_value = pager
        container = MagicMock()
        container.query_items.return_value = query
        mock_get_container.return_value = container

        page, continuation = cosmos.query_items_page(
            "orgs",
            "SELECT * FROM c",
            continuation_token="cursor-start",
            max_item_count=7,
        )

        assert page == [{"id": "org-1"}]
        assert continuation == "cursor-next"
        query.by_page.assert_called_once_with(continuation_token="cursor-start")
        query_kwargs = container.query_items.call_args.kwargs
        assert query_kwargs["enable_cross_partition_query"] is True
        assert query_kwargs["max_item_count"] == 7

    def test_rejects_unbounded_page_size(self):
        with pytest.raises(ValueError, match="max_item_count"):
            cosmos.query_items_page("orgs", "SELECT * FROM c", continuation_token=None, max_item_count=0)


class TestDeleteItem:
    @patch("treesight.storage.cosmos.get_container")
    def test_deletes_existing_item(self, mock_get_container):
        mock_container = MagicMock()
        mock_get_container.return_value = mock_container

        cosmos.delete_item("runs", "doc1", "u1")

        mock_container.delete_item.assert_called_once_with(item="doc1", partition_key="u1")

    @patch("treesight.storage.cosmos.get_container")
    def test_noop_for_missing_item(self, mock_get_container):
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        mock_container = MagicMock()
        mock_container.delete_item.side_effect = CosmosResourceNotFoundError(status_code=404, message="Not found")
        mock_get_container.return_value = mock_container

        # Should not raise
        cosmos.delete_item("runs", "missing", "u1")


# --- Reset ---


class TestResetClient:
    @patch("treesight.storage.cosmos.DefaultAzureCredential")
    @patch("treesight.storage.cosmos.CosmosClient")
    def test_reset_clears_singletons(self, mock_client_cls, mock_cred_cls, mock_cosmos_env):
        cosmos._get_client()
        assert cosmos._client is not None

        cosmos.reset_client()
        assert cosmos._client is None
        assert cosmos._database is None
        assert cosmos._credential is None


# --- Security: key auth is local/emulator-only ---


class TestKeyAuthNeverDefaultsOn:
    """COSMOS_KEY must be an explicit opt-in, never inferred."""

    def test_cosmos_key_defaults_to_empty(self):
        """Real deployments (infra/tofu/main.tf) never set COSMOS_KEY, so the
        config default must be falsy -- otherwise DefaultAzureCredential
        (the cloud/production path) could silently stop being used."""
        import treesight.config as cfg

        assert not cfg.COSMOS_KEY


# --- ETag optimistic-concurrency helpers (issue #814) ---


class TestReadItemWithEtag:
    @patch("treesight.storage.cosmos.get_container")
    def test_returns_item_and_etag(self, mock_get_container):
        mock_container = MagicMock()
        mock_container.read_item.return_value = {"id": "x", "_etag": "abc", "v": 1}
        mock_get_container.return_value = mock_container

        result = cosmos.read_item_with_etag("orgs", "x", "x")

        assert result is not None
        item, etag = result
        assert item["id"] == "x"
        assert etag == "abc"
        mock_container.read_item.assert_called_once_with(item="x", partition_key="x")

    @patch("treesight.storage.cosmos.get_container")
    def test_returns_none_for_missing_item(self, mock_get_container):
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        mock_container = MagicMock()
        mock_container.read_item.side_effect = CosmosResourceNotFoundError(message="not found")
        mock_get_container.return_value = mock_container

        assert cosmos.read_item_with_etag("orgs", "ghost", "ghost") is None

    @patch("treesight.storage.cosmos.get_container")
    def test_empty_etag_when_field_missing(self, mock_get_container):
        mock_container = MagicMock()
        mock_container.read_item.return_value = {"id": "x"}
        mock_get_container.return_value = mock_container

        result = cosmos.read_item_with_etag("orgs", "x", "x")
        assert result is not None
        _item, etag = result
        assert etag == ""


class TestReplaceItemWithEtag:
    @patch("treesight.storage.cosmos.get_container")
    def test_passes_etag_with_if_not_modified(self, mock_get_container):
        from azure.core import MatchConditions

        mock_container = MagicMock()
        mock_container.replace_item.return_value = {"id": "x", "v": 2}
        mock_get_container.return_value = mock_container

        cosmos.replace_item_with_etag("orgs", {"id": "x", "v": 2}, etag="abc")

        mock_container.replace_item.assert_called_once_with(
            item="x",
            body={"id": "x", "v": 2},
            etag="abc",
            match_condition=MatchConditions.IfNotModified,
        )

    @patch("treesight.storage.cosmos.get_container")
    def test_translates_access_condition_to_etag_error(self, mock_get_container):
        from azure.cosmos.exceptions import (
            CosmosAccessConditionFailedError,
        )

        mock_container = MagicMock()
        mock_container.replace_item.side_effect = CosmosAccessConditionFailedError(message="precondition failed")
        mock_get_container.return_value = mock_container

        with pytest.raises(cosmos.EtagPreconditionFailedError):
            cosmos.replace_item_with_etag("orgs", {"id": "x"}, etag="stale")

    @patch("treesight.storage.cosmos.get_container")
    def test_other_cosmos_errors_propagate(self, mock_get_container):
        from azure.cosmos.exceptions import CosmosHttpResponseError

        mock_container = MagicMock()
        mock_container.replace_item.side_effect = CosmosHttpResponseError(message="server error")
        mock_get_container.return_value = mock_container

        with pytest.raises(CosmosHttpResponseError):
            cosmos.replace_item_with_etag("orgs", {"id": "x"}, etag="abc")
