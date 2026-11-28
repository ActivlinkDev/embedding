"""Portal user permissions: what each human user may do in the admin portal.

The backend stores and reports permissions; the frontend enforces them. What must hold here:
users stored before permissions existed keep full access, unknown names are refused, and a
client can never be left with nobody able to manage users.
"""
import copy

import pytest
from bson import ObjectId
from fastapi import HTTPException

from routers import portal as pt

CLIENT = "ACME"
ALL = ["sku", "sku:delete", "users", "styles"]


def _match(doc: dict, query: dict) -> bool:
    for key, want in query.items():
        if key == "$or":
            if not any(_match(doc, sub) for sub in want):
                return False
            continue
        if isinstance(want, dict):
            for op, arg in want.items():
                if op == "$exists" and (key in doc) != arg:
                    return False
                if op == "$ne" and doc.get(key) == arg:
                    return False
            continue
        have = doc.get(key)
        if isinstance(have, list) and not isinstance(want, list):
            if want not in have:
                return False
        elif have != want:
            return False
    return True


class _Cursor(list):
    def sort(self, key, direction):
        return _Cursor(sorted(self, key=lambda d: d.get(key), reverse=direction < 0))


class FakeCollection:
    """Just enough of a pymongo collection for routers/portal.py's queries."""

    def __init__(self, docs=()):
        self.docs = [copy.deepcopy(d) for d in docs]
        for d in self.docs:
            d.setdefault("_id", ObjectId())

    @staticmethod
    def _project(doc, projection):
        if not projection:
            return copy.deepcopy(doc)
        return {k: copy.deepcopy(v) for k, v in doc.items() if projection.get(k)}

    def create_index(self, *args, **kwargs):
        return "ok"

    def find_one(self, query, projection=None):
        found = next((d for d in self.docs if _match(d, query)), None)
        return None if found is None else self._project(found, projection)

    def find(self, query, projection=None):
        return _Cursor(self._project(d, projection) for d in self.docs if _match(d, query))

    def count_documents(self, query):
        return sum(1 for d in self.docs if _match(d, query))

    def insert_one(self, doc):
        doc = copy.deepcopy(doc)
        doc.setdefault("_id", ObjectId())
        if any(d["username"] == doc["username"] for d in self.docs):
            from pymongo.errors import DuplicateKeyError
            raise DuplicateKeyError("username")
        self.docs.append(doc)

    def update_one(self, query, update):
        class Result:
            matched_count = 0

        for d in self.docs:
            if _match(d, query):
                d.update(copy.deepcopy(update.get("$set", {})))
                for key in update.get("$unset", {}):
                    d.pop(key, None)
                Result.matched_count = 1
                break
        return Result()

    def delete_one(self, query):
        before = len(self.docs)
        self.docs = [d for d in self.docs if not _match(d, query)]

        class Result:
            deleted_count = before - len(self.docs)

        return Result()


def _user(username, permissions="legacy", client=CLIENT, password="pw"):
    doc = {"username": username, "client_id": client, "role": "user",
           "password_hash": pt._hash_password(password)}
    if permissions != "legacy":
        doc["permissions"] = permissions
    return doc


@pytest.fixture
def db(monkeypatch):
    def install(*users):
        users_col = FakeCollection(users)
        keys_col = FakeCollection([{"ClientKey": "acme_live", "Client_ID": CLIENT, "Source": "web"}])
        monkeypatch.setattr(pt, "_users", users_col)
        monkeypatch.setattr(pt, "_keys", keys_col)
        monkeypatch.setattr(pt, "_index_ready", True)
        return users_col
    return install


def _perms_of(users_col, username):
    return next(d for d in users_col.docs if d["username"] == username).get("permissions", "legacy")


# --- login / read -------------------------------------------------------------------

def test_legacy_user_without_permissions_field_keeps_full_access(db):
    db(_user("old"))
    result = pt.portal_login(pt.LoginRequest(username="old", password="pw"))
    assert result.permissions == ALL


def test_login_reports_stored_permissions_in_canonical_order(db):
    db(_user("editor", ["sku:delete", "sku"]))
    result = pt.portal_login(pt.LoginRequest(username="editor", password="pw"))
    assert result.permissions == ["sku", "sku:delete"]


def test_stored_permission_no_longer_in_vocabulary_is_dropped(db):
    db(_user("editor", ["sku", "retired-permission"]))
    assert pt.get_portal_user("editor", clientId=CLIENT).permissions == ["sku"]


def test_get_user_is_scoped_to_client(db):
    db(_user("sam", ["sku"]))
    assert pt.get_portal_user("sam", clientId=CLIENT).permissions == ["sku"]
    with pytest.raises(HTTPException) as exc:
        pt.get_portal_user("sam", clientId="OTHER")
    assert exc.value.status_code == 404


def test_list_users_includes_permissions(db):
    db(_user("a", ["sku"]), _user("b"), _user("c", ["sku"], client="OTHER"))
    users = pt.list_portal_users(clientId=CLIENT).users
    assert [(u.username, u.permissions) for u in users] == [("a", ["sku"]), ("b", ALL)]


# --- create --------------------------------------------------------------------------

def test_create_stores_requested_permissions(db):
    users = db()
    body = pt.CreateUserRequest(username="sam", password="pw", clientId=CLIENT, permissions=["sku"])
    assert pt.create_portal_user(body).permissions == ["sku"]
    assert _perms_of(users, "sam") == ["sku"]


def test_create_without_permissions_grants_all(db):
    users = db()
    pt.create_portal_user(pt.CreateUserRequest(username="sam", password="pw", clientId=CLIENT))
    assert _perms_of(users, "sam") == ALL


def test_create_rejects_unknown_permission_before_writing(db):
    users = db()
    body = pt.CreateUserRequest(username="sam", password="pw", clientId=CLIENT, permissions=["sku", "root"])
    with pytest.raises(HTTPException) as exc:
        pt.create_portal_user(body)
    assert exc.value.status_code == 422 and "root" in exc.value.detail
    assert users.docs == []


def test_sku_delete_without_sku_is_refused_on_create(db):
    users = db()
    body = pt.CreateUserRequest(username="sam", password="pw", clientId=CLIENT, permissions=["sku:delete"])
    with pytest.raises(HTTPException) as exc:
        pt.create_portal_user(body)
    assert exc.value.status_code == 422 and "requires 'sku'" in exc.value.detail
    assert users.docs == []


# --- update permissions ----------------------------------------------------------------

def test_patch_cannot_leave_sku_delete_without_sku(db):
    users = db(_user("admin", ALL), _user("sam", ["sku", "sku:delete"]))
    with pytest.raises(HTTPException) as exc:
        pt.update_portal_user_permissions("sam", pt.UpdatePermissionsRequest(permissions=["sku:delete"]), clientId=CLIENT)
    assert exc.value.status_code == 422
    assert _perms_of(users, "sam") == ["sku", "sku:delete"]


def test_patch_replaces_permissions(db):
    users = db(_user("admin", ALL), _user("sam", ["sku"]))
    result = pt.update_portal_user_permissions("sam", pt.UpdatePermissionsRequest(permissions=["sku", "styles"]), clientId=CLIENT)
    assert result.permissions == ["sku", "styles"]
    assert _perms_of(users, "sam") == ["sku", "styles"]


def test_patch_unknown_user_or_other_client_is_404(db):
    db(_user("sam", ["sku"], client="OTHER"))
    with pytest.raises(HTTPException) as exc:
        pt.update_portal_user_permissions("sam", pt.UpdatePermissionsRequest(permissions=[]), clientId=CLIENT)
    assert exc.value.status_code == 404


def test_patch_rejects_unknown_permission(db):
    db(_user("admin", ALL), _user("sam", ["sku"]))
    with pytest.raises(HTTPException) as exc:
        pt.update_portal_user_permissions("sam", pt.UpdatePermissionsRequest(permissions=["admin"]), clientId=CLIENT)
    assert exc.value.status_code == 422


def test_cannot_remove_users_from_last_holder(db):
    users = db(_user("admin", ALL), _user("sam", ["sku"]))
    with pytest.raises(HTTPException) as exc:
        pt.update_portal_user_permissions("admin", pt.UpdatePermissionsRequest(permissions=["sku"]), clientId=CLIENT)
    assert exc.value.status_code == 409
    assert _perms_of(users, "admin") == ALL


def test_last_holder_check_ignores_other_clients(db):
    db(_user("admin", ALL), _user("elsewhere", ALL, client="OTHER"))
    with pytest.raises(HTTPException) as exc:
        pt.update_portal_user_permissions("admin", pt.UpdatePermissionsRequest(permissions=["sku"]), clientId=CLIENT)
    assert exc.value.status_code == 409


def test_legacy_user_counts_as_a_users_holder(db):
    users = db(_user("admin", ALL), _user("old"))
    pt.update_portal_user_permissions("admin", pt.UpdatePermissionsRequest(permissions=["sku"]), clientId=CLIENT)
    assert _perms_of(users, "admin") == ["sku"]


def test_concurrent_demotion_is_undone_when_it_leaves_nobody(db):
    users = db(_user("a", ALL), _user("b", ALL))
    real_update = users.update_one

    def update_and_lose_b(query, update):
        result = real_update(query, update)
        if "$set" in update and update["$set"].get("permissions") == ["sku"]:
            # b was demoted by another request between our check and our write.
            for d in users.docs:
                if d["username"] == "b":
                    d["permissions"] = ["sku"]
        return result

    users.update_one = update_and_lose_b
    with pytest.raises(HTTPException) as exc:
        pt.update_portal_user_permissions("a", pt.UpdatePermissionsRequest(permissions=["sku"]), clientId=CLIENT)
    assert exc.value.status_code == 409
    assert _perms_of(users, "a") == ALL


def test_concurrent_demotion_of_legacy_user_restores_missing_field(db):
    users = db(_user("a"), _user("b", ALL))
    real_update = users.update_one

    def update_and_lose_b(query, update):
        result = real_update(query, update)
        if "$set" in update and update["$set"].get("permissions") == ["sku"]:
            for d in users.docs:
                if d["username"] == "b":
                    d["permissions"] = ["sku"]
        return result

    users.update_one = update_and_lose_b
    with pytest.raises(HTTPException):
        pt.update_portal_user_permissions("a", pt.UpdatePermissionsRequest(permissions=["sku"]), clientId=CLIENT)
    assert _perms_of(users, "a") == "legacy"


def _promote_a_and_demote_b(users):
    """Another request grants A `users`, then a third demotes B because A now qualifies."""
    for d in users.docs:
        if d["username"] == "a":
            d["permissions"] = ["sku", "users"]
        if d["username"] == "b":
            d["permissions"] = ["sku"]


def test_stale_read_cannot_overwrite_a_concurrent_promotion(db):
    users = db(_user("a", ["sku"]), _user("b", ALL))
    real_update = users.update_one
    raced = []

    def race_then_update(query, update):
        if not raced:
            raced.append(True)
            _promote_a_and_demote_b(users)
        return real_update(query, update)

    users.update_one = race_then_update
    with pytest.raises(HTTPException) as exc:
        pt.update_portal_user_permissions("a", pt.UpdatePermissionsRequest(permissions=[]), clientId=CLIENT)
    assert exc.value.status_code == 409
    assert _perms_of(users, "a") == ["sku", "users"]


# --- delete --------------------------------------------------------------------------

def test_stale_read_cannot_delete_a_concurrently_promoted_user(db):
    users = db(_user("a", ["sku"]), _user("b", ALL))
    real_delete = users.delete_one

    def race_then_delete(query):
        _promote_a_and_demote_b(users)
        return real_delete(query)

    users.delete_one = race_then_delete
    with pytest.raises(HTTPException) as exc:
        pt.delete_portal_user("a", clientId=CLIENT)
    assert exc.value.status_code == 409
    assert _perms_of(users, "a") == ["sku", "users"]


def test_delete_last_users_holder_is_refused(db):
    users = db(_user("admin", ALL), _user("sam", ["sku"]))
    with pytest.raises(HTTPException) as exc:
        pt.delete_portal_user("admin", clientId=CLIENT)
    assert exc.value.status_code == 409
    assert len(users.docs) == 2


def test_delete_non_admin_and_admin_with_a_survivor(db):
    users = db(_user("a", ALL), _user("b", ALL), _user("sam", ["sku"]))
    pt.delete_portal_user("sam", clientId=CLIENT)
    pt.delete_portal_user("a", clientId=CLIENT)
    assert [d["username"] for d in users.docs] == ["b"]


def test_delete_is_scoped_to_client(db):
    users = db(_user("sam", ["sku"], client="OTHER"))
    with pytest.raises(HTTPException) as exc:
        pt.delete_portal_user("sam", clientId=CLIENT)
    assert exc.value.status_code == 404
    assert len(users.docs) == 1


def test_concurrent_delete_is_undone_when_it_leaves_nobody(db):
    users = db(_user("a", ALL), _user("b", ALL))
    real_delete = users.delete_one

    def delete_and_lose_b(query):
        result = real_delete(query)
        for d in users.docs:
            if d["username"] == "b":
                d["permissions"] = ["sku"]
        return result

    users.delete_one = delete_and_lose_b
    with pytest.raises(HTTPException) as exc:
        pt.delete_portal_user("a", clientId=CLIENT)
    assert exc.value.status_code == 409
    assert "a" in [d["username"] for d in users.docs]
