"""Tests for org/team data model and service (#614)."""

import json
from contextlib import ExitStack
from unittest.mock import patch

import azure.functions as func
import pytest

_COSMOS_PKG = "treesight.storage.cosmos"


def _mock_cosmos():  # noqa: C901
    """Return mock patches for Cosmos read/write operations."""
    store: dict[str, dict] = {}

    def upsert(container: str, item: dict):
        key = f"{container}:{item['id']}"
        store[key] = item
        return item

    def read(container: str, item_id: str, partition_key: str):
        return store.get(f"{container}:{item_id}")

    def delete(container: str, item_id: str, partition_key: str):
        store.pop(f"{container}:{item_id}", None)

    def query(container: str, query_str: str, **kwargs):  # noqa: C901
        """Mock SQL query — performs basic filtering."""
        results = []
        params = {}

        # Parse parameters from kwargs
        if "parameters" in kwargs:
            for param in kwargs["parameters"]:
                params[param["name"]] = param["value"]

        for key, val in store.items():
            if not key.startswith(f"{container}:"):
                continue

            # Basic filtering logic for common patterns
            matches = True

            # WHERE c.org_id = @org_id
            if "@org_id" in params and val.get("org_id") != params["@org_id"]:
                matches = False

            # WHERE c.doc_type = 'invite'
            if "doc_type = 'invite'" in query_str and val.get("doc_type") != "invite":
                matches = False

            # WHERE c.doc_type = 'org'
            if "doc_type = 'org'" in query_str and val.get("doc_type") != "org":
                matches = False

            # WHERE c.status = 'pending'
            if "c.status = 'pending'" in query_str and val.get("status") != "pending":
                matches = False

            # WHERE LOWER(c.email) = LOWER(@email)  (top-level invite/org email)
            is_member_email_query = "m IN c.members" in query_str and "m.email" in query_str
            if "@email" in params and not is_member_email_query:
                val_email = val.get("email", "").lower()
                param_email = params["@email"].lower()
                if val_email != param_email:
                    matches = False

            # ARRAY_CONTAINS(c.members, {user_id: @user_id}, true)
            if "@user_id" in params and "ARRAY_CONTAINS(c.members" in query_str:
                members = val.get("members", [])
                if not any(m.get("user_id") == params["@user_id"] for m in members):
                    matches = False

            # EXISTS(SELECT VALUE m FROM m IN c.members WHERE LOWER(m.email) = @email)
            if "@email" in params and is_member_email_query:
                members = val.get("members", [])
                param_email = params["@email"].lower().strip()
                if not any(
                    isinstance(m.get("email"), str) and m["email"].strip().lower() == param_email for m in members
                ):
                    matches = False

            if matches:
                results.append(val)

        # Handle ORDER BY
        if "ORDER BY c.invited_at DESC" in query_str:
            results.sort(
                key=lambda x: x.get("invited_at", ""),
                reverse=True,
            )

        return results

    return store, upsert, read, delete, query


def _apply_patches(stack, store, upsert, read, delete, query):
    """Apply all Cosmos mock patches using an ExitStack."""
    import copy

    from treesight.storage.cosmos import EtagPreconditionFailedError

    def read_with_etag(container: str, item_id: str, partition_key: str):
        document = read(container, item_id, partition_key)
        if document is None:
            return None
        return copy.deepcopy(document), json.dumps(document, sort_keys=True, default=str)

    def replace_with_etag(container: str, item: dict, *, etag: str):
        partition_key = str(item.get("org_id", item["id"]))
        current = read(container, item["id"], partition_key)
        current_etag = json.dumps(current, sort_keys=True, default=str) if current is not None else None
        if current_etag != etag:
            raise EtagPreconditionFailedError("The document changed during the test operation")
        return upsert(container, item)

    def create_if_absent(container: str, item: dict):
        if f"{container}:{item['id']}" in store:
            return None
        return upsert(container, item)

    stack.enter_context(patch(f"{_COSMOS_PKG}.upsert_item", side_effect=upsert))
    stack.enter_context(patch(f"{_COSMOS_PKG}.create_item_if_absent", side_effect=create_if_absent))
    stack.enter_context(patch(f"{_COSMOS_PKG}.read_item", side_effect=read))
    stack.enter_context(patch(f"{_COSMOS_PKG}.delete_item", side_effect=delete))
    stack.enter_context(patch(f"{_COSMOS_PKG}.query_items", side_effect=query))
    stack.enter_context(patch(f"{_COSMOS_PKG}.read_item_with_etag", side_effect=read_with_etag))
    stack.enter_context(patch(f"{_COSMOS_PKG}.replace_item_with_etag", side_effect=replace_with_etag))
    stack.enter_context(patch(f"{_COSMOS_PKG}.cosmos_available", return_value=True))


class TestOrgService:
    def test_create_org(self):
        from treesight.security.orgs import create_org

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1", name="Test Corp", email="alice@test.com")

        assert org["name"] == "Test Corp"
        assert org["created_by"] == "user-1"
        assert len(org["members"]) == 1
        assert org["members"][0]["role"] == "owner"
        assert org["members"][0]["email"] == "alice@test.com"

        # User doc should have org_id
        user_doc = store.get("users:user-1")
        assert user_doc is not None
        assert user_doc["org_id"] == org["org_id"]
        assert user_doc["org_role"] == "owner"

    def test_personal_org_creation_uses_one_opaque_stable_id_and_preserves_winner(self):
        from treesight.security.orgs import create_personal_org

        store, upsert, read, delete, query = _mock_cosmos()
        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            first = create_personal_org("tenant:user", name="First name", email="user@example.com")
            store[f"orgs:{first['org_id']}"]["usage"] = {"runs_completed": 4}
            second = create_personal_org("tenant:user", name="Different retry name", email="user@example.com")

        assert first["org_id"] == second["org_id"]
        assert first["org_id"].startswith("personal-")
        assert "tenant:user" not in first["org_id"]
        assert second["name"] == "First name"
        assert second["usage"] == {"runs_completed": 4}
        assert len([key for key in store if key.startswith("orgs:personal-")]) == 1
        assert store["users:tenant:user"]["org_id"] == first["org_id"]

    def test_create_org_uses_atomic_create_if_absent(self):
        from treesight.security.orgs import create_org

        created = {"id": "org-new", "org_id": "org-new", "members": [{"user_id": "owner", "role": "owner"}]}
        with (
            patch("treesight.storage.cosmos.create_item_if_absent", return_value=created) as create_item,
            patch("treesight.storage.cosmos.upsert_item") as upsert,
            patch("treesight.storage.cosmos.read_item", return_value=None),
            patch("treesight.security.orgs._set_user_org") as set_pointer,
        ):
            result = create_org("owner", org_id="org-new")

        assert result == created
        create_item.assert_called_once()
        upsert.assert_not_called()
        set_pointer.assert_called_once_with("owner", "org-new", "owner")

    def test_create_org_collision_only_reuses_existing_membership(self):
        from treesight.security.orgs import create_org

        existing = {
            "id": "org-shared",
            "org_id": "org-shared",
            "name": "Existing org",
            "members": [{"user_id": "owner", "role": "owner"}],
            "billing": {"eudr_status": "active"},
            "usage": {"runs_completed": 7},
        }
        with (
            patch("treesight.storage.cosmos.create_item_if_absent", return_value=None) as create_item,
            patch("treesight.storage.cosmos.read_item", return_value=existing),
            patch("treesight.security.orgs._set_user_org") as set_pointer,
        ):
            result = create_org("owner", org_id="org-shared", name="retry name")

        assert result is existing
        assert result["name"] == "Existing org"
        assert result["billing"] == {"eudr_status": "active"}
        assert result["usage"] == {"runs_completed": 7}
        create_item.assert_called_once()
        set_pointer.assert_called_once_with("owner", "org-shared", "owner")

    def test_create_org_collision_does_not_claim_another_users_org(self):
        from treesight.security.orgs import create_org

        existing = {
            "id": "org-shared",
            "org_id": "org-shared",
            "members": [{"user_id": "different-owner", "role": "owner"}],
        }
        with (
            patch("treesight.storage.cosmos.create_item_if_absent", return_value=None),
            patch("treesight.storage.cosmos.read_item", return_value=existing),
            patch("treesight.security.orgs._set_user_org") as set_pointer,
            pytest.raises(ValueError, match="already exists and caller is not a member"),
        ):
            create_org("attacker", org_id="org-shared")

        set_pointer.assert_not_called()

    def test_create_org_conflict_read_failure_is_typed_unavailable(self):
        from treesight.security.orgs import OrganizationMutationUnavailableError, create_org

        with (
            patch("treesight.storage.cosmos.create_item_if_absent", return_value=None),
            patch("treesight.storage.cosmos.read_item", side_effect=RuntimeError("read unavailable")),
            pytest.raises(OrganizationMutationUnavailableError, match="temporarily unavailable"),
        ):
            create_org("owner", org_id="org-race")

    def test_create_org_write_failure_is_typed_unavailable(self):
        from treesight.security.orgs import OrganizationMutationUnavailableError, create_org

        with (
            patch(
                "treesight.storage.cosmos.create_item_if_absent",
                side_effect=RuntimeError("write unavailable"),
            ),
            pytest.raises(OrganizationMutationUnavailableError, match="temporarily unavailable"),
        ):
            create_org("owner", org_id="org-write-failure")

    def test_departed_personal_workspace_creator_gets_a_new_generation(self):
        from treesight.security.orgs import add_member, create_personal_org, remove_member

        store, upsert, read, delete, query = _mock_cosmos()
        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            original = create_personal_org("tenant:creator", email="creator@example.com")
            original["billing"] = {"eudr_status": "active"}
            add_member(original["org_id"], "promoted-owner", role="owner")
            remove_member(original["org_id"], "tenant:creator")

            replacement = create_personal_org("tenant:creator", email="creator@example.com")

        assert replacement["org_id"] != original["org_id"]
        assert replacement["members"] == [
            {
                "user_id": "tenant:creator",
                "email": "creator@example.com",
                "role": "owner",
                "joined_at": replacement["members"][0]["joined_at"],
            }
        ]
        assert store[f"orgs:{original['org_id']}"]["billing"] == {"eudr_status": "active"}
        assert store[f"orgs:{original['org_id']}"]["members"][0]["user_id"] == "promoted-owner"

    def test_add_member(self):
        from treesight.security.orgs import add_member, create_org

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            org = add_member(org["org_id"], "user-2", email="bob@test.com")

        assert len(org["members"]) == 2
        assert org["members"][1]["user_id"] == "user-2"
        assert org["members"][1]["role"] == "member"

    def test_create_org_with_existing_explicit_org_id_preserves_state(self):
        from treesight.security.orgs import create_org

        store, upsert, read, delete, query = _mock_cosmos()
        existing_org = {
            "id": "personal-user-1",
            "org_id": "personal-user-1",
            "doc_type": "org",
            "name": "My Organisation",
            "created_by": "user-1",
            "created_at": "2026-06-01T00:00:00+00:00",
            "members": [
                {
                    "user_id": "user-1",
                    "email": "alice@test.com",
                    "role": "owner",
                    "joined_at": "2026-06-01T00:00:00+00:00",
                }
            ],
            "billing": {},
            "usage": {
                "month": "2026-06",
                "runs_used": 3,
            },
        }
        store["orgs:personal-user-1"] = existing_org.copy()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org(
                "user-1",
                name="Should Not Overwrite",
                email="new@test.com",
                org_id="personal-user-1",
            )

        # Existing document must be reused as-is.
        assert org["usage"]["runs_used"] == 3
        assert org["name"] == "My Organisation"

        stored_org = store["orgs:personal-user-1"]
        assert stored_org["usage"]["runs_used"] == 3
        assert stored_org["name"] == "My Organisation"

        # User org pointer should still be repaired/confirmed.
        user_doc = store.get("users:user-1")
        assert user_doc is not None
        assert user_doc["org_id"] == "personal-user-1"

    def test_add_duplicate_member_raises(self):
        from treesight.security.orgs import add_member, create_org

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            with pytest.raises(ValueError, match="already a member"):
                add_member(org["org_id"], "user-1")

    def test_remove_member(self):
        from treesight.security.orgs import add_member, create_org, remove_member

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            add_member(org["org_id"], "user-2")
            org = remove_member(org["org_id"], "user-2")

        assert len(org["members"]) == 1
        assert org["members"][0]["user_id"] == "user-1"

    def test_cannot_remove_last_owner(self):
        from treesight.security.orgs import create_org, remove_member

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            with pytest.raises(ValueError, match="last owner"):
                remove_member(org["org_id"], "user-1")

    def test_change_role_to_owner(self):
        from treesight.security.orgs import add_member, change_member_role, create_org

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            add_member(org["org_id"], "user-2")
            org = change_member_role(org["org_id"], "user-2", "owner")

        owners = [m for m in org["members"] if m["role"] == "owner"]
        assert len(owners) == 2

    def test_cannot_demote_last_owner(self):
        from treesight.security.orgs import change_member_role, create_org

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            with pytest.raises(ValueError, match="last owner"):
                change_member_role(org["org_id"], "user-1", "member")

    def test_demote_co_owner(self):
        from treesight.security.orgs import add_member, change_member_role, create_org

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            add_member(org["org_id"], "user-2")
            change_member_role(org["org_id"], "user-2", "owner")
            org = change_member_role(org["org_id"], "user-1", "member")

        owners = [m for m in org["members"] if m["role"] == "owner"]
        assert len(owners) == 1
        assert owners[0]["user_id"] == "user-2"

    def test_invalid_role_raises(self):
        from treesight.security.orgs import change_member_role, create_org

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            with pytest.raises(ValueError, match="Invalid role"):
                change_member_role(org["org_id"], "user-1", "admin")

    def test_update_org_name(self):
        from treesight.security.orgs import create_org, update_org_name

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            updated = update_org_name(org["org_id"], "New Name")

        assert updated["name"] == "New Name"

    def test_list_members(self):
        from treesight.security.orgs import add_member, create_org, list_members

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            add_member(org["org_id"], "user-2")
            members = list_members(org["org_id"])

        assert len(members) == 2


class TestSetUserOrgRobustness:
    """_set_user_org must not fail when the user doc is a legacy document that
    pre-dates the user_id field (partition-key normalisation).

    If the existing Cosmos doc only has 'id' but not 'user_id', the old
    ``or {fallback}`` branch never fires and upsert_item raises because the
    SDK cannot extract the /user_id partition key from the document.
    """

    def test_legacy_doc_missing_user_id_field_is_repaired(self):
        from treesight.security.orgs import _set_user_org

        store, upsert, read, delete, query = _mock_cosmos()
        # Seed a legacy user doc with only 'id', no 'user_id' field.
        store["users:user-1"] = {"id": "user-1", "email": "old@test.com"}

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            _set_user_org("user-1", "org-abc", "owner")

        user_doc = store.get("users:user-1")
        assert user_doc is not None, "_set_user_org should have upserted the user doc"
        assert user_doc["user_id"] == "user-1", "partition-key field must be added"
        assert user_doc["org_id"] == "org-abc"
        assert user_doc["org_role"] == "owner"
        # Legacy field preserved
        assert user_doc["email"] == "old@test.com"

    def test_no_existing_doc_creates_minimal_doc(self):
        from treesight.security.orgs import _set_user_org

        store, upsert, read, delete, query = _mock_cosmos()
        # Store is empty — no user doc exists yet.

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            _set_user_org("user-99", "org-xyz", "member")

        user_doc = store.get("users:user-99")
        assert user_doc is not None
        assert user_doc["id"] == "user-99"
        assert user_doc["user_id"] == "user-99"
        assert user_doc["org_id"] == "org-xyz"


class TestGetUserOrgRecovery:
    """get_user_org falls back to membership query when user doc has no org_id.

    This covers the scenario where _set_user_org failed silently during
    create_org (e.g. partition-key bug on legacy doc, transient Cosmos error).
    The org's members array is the authoritative source of membership.
    """

    def test_returns_org_when_user_doc_has_org_id(self):
        from treesight.security.orgs import create_org, get_user_org

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            result = get_user_org("user-1")

        assert result is not None
        assert result["org_id"] == org["org_id"]

    def test_recovers_via_membership_when_user_doc_missing_org_id(self):
        """org exists with user in members, but user doc has no org_id set."""
        from treesight.security.orgs import get_user_org

        store, upsert, read, delete, query = _mock_cosmos()

        org_id = "org-orphan"
        # Org doc exists; user is an owner in the members array.
        store[f"orgs:{org_id}"] = {
            "id": org_id,
            "org_id": org_id,
            "doc_type": "org",
            "name": "Orphaned Org",
            "created_by": "user-1",
            "created_at": "2026-01-01T00:00:00+00:00",
            "members": [
                {
                    "user_id": "user-1",
                    "email": "",
                    "role": "owner",
                    "joined_at": "2026-01-01T00:00:00+00:00",
                }
            ],
            "billing": {},
        }
        # User doc exists but _set_user_org never ran — no org_id.
        store["users:user-1"] = {"id": "user-1", "user_id": "user-1", "email": "u@test.com"}

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            result = get_user_org("user-1")

        assert result is not None
        assert result["org_id"] == org_id

        # Recovery should have repaired the user doc.
        user_doc = store.get("users:user-1")
        assert user_doc is not None
        assert user_doc.get("org_id") == org_id, "user doc should be repaired in place"

    def test_returns_none_when_user_has_no_org_anywhere(self):
        from treesight.security.orgs import get_user_org

        store, upsert, read, delete, query = _mock_cosmos()
        store["users:user-1"] = {"id": "user-1", "user_id": "user-1", "email": "u@test.com"}

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            result = get_user_org("user-1")

        assert result is None


class TestOrgInvites:
    def test_create_invite(self):
        from treesight.security.orgs import create_invite

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            invite = create_invite("org-1", "bob@test.com", invited_by="user-1")

        assert invite["email"] == "bob@test.com"
        assert invite["org_id"] == "org-1"
        assert invite["doc_type"] == "invite"
        assert invite["status"] == "pending"
        assert invite["token"]  # Should have a token

    def test_accept_invite(self):
        from treesight.security.orgs import accept_invite, create_invite, create_org

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            invite = create_invite(org["org_id"], "bob@test.com", invited_by="user-1")
            result = accept_invite(invite, "user-2")

        assert len(result["members"]) == 2
        # Invite should be deleted
        invite_key = f"orgs:{invite['id']}"
        assert invite_key not in store

    def test_create_invite_generates_valid_token(self):
        from treesight.security.orgs import create_invite, validate_invite_token

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            invite = create_invite("org-1", "bob@test.com", invited_by="user-1")

        token = invite["token"]
        payload = validate_invite_token(token)

        assert payload is not None
        assert payload["org_id"] == "org-1"
        assert payload["email"] == "bob@test.com"

    def test_accept_invite_by_token(self):
        from treesight.security.orgs import (
            accept_invite_by_token,
            create_invite,
            create_org,
        )

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            invite = create_invite(org["org_id"], "bob@test.com", invited_by="user-1")
            token = invite["token"]

            # Seed user-2 with matching email (B3: token binds to invitee email).
            store["users:user-2"] = {
                "id": "user-2",
                "user_id": "user-2",
                "email": "bob@test.com",
            }

            result = accept_invite_by_token(token, "user-2")

        assert len(result["members"]) == 2
        assert result["members"][1]["user_id"] == "user-2"

        # Invite should be marked as accepted (not deleted)
        updated_invite = store.get(f"orgs:{invite['id']}")
        assert updated_invite["status"] == "accepted"
        assert updated_invite["accepted_by"] == "user-2"

    def test_accept_invite_with_expired_token_raises(self):
        from unittest.mock import patch

        from treesight.security.orgs import accept_invite_by_token, create_invite, create_org

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            invite = create_invite(org["org_id"], "bob@test.com", invited_by="user-1")
            token = invite["token"]

            # Simulate token expiration by mocking validation
            with patch("treesight.security.orgs.validate_invite_token", return_value=None):
                with pytest.raises(ValueError, match="Invalid or expired"):
                    accept_invite_by_token(token, "user-2")

    def test_revoke_invite(self):
        from treesight.security.orgs import create_invite, revoke_invite

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            invite = create_invite("org-1", "bob@test.com", invited_by="user-1")
            revoke_invite("org-1", "bob@test.com")

        # Invite should be marked as revoked
        updated_invite = store.get(f"orgs:{invite['id']}")
        assert updated_invite["status"] == "revoked"
        assert updated_invite["revoked_at"]

    def test_accept_revoked_invite_raises(self):
        from treesight.security.orgs import (
            accept_invite_by_token,
            create_invite,
            revoke_invite,
        )

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            invite = create_invite("org-1", "bob@test.com", invited_by="user-1")
            revoke_invite("org-1", "bob@test.com")

            # Seed user-2 with matching email (B3: token binds to invitee email).
            store["users:user-2"] = {
                "id": "user-2",
                "user_id": "user-2",
                "email": "bob@test.com",
            }

            with pytest.raises(ValueError, match="revoked"):
                accept_invite_by_token(invite["token"], "user-2")

    def test_list_pending_invites(self):
        from treesight.security.orgs import (
            create_invite,
            list_pending_invites,
            revoke_invite,
        )

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            create_invite("org-1", "bob@test.com", invited_by="user-1")
            create_invite("org-1", "charlie@test.com", invited_by="user-1")
            revoke_invite("org-1", "bob@test.com")

            invites = list_pending_invites("org-1")

        # Only non-revoked invites should be returned
        assert len(invites) == 1
        assert invites[0]["email"] == "charlie@test.com"

    def test_accept_invite_by_token_rejects_superseded_token(self):
        """An original token is rejected after the invite document records a newer one.

        Simulates re-issuance: the stored ``token`` field is overwritten; the
        old JWT (still unexpired) must raise "superseded" so the caller is
        forced to request a fresh invitation.
        """
        from treesight.security.orgs import (
            accept_invite_by_token,
            create_invite,
            create_org,
        )

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")
            invite = create_invite(org["org_id"], "bob@test.com", invited_by="user-1")
            original_token = invite["token"]

            # Simulate re-issuance: overwrite the stored token so it no longer
            # matches the JWT that was issued first.
            stored = store[f"orgs:{invite['id']}"]
            stored["token"] = "different-token-after-reissue"

            # Seed user with matching email
            store["users:user-2"] = {
                "id": "user-2",
                "user_id": "user-2",
                "email": "bob@test.com",
            }

            with pytest.raises(ValueError, match="superseded"):
                accept_invite_by_token(original_token, "user-2")

    def test_create_invite_token_propagates_exception(self):
        """create_invite_token raises when the secret env var is missing.

        Ensures the removed try/except no longer swallows errors.
        """
        import os
        from unittest.mock import patch

        from treesight.security.orgs import create_invite_token

        with patch.dict(os.environ, {}, clear=False):
            # Temporarily unset the secret so _get_invite_secret raises.
            saved = os.environ.pop("INVITE_TOKEN_SECRET", None)
            try:
                with pytest.raises(RuntimeError, match="INVITE_TOKEN_SECRET"):
                    create_invite_token("org-1", "bob@test.com")
            finally:
                if saved is not None:
                    os.environ["INVITE_TOKEN_SECRET"] = saved


class TestOrgInviteAcceptEndpoint:
    def test_records_verified_profile_before_accepting_invite(self):
        from types import SimpleNamespace

        from blueprints.org import org_invite_accept

        claims = {
            "tid": "tenant-1",
            "oid": "invitee-1",
            "email": "bob@test.com",
            "email_verified": True,
            "identityProvider": "email",
        }
        events = []
        req = SimpleNamespace(method="POST", headers={}, route_params={"token": "invite-token"})

        with (
            patch("blueprints._helpers._resolve_bearer_claims", return_value=claims),
            patch("blueprints._helpers._resolve_org_for_policy", return_value=None),
            patch("blueprints._helpers._track_req"),
            patch(
                "treesight.security.users.record_user_sign_in",
                side_effect=lambda user_id, **kwargs: events.append(("profile", user_id, kwargs)),
            ),
            patch(
                "treesight.security.orgs.accept_invite_by_token",
                side_effect=lambda token, user_id: events.append(("accept", token, user_id)) or {"org_id": "org-1"},
            ),
        ):
            response = org_invite_accept(req)

        assert response.status_code == 200
        assert events[0] == (
            "profile",
            "tenant-1:invitee-1",
            {"email": "bob@test.com", "display_name": "", "identity_provider": "email"},
        )
        assert events[1] == ("accept", "invite-token", "tenant-1:invitee-1")

    @pytest.mark.parametrize(
        "claims",
        [
            {"tid": "tenant-1", "oid": "invitee-1", "email": "bob@test.com"},
            {
                "tid": "tenant-1",
                "oid": "invitee-1",
                "email": "bob@test.com",
                "email_verified": False,
            },
        ],
    )
    def test_rejects_unverified_email_before_profile_or_invite_write(self, claims):
        from types import SimpleNamespace

        from blueprints.org import org_invite_accept

        req = SimpleNamespace(method="POST", headers={}, route_params={"token": "invite-token"})
        with (
            patch("blueprints._helpers._resolve_bearer_claims", return_value=claims),
            patch("blueprints._helpers._resolve_org_for_policy", return_value=None),
            patch("blueprints._helpers._track_req"),
            patch("treesight.security.users.record_user_sign_in") as record_profile,
            patch("treesight.security.orgs.accept_invite_by_token") as accept,
        ):
            response = org_invite_accept(req)

        assert response.status_code == 403
        record_profile.assert_not_called()
        accept.assert_not_called()

    def test_returns_service_unavailable_when_profile_write_fails(self):
        from types import SimpleNamespace

        from blueprints.org import org_invite_accept

        claims = {
            "tid": "tenant-1",
            "oid": "invitee-1",
            "email": "bob@test.com",
            "email_verified": True,
        }
        req = SimpleNamespace(method="POST", headers={}, route_params={"token": "invite-token"})
        with (
            patch("blueprints._helpers._resolve_bearer_claims", return_value=claims),
            patch("blueprints._helpers._resolve_org_for_policy", return_value=None),
            patch("blueprints._helpers._track_req"),
            patch("treesight.security.users.record_user_sign_in", side_effect=RuntimeError("Cosmos down")),
            patch("treesight.security.orgs.accept_invite_by_token") as accept,
        ):
            response = org_invite_accept(req)

        assert response.status_code == 503
        accept.assert_not_called()


class TestOrgCreationEndpoint:
    def test_uses_verified_claim_email_for_new_workspace_owner(self):
        from types import SimpleNamespace

        from blueprints.org import _create_org

        req = SimpleNamespace(
            headers={},
            params={},
            get_json=lambda: {"name": "My Workspace"},
        )
        claims = {"email": "owner@example.test", "email_verified": True}
        with (
            patch(
                "treesight.security.orgs.create_personal_org",
                return_value={"org_id": "org-1", "name": "My Workspace", "members": []},
            ) as create_personal_org,
            patch("treesight.security.users.get_user") as get_user,
        ):
            response = _create_org(req, "tenant:owner", None, claims)

        assert response.status_code == 201
        create_personal_org.assert_called_once_with("tenant:owner", name="My Workspace", email="owner@example.test")
        get_user.assert_not_called()

    def test_returns_conflict_when_atomic_create_loses_to_another_tenant(self):
        from types import SimpleNamespace

        from blueprints.org import _create_org
        from treesight.security.orgs import OrganizationIdCollisionError

        req = SimpleNamespace(headers={}, params={}, get_json=lambda: {"name": "My Workspace"})
        claims = {"email": "user@example.test", "email_verified": True}
        with patch(
            "treesight.security.orgs.create_personal_org",
            side_effect=OrganizationIdCollisionError("Organization already exists and caller is not a member"),
        ):
            response = _create_org(req, "tenant:user", None, claims)

        assert response.status_code == 409

    def test_returns_503_when_create_conflict_winner_cannot_be_read(self):
        from types import SimpleNamespace

        from blueprints.org import _create_org
        from treesight.security.orgs import OrganizationMutationUnavailableError

        req = SimpleNamespace(headers={}, params={}, get_json=lambda: {"name": "My Workspace"})
        claims = {"email": "user@example.test", "email_verified": True}
        with patch(
            "treesight.security.orgs.create_personal_org",
            side_effect=OrganizationMutationUnavailableError("winner unavailable"),
        ):
            response = _create_org(req, "tenant:user", None, claims)

        assert response.status_code == 503


class TestListOrgsForUser:
    """F1 — list_orgs_for_user uses correct Cosmos SQL with quoted property names."""

    def test_lists_orgs_for_member(self):
        from treesight.security.orgs import add_member, create_org, list_orgs_for_user

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org1 = create_org("user-1")
            add_member(org1["org_id"], "user-2")
            create_org("user-3", name="Other Org")

            result = list_orgs_for_user("user-2")

        assert len(result) == 1
        assert result[0]["org_id"] == org1["org_id"]

    def test_returns_empty_for_non_member(self):
        from treesight.security.orgs import create_org, list_orgs_for_user

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            create_org("user-1")

            result = list_orgs_for_user("user-99")

        assert result == []

    def test_strict_lookup_does_not_wrap_membership_row_processing_errors(self):
        from treesight.security.orgs import list_orgs_for_user_strict

        with (
            patch(
                f"{_COSMOS_PKG}.query_items",
                return_value=[{"org_id": "org-1", "members": [{"role": "member"}]}],
            ),
            pytest.raises(KeyError, match="user_id"),
        ):
            list_orgs_for_user_strict("user-1")

    def test_owner_appears_in_own_org(self):
        from treesight.security.orgs import create_org, list_orgs_for_user

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("user-1")

            result = list_orgs_for_user("user-1")

        assert len(result) == 1
        assert result[0]["org_id"] == org["org_id"]


class TestResolveActiveOrgForUser:
    def test_revalidates_membership_against_latest_org_document(self):
        from treesight.security.orgs import resolve_active_org_for_user

        membership = {"org_id": "org-a", "org_role": "owner", "created_at": "2026-01-01"}
        latest_org = {
            "org_id": "org-a",
            "members": [{"user_id": "other-user", "role": "owner"}],
        }
        with (
            patch("treesight.security.orgs.list_orgs_for_user_strict", return_value=[membership]),
            patch(f"{_COSMOS_PKG}.read_item", return_value={}),
            patch("treesight.security.orgs.get_org", return_value=latest_org),
            patch("treesight.security.orgs._repair_user_org_if_changed") as repair,
        ):
            assert resolve_active_org_for_user("removed-user", raise_on_error=True) is None

        repair.assert_not_called()

    @pytest.mark.parametrize("members", [None, "", {}, False, 0, ["invalid"]])
    def test_malformed_member_list_cannot_authorize_legacy_pointer(self, members):
        from treesight.security.orgs import resolve_active_org_for_user

        with (
            patch(f"{_COSMOS_PKG}.query_items", return_value=[]),
            patch(f"{_COSMOS_PKG}.read_item", return_value={"org_id": "org-stale"}),
            patch("treesight.security.orgs.get_org", return_value={"org_id": "org-stale", "members": members}),
        ):
            assert resolve_active_org_for_user("removed-user", raise_on_error=True) is None

    @pytest.mark.parametrize("org", [{"org_id": "org-legacy"}, {"org_id": "org-legacy", "members": []}])
    def test_absent_or_empty_legacy_member_list_remains_compatible(self, org):
        from treesight.security.orgs import resolve_active_org_for_user

        with (
            patch(f"{_COSMOS_PKG}.query_items", return_value=[]),
            patch(f"{_COSMOS_PKG}.read_item", return_value={"org_id": "org-legacy"}),
            patch("treesight.security.orgs.get_org", return_value=org),
        ):
            assert resolve_active_org_for_user("legacy-user", raise_on_error=True) == org

    @pytest.mark.parametrize("raise_on_error", [False, True])
    def test_membership_failure_never_uses_legacy_pointer(self, raise_on_error):
        from treesight.security.orgs import OrganizationMembershipLookupError, resolve_active_org_for_user

        with (
            patch(f"{_COSMOS_PKG}.query_items", side_effect=RuntimeError("membership unavailable")),
            patch(f"{_COSMOS_PKG}.read_item", return_value={"org_id": "org-stale"}) as read,
            patch("treesight.security.orgs._heal_membership_from_verified_email") as heal,
        ):
            if raise_on_error:
                with pytest.raises(OrganizationMembershipLookupError) as raised:
                    resolve_active_org_for_user("user-1", verified_email="user@example.com", raise_on_error=True)
                assert isinstance(raised.value.__cause__, RuntimeError)
                assert str(raised.value.__cause__) == "membership unavailable"
            else:
                assert resolve_active_org_for_user("user-1", verified_email="user@example.com") is None
        read.assert_not_called()
        heal.assert_not_called()

    @pytest.mark.parametrize("requested_org", ["", "org-a"])
    def test_removed_member_stale_pointer_cannot_restore_access(self, requested_org):
        from treesight.security.orgs import add_member, create_org, remove_member, resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            create_org("owner", org_id="org-a")
            add_member("org-a", "removed-user")
            with patch("treesight.security.orgs._clear_user_org"):
                remove_member("org-a", "removed-user")
            assert store["users:removed-user"]["org_id"] == "org-a"
            assert (
                resolve_active_org_for_user("removed-user", requested_org_id=requested_org, raise_on_error=True) is None
            )

    def test_strict_resolution_propagates_legacy_org_read_failure(self):
        from treesight.security.orgs import OrganizationMembershipLookupError, resolve_active_org_for_user

        with (
            patch("treesight.security.orgs.list_orgs_for_user_strict", return_value=[]),
            patch(f"{_COSMOS_PKG}.read_item", side_effect=RuntimeError("Cosmos down")),
            pytest.raises(OrganizationMembershipLookupError) as raised,
        ):
            resolve_active_org_for_user("user-1", raise_on_error=True)
        assert isinstance(raised.value.__cause__, RuntimeError)
        assert str(raised.value.__cause__) == "Cosmos down"

    @pytest.mark.parametrize("raise_on_error", [False, True])
    def test_verified_email_lookup_failure_is_typed_and_never_uses_legacy_fallback(self, raise_on_error):
        from treesight.security.orgs import OrganizationMembershipLookupError, resolve_active_org_for_user

        with (
            patch("treesight.security.orgs.list_orgs_for_user_strict", return_value=[]),
            patch(f"{_COSMOS_PKG}.query_items", side_effect=ValueError("email membership lookup failed")),
            patch(f"{_COSMOS_PKG}.read_item") as read,
        ):
            if raise_on_error:
                with pytest.raises(OrganizationMembershipLookupError) as raised:
                    resolve_active_org_for_user(
                        "user-1",
                        verified_email="user@example.com",
                        raise_on_error=True,
                    )
                assert isinstance(raised.value.__cause__, ValueError)
                assert str(raised.value.__cause__) == "email membership lookup failed"
            else:
                assert (
                    resolve_active_org_for_user(
                        "user-1",
                        verified_email="user@example.com",
                    )
                    is None
                )
        read.assert_not_called()

    def test_strict_resolution_wraps_org_document_read_failure(self):
        from treesight.security.orgs import OrganizationMembershipLookupError, resolve_active_org_for_user

        memberships = [{"org_id": "org-a", "org_role": "owner", "created_at": "2026-01-01"}]
        with (
            patch("treesight.security.orgs.list_orgs_for_user_strict", return_value=memberships),
            patch(f"{_COSMOS_PKG}.read_item", return_value={}),
            patch("treesight.security.orgs.get_org", side_effect=ValueError("org read failed")),
            pytest.raises(OrganizationMembershipLookupError) as raised,
        ):
            resolve_active_org_for_user("user-1", raise_on_error=True)

        assert isinstance(raised.value.__cause__, ValueError)
        assert str(raised.value.__cause__) == "org read failed"

    def test_strict_resolution_preserves_membership_lookup_failure_cause(self):
        from treesight.security.orgs import OrganizationMembershipLookupError, resolve_active_org_for_user

        with (
            patch(f"{_COSMOS_PKG}.query_items", side_effect=RuntimeError("membership store unavailable")),
            pytest.raises(OrganizationMembershipLookupError) as raised,
        ):
            resolve_active_org_for_user("user-1", raise_on_error=True)

        assert isinstance(raised.value.__cause__, RuntimeError)
        assert str(raised.value.__cause__) == "membership store unavailable"

    def test_strict_resolution_propagates_org_preference_read_failure(self):
        from treesight.security.orgs import OrganizationMembershipLookupError, resolve_active_org_for_user

        memberships = [
            {"org_id": "org-a", "org_role": "owner", "created_at": "2026-01-01"},
            {"org_id": "org-b", "org_role": "member", "created_at": "2026-02-01"},
        ]
        with (
            patch("treesight.security.orgs.list_orgs_for_user_strict", return_value=memberships),
            patch(f"{_COSMOS_PKG}.read_item", side_effect=RuntimeError("preference read failed")),
            patch("treesight.security.orgs.get_org", return_value={"org_id": "org-a"}),
            pytest.raises(OrganizationMembershipLookupError) as raised,
        ):
            resolve_active_org_for_user("user-1", raise_on_error=True)
        assert isinstance(raised.value.__cause__, RuntimeError)
        assert str(raised.value.__cause__) == "preference read failed"

    @pytest.mark.parametrize("raise_on_error", [False, True])
    def test_prefers_requested_org_id_when_user_is_member(self, raise_on_error):
        from treesight.security.orgs import create_org, resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org_a = create_org("user-1", org_id="org-a", name="Org A")
            org_b = create_org("user-1", org_id="org-b", name="Org B")
            store["users:user-1"] = {**store["users:user-1"], "org_id": "org-a"}

            selected = resolve_active_org_for_user("user-1", requested_org_id="org-b", raise_on_error=raise_on_error)
            assert store["users:user-1"]["org_id"] == "org-a"

        assert selected is not None
        assert selected["org_id"] == org_b["org_id"]
        assert selected["org_id"] != org_a["org_id"]

    @pytest.mark.parametrize("raise_on_error", [False, True])
    def test_legacy_user_doc_org_id_fallback_when_membership_query_empty(self, raise_on_error):
        from treesight.security.orgs import resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        store["users:user-1"] = {"id": "user-1", "user_id": "user-1", "org_id": "org-legacy"}
        store["orgs:org-legacy"] = {
            "id": "org-legacy",
            "org_id": "org-legacy",
            "doc_type": "org",
            "name": "Legacy Org",
            "members": [],
            "billing": {},
        }

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            selected = resolve_active_org_for_user("user-1", raise_on_error=raise_on_error)

        assert selected is not None
        assert selected["org_id"] == "org-legacy"

    def test_returns_none_when_requested_org_is_not_a_membership(self):
        """A requested org the user is not a member of must never resolve."""
        from treesight.security.orgs import create_org, resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            create_org("user-1", org_id="org-a", name="Org A")

            selected = resolve_active_org_for_user("user-1", requested_org_id="org-not-mine")

        assert selected is None

    def test_legacy_fallback_rejects_requested_org_that_differs(self):
        """Legacy fallback must reject a requested org that isn't the user's own."""
        from treesight.security.orgs import resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        store["users:user-1"] = {"id": "user-1", "user_id": "user-1", "org_id": "org-legacy"}
        store["orgs:org-legacy"] = {
            "id": "org-legacy",
            "org_id": "org-legacy",
            "doc_type": "org",
            "name": "Legacy Org",
            "members": [],
            "billing": {},
        }

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            selected = resolve_active_org_for_user("user-1", requested_org_id="org-other")

        assert selected is None


@pytest.mark.usefixtures("empty_org_storage")
class TestOrgInviteListEndpoint:
    """S1 + Q2 — GET /api/org/invites is owner-only."""

    def _make_req(self, user_id: str) -> func.HttpRequest:
        from tests.conftest import TEST_LOCAL_ORIGIN, make_test_request

        return make_test_request(
            url="/api/org/invites",
            method="GET",
            origin=TEST_LOCAL_ORIGIN,
            principal_user_id=user_id,
            auth_header=None,
        )

    @patch(
        "blueprints._helpers._resolve_active_org",
        return_value={
            "org_id": "org-abc",
            "members": [{"user_id": "owner-user", "role": "owner"}],
        },
    )
    @patch(
        "treesight.security.orgs.list_pending_invites",
        return_value=[{"email": "bob@test.com", "status": "pending"}],
    )
    def test_owner_receives_invite_list(self, _mock_pending, _mock_active_org):
        from blueprints.org import org_invites_list

        req = self._make_req("owner-user")
        resp = org_invites_list(req)

        assert resp.status_code == 200
        body = json.loads(resp.get_body())
        assert len(body["invites"]) == 1
        assert body["invites"][0]["email"] == "bob@test.com"
        # Token must NOT be exposed in the listing.
        assert "token" not in body["invites"][0]

    @patch(
        "blueprints._helpers._resolve_active_org",
        return_value={
            "org_id": "org-abc",
            "members": [
                {"user_id": "owner-user", "role": "owner"},
                {"user_id": "member-user", "role": "member"},
            ],
        },
    )
    def test_member_receives_403(self, _mock_active_org):
        from blueprints.org import org_invites_list

        req = self._make_req("member-user")
        resp = org_invites_list(req)

        assert resp.status_code == 403

    def test_user_without_org_receives_403(self):
        from blueprints.org import org_invites_list

        req = self._make_req("no-org-user")
        resp = org_invites_list(req)

        assert resp.status_code == 403


@pytest.mark.usefixtures("empty_org_storage")
class TestOrgSetupAndRenamePolicies:
    def test_org_setup_allows_successful_empty_membership(self):
        from blueprints.org import org_endpoint
        from tests.conftest import make_test_request

        req = make_test_request(
            url="/api/org",
            method="POST",
            body={"name": "New Org"},
            auth_header=None,
            principal_user_id="new-user",
        )
        created_org = {"org_id": "org-new", "name": "New Org"}
        with (
            patch("blueprints._helpers._resolve_active_org", return_value=None) as resolve,
            patch(
                "blueprints._helpers._resolve_bearer_claims",
                return_value={"sub": "new-user", "email": "new@example.com", "email_verified": True},
            ),
            patch("treesight.security.orgs.create_personal_org", return_value=created_org) as create,
        ):
            response = org_endpoint(req)

        assert response.status_code == 201
        assert json.loads(response.get_body()) == {"org": created_org}
        resolve.assert_called_once()
        create.assert_called_once_with("new-user", name="New Org", email="new@example.com")

    def test_org_setup_rejects_inaccessible_selector_for_existing_member(self):
        from blueprints.org import org_endpoint
        from tests.conftest import make_test_request

        req = make_test_request(
            url="/api/org",
            method="POST",
            body={"name": "Unexpected Org"},
            params={"org_id": "org-inaccessible"},
            auth_header="Bearer fake-token",
            principal_user_id=None,
        )
        memberships = [{"org_id": "org-existing", "org_role": "owner", "created_at": "2026-01-01"}]
        with (
            patch("blueprints._helpers.verify_bearer_token", return_value={"tid": "tenant", "oid": "member"}),
            patch("treesight.security.orgs.list_orgs_for_user_strict", return_value=memberships),
            patch("treesight.security.users.get_user", return_value={"email": "member@example.com"}),
            patch("treesight.security.orgs.create_org") as create,
        ):
            response = org_endpoint(req)

        assert response.status_code == 403
        create.assert_not_called()

    def test_org_rename_uses_required_membership(self):
        from blueprints.org import org_update_endpoint
        from tests.conftest import make_test_request

        req = make_test_request(
            url="/api/org",
            method="PATCH",
            body={"name": "Renamed Org"},
            auth_header=None,
            principal_user_id="owner-user",
        )
        active_org = {
            "org_id": "org-1",
            "members": [{"user_id": "owner-user", "role": "owner"}],
        }
        with (
            patch("blueprints._helpers._resolve_active_org", return_value=active_org) as resolve,
            patch(
                "treesight.security.orgs.update_org_name", return_value={**active_org, "name": "Renamed Org"}
            ) as update,
        ):
            response = org_update_endpoint(req)

        assert response.status_code == 200
        assert json.loads(response.get_body())["org"]["name"] == "Renamed Org"
        assert resolve.call_args.kwargs["raise_on_error"] is True
        update.assert_called_once_with("org-1", "Renamed Org")


class TestMembershipHealingFromVerifiedEmail:
    """resolve_active_org_for_user heals membership when auth subject changes.

    Covers the D1 acceptance signal: a user whose CIAM oid changes (e.g. after
    LocalAccount → MicrosoftAccount federation) must retain access to their
    org's account/upload state via their verified email address.
    """

    def _org_with_member(self, org_id: str, user_id: str, email: str, role: str = "owner") -> dict:
        return {
            "id": org_id,
            "org_id": org_id,
            "doc_type": "org",
            "name": "Test Org",
            "created_by": user_id,
            "created_at": "2026-01-01T00:00:00+00:00",
            "members": [
                {
                    "user_id": user_id,
                    "email": email,
                    "role": role,
                    "joined_at": "2026-01-01T00:00:00+00:00",
                }
            ],
            "billing": {},
        }

    def test_heals_membership_when_email_matches_existing_member(self):
        """New user_id with matching verified email is added to existing org."""
        from treesight.security.orgs import resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()

        # Old identity has an org with their email.
        store["orgs:personal-old-uid"] = self._org_with_member("personal-old-uid", "old-uid", "j.brewster@outlook.com")

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            result = resolve_active_org_for_user(
                "new-uid",
                verified_email="j.brewster@outlook.com",
            )

        assert result is not None
        assert result["org_id"] == "personal-old-uid"

        # new-uid should now be a member of the org.
        org_doc = store.get("orgs:personal-old-uid")
        assert org_doc is not None
        new_member = next(m for m in org_doc.get("members", []) if m["user_id"] == "new-uid")
        member_ids = [m["user_id"] for m in org_doc.get("members", [])]
        assert "new-uid" in member_ids, "new user_id should be added to org members"
        assert new_member.get("_email_recovered") is True

    def test_removed_identity_is_not_recreated_by_verified_email_healing(self):
        from treesight.security.orgs import add_member, create_org, remove_member, resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("owner", email="shared@example.com", org_id="org-shared")
            add_member(org["org_id"], "old-identity", email="shared@example.com")
            add_member(org["org_id"], "removed-identity", email="shared@example.com")
            remove_member(org["org_id"], "removed-identity")

            resolved = resolve_active_org_for_user(
                "removed-identity",
                verified_email="shared@example.com",
            )
            newly_observed_identity = resolve_active_org_for_user(
                "newly-observed-identity",
                verified_email="shared@example.com",
            )

        assert resolved is None
        assert newly_observed_identity is None
        org_doc = store["orgs:org-shared"]
        assert "removed-identity" not in [member["user_id"] for member in org_doc["members"]]
        surviving_alias = next(member for member in org_doc["members"] if member["user_id"] == "old-identity")
        assert surviving_alias.get("_email_recovery_disabled") is True
        assert not any(item.get("doc_type") == "membership_revocation" for item in store.values())

    def test_explicit_member_add_restores_a_recovery_source(self):
        from treesight.security.orgs import add_member, create_org, remove_member, resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("old-identity", email="shared@example.com", org_id="org-shared")
            add_member(org["org_id"], "removed-identity", email="shared@example.com")
            remove_member(org["org_id"], "removed-identity")
            blocked = resolve_active_org_for_user(
                "newly-observed-identity",
                verified_email="shared@example.com",
            )
            add_member(org["org_id"], "explicitly-added-identity", email="shared@example.com")

            resolved = resolve_active_org_for_user(
                "newly-observed-identity",
                verified_email="shared@example.com",
            )

        assert blocked is None
        assert resolved is not None
        assert resolved["org_id"] == "org-shared"
        org_doc = store["orgs:org-shared"]
        explicitly_added = next(
            member for member in org_doc["members"] if member["user_id"] == "explicitly-added-identity"
        )
        assert not explicitly_added.get("_email_recovery_disabled", False)

    def test_new_same_email_identity_does_not_restore_removed_identity_recovery(self):
        from treesight.security.orgs import add_member, create_org, remove_member, resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("owner", email="shared@example.com", org_id="org-recovery-revocation")
            add_member(org["org_id"], "removed-identity", email="shared@example.com")
            remove_member(org["org_id"], "removed-identity")
            add_member(org["org_id"], "new-identity", email="shared@example.com")

            recovered = resolve_active_org_for_user(
                "removed-identity",
                verified_email="shared@example.com",
            )

        assert recovered is None
        recovered_members = store["orgs:org-recovery-revocation"]["members"]
        assert "removed-identity" not in [member["user_id"] for member in recovered_members]

    def test_removed_recovered_aliases_remain_revoked_after_new_same_email_add(self):
        from treesight.security.orgs import add_member, create_org, remove_member, resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("old-identity", email="shared@example.com", org_id="org-alias-closure")
            add_member(org["org_id"], "surviving-owner", email="owner@example.com", role="owner")
            resolve_active_org_for_user("recovered-alias", verified_email="shared@example.com")
            remove_member(org["org_id"], "old-identity")
            add_member(org["org_id"], "new-same-email", email="shared@example.com")

            removed_original = resolve_active_org_for_user(
                "old-identity",
                verified_email="shared@example.com",
            )
            removed_alias = resolve_active_org_for_user(
                "recovered-alias",
                verified_email="shared@example.com",
            )

        assert removed_original is None
        assert removed_alias is None
        members = store["orgs:org-alias-closure"]["members"]
        assert {member["user_id"] for member in members} == {"surviving-owner", "new-same-email"}

    def test_removing_original_owner_cannot_delete_recovered_last_owner(self):
        from treesight.security.orgs import create_org, remove_member, resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("original-owner", email="shared@example.com", org_id="org-last-owner")
            resolve_active_org_for_user("recovered-owner", verified_email="shared@example.com")

            with pytest.raises(ValueError, match="last owner"):
                remove_member(org["org_id"], "original-owner")

        members = store["orgs:org-last-owner"]["members"]
        assert any(member["user_id"] == "original-owner" and member["role"] == "owner" for member in members)
        assert any(member["user_id"] == "recovered-owner" and member["role"] == "owner" for member in members)

    def test_revoked_candidate_does_not_block_recovery_in_another_org(self):
        from treesight.security.orgs import resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        revoked_org = self._org_with_member("org-a", "old-identity-a", "shared@example.com")
        revoked_org["members"][0]["_email_recovery_disabled"] = True
        revoked_org["created_at"] = "2026-01-01T00:00:00+00:00"
        recoverable_org = self._org_with_member("org-b", "old-identity-b", "shared@example.com")
        recoverable_org["created_at"] = "2026-02-01T00:00:00+00:00"
        store["orgs:org-a"] = revoked_org
        store["orgs:org-b"] = recoverable_org

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            resolved = resolve_active_org_for_user(
                "new-identity",
                verified_email="shared@example.com",
            )

        assert resolved is not None
        assert resolved["org_id"] == "org-b"
        assert "new-identity" not in [member["user_id"] for member in store["orgs:org-a"]["members"]]
        assert "new-identity" in [member["user_id"] for member in store["orgs:org-b"]["members"]]

    def test_explicit_member_add_restores_recovery_for_that_identity(self):
        from treesight.security.orgs import add_member, create_org, remove_member, resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("owner", email="owner@example.com")
            add_member(org["org_id"], "old-identity", email="shared@example.com")
            add_member(org["org_id"], "returning-identity", email="shared@example.com")
            remove_member(org["org_id"], "returning-identity")
            rejoined = add_member(org["org_id"], "returning-identity", email="shared@example.com")
            healed = resolve_active_org_for_user(
                "newly-observed-identity",
                verified_email="shared@example.com",
            )

        old_alias = next(member for member in rejoined["members"] if member["user_id"] == "old-identity")
        assert old_alias.get("_email_recovery_disabled") is True
        returning_identity = next(member for member in rejoined["members"] if member["user_id"] == "returning-identity")
        assert not returning_identity.get("_email_recovery_disabled", False)
        assert not rejoined.get("_revoked_member_hashes")
        assert healed is not None
        assert healed["org_id"] == org["org_id"]
        assert "returning-identity" in [member["user_id"] for member in rejoined["members"]]

    def test_inherited_role_matches_original_member(self):
        """New user_id inherits the same role as the matching email member."""
        from treesight.security.orgs import resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        store["orgs:personal-old-uid"] = self._org_with_member(
            "personal-old-uid", "old-uid", "j.brewster@outlook.com", role="owner"
        )

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            resolve_active_org_for_user(
                "new-uid",
                verified_email="j.brewster@outlook.com",
            )

        org_doc = store.get("orgs:personal-old-uid")
        new_member = next((m for m in org_doc.get("members", []) if m["user_id"] == "new-uid"), None)
        assert new_member is not None
        assert new_member["role"] == "owner"

    def test_no_healing_without_verified_email(self):
        """Without verified_email, no healing occurs — returns None."""
        from treesight.security.orgs import resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        store["orgs:personal-old-uid"] = self._org_with_member("personal-old-uid", "old-uid", "j.brewster@outlook.com")

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            result = resolve_active_org_for_user("new-uid")

        assert result is None

    def test_no_healing_when_requested_org_id_is_set(self):
        """Email healing only applies to the default (non-requested) resolution."""
        from treesight.security.orgs import resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        store["orgs:personal-old-uid"] = self._org_with_member("personal-old-uid", "old-uid", "j.brewster@outlook.com")

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            result = resolve_active_org_for_user(
                "new-uid",
                requested_org_id="personal-old-uid",
                verified_email="j.brewster@outlook.com",
            )

        # requested_org_id is set, so healing should not occur.
        assert result is None

    def test_already_member_returns_org_without_duplicate(self):
        """If new_uid is already a member, returns org without adding a duplicate."""
        from treesight.security.orgs import resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        org_doc = self._org_with_member("personal-old-uid", "old-uid", "j.brewster@outlook.com")
        # Pre-add new-uid as a member.
        org_doc["members"].append(
            {
                "user_id": "new-uid",
                "email": "j.brewster@outlook.com",
                "role": "owner",
                "joined_at": "2026-02-01T00:00:00+00:00",
            }
        )
        store["orgs:personal-old-uid"] = org_doc

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            result = resolve_active_org_for_user(
                "new-uid",
                verified_email="j.brewster@outlook.com",
            )

        assert result is not None
        assert result["org_id"] == "personal-old-uid"

    def test_healing_case_insensitive_email(self):
        """Email comparison is case-insensitive."""
        from treesight.security.orgs import resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        store["orgs:personal-old-uid"] = self._org_with_member("personal-old-uid", "old-uid", "J.Brewster@Outlook.COM")

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            result = resolve_active_org_for_user(
                "new-uid",
                verified_email="j.brewster@outlook.com",
            )

        assert result is not None
        assert result["org_id"] == "personal-old-uid"

    def test_mismatched_existing_identity_does_not_block_verified_email_candidate(self):
        from treesight.security.orgs import _heal_membership_from_verified_email

        mismatched_identity = self._org_with_member("org-a", "new-uid", "different@example.com", role="member")
        verified_email_member = self._org_with_member("org-b", "old-uid", "verified@example.com", role="owner")

        orgs = {"org-a": mismatched_identity, "org-b": verified_email_member}

        def update_org_with_etag(org_id, transform):
            org = orgs[org_id]
            updated = transform(org)
            if updated is not None:
                orgs[org_id] = updated
            return orgs[org_id]

        with (
            patch(
                f"{_COSMOS_PKG}.query_items",
                return_value=[mismatched_identity, verified_email_member],
            ),
            patch("treesight.security.orgs.update_org_with_etag", side_effect=update_org_with_etag),
        ):
            result = _heal_membership_from_verified_email("new-uid", "verified@example.com", raise_on_error=True)

        assert result is not None
        assert result["org_id"] == "org-b"
        assert orgs["org-a"]["members"] == [
            {
                "user_id": "new-uid",
                "email": "different@example.com",
                "role": "member",
                "joined_at": "2026-01-01T00:00:00+00:00",
            }
        ]
        assert "new-uid" in [member["user_id"] for member in orgs["org-b"]["members"]]

    def test_ambiguous_verified_email_never_inherits_a_role(self):
        from treesight.security.orgs import resolve_active_org_for_user

        store, upsert, read, delete, query = _mock_cosmos()
        store["orgs:org-a"] = self._org_with_member("org-a", "owner-a", "shared@example.com", role="owner")
        store["orgs:org-b"] = self._org_with_member("org-b", "member-b", "shared@example.com", role="member")

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            resolved = resolve_active_org_for_user(
                "new-identity",
                verified_email="shared@example.com",
                raise_on_error=True,
            )

        assert resolved is None
        assert "new-identity" not in [m["user_id"] for m in store["orgs:org-a"]["members"]]
        assert "new-identity" not in [m["user_id"] for m in store["orgs:org-b"]["members"]]

    def test_existing_matching_identity_returns_org_without_duplicate_add(self):
        from treesight.security.orgs import _heal_membership_candidate

        org = {
            "org_id": "org-a",
            "members": [{"user_id": "new-uid", "email": "Verified@example.com"}],
        }
        candidate = {
            "org_id": "org-a",
            "members": [{"user_id": "new-uid", "email": "Verified@example.com"}],
        }
        with patch(
            "treesight.security.orgs.update_org_with_etag",
            side_effect=lambda _org_id, transform: transform(org) or org,
        ):
            handled, resolved = _heal_membership_candidate(
                candidate,
                "new-uid",
                "verified@example.com",
                "verified@example.com",
            )

        assert handled is True
        assert resolved == org

    def test_add_member_race_rereads_org(self):
        from treesight.security.orgs import _heal_membership_candidate

        org = {
            "org_id": "org-a",
            "members": [
                {"user_id": "old-uid", "email": "verified@example.com", "role": "member"},
                {"user_id": "new-uid", "email": "verified@example.com", "role": "member"},
            ],
        }
        candidate = {
            "org_id": "org-a",
            "members": [{"user_id": "old-uid", "email": "verified@example.com", "role": "member"}],
        }
        with patch(
            "treesight.security.orgs.update_org_with_etag",
            side_effect=lambda _org_id, transform: transform(org) or org,
        ):
            handled, resolved = _heal_membership_candidate(
                candidate,
                "new-uid",
                "verified@example.com",
                "verified@example.com",
            )

        assert handled is True
        assert resolved == org
        assert len([member for member in org["members"] if member["user_id"] == "new-uid"]) == 1


class TestOrgMembershipMutationConcurrency:
    def test_stale_role_change_cannot_restore_a_concurrently_removed_member(self):
        from copy import deepcopy

        from treesight.security.orgs import add_member, change_member_role, create_org
        from treesight.storage.cosmos import EtagPreconditionFailedError

        store, upsert, read, delete, query = _mock_cosmos()
        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("owner", org_id="org-race")
            add_member(org["org_id"], "removed-user", email="removed@example.com")
            conflict = {"raised": False}

            def read_item_with_etag(container, item_id, partition_key):
                document = store.get(f"{container}:{item_id}")
                return (deepcopy(document), "etag-1") if document is not None else None

            def replace_item_with_etag(container, item, *, etag):
                if not conflict["raised"]:
                    conflict["raised"] = True
                    latest = deepcopy(store[f"{container}:org-race"])
                    latest["members"] = [member for member in latest["members"] if member["user_id"] != "removed-user"]
                    store[f"{container}:org-race"] = latest
                    raise EtagPreconditionFailedError("concurrent removal won")
                store[f"{container}:{item['id']}"] = item
                return item

            stack.enter_context(patch(f"{_COSMOS_PKG}.read_item_with_etag", side_effect=read_item_with_etag))
            stack.enter_context(patch(f"{_COSMOS_PKG}.replace_item_with_etag", side_effect=replace_item_with_etag))

            with pytest.raises(ValueError, match="not a member"):
                change_member_role("org-race", "removed-user", "owner")

        assert conflict["raised"]
        assert "removed-user" not in [member["user_id"] for member in store["orgs:org-race"]["members"]]

    def test_removal_wins_when_email_healing_commits_before_its_retry(self):
        from copy import deepcopy

        from treesight.security.orgs import add_member, create_org, remove_member
        from treesight.storage.cosmos import EtagPreconditionFailedError

        store, upsert, read, delete, query = _mock_cosmos()
        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)
            org = create_org("owner", email="shared@example.com", org_id="org-remove-race")
            add_member(org["org_id"], "removed-alias", email="shared@example.com")
            add_member(org["org_id"], "second-owner", email="owner@example.com", role="owner")
            replace_calls = {"count": 0}

            def replace_with_heal_race(container, item, *, etag):
                replace_calls["count"] += 1
                current = deepcopy(store[f"{container}:org-remove-race"])
                current_etag = json.dumps(current, sort_keys=True, default=str)
                if replace_calls["count"] == 1:
                    current["members"].append(
                        {
                            "user_id": "concurrent-healed",
                            "email": "shared@example.com",
                            "role": "owner",
                            "_email_recovered": True,
                        }
                    )
                    store[f"{container}:org-remove-race"] = current
                    raise EtagPreconditionFailedError("healing committed first")
                if current_etag != etag:
                    raise EtagPreconditionFailedError("document changed during retry")
                return upsert(container, item)

            stack.enter_context(patch(f"{_COSMOS_PKG}.replace_item_with_etag", side_effect=replace_with_heal_race))
            remove_member("org-remove-race", "removed-alias")

        assert replace_calls["count"] == 2
        members = store["orgs:org-remove-race"]["members"]
        member_ids = {member["user_id"] for member in members}
        assert "removed-alias" not in member_ids
        assert "concurrent-healed" not in member_ids
        owner = next(member for member in members if member["user_id"] == "owner")
        assert owner.get("_email_recovery_disabled") is True

    def test_healing_retry_observes_removal_that_commits_first(self):
        from copy import deepcopy

        from treesight.security.orgs import _heal_membership_candidate
        from treesight.storage.cosmos import EtagPreconditionFailedError

        store, upsert, read, delete, query = _mock_cosmos()
        org = {
            "id": "org-heal-race",
            "org_id": "org-heal-race",
            "doc_type": "org",
            "created_at": "2026-01-01T00:00:00+00:00",
            "members": [
                {"user_id": "removed-owner", "email": "shared@example.com", "role": "owner"},
                {"user_id": "surviving-alias", "email": "shared@example.com", "role": "member"},
                {"user_id": "other-owner", "email": "other@example.com", "role": "owner"},
            ],
        }
        store["orgs:org-heal-race"] = deepcopy(org)
        candidate = deepcopy(org)
        replacement_calls = {"count": 0}

        with ExitStack() as stack:
            _apply_patches(stack, store, upsert, read, delete, query)

            def remove_before_heal_replace(container, item, *, etag):
                replacement_calls["count"] += 1
                if replacement_calls["count"] == 1:
                    latest = deepcopy(store[f"{container}:org-heal-race"])
                    latest["members"] = [
                        {**member, "_email_recovery_disabled": True}
                        for member in latest["members"]
                        if member["user_id"] != "removed-owner"
                        and member.get("email", "").lower() == "shared@example.com"
                    ] + [
                        member
                        for member in latest["members"]
                        if member.get("email", "").lower() != "shared@example.com"
                    ]
                    store[f"{container}:org-heal-race"] = latest
                    raise EtagPreconditionFailedError("removal committed before healing")

                current = read(container, item["id"], item["org_id"])
                current_etag = json.dumps(current, sort_keys=True, default=str)
                if current_etag != etag:
                    raise EtagPreconditionFailedError("document changed during healing retry")
                return upsert(container, item)

            stack.enter_context(patch(f"{_COSMOS_PKG}.replace_item_with_etag", side_effect=remove_before_heal_replace))
            handled, resolved = _heal_membership_candidate(
                candidate,
                "new-healed-id",
                "shared@example.com",
                "shared@example.com",
            )

        assert replacement_calls["count"] == 1
        assert handled is False
        assert resolved is None
        current_members = store["orgs:org-heal-race"]["members"]
        assert "removed-owner" not in [member["user_id"] for member in current_members]
        assert "new-healed-id" not in [member["user_id"] for member in current_members]
        assert (
            next(member for member in current_members if member["user_id"] == "surviving-alias").get(
                "_email_recovery_disabled"
            )
            is True
        )


class TestMutateOrgDocument:
    def test_storage_failures_are_typed_for_http_mapping(self):
        from treesight.security.orgs import OrganizationMutationUnavailableError, update_org_with_etag
        from treesight.storage.cosmos import ItemMutationUnavailableError

        with (
            patch(
                "treesight.storage.cosmos.update_item_with_etag",
                side_effect=ItemMutationUnavailableError("storage unavailable"),
            ),
            pytest.raises(OrganizationMutationUnavailableError, match="unavailable"),
        ):
            update_org_with_etag("org-a", lambda org: org)


class TestOrgResponseRedaction:
    def test_org_get_does_not_expose_internal_recovery_state(self):
        from types import SimpleNamespace

        from blueprints.org import _get_org

        org = {
            "org_id": "org-a",
            "members": [{"user_id": "member-a", "_email_recovery_disabled": True}],
        }
        response = _get_org(SimpleNamespace(headers={}), org)
        payload = json.loads(response.get_body())

        assert "_email_recovery_disabled" not in payload["org"]["members"][0]

    def test_org_member_list_does_not_expose_internal_recovery_state(self):
        from blueprints.org import org_members_list
        from tests.conftest import make_test_request

        req = make_test_request(
            url="/api/org/members",
            method="GET",
            auth_header=None,
            principal_user_id="member-a",
        )
        active_org = {"org_id": "org-a", "members": [{"user_id": "member-a", "role": "owner"}]}
        with (
            patch("blueprints._helpers._resolve_org_for_policy", return_value=active_org),
            patch(
                "treesight.security.orgs.list_members",
                return_value=[{"user_id": "member-a", "_email_recovery_disabled": True}],
            ),
        ):
            response = org_members_list(req)

        payload = json.loads(response.get_body())
        assert response.status_code == 200
        assert "_email_recovery_disabled" not in payload["members"][0]


class TestOrgMutationConflictResponses:
    def test_org_rename_conflict_returns_503(self):
        from types import SimpleNamespace

        from blueprints.org import _update_org
        from treesight.security.orgs import OrganizationMutationUnavailableError

        req = SimpleNamespace(headers={}, get_json=lambda: {"name": "Renamed"})
        org = {"org_id": "org-a", "members": [{"user_id": "owner", "role": "owner"}]}
        with patch(
            "treesight.security.orgs.update_org_name",
            side_effect=OrganizationMutationUnavailableError("CAS retries exhausted"),
        ):
            response = _update_org(req, "owner", org)

        assert response.status_code == 503

    def test_member_removal_conflict_returns_503(self):
        from types import SimpleNamespace

        from blueprints.org import _remove_member
        from treesight.security.orgs import OrganizationMutationUnavailableError

        req = SimpleNamespace(headers={})
        with patch(
            "treesight.security.orgs.remove_member",
            side_effect=OrganizationMutationUnavailableError("CAS retries exhausted"),
        ):
            response = _remove_member(req, "org-a", "member")

        assert response.status_code == 503

    def test_role_change_conflict_returns_503(self):
        from types import SimpleNamespace

        from blueprints.org import _change_role
        from treesight.security.orgs import OrganizationMutationUnavailableError

        req = SimpleNamespace(headers={}, get_json=lambda: {"role": "member"})
        with patch(
            "treesight.security.orgs.change_member_role",
            side_effect=OrganizationMutationUnavailableError("CAS retries exhausted"),
        ):
            response = _change_role(req, "org-a", "member")

        assert response.status_code == 503


class TestGetEmailFromBearerClaims:
    """Only an explicitly verified email claim may drive identity healing."""

    def _get_email(self, claims: dict) -> str:
        from treesight.security.auth import get_email_from_bearer_claims

        return get_email_from_bearer_claims(claims)

    def test_returns_normalized_email_only_when_explicitly_verified(self):
        claims = {"email": "USER@Example.COM", "email_verified": True}
        assert self._get_email(claims) == "user@example.com"

    @pytest.mark.parametrize(
        "claims",
        [
            {"email": "user@example.com"},
            {"preferred_username": "user@example.com"},
            {"emails": ["user@example.com"]},
            {"email": "user@example.com", "email_verified": False},
            {"email": "user@example.com", "email_verified": "true"},
        ],
    )
    def test_ignores_unverified_or_ambiguous_email_claims(self, claims):
        assert self._get_email(claims) == ""

    def test_returns_empty_when_no_email(self):
        assert self._get_email({"tid": "t1", "oid": "o1"}) == ""

    def test_returns_empty_when_value_has_no_at_sign(self):
        assert self._get_email({"email": "notanemail", "email_verified": True}) == ""

    def test_requires_boolean_true_verification_signal(self):
        assert self._get_email({"email": "user@example.com", "email_verified": 1}) == ""


class TestResolveLegacyUserOrgLogging:
    """#888/#1296: _resolve_legacy_user_org must log LEGACY_COMPAT_HIT only when
    it actually resolves a real org via the bare org_id fallback field."""

    def test_logs_hit_when_org_resolved(self, caplog):
        from treesight.security.orgs import _resolve_legacy_user_org

        def read_item(container, item_id, partition_key):
            return {"user_id": item_id, "org_id": "org-legacy"}

        with (
            patch("treesight.security.orgs.get_org", return_value={"org_id": "org-legacy"}),
            caplog.at_level("WARNING"),
        ):
            result = _resolve_legacy_user_org("user-1", "", read_item)

        assert result == {"org_id": "org-legacy"}
        assert any("LEGACY_COMPAT_HIT legacy_user_org_resolved" in r.message for r in caplog.records)

    def test_no_hit_when_user_has_no_legacy_org_id(self, caplog):
        from treesight.security.orgs import _resolve_legacy_user_org

        def read_item(container, item_id, partition_key):
            return {"user_id": item_id}

        with caplog.at_level("WARNING"):
            result = _resolve_legacy_user_org("user-1", "", read_item)

        assert result is None
        assert not any("LEGACY_COMPAT_HIT" in r.message for r in caplog.records)

    def test_no_hit_when_requested_org_id_mismatches(self, caplog):
        from treesight.security.orgs import _resolve_legacy_user_org

        def read_item(container, item_id, partition_key):
            return {"user_id": item_id, "org_id": "org-legacy"}

        with caplog.at_level("WARNING"):
            result = _resolve_legacy_user_org("user-1", "org-other", read_item)

        assert result is None
        assert not any("LEGACY_COMPAT_HIT" in r.message for r in caplog.records)

    def test_no_hit_when_get_org_returns_none(self, caplog):
        """org_id field present but the org itself no longer exists."""
        from treesight.security.orgs import _resolve_legacy_user_org

        def read_item(container, item_id, partition_key):
            return {"user_id": item_id, "org_id": "org-deleted"}

        with (
            patch("treesight.security.orgs.get_org", return_value=None),
            caplog.at_level("WARNING"),
        ):
            result = _resolve_legacy_user_org("user-1", "", read_item)

        assert result is None
        assert not any("LEGACY_COMPAT_HIT" in r.message for r in caplog.records)
