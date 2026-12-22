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


class TestCreateItemIfAbsent:
    @patch("treesight.storage.cosmos.get_container")
    def test_creates_item_and_returns_created_document(self, mock_get_container):
        mock_container = MagicMock()
        document = {"id": "org-1", "org_id": "org-1"}
        mock_container.create_item.return_value = document
        mock_get_container.return_value = mock_container

        result = cosmos.create_item_if_absent("orgs", document)

        assert result == document
        mock_container.create_item.assert_called_once_with(body=document)

    @patch("treesight.storage.cosmos.get_container")
    def test_returns_none_only_for_existing_item_conflict(self, mock_get_container):
        from azure.cosmos.exceptions import CosmosResourceExistsError

        mock_container = MagicMock()
        mock_container.create_item.side_effect = CosmosResourceExistsError(message="already exists")
        mock_get_container.return_value = mock_container

        assert cosmos.create_item_if_absent("orgs", {"id": "org-1", "org_id": "org-1"}) is None

        mock_container.create_item.assert_called_once()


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


class TestUpdateItemWithEtag:
    @patch("treesight.storage.cosmos.get_container")
    def test_wraps_storage_failures_without_wrapping_mutator_errors(self, mock_get_container):
        from azure.cosmos.exceptions import CosmosHttpResponseError

        mock_container = MagicMock()
        mock_container.read_item.side_effect = CosmosHttpResponseError(message="storage unavailable")
        mock_get_container.return_value = mock_container

        with pytest.raises(cosmos.ItemMutationUnavailableError):
            cosmos.update_item_with_etag(
                "orgs",
                "org-1",
                "org-1",
                lambda document: {**document, "value": 1},
            )

        mock_container.read_item.side_effect = None
        mock_container.read_item.return_value = {"id": "org-1", "_etag": "current"}
        with pytest.raises(ValueError, match="invalid org transition"):
            cosmos.update_item_with_etag(
                "orgs",
                "org-1",
                "org-1",
                lambda _document: (_ for _ in ()).throw(ValueError("invalid org transition")),
            )

    @patch("treesight.storage.cosmos.get_container")
    def test_retries_transform_against_latest_document_after_conflict(self, mock_get_container):
        from azure.cosmos.exceptions import CosmosAccessConditionFailedError

        mock_container = MagicMock()
        mock_container.read_item.side_effect = [
            {"id": "org-1", "org_id": "org-1", "eudr_assessments_used": 0, "_etag": "old"},
            {
                "id": "org-1",
                "org_id": "org-1",
                "eudr_assessments_used": 0,
                "_email_recovery_disabled": True,
                "_etag": "new",
            },
        ]
        mock_container.replace_item.side_effect = [
            CosmosAccessConditionFailedError(message="concurrent membership update"),
            {"id": "org-1", "eudr_assessments_used": 1, "_email_recovery_disabled": True},
        ]
        mock_get_container.return_value = mock_container

        def increment_trial(document: dict) -> dict:
            return {**document, "eudr_assessments_used": document["eudr_assessments_used"] + 1}

        result = cosmos.update_item_with_etag(
            "orgs",
            "org-1",
            "org-1",
            increment_trial,
            max_attempts=3,
        )

        assert result["eudr_assessments_used"] == 1
        assert result["_email_recovery_disabled"] is True
        assert mock_container.read_item.call_count == 2
        assert mock_container.replace_item.call_count == 2
        assert mock_container.replace_item.call_args_list[1].kwargs["body"]["_email_recovery_disabled"] is True

    @patch("treesight.storage.cosmos.get_container")
    def test_raises_after_bounded_etag_conflicts(self, mock_get_container):
        from azure.cosmos.exceptions import CosmosAccessConditionFailedError

        mock_container = MagicMock()
        mock_container.read_item.return_value = {"id": "org-1", "value": 0, "_etag": "stale"}
        mock_container.replace_item.side_effect = CosmosAccessConditionFailedError(message="conflict")
        mock_get_container.return_value = mock_container

        with pytest.raises(cosmos.EtagPreconditionFailedError):
            cosmos.update_item_with_etag(
                "orgs",
                "org-1",
                "org-1",
                lambda document: {**document, "value": document["value"] + 1},
                max_attempts=2,
            )

        assert mock_container.read_item.call_count == 2
        assert mock_container.replace_item.call_count == 2
