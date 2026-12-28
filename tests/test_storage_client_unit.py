"""Unit tests for treesight.storage.client without Azure network calls."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from azure.core.exceptions import HttpResponseError, ResourceExistsError, ServiceRequestError

import treesight.storage.client as storage_client


class _FakeBlob:
    def __init__(self):
        self.url = "https://example.blob.core.windows.net/c/path"
        self.upload_calls: list[tuple[bytes, bool, object]] = []
        self.conditional_upload_calls = []
        self.exists_value = True
        self.download_value = b"{}"
        self.delete_calls = []

    def upload_blob(self, data, *, overwrite, content_settings, etag=None, match_condition=None):
        self.upload_calls.append((data, overwrite, content_settings))
        if etag is not None:
            self.conditional_upload_calls.append({"etag": etag, "match_condition": match_condition})
        self.download_value = data

    def download_blob(self, **_kwargs):
        return SimpleNamespace(readall=lambda: self.download_value)

    def exists(self):
        return self.exists_value

    def get_blob_properties(self):
        return SimpleNamespace(
            name="path",
            size=11,
            content_settings=SimpleNamespace(content_type="application/json"),
            last_modified=datetime(2026, 1, 2, tzinfo=UTC),
            etag='"etag-1"',
        )

    def delete_blob(self, **kwargs):
        self.delete_calls.append(kwargs)
        return None


class _FakeContainer:
    def __init__(self, *, exists: bool):
        self._exists = exists
        self.created = False
        self.create_calls = 0

    def exists(self):
        return self._exists

    def create_container(self):
        self.create_calls += 1
        self.created = True

    def list_blobs(self, *, name_starts_with=None):
        if name_starts_with:
            return [SimpleNamespace(name=f"{name_starts_with}/a.json")]
        return [SimpleNamespace(name="x.json")]


class _FakeServiceClient:
    def __init__(self):
        self.container = _FakeContainer(exists=False)
        self.blob = _FakeBlob()

    def get_container_client(self, _name):
        return self.container

    def get_blob_client(self, _container, _path):
        return self.blob


class TestGetBlobServiceClient:
    def setup_method(self):
        storage_client._client = None

    def test_uses_connection_string(self, monkeypatch: pytest.MonkeyPatch):
        fake = _FakeServiceClient()
        monkeypatch.setattr(storage_client, "STORAGE_CONNECTION_STRING", "UseDevelopmentStorage=true")
        monkeypatch.setattr(storage_client, "STORAGE_ACCOUNT_NAME", "")
        monkeypatch.setattr(
            storage_client.BlobServiceClient,
            "from_connection_string",
            lambda _conn: fake,
        )

        assert storage_client.get_blob_service_client() is fake

    def test_uses_managed_identity_account_name(self, monkeypatch: pytest.MonkeyPatch):
        fake = _FakeServiceClient()
        monkeypatch.setattr(storage_client, "STORAGE_CONNECTION_STRING", "")
        monkeypatch.setattr(storage_client, "STORAGE_ACCOUNT_NAME", "acct")
        monkeypatch.setattr(storage_client, "BlobServiceClient", lambda *_args, **_kwargs: fake)
        monkeypatch.setattr("azure.identity.DefaultAzureCredential", object)

        assert storage_client.get_blob_service_client() is fake

    def test_raises_when_not_configured(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(storage_client, "STORAGE_CONNECTION_STRING", "")
        monkeypatch.setattr(storage_client, "STORAGE_ACCOUNT_NAME", "")

        with pytest.raises(RuntimeError, match="Storage is not configured"):
            storage_client.get_blob_service_client()


class TestBlobStorageClientMethods:
    def setup_method(self):
        storage_client.BlobStorageClient._known_containers.clear()

    def test_ensure_container_caches_known_container(self):
        fake = _FakeServiceClient()
        client = storage_client.BlobStorageClient.__new__(storage_client.BlobStorageClient)
        client._client = fake

        client.ensure_container("kml-input")
        client.ensure_container("kml-input")

        assert fake.container.created is True
        assert fake.container.create_calls == 1

    def test_ensure_container_accepts_concurrent_creation(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = _FakeServiceClient()
        conflict = ResourceExistsError("ContainerAlreadyExists")
        conflict.error_code = "ContainerAlreadyExists"
        create = Mock(side_effect=conflict)
        monkeypatch.setattr(fake.container, "create_container", create)
        client = storage_client.BlobStorageClient.__new__(storage_client.BlobStorageClient)
        client._client = fake

        assert client.upload_bytes("kml-output", "first.json", b"first") == fake.blob.url
        assert client.upload_bytes("kml-output", "second.json", b"second") == fake.blob.url

        create.assert_called_once_with()
        assert len(fake.blob.upload_calls) == 2
        assert "kml-output" in client._known_containers

    @pytest.mark.parametrize(
        ("error", "error_code"),
        [
            (ResourceExistsError("unclassified conflict"), None),
            (ResourceExistsError("container being deleted"), "ContainerBeingDeleted"),
            (HttpResponseError("authorization denied"), "AuthorizationFailure"),
            (ServiceRequestError("connection failed"), None),
        ],
    )
    def test_ensure_container_propagates_creation_errors(
        self, monkeypatch: pytest.MonkeyPatch, error: Exception, error_code: str | None
    ) -> None:
        fake = _FakeServiceClient()
        if error_code is not None:
            monkeypatch.setattr(error, "error_code", error_code, raising=False)
        create = Mock(side_effect=error)
        monkeypatch.setattr(fake.container, "create_container", create)
        client = storage_client.BlobStorageClient.__new__(storage_client.BlobStorageClient)
        client._client = fake

        with pytest.raises(type(error)) as raised:
            client.upload_bytes("kml-output", "first.json", b"first")

        assert raised.value is error
        assert "kml-output" not in client._known_containers
        assert not fake.blob.upload_calls
        create.side_effect = None
        client.ensure_container("kml-output")
        assert create.call_count == 2

    def test_upload_bytes_uploads_and_returns_url(self):
        fake = _FakeServiceClient()
        client = storage_client.BlobStorageClient.__new__(storage_client.BlobStorageClient)
        client._client = fake

        url = client.upload_bytes("kml-input", "analysis/out.json", b"abc", content_type="text/plain")

        assert url == fake.blob.url
        assert fake.blob.upload_calls

    def test_create_json_if_absent_reports_atomic_winner_or_conflict(self):
        fake = _FakeServiceClient()
        client = storage_client.BlobStorageClient.__new__(storage_client.BlobStorageClient)
        client._client = fake

        assert client.create_json_if_absent("kml-input", "marker.json", {"id": "run"}) is True
        assert fake.blob.upload_calls[-1][1] is False

        conflict = ResourceExistsError("BlobAlreadyExists")
        fake.blob.upload_blob = Mock(side_effect=conflict)
        assert client.create_json_if_absent("kml-input", "marker.json", {"id": "run"}) is False

    def test_delete_blob_uses_safe_marker_path(self):
        fake = _FakeServiceClient()
        client = storage_client.BlobStorageClient.__new__(storage_client.BlobStorageClient)
        client._client = fake

        client.delete_blob("kml-input", "marker.json")

    def test_delete_blob_if_older_than_uses_etag_condition(self):
        fake = _FakeServiceClient()
        client = storage_client.BlobStorageClient.__new__(storage_client.BlobStorageClient)
        client._client = fake

        assert client.delete_blob_if_older_than("kml-input", "marker.json", 1) is True

    def test_replace_json_if_older_than_atomically_transfers_marker_owner(self):
        fake = _FakeServiceClient()
        client = storage_client.BlobStorageClient.__new__(storage_client.BlobStorageClient)
        client._client = fake
        fake.blob.download_value = b'{"claim_id":"attempt-a"}'

        prior = client.replace_json_if_older_than(
            "kml-input",
            "marker.json",
            1,
            {"claim_id": "attempt-b"},
        )

        assert prior == {"claim_id": "attempt-a"}
        assert json.loads(fake.blob.upload_calls[-1][0]) == {"claim_id": "attempt-b"}
        assert fake.blob.conditional_upload_calls == [
            {"etag": '"etag-1"', "match_condition": storage_client.MatchConditions.IfNotModified}
        ]
        assert fake.blob.delete_calls == []

    def test_delete_json_if_owner_requires_matching_owner_and_etag(self):
        fake = _FakeServiceClient()
        client = storage_client.BlobStorageClient.__new__(storage_client.BlobStorageClient)
        client._client = fake
        fake.blob.download_value = b'{"claim_id":"attempt-a"}'

        assert client.delete_json_if_owner("kml-input", "marker.json", claim_id="attempt-b") is False
        assert fake.blob.delete_calls == []
        assert client.delete_json_if_owner("kml-input", "marker.json", claim_id="attempt-a") is True
        assert fake.blob.delete_calls == [
            {"etag": '"etag-1"', "match_condition": storage_client.MatchConditions.IfNotModified}
        ]

    def test_download_json_requires_dict(self):
        fake = _FakeServiceClient()
        fake.blob.download_value = b"[]"
        client = storage_client.BlobStorageClient.__new__(storage_client.BlobStorageClient)
        client._client = fake

        with pytest.raises(TypeError, match="Expected JSON object"):
            client.download_json("kml-output", "x.json")

    def test_download_json_list_requires_list(self):
        fake = _FakeServiceClient()
        fake.blob.download_value = b"{}"
        client = storage_client.BlobStorageClient.__new__(storage_client.BlobStorageClient)
        client._client = fake

        with pytest.raises(TypeError, match="Expected JSON array"):
            client.download_json_list("kml-output", "x.json")

    def test_blob_exists_and_properties_and_stream_and_list(self):
        fake = _FakeServiceClient()
        client = storage_client.BlobStorageClient.__new__(storage_client.BlobStorageClient)
        client._client = fake

        assert client.blob_exists("kml-output", "folder/file.json") is True

        props = client.get_blob_properties("kml-output", "folder/file.json")
        assert props["name"] == "path"
        assert props["content_type"] == "application/json"
        assert props["last_modified"].startswith("2026-01-02")

        stream = client.stream_blob("kml-output", "folder/file.json")
        assert stream.readall() == b"{}"

        assert client.list_blobs("kml-output") == ["x.json"]
        assert client.list_blobs("kml-output", prefix="folder") == ["folder/a.json"]
