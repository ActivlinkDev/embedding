from fastapi import APIRouter, HTTPException, Depends, Query
from pydantic import BaseModel, Field
from pymongo.errors import DuplicateKeyError
import os, hashlib, hmac, secrets, datetime
from utils.api_docs import error, json_response, secured
from utils.dependencies import verify_token
from utils.mongo import get_client
from utils.scopes import PORTAL_PERMISSION_REQUIRES, PORTAL_PERMISSIONS, unknown_portal_permissions

router = APIRouter(prefix="/portal", tags=["Portal"])

_client = get_client()
_db = _client["Activlink"] if _client is not None else None
_users = _db["PortalUser"] if _db is not None else None
_keys = _db["ClientKey"] if _db is not None else None

# The index is created before the first write rather than at import: the shared client is
# lazy, and a create_index here would open a connection (and resolve SRV) just to import.
_index_ready = False


def _ensure_index() -> None:
    global _index_ready
    if _index_ready:
        return
    if _users is None:
        return
    try:
        _users.create_index("username", unique=True)
        _index_ready = True
    except Exception as e:
        raise HTTPException(
            status_code=503,
            detail=f"Database index unavailable, cannot accept writes safely: {e}",
        )


def _hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 260_000)
    return f"{salt}${h.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        salt, expected = stored.split("$", 1)
    except ValueError:
        return False
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 260_000)
    return hmac.compare_digest(h.hex(), expected)


def _get_collections():
    if _users is None or _keys is None:
        raise HTTPException(status_code=503, detail="Database not configured")
    return _users, _keys


_ALL_PERMISSIONS = list(PORTAL_PERMISSIONS)
_USERS_PERMISSION = "users"

_PERMISSIONS_DESCRIPTION = (
    "What the user may do in the portal: "
    + ", ".join(f"`{name}` — {text}" for name, text in PORTAL_PERMISSIONS.items())
    + " The frontend enforces these; this API only stores and reports them."
)


def _permissions_of(user: dict) -> list[str]:
    """A user stored before permissions existed could do everything, so still can."""
    stored = user.get("permissions")
    if not isinstance(stored, list):
        return list(_ALL_PERMISSIONS)
    return [p for p in _ALL_PERMISSIONS if p in stored]


def _clean_permissions(requested: list[str]) -> list[str]:
    unknown = unknown_portal_permissions(requested)
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown permission(s): {', '.join(unknown)}")
    missing = [f"'{p}' requires '{needs}'" for p, needs in PORTAL_PERMISSION_REQUIRES.items()
               if p in requested and needs not in requested]
    if missing:
        raise HTTPException(status_code=422, detail="; ".join(missing))
    return [p for p in _ALL_PERMISSIONS if p in requested]


def _user_admin_query(client_id: str, exclude_username: str | None = None) -> dict:
    """Users of a client who can manage users — including legacy users with no permissions field."""
    query: dict = {
        "client_id": client_id,
        # None matches a missing field and an explicit null alike, both of which mean "legacy".
        "$or": [{"permissions": _USERS_PERMISSION}, {"permissions": None}],
    }
    if exclude_username is not None:
        query["username"] = {"$ne": exclude_username}
    return query


_CHANGED_MEANWHILE = "This user was changed by someone else at the same time. Reload and try again."


def _unchanged_since(doc: dict) -> dict:
    """Match `doc` only if its permissions are still what was read, so a decision made on that
    read cannot land on a user someone else has changed since. None matches a missing field."""
    stored = doc.get("permissions")
    return {"_id": doc["_id"], "permissions": stored if isinstance(stored, list) else None}


_LAST_USER_ADMIN = (
    "Refusing to remove the last user who can manage users for this client. "
    "Give another user the 'users' permission first."
)


def _get_client_keys(keys_col, client_id: str) -> list:
    """Return all clientkeys for the given client_id as [{clientKey, source}]."""
    docs = list(keys_col.find({"Client_ID": client_id}, {"ClientKey": 1, "Source": 1, "_id": 0}))
    return [{"clientKey": d["ClientKey"], "source": d.get("Source", "")} for d in docs]


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    """Credentials of a portal (human) user. Both fields are mandatory."""

    username: str = Field(..., description="**Mandatory.** The portal user's username.", examples=["jane.okafor"])
    password: str = Field(
        ...,
        description="**Mandatory.** Plain-text password, checked against a stored PBKDF2 hash.",
        examples=["<your-portal-password>"],
    )

    model_config = {
        "json_schema_extra": {
            "example": {"username": "jane.okafor", "password": "<your-portal-password>"}
        }
    }


class ClientKeyEntry(BaseModel):
    """One ClientKey the logged-in user may operate under."""

    clientKey: str = Field(..., description="The key to send as `clientkey` on other endpoints.", examples=["acme_uk_live"])
    source: str = Field(..., description="The channel this key represents, e.g. `web`, `pos`.", examples=["web"])


class LoginResponse(BaseModel):
    username: str = Field(..., description="The authenticated user.", examples=["jane.okafor"])
    clientId: str = Field(..., description="The client this user is scoped to.", examples=["ACME-UK"])
    clientKeys: list[ClientKeyEntry] = Field(
        ..., description="Every ClientKey belonging to that client. Never empty — login fails with `404` if there are none."
    )
    permissions: list[str] = Field(..., description=_PERMISSIONS_DESCRIPTION, examples=[["sku", "sku:delete", "users", "styles"]])


class CreateUserRequest(BaseModel):
    """A new portal user, scoped to a client rather than to one specific ClientKey."""

    username: str = Field(
        ...,
        description="**Mandatory.** Must be unique across the whole portal; a clash returns `409`.",
        examples=["sam.reeves"],
    )
    password: str = Field(
        ...,
        description="**Mandatory.** Stored only as a PBKDF2-SHA256 hash with a per-user salt.",
        examples=["<your-portal-password>"],
    )
    clientId: str = Field(
        ...,
        description=(
            "**Mandatory.** The client the user belongs to. Must already have at least one "
            "ClientKey, otherwise `404`."
        ),
        examples=["ACME-UK"],
    )
    permissions: list[str] | None = Field(
        None,
        description=(
            "Optional. " + _PERMISSIONS_DESCRIPTION + " Omitted means every permission, which is "
            "what users created before permissions existed hold. Unknown names return `422`."
        ),
        examples=[["sku"]],
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "username": "sam.reeves",
                "password": "<your-portal-password>",
                "clientId": "ACME-UK",
                "permissions": ["sku"],
            }
        }
    }


class CreateUserResponse(BaseModel):
    username: str = Field(..., description="The created user's username.", examples=["sam.reeves"])
    clientId: str = Field(..., description="The client they belong to.", examples=["ACME-UK"])
    role: str = Field(..., description="Always `user` — the API creates no other role.", examples=["user"])
    permissions: list[str] = Field(..., description=_PERMISSIONS_DESCRIPTION, examples=[["sku"]])
    created_at: str = Field(..., description="UTC ISO-8601 timestamp.", examples=["2026-08-06T10:14:52.113000Z"])


class PortalUserEntry(BaseModel):
    username: str = Field(..., description="The user's username, unique portal-wide.", examples=["sam.reeves"])
    clientId: str = Field(..., description="The client they belong to.", examples=["ACME-UK"])
    role: str = Field(..., description="Always `user` for API-created accounts.", examples=["user"])
    permissions: list[str] = Field(..., description=_PERMISSIONS_DESCRIPTION, examples=[["sku"]])
    created_at: str | None = Field(None, description="Null for users created before this was recorded.", examples=["2026-08-06T10:14:52.113000Z"])


class UpdatePermissionsRequest(BaseModel):
    permissions: list[str] = Field(
        ...,
        description="**Mandatory.** The complete new list — it replaces, not merges. " + _PERMISSIONS_DESCRIPTION,
        examples=[["sku", "sku:delete"]],
    )


class ListUsersResponse(BaseModel):
    users: list[PortalUserEntry] = Field(..., description="Users for the requested client, sorted by username.")


class UpdateStylesRequest(BaseModel):
    """Branding overrides stored against one ClientKey."""

    clientKey: str = Field(
        ...,
        description="**Mandatory.** The ClientKey whose styling is being replaced.",
        examples=["acme_uk_live"],
    )
    styles: dict = Field(
        ...,
        description=(
            "**Mandatory.** Free-form styling object. It **replaces** the stored `Styles` "
            "wholesale rather than merging, so send the complete set every time."
        ),
        examples=[{"primaryColour": "#0B5FFF", "fontFamily": "Inter, sans-serif", "logoUrl": "https://cdn.example.com/acme.svg"}],
    )

    model_config = {
        "json_schema_extra": {
            "example": {
                "clientKey": "acme_uk_live",
                "styles": {
                    "primaryColour": "#0B5FFF",
                    "fontFamily": "Inter, sans-serif",
                    "logoUrl": "https://cdn.example.com/acme.svg",
                },
            }
        }
    }


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.post(
    "/login",
    response_model=LoginResponse,
    summary="Authenticate a portal user",
    response_description="The user, the client they belong to, and every ClientKey they may use.",
    responses=secured({
        200: json_response(
            "Credentials accepted.",
            {
                "username": "jane.okafor",
                "clientId": "ACME-UK",
                "clientKeys": [
                    {"clientKey": "acme_uk_live", "source": "web"},
                    {"clientKey": "acme_uk_pos", "source": "pos"},
                ],
                "permissions": ["sku", "sku:delete", "users", "styles"],
            },
        ),
        401: error("Unknown username or wrong password.", "Invalid credentials"),
        404: error(
            "The credentials are valid but the client has no ClientKey, so there is nothing "
            "the user could operate on.",
            "No client keys found for client 'ACME-UK'",
        ),
        503: error("`MONGO_URI` is not configured on this deployment.", "Database not configured"),
    }),
)
def portal_login(body: LoginRequest, _: None = Depends(verify_token)):
    """
    Authenticate a **portal user** (a human logging into the admin portal) and return the
    ClientKeys they are entitled to use.

    This is a second, separate identity layer: the request itself still needs a valid
    service bearer token, and this endpoint then verifies the end user's username and password
    on top of it. It issues **no token of its own** — the returned `clientKeys` are what the
    portal passes as `clientkey` on subsequent calls.

    Passwords are verified against a PBKDF2-SHA256 hash with a constant-time comparison. A wrong
    username and a wrong password are indistinguishable in the response, by design.
    """
    users_col, keys_col = _get_collections()
    user = users_col.find_one({"username": body.username})
    if not user or not _verify_password(body.password, user.get("password_hash", "")):
        raise HTTPException(status_code=401, detail="Invalid credentials")

    client_id = user.get("client_id", "")
    client_keys = _get_client_keys(keys_col, client_id)
    if not client_keys:
        raise HTTPException(status_code=404, detail=f"No client keys found for client '{client_id}'")

    return LoginResponse(
        username=user["username"],
        clientId=client_id,
        clientKeys=client_keys,
        permissions=_permissions_of(user),
    )


@router.put(
    "/styles",
    summary="Replace the branding styles for a ClientKey",
    response_description="Confirmation that the styles were written.",
    responses=secured({
        200: json_response("The styles were replaced.", {"ok": True, "message": "Styles updated successfully"}),
        404: error("No ClientKey matches `clientKey`.", "Client not found"),
        503: error("`MONGO_URI` is not configured on this deployment.", "Database not configured"),
    }),
)
def update_client_styles(body: UpdateStylesRequest, _: None = Depends(verify_token)):
    """
    Store the branding used by the embedded widget and customer-facing pages for one ClientKey.

    The `styles` object **overwrites** whatever is stored — it is a `$set` of the whole field,
    not a merge — so always send the complete style set, not just the keys you are changing.

    Both `clientKey` and `styles` are mandatory. `styles` is deliberately free-form: no key
    names are validated here, so a typo will be stored happily and simply not take effect.
    """
    _, keys_col = _get_collections()
    result = keys_col.update_one(
        {"ClientKey": body.clientKey},
        {"$set": {"Styles": body.styles}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Client not found")
    return {"ok": True, "message": "Styles updated successfully"}


@router.post(
    "/users",
    response_model=CreateUserResponse,
    summary="Create a portal user for a client",
    response_description="The created user. Passwords are never echoed back.",
    responses=secured({
        200: json_response(
            "The user was created.",
            {
                "username": "sam.reeves",
                "clientId": "ACME-UK",
                "role": "user",
                "permissions": ["sku"],
                "created_at": "2026-08-06T10:14:52.113000Z",
            },
        ),
        404: error("No ClientKey exists for this `clientId`, so the user would have nothing to use.", "Client ID 'ACME-UK' not found"),
        409: error("That username is already taken (usernames are unique portal-wide).", "Username already exists"),
        500: error("The user could not be written.", "Failed to create user: ..."),
        503: error("The unique-username index is unavailable, so writes are refused rather than risking duplicates.", "Database index unavailable, cannot accept writes safely: ..."),
    }),
)
def create_portal_user(body: CreateUserRequest, _: None = Depends(verify_token)):
    """
    Create a portal user scoped to a client.

    The user is bound to a `clientId`, **not** to a single ClientKey — at login they receive
    every ClientKey belonging to that client. The client must already have at least one
    ClientKey, otherwise the request is rejected with `404`.

    The password is hashed with PBKDF2-SHA256 (260,000 iterations, per-user salt) before
    storage; the plain value is never persisted or returned. Every user is created with
    `role: "user"`; what they may do is set by `permissions`.

    Usernames are unique across the entire portal, enforced by a unique index. If that index
    cannot be created the request fails with `503` rather than risk duplicate usernames.
    """
    permissions = _ALL_PERMISSIONS if body.permissions is None else _clean_permissions(body.permissions)
    _ensure_index()
    users_col, keys_col = _get_collections()

    # Validate that at least one clientkey exists for this client_id
    if not keys_col.find_one({"Client_ID": body.clientId}, {"_id": 1}):
        raise HTTPException(status_code=404, detail=f"Client ID '{body.clientId}' not found")

    now = datetime.datetime.utcnow()
    doc = {
        "username": body.username,
        "password_hash": _hash_password(body.password),
        "client_id": body.clientId,
        "role": "user",
        "permissions": list(permissions),
        "created_at": now,
    }
    try:
        users_col.insert_one(doc)
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="Username already exists")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create user: {e}")

    return CreateUserResponse(
        username=body.username,
        clientId=body.clientId,
        role="user",
        permissions=list(permissions),
        created_at=now.isoformat() + "Z",
    )


def _serialize_created_at(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime.datetime):
        return value.isoformat() + "Z"
    return str(value)


_USER_PROJECTION = {"username": 1, "client_id": 1, "role": 1, "permissions": 1, "created_at": 1, "_id": 0}


def _entry(doc: dict) -> PortalUserEntry:
    return PortalUserEntry(
        username=doc.get("username", ""),
        clientId=doc.get("client_id", ""),
        role=doc.get("role", "user"),
        permissions=_permissions_of(doc),
        created_at=_serialize_created_at(doc.get("created_at")),
    )


@router.get(
    "/users",
    response_model=ListUsersResponse,
    summary="List the portal users of a client",
    response_description="Portal users for the requested client, sorted by username.",
    responses=secured({
        200: json_response(
            "The client's users. An unknown `clientId` is not an error — it simply returns an "
            "empty list.",
            {
                "users": [
                    {
                        "username": "jane.okafor",
                        "clientId": "ACME-UK",
                        "role": "user",
                        "permissions": ["sku", "sku:delete", "users", "styles"],
                        "created_at": "2026-01-14T09:32:11Z",
                    },
                    {
                        "username": "sam.reeves",
                        "clientId": "ACME-UK",
                        "role": "user",
                        "permissions": ["sku"],
                        "created_at": "2026-08-06T10:14:52.113000Z",
                    },
                ]
            },
        ),
        503: error("`MONGO_URI` is not configured on this deployment.", "Database not configured"),
    }),
)
def list_portal_users(
    clientId: str = Query(
        ...,
        description="**Mandatory.** Only users belonging to this client are returned.",
        examples=["ACME-UK"],
    ),
    _: None = Depends(verify_token),
):
    """
    List every portal user belonging to one client, sorted by username.

    `clientId` is mandatory and selects which client's users are returned — one call cannot span
    clients. It is **not** an authorization check: the API does not verify that the caller is
    entitled to that client, so any valid token can list any client's users by supplying their
    `clientId`. Access to this endpoint is the control, not the parameter.

    Password hashes are never included. A client with no users, or an id that does not exist,
    both return `{"users": []}`.
    """
    users_col, _ = _get_collections()
    docs = users_col.find({"client_id": clientId}, _USER_PROJECTION).sort("username", 1)
    return ListUsersResponse(users=[_entry(d) for d in docs])


_CLIENT_ID_QUERY = Query(
    ...,
    description=(
        "**Mandatory.** The user must belong to this client, so a username alone will not match. "
        "Not checked against the caller's own tenant — see `DELETE /portal/users/{username}`."
    ),
    examples=["ACME-UK"],
)


@router.get(
    "/users/{username}",
    response_model=PortalUserEntry,
    summary="Fetch one portal user",
    response_description="The user's current client and permissions.",
    responses=secured({
        200: json_response(
            "The user exists under that client.",
            {
                "username": "sam.reeves",
                "clientId": "ACME-UK",
                "role": "user",
                "permissions": ["sku"],
                "created_at": "2026-08-06T10:14:52.113000Z",
            },
        ),
        404: error("No user matches that username for that client.", "User not found"),
        503: error("`MONGO_URI` is not configured on this deployment.", "Database not configured"),
    }),
)
def get_portal_user(username: str, clientId: str = _CLIENT_ID_QUERY, _: None = Depends(verify_token)):
    """
    Read one portal user's current permissions.

    The frontend calls this on every portal request so that deleting a user, or narrowing their
    permissions, takes effect immediately rather than when their session cookie expires.
    """
    users_col, _ = _get_collections()
    doc = users_col.find_one({"username": username, "client_id": clientId}, _USER_PROJECTION)
    if not doc:
        raise HTTPException(status_code=404, detail="User not found")
    return _entry(doc)


@router.patch(
    "/users/{username}",
    response_model=PortalUserEntry,
    summary="Replace a portal user's permissions",
    response_description="The user after the change.",
    responses=secured({
        200: json_response(
            "The permissions were replaced.",
            {
                "username": "sam.reeves",
                "clientId": "ACME-UK",
                "role": "user",
                "permissions": ["sku", "sku:delete"],
                "created_at": "2026-08-06T10:14:52.113000Z",
            },
        ),
        404: error("No user matches that username for that client.", "User not found"),
        409: error(
            "This would leave the client with nobody able to manage users, or the user was "
            "changed by another request at the same time.",
            _LAST_USER_ADMIN,
        ),
        503: error("`MONGO_URI` is not configured on this deployment.", "Database not configured"),
    }),
)
def update_portal_user_permissions(
    username: str,
    body: UpdatePermissionsRequest,
    clientId: str = _CLIENT_ID_QUERY,
    _: None = Depends(verify_token),
):
    """
    Replace a portal user's permissions with the given list.

    Taking `users` away from the client's last holder of it is refused with `409`, so a client
    can never lock itself out of user management. Unknown permission names return `422`.

    This API does not know which portal user is asking: the frontend checks that the caller holds
    `users` and grants nothing it does not hold itself.
    """
    permissions = _clean_permissions(body.permissions)
    users_col, _ = _get_collections()
    doc = users_col.find_one({"username": username, "client_id": clientId})
    if not doc:
        raise HTTPException(status_code=404, detail="User not found")

    previous = doc.get("permissions")
    losing_admin = _USERS_PERMISSION in _permissions_of(doc) and _USERS_PERMISSION not in permissions
    if losing_admin and users_col.count_documents(_user_admin_query(clientId, exclude_username=username)) == 0:
        raise HTTPException(status_code=409, detail=_LAST_USER_ADMIN)

    written = users_col.update_one(_unchanged_since(doc), {"$set": {"permissions": permissions}})
    if written.matched_count == 0:
        raise HTTPException(status_code=409, detail=_CHANGED_MEANWHILE)

    # Two admins demoting each other at once can each see the other as the survivor. Whichever
    # write lands second finds nobody left and puts its user back.
    if losing_admin and users_col.count_documents(_user_admin_query(clientId)) == 0:
        restore = {"$set": {"permissions": previous}} if isinstance(previous, list) else {"$unset": {"permissions": ""}}
        users_col.update_one({"_id": doc["_id"], "permissions": permissions}, restore)
        raise HTTPException(status_code=409, detail=_LAST_USER_ADMIN)

    return _entry(users_col.find_one({"_id": doc["_id"]}, _USER_PROJECTION))


@router.delete(
    "/users/{username}",
    summary="Delete a portal user",
    response_description="Confirmation that the user was removed.",
    responses=secured({
        200: json_response("The user was deleted.", {"ok": True, "message": "User deleted successfully"}),
        404: error(
            "No user matches that username **for that client** — the same response as a user "
            "that exists under a different client.",
            "User not found",
        ),
        409: error(
            "This is the client's last user who can manage users, or the user was changed by "
            "another request at the same time.",
            _LAST_USER_ADMIN,
        ),
        503: error("`MONGO_URI` is not configured on this deployment.", "Database not configured"),
    }),
)
def delete_portal_user(
    username: str,
    clientId: str = Query(
        ...,
        description=(
            "**Mandatory.** The user must belong to this client, so a username alone will not "
            "match. Note this is **not** checked against the caller's own tenant — see the "
            "endpoint description."
        ),
        examples=["ACME-UK"],
    ),
    _: None = Depends(verify_token),
):
    """
    Delete a portal user.

    Both the path parameter `username` and the query parameter `clientId` are mandatory, and the
    delete only matches when **both** agree, so a username alone is not enough to remove someone.
    A username that exists under a different client returns `404`.

    **This is not a tenant authorization boundary.** The API does not check that the caller is
    entitled to the `clientId` it was given: `verify_token` scopes fields spelled `clientkey`,
    and this is a `Client_ID`. Any caller holding a valid token can therefore delete a portal
    user of any client whose `clientId` and username they know. Treat access to this endpoint,
    not the `clientId` parameter, as the control.

    The operation is idempotent in effect — deleting an already-deleted user returns `404`.

    Deleting the client's last user who holds `users` is refused with `409`, so a client can
    never lock itself out of user management.
    """
    users_col, _ = _get_collections()
    doc = users_col.find_one({"username": username, "client_id": clientId})
    if not doc:
        raise HTTPException(status_code=404, detail="User not found")

    was_admin = _USERS_PERMISSION in _permissions_of(doc)
    if was_admin and users_col.count_documents(_user_admin_query(clientId, exclude_username=username)) == 0:
        raise HTTPException(status_code=409, detail=_LAST_USER_ADMIN)

    result = users_col.delete_one(_unchanged_since(doc))
    if result.deleted_count == 0:
        if users_col.find_one({"_id": doc["_id"]}, {"_id": 1}) is None:
            raise HTTPException(status_code=404, detail="User not found")
        raise HTTPException(status_code=409, detail=_CHANGED_MEANWHILE)

    # Same race as the permissions update: if a concurrent change left nobody, undo this delete.
    if was_admin and users_col.count_documents(_user_admin_query(clientId)) == 0:
        users_col.insert_one(doc)
        raise HTTPException(status_code=409, detail=_LAST_USER_ADMIN)
    return {"ok": True, "message": "User deleted successfully"}
