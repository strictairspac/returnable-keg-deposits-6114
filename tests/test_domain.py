from unittest import TestCase

from app.domain.contracts import POLICY, RECORDS
from app.domain.engine import evaluate
from app.domain.workflow import apply

CONTEXT = {"actor": "demo-viewer", "role": "viewer", "generation": 1, "revision": 1}


class DomainTests(TestCase):
    def result(self, query, records=RECORDS, policy=POLICY):
        return evaluate(query, records, policy, CONTEXT)

    def test_published_change_affects_lookup(self):
        query = {'owner': 'harbor-ale', 'serial': 'HA-100', 'mouth': 'DIN-S', 'beverage': 'beer', 'quantity': 1, 'district': 'East Quay', 'empty': True}
        outcome = apply('suspend_acceptor', {'acceptor': 'KD-23', 'revision': 1, 'reason': 'DCK-227 cleaning audit'}, RECORDS, POLICY, CONTEXT)
        updated = {row["id"]: row for row in RECORDS}
        for row in outcome.get("changes", []):
            if row.get("withdrawn"):
                updated.pop(row["id"], None)
            else:
                updated[row["id"]] = row
        before = self.result(query)["items"]
        after = self.result(query, list(updated.values()), outcome.get("policy", POLICY))["items"]
        first = lambda rows: rows[0]["id"] if rows else None
        self.assertEqual(first(after), 'KD-51')
        self.assertNotEqual(first(before), first(after))

    def test_serial_precedence_has_evidence(self):
        query = {'owner': 'harbor-ale', 'serial': 'HA-100', 'mouth': 'DIN-S', 'beverage': 'beer', 'quantity': 1, 'district': 'East Quay', 'empty': True}
        result = self.result(query)
        self.assertEqual(result["items"][0]["channels"][0], 'registered_serial')

    def test_differing_ownership_excluded(self):
        query = {'owner': 'harbor-ale', 'serial': 'HA-100', 'mouth': 'DIN-S', 'beverage': 'beer', 'quantity': 1, 'district': 'East Quay', 'empty': True}
        result = self.result(query)
        self.assertEqual(len(result["items"]), 2)

    def test_adapter_is_explicit(self):
        query = {'owner': 'harbor-ale', 'serial': 'HA-100', 'mouth': 'DIN-S', 'beverage': 'beer', 'quantity': 1, 'district': 'East Quay', 'empty': True}
        result = self.result(query)
        self.assertEqual(result["items"][1]["mouth"], 'DIN-S-adapter')

    def test_incompatible_mouth_beats_serial(self):
        query = {'owner': 'harbor-ale', 'serial': 'HA-100', 'mouth': 'other', 'beverage': 'beer', 'quantity': 1, 'district': 'East Quay', 'empty': True}
        result = self.result(query)
        self.assertEqual(result["items"], [])

    def test_food_safety_filter(self):
        query = {'owner': 'harbor-ale', 'serial': 'HA-100', 'mouth': 'DIN-S', 'beverage': 'solvent', 'quantity': 1, 'district': 'East Quay', 'empty': True}
        result = self.result(query)
        self.assertEqual(result["items"], [])

    def test_lack_capacity(self):
        query = {'owner': 'harbor-ale', 'serial': 'HA-100', 'mouth': 'DIN-S', 'beverage': 'beer', 'quantity': 5, 'district': 'East Quay', 'empty': True}
        result = self.result(query)
        self.assertEqual(result["items"], [])

    def test_reject_bool_quantity(self):
        query = {'owner': 'harbor-ale', 'serial': 'HA-100', 'mouth': 'DIN-S', 'beverage': 'beer', 'quantity': True, 'district': 'East Quay', 'empty': True}
        with self.assertRaises(ValueError):
            self.result(query)

    def test_needs_emptying(self):
        query = {'owner': 'harbor-ale', 'serial': 'HA-100', 'mouth': 'DIN-S', 'beverage': 'beer', 'quantity': 1, 'district': 'East Quay', 'empty': False}
        result = self.result(query)
        self.assertEqual(result["status"], 'needs_emptying')

    def test_stale_acceptor_status(self):
        with self.assertRaisesRegex(ValueError, '整数'):
            apply('suspend_acceptor', {'acceptor': 'KD-23', 'revision': 0, 'reason': 'DCK-227 cleaning audit'}, RECORDS, POLICY, CONTEXT)

    def test_no_redemption_with_wrong_owner(self):
        with self.assertRaisesRegex(ValueError, '不具备'):
            apply('redeem', {'acceptor': 'KD-67', 'revision': 1, 'request': {'owner': 'harbor-ale', 'serial': 'HA-100', 'mouth': 'DIN-S', 'beverage': 'beer', 'quantity': 1, 'district': 'East Quay', 'empty': True}}, RECORDS, POLICY, CONTEXT)

    def test_receipt_prevents_double_redemption(self):
        query = {'owner': 'harbor-ale', 'serial': 'HA-100', 'mouth': 'DIN-S', 'beverage': 'beer', 'quantity': 1, 'district': 'East Quay', 'empty': True}
        outcome = apply('redeem', {'acceptor': 'KD-23', 'revision': 1, 'request': query}, RECORDS, POLICY, CONTEXT)
        acceptor, receipt = outcome['changes']
        self.assertEqual(acceptor['capacity'], 3)
        self.assertEqual(receipt['deposit_cents'], 1800)
        records = [acceptor if row['id'] == acceptor['id'] else row for row in RECORDS] + [receipt]
        self.assertEqual(self.result(query, records)['status'], 'already_redeemed')
        with self.assertRaisesRegex(ValueError, '不具备'):
            apply('redeem', {'acceptor': 'KD-51', 'revision': 1, 'request': query}, records, POLICY, CONTEXT)

    def test_malformed_acceptor_cannot_outrank_verified(self):
        query = {'owner': 'harbor-ale', 'serial': 'HA-100', 'mouth': 'DIN-S', 'beverage': 'beer', 'quantity': 1, 'district': 'East Quay', 'empty': True}
        malformed = {**RECORDS[0], 'id': 'UNVERIFIED', 'deposit_cents': '999999'}
        result = self.result(query, [*RECORDS, malformed])
        self.assertEqual(result['malformed_acceptors'], 1)
        self.assertEqual(result['items'][0]['id'], 'KD-23')
