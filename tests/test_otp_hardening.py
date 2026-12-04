"""F5: one-time codes are unguessable, stored hashed, attempt-limited and cost-capped.

Before: codes came from `random` (not a CSPRNG), sat in process memory (lost on restart,
split across replicas), any international number was accepted and nothing capped how many
SMS a caller could trigger (SMS pumping).
"""
from datetime import datetime

import pytest
from fastapi import HTTPException

from routers import otp


class Codes:
    def __init__(self):
        self.docs = {}

    def find_one(self, q):
        return self.docs.get(q["_id"])

    def replace_one(self, q, doc, upsert=False):
        self.docs[q["_id"]] = dict(doc)

    def find_one_and_update(self, q, update, return_document=None):
        d = self.docs.get(q["_id"])
        if not d or d["createdAt"] != q["createdAt"] or not d["attempts"] < q["attempts"]["$lt"]:
            return None
        d["attempts"] += update["$inc"]["attempts"]
        return dict(d)

    def delete_one(self, q):
        self.docs.pop(q["_id"], None)


class Sends:
    def __init__(self):
        self.docs = []

    def count_documents(self, q):
        return sum(1 for d in self.docs if d["at"] >= q["at"]["$gte"]
                   and ("phone" not in q or d["phone"] == q["phone"]))

    def insert_one(self, d):
        self.docs.append(d)


@pytest.fixture
def sms(monkeypatch):
    sent = []
    monkeypatch.setattr(otp, "_codes", Codes())
    monkeypatch.setattr(otp, "_sends", Sends())
    monkeypatch.setattr(otp, "_indexes_ready", True)
    monkeypatch.setattr(otp, "_send_sms", lambda n, m: sent.append((n, m.rsplit(" ", 1)[1])))
    return sent


def test_codes_come_from_the_secrets_module(monkeypatch):
    monkeypatch.setattr(otp.secrets, "randbelow", lambda n: 7)
    assert otp._generate_code() == "777777"


def test_only_a_hash_of_the_code_is_stored(sms):
    otp.issue_code("+447700900123")
    code = sms[0][1]
    stored = otp._codes.docs["sms:+447700900123"]
    assert code not in str(stored)


def test_the_right_code_verifies_once(sms):
    otp.issue_code("+447700900123")
    code = sms[0][1]
    assert otp._verify("+447700900123", "sms", code) == {"ok": True}
    assert otp._verify("+447700900123", "sms", code)["reason"] == "not_found"


def test_guesses_stop_after_five_even_with_the_right_code(sms):
    otp.issue_code("+447700900123")
    code = sms[0][1]
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(otp.MAX_ATTEMPTS):
        assert otp._verify("+447700900123", "sms", wrong)["reason"] == "invalid_code"
    assert otp._verify("+447700900123", "sms", code)["reason"] == "too_many_attempts"


@pytest.mark.parametrize("phone", ["+8821234567", "+2341234567890", "+15551234567"])
def test_numbers_outside_served_markets_get_no_sms(sms, phone):
    with pytest.raises(HTTPException) as exc:
        otp.issue_code(phone)
    assert exc.value.status_code == 422
    assert sms == []


def test_one_number_is_capped_per_hour(sms, monkeypatch):
    monkeypatch.setattr(otp, "RESEND_COOLDOWN_SECONDS", 0)
    for _ in range(otp.MAX_SENDS_PER_PHONE_PER_HOUR):
        otp.issue_code("+447700900123")
    with pytest.raises(HTTPException) as exc:
        otp.issue_code("+447700900123")
    assert exc.value.status_code == 429
    assert len(sms) == otp.MAX_SENDS_PER_PHONE_PER_HOUR


def test_the_platform_is_capped_per_hour(sms, monkeypatch):
    monkeypatch.setattr(otp, "MAX_SENDS_PER_HOUR", 3)
    for n in range(3):
        otp.issue_code(f"+44770090010{n}")
    with pytest.raises(HTTPException) as exc:
        otp.issue_code("+447700900109")
    assert exc.value.status_code == 429


def test_a_resend_within_30s_reuses_the_code_without_another_sms(sms):
    assert otp.issue_code("+447700900123") == {"reused": False}
    assert otp.issue_code("+447700900123") == {"reused": True}
    assert len(sms) == 1
