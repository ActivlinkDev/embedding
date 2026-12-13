"""A customer is only matched on identifiers that were actually supplied, and literally."""
from routers.customer.create_customer import get_or_create_customer


class FakeCollection:
    """Applies the real match semantics we rely on: exact telephone, regex email (case-insensitive)."""

    def __init__(self, docs):
        self.docs = list(docs)

    def _matches(self, doc, clause):
        import re
        if "telephone" in clause:
            return doc.get("telephone") == clause["telephone"]
        spec = clause["email"]
        return re.search(spec["$regex"], doc.get("email") or "", re.I) is not None

    def find_one(self, query):
        for doc in self.docs:
            if any(self._matches(doc, c) for c in query["$or"]):
                return doc
        return None

    def insert_one(self, doc):
        doc = dict(doc, _id=f"new{len(self.docs)}")
        self.docs.append(doc)
        return type("R", (), {"inserted_id": doc["_id"]})()


def test_blank_phone_does_not_match_another_customer_without_a_phone():
    coll = FakeCollection([{"_id": "alice", "telephone": "", "email": "alice@example.com"}])
    cid, existing = get_or_create_customer(coll, "Bob", "", "bob@example.com")
    assert (cid, existing) != ("alice", True)
    assert existing is False


def test_regex_characters_in_email_are_literal():
    coll = FakeCollection([{"_id": "alice", "telephone": "+441", "email": "alice@example.com"}])
    cid, existing = get_or_create_customer(coll, "X", "+449", "a....@example.com")
    assert existing is False
    cid, existing = get_or_create_customer(coll, "Y", "+448", ".*")
    assert existing is False


def test_plus_addresses_and_case_still_match():
    coll = FakeCollection([{"_id": "jo", "telephone": "+441", "email": "Jo+cover@Example.com"}])
    assert get_or_create_customer(coll, "Jo", "", "jo+cover@example.com") == ("jo", True)


def test_nothing_identifying_creates_a_new_customer():
    coll = FakeCollection([{"_id": "alice", "telephone": "", "email": ""}])
    assert get_or_create_customer(coll, "Anon", "", "")[1] is False
