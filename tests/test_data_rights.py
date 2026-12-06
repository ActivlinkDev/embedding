"""F13: right to erasure removes a customer's personal data, touches nobody else's, keeps
contracts, refuses while cover is live; old diagnostic logs are purged by age."""
import re
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId
from fastapi import HTTPException
from fastapi.testclient import TestClient

from routers.customer import data_rights


# --- a small in-memory Mongo, enough for the filters erasure uses -------------------------
_MISSING = object()


def _get(doc, path):
    for part in path.split("."):
        if not isinstance(doc, dict) or part not in doc:
            return _MISSING
        doc = doc[part]
    return doc


def _cond(value, cond):
    if isinstance(cond, dict) and any(k.startswith("$") for k in cond):
        for op, arg in cond.items():
            if op == "$regex":
                flags = re.I if "i" in cond.get("$options", "") else 0
                if not (isinstance(value, str) and re.search(arg, value, flags)):
                    return False
            elif op == "$options":
                continue
            elif op == "$in" and value not in arg:
                return False
            elif op == "$ne" and (None if value is _MISSING else value) == arg:
                return False
            elif op == "$lt" and not (value is not _MISSING and value < arg):
                return False
        return True
    return value == cond


def _match(doc, flt):
    for key, cond in flt.items():
        if key == "$or":
            if not any(_match(doc, c) for c in cond):
                return False
        elif not _cond(_get(doc, key), cond):
            return False
    return True


def _set(doc, path, value=_MISSING):
    *parents, last = path.split(".")
    for part in parents:
        doc = doc.setdefault(part, {})
    if value is _MISSING:
        doc.pop(last, None)
    else:
        doc[last] = value


class Coll:
    def __init__(self):
        self.docs = []

    def insert_one(self, doc):
        doc.setdefault("_id", ObjectId())
        self.docs.append(doc)

    def find(self, flt, projection=None):
        return [d for d in self.docs if _match(d, flt)]

    def find_one(self, flt):
        return next(iter(self.find(flt)), None)

    def count_documents(self, flt):
        return len(self.find(flt))

    def update_many(self, flt, update):
        hits = self.find(flt)
        for d in hits:
            for path, value in update.get("$set", {}).items():
                _set(d, path, value)
            for path in update.get("$unset", {}):
                _set(d, path)
        return type("R", (), {"modified_count": len(hits)})()

    update_one = update_many

    def delete_many(self, flt):
        hits = self.find(flt)
        self.docs = [d for d in self.docs if d not in hits]
        return type("R", (), {"deleted_count": len(hits)})()


class DB(dict):
    def __missing__(self, name):
        self[name] = Coll()
        return self[name]


# --- fixture: Jane (to erase) and Sam (must be untouched) ---------------------------------
JANE = ObjectId()
SAM = ObjectId()
JANE_DEVICE = ObjectId()


@pytest.fixture
def db():
    db = DB()
    db["Customer"].insert_one({"_id": JANE, "name": "Jane", "email": "Jane+x@example.com",
                               "telephone": "+447700900123", "address": {"line1": "1 High St"},
                               "marketingPreferences": [{"clientKey": "AO"}],
                               "transaction_log": [{"event_type": "checkout.session.completed",
                                                    "stripe_event_id": "evt_1",
                                                    "session": {"id": "cs_1", "amount_total": 999,
                                                                "customer_details": {"email": "Jane+x@example.com",
                                                                                     "name": "Jane"}},
                                                    "raw_event": {"data": {"name": "Jane"}}}]})
    db["Customer"].insert_one({"_id": SAM, "name": "Sam", "email": "sam@example.com",
                               "telephone": "", "address": {"line1": "2 Low Rd"}})
    db["Devices"].insert_one({"_id": JANE_DEVICE, "serial": "S1", "registrationPhone": "+447700900123",
                              "registrationParameters": {"customerId": str(JANE)}})
    db["Devices"].insert_one({"serial": "S2", "registrationPhone": "+447700900999",
                              "registrationParameters": {"customerId": str(SAM)}})
    db["ServiceRequests"].insert_one({"deviceId": str(JANE_DEVICE), "contact": {"name": "Jane"}})
    db["ServiceRequests"].insert_one({"deviceId": "other", "contact": {"name": "Sam"}})
    db["Registrations"].insert_one({"customer": {"email": "jane+x@EXAMPLE.com", "phone": ""}})
    db["Registrations"].insert_one({"customer": {"email": "", "phone": ""}})  # anonymous: keep
    db["Registrations_Error_Log"].insert_one({"customer": {"phone": "+447700900123"}})
    db["OtpCodes"].insert_one({"_id": "sms:+447700900123"})
    db["OtpCodes"].insert_one({"_id": "sms:+4477009001234"})  # a different number
    db["OtpSends"].insert_one({"phone": "+447700900123"})
    db["Stripe_completed"].insert_one({"session": {"amount_total": 999, "customer_details":
                                       {"email": "jane+x@example.com"}}, "raw_event": {"x": 1}})
    db["Stripe_completed"].insert_one({"session": {"customer_details": {"email": "sam@example.com"}},
                                       "raw_event": {"x": 2}})
    db["Contracts"].insert_one({"customer_id": str(JANE), "status": "EXPIRED", "price": 9.99,
                                "stripe_customer_id": "cus_jane"})
    return db


def test_dry_run_counts_and_changes_nothing(db):
    before = repr(sorted((k, repr(v.docs)) for k, v in db.items() if k != "Erasure_Log"))
    out = data_rights.erase_customer(db, str(JANE), dry_run=True, requested_by="t")
    after = repr(sorted((k, repr(v.docs)) for k, v in db.items() if k != "Erasure_Log"))
    assert before == after
    assert out["counts"] == {"Devices": 1, "ServiceRequests": 1, "Registrations": 1,
                             "Registrations_Error_Log": 1, "OtpCodes": 1, "OtpSends": 1,
                             "Stripe_completed": 1, "Customer": 1}


def test_erasure_removes_only_janes_personal_data_and_keeps_contracts(db):
    out = data_rights.erase_customer(db, str(JANE), dry_run=False, requested_by="admin-1")
    jane = db["Customer"].find_one({"_id": JANE})
    assert (jane["name"], jane["email"], jane["telephone"]) == (None, None, None)
    assert "address" not in jane and jane["marketingPreferences"] == [] and jane["erasedAt"]
    assert jane["transaction_log"] == [{"event_type": "checkout.session.completed",
                                        "stripe_event_id": "evt_1", "id": "cs_1", "amount_total": 999}]
    sam = db["Customer"].find_one({"_id": SAM})
    assert sam["name"] == "Sam" and sam["address"] == {"line1": "2 Low Rd"}

    devices = {d["serial"]: d for d in db["Devices"].docs}
    assert "registrationPhone" not in devices["S1"] and devices["S2"]["registrationPhone"]
    assert [r["contact"] for r in db["ServiceRequests"].docs] == [None, {"name": "Sam"}]
    assert [r["customer"] for r in db["Registrations"].docs] == [{}, {"email": "", "phone": ""}]
    assert db["Registrations_Error_Log"].docs[0]["customer"] == {}
    assert [c["_id"] for c in db["OtpCodes"].docs] == ["sms:+4477009001234"]
    assert db["OtpSends"].docs == []
    jane_session, sam_session = db["Stripe_completed"].docs
    assert jane_session == {"_id": jane_session["_id"], "session": {"amount_total": 999}}
    assert sam_session["raw_event"] == {"x": 2}

    assert db["Contracts"].docs[0]["price"] == 9.99
    assert out["contracts_retained"] == 1 and out["stripe_customers_to_review"] == ["cus_jane"]
    log = db["Erasure_Log"].docs[-1]
    assert log["requested_by"] == "admin-1" and "Jane" not in repr(log) and "+4477" not in repr(log)


def test_customer_without_phone_does_not_erase_others_without_one(db):
    """Sam has no phone: a blank identifier must not become a filter matching everyone."""
    out = data_rights.erase_customer(db, str(SAM), dry_run=False, requested_by="t")
    assert out["counts"]["OtpSends"] == 0 and out["counts"]["OtpCodes"] == 0
    assert db["Registrations"].docs[1]["customer"] == {"email": "", "phone": ""}
    assert db["Registrations_Error_Log"].docs[0]["customer"] == {"phone": "+447700900123"}


def test_live_cover_blocks_erasure(db):
    db["Contracts"].insert_one({"customer_id": str(JANE), "status": "ACTIVE"})
    with pytest.raises(HTTPException) as e:
        data_rights.erase_customer(db, str(JANE), dry_run=False, requested_by="t")
    assert e.value.status_code == 409
    assert db["Customer"].find_one({"_id": JANE})["name"] == "Jane"


def test_unknown_and_malformed_ids(db):
    for cid, code in ((str(ObjectId()), 404), ("not-an-id", 400)):
        with pytest.raises(HTTPException) as e:
            data_rights.erase_customer(db, cid, dry_run=True, requested_by="t")
        assert e.value.status_code == code


def test_purge_deletes_only_old_log_entries():
    db = DB()
    old = ObjectId.from_datetime(datetime.now(timezone.utc) - timedelta(days=100))
    db["Error_Log_RateRequest"].insert_one({"_id": old})
    db["Error_Log_RateRequest"].insert_one({})
    db["Customer"].insert_one({"_id": old})  # not a log: never purged
    out = data_rights.purge_logs(db, 90)
    assert out["Error_Log_RateRequest"] == 1
    assert len(db["Error_Log_RateRequest"].docs) == 1 and len(db["Customer"].docs) == 1


def test_endpoints_need_admin_and_an_unpinned_credential():
    import main
    from utils.jwt_auth import issue_jwt
    from utils.scopes import ADMIN_SCOPE, CLIENT_KEY_WILDCARD_SCOPE, ROLES

    client = TestClient(main.app)
    url = f"/customers/{JANE}/erase"

    def auth(scopes, key):
        return {"Authorization": f"Bearer {issue_jwt('t', key, scopes)}"}

    assert client.post(url).status_code in (401, 403)  # no token
    assert client.post(url, headers=auth(ROLES["frontend"], None)).status_code == 403
    pinned = auth([ADMIN_SCOPE, "ops"], "AO")
    r = client.post(url, headers=pinned)
    assert r.status_code == 403 and "tenant-scoped" in r.json()["detail"]
    assert client.post("/ops/retention/purge-logs", headers=pinned).status_code == 403
