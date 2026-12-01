"""Tests for the multi-item emergency requisition workflow (M7).

Every clause of the business brief is exercised:

* multi-line order through the existing valve retrieval entry and per-cabinet
  pickup receipt;
* full-catalog allocation that is not truncated by recall budget / rank limit;
* one-cabinet feasibility with a system-judged single-vs-two-cabinet plan;
* hard matching on interface profile, pressure and seal only;
* whole-order issuance from pooled qualified stock, manual escalation;
* cabinet reconciliation counting only the pieces actually allocated.
"""

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError

from valvebench.domain import DepotOperator, FittingCard
from valvebench.engine import ValveDesk, fixture_at
from valvebench.api import credentials, server
from valvebench import cli as cli_module
from valvebench.plate_alias.service import prepare
from valvebench.water_catalog.service import resolve
from valvebench.coupling_gate.service import filter_records
from valvebench.valve_terms.service import retrieve
from valvebench.requisition import plan_requisition


CLOCK = 12000


def card(key, shelf, *, part=None, profiles=('flange-50',), pressure=16, seals=('EPDM',),
         on_hand=10, checks=0, quality=0.5, failures=0, text='isolating valve',
         label=None, tags=(), zone='river-east', rng=(1, 16), begin=9600, until=21600,
         updated=9950):
    meta = {'profiles': list(profiles), 'pressure_bar': pressure,
            'part_no': part or key.upper().replace('-', '_'), 'shelf': shelf,
            'on_hand': on_hand, 'seals': list(seals), 'quality': quality,
            'checks': checks, 'failures': failures, 'zone': zone}
    if rng is not None:
        meta['range'] = list(rng)
    return {'id': key, 'label': label or f'{key} spare valve', 'group': 'gate',
            'text': text, 'tags': list(tags), 'roles': [], 'begin': begin,
            'until': until, 'updated': updated, 'meta': meta}


def fixture(records, config=None):
    return {'actor': 'req-desk', 'roles': ['depot'], 'clock': CLOCK, 'effective': 9600,
            'initial': {'records': records, 'rules': [], 'signals': [], 'campaigns': [],
                        'exposures': [], 'config': config or {}}}


def two_line_order():
    return {'at': CLOCK, 'order_id': 'URG-2026-001', 'lines': [
        {'id': 'L1', 'text': 'DN50 isolating',
         'context': {'fit': 'flange-50', 'pressure_bar': 13, 'seal': 'EPDM',
                     'quantity': 2, 'zone': 'river-east'}},
        {'id': 'L2', 'text': '1 inch ball',
         'context': {'fit': 'thread-25', 'pressure_bar': 10, 'seal': 'NBR',
                     'quantity': 1, 'zone': 'dock'}},
    ]}


class RequisitionCase(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.db = Path(self.scratch.name) / 'ops.sqlite'
        self.actor = DepotOperator('req-desk', frozenset({'depot'}), True)

    def desk_with(self, records, config=None):
        desk = ValveDesk(self.db, lambda: CLOCK)
        desk.seed(fixture(records, config))
        return desk

    def run_order(self, desk, body=None, actor=None):
        return desk.requisition(body or two_line_order(), actor or self.actor)

    def assertPickup(self, receipt, expected):
        pickup = {cab: manifest['collect_parts'] for cab, manifest in receipt['cabinet_pickup'].items()}
        self.assertEqual(pickup, expected)
        self.assertEqual(sum(pickup.values()), receipt['details']['requested_units'])
        # Reconciliation must agree with the flat allocation rows.
        row_totals = {}
        for item in receipt['items']:
            row_totals[item['shelf']] = row_totals.get(item['shelf'], 0) + item['quantity']
        self.assertEqual(row_totals, expected)
        for cab, total in expected.items():
            self.assertEqual(receipt['reconciliation']['cabinet_totals'][cab]['collect_parts'], total)


class TestPlanArbitration(RequisitionCase):
    def test_split_wins_when_second_cabinet_has_much_solid_records(self):
        desk = self.desk_with([
            # One cabinet fully covers the order, but its valves have no inspection history.
            card('c1-l1', 'C01', part='WF-WEAK-50', on_hand=12, checks=0, quality=0.2),
            card('c1-l2', 'C01', part='BR-WEAK-25', profiles=('thread-25',), seals=('NBR',),
                 on_hand=6, checks=0, quality=0.2, zone='dock', rng=(0, 20)),
            # Second cabinet holds the strongly inspected DN50 valve only.
            card('c2-l1', 'C02', part='WF-STRONG-50', on_hand=12, checks=24, quality=0.95),
        ])
        receipt = self.run_order(desk)
        self.assertEqual(receipt['status'], 'issue-requisition')
        self.assertEqual(receipt['reason'], 'split-cabinet-stronger-inspection')
        self.assertEqual(receipt['details']['selected_scheme'], 'split-cabinet')
        self.assertEqual(receipt['details']['cabinet_count'], 2)
        self.assertPickup(receipt, {'C02': 2, 'C01': 1})
        used = {(i['line_id'], i['record_id']) for i in receipt['items']}
        self.assertIn(('L1', 'c2-l1'), used)
        self.assertIn(('L2', 'c1-l2'), used)
        comparison = receipt['requisition']['comparison']
        self.assertGreater(comparison['evidence_gain'], 0.15)
        # Both candidate plans are retained for audit, with only the winner marked.
        schemes = {p['scheme']: p['selected'] for p in receipt['requisition']['plans']}
        self.assertEqual(schemes['single-cabinet'], False)
        self.assertEqual(schemes['split-cabinet'], True)
        # The weak C01 DN50 card is an alternative and must not be counted for L1.
        self.assertNotIn('WF-WEAK-50', receipt['reconciliation']['cabinet_totals']['C02']['verified_codes'])
        self.assertTrue(receipt['audit']['generation_proven'])
        self.assertFalse(receipt['audit']['manual'])

    def test_single_cabinet_wins_when_inspection_evidence_is_comparable(self):
        desk = self.desk_with([
            card('c1-l1', 'C01', part='WF-GOOD-50', on_hand=10, checks=16, quality=0.92),
            card('c1-l2', 'C01', part='BR-GOOD-25', profiles=('thread-25',), seals=('NBR',),
                 on_hand=5, checks=16, quality=0.92, zone='dock', rng=(0, 20)),
            # Marginally better inspected DN50 in a second cabinet; gain is not material.
            card('c2-l1', 'C02', part='WF-BETTER-50', on_hand=10, checks=20, quality=0.95),
        ])
        receipt = self.run_order(desk)
        self.assertEqual(receipt['status'], 'issue-requisition')
        self.assertEqual(receipt['reason'], 'single-cabinet-earlier-departure')
        self.assertEqual(receipt['details']['selected_scheme'], 'single-cabinet')
        self.assertEqual(receipt['details']['cabinet_count'], 1)
        self.assertPickup(receipt, {'C01': 3})
        codes = receipt['cabinet_pickup']['C01']['verified_codes']
        self.assertEqual(sorted(codes), ['BR-GOOD-25', 'WF-GOOD-50'])
        # C02 stock is qualified alternative supply but never reconciled into the order.
        self.assertNotIn('C02', receipt['cabinet_pickup'])
        self.assertGreaterEqual(receipt['reconciliation']['alternative_candidate_occurrences'], 1)

    def test_policy_can_force_evidence_first_split(self):
        records = [
            card('c1-l1', 'C01', part='WF-WEAK-50', on_hand=12, checks=0, quality=0.2),
            card('c1-l2', 'C01', part='BR-WEAK-25', profiles=('thread-25',), seals=('NBR',),
                 on_hand=6, checks=0, quality=0.2, zone='dock', rng=(0, 20)),
            card('c2-l1', 'C02', part='WF-STRONG-50', on_hand=12, checks=24, quality=0.95),
        ]
        desk = self.desk_with(records, config={'requisition': {
            'evidence_weight': 1.0, 'departure_weight': 0.0, 'stop_cost': 0.0}})
        body = two_line_order()
        receipt = self.run_order(desk, body)
        self.assertEqual(receipt['details']['selected_scheme'], 'split-cabinet')
        self.assertPickup(receipt, {'C02': 2, 'C01': 1})

    def test_policy_gain_floor_keeps_single(self):
        records = [
            card('c1-l1', 'C01', part='WF-A', on_hand=10, checks=10, quality=0.8),
            card('c1-l2', 'C01', part='BR-A', profiles=('thread-25',), seals=('NBR',),
                 on_hand=5, checks=10, quality=0.8, zone='dock', rng=(0, 20)),
            card('c2-l1', 'C02', part='WF-B', on_hand=10, checks=12, quality=0.85),
        ]
        desk = self.desk_with(records, config={'requisition': {'evidence_gain_floor': 0.5}})
        receipt = self.run_order(desk)
        self.assertEqual(receipt['details']['selected_scheme'], 'single-cabinet')
        self.assertPickup(receipt, {'C01': 3})


class TestPooledCompletionAndManual(RequisitionCase):
    def test_no_single_cabinet_but_pooled_stock_completes_full_order(self):
        desk = self.desk_with([
            card('c1-l1', 'C01', part='WF-ONLY-50', on_hand=4, checks=4, quality=0.6),
            card('c2-l2', 'C02', part='BR-ONLY-25', profiles=('thread-25',), seals=('NBR',),
                 on_hand=3, checks=4, quality=0.6, zone='dock', rng=(0, 20)),
        ])
        receipt = self.run_order(desk)
        self.assertEqual(receipt['status'], 'issue-requisition')
        self.assertEqual(receipt['reason'], 'multi-cabinet-completes-order')
        self.assertEqual(receipt['details']['selected_scheme'], 'multi-cabinet')
        self.assertPickup(receipt, {'C01': 2, 'C02': 1})
        self.assertEqual(receipt['lines'][0]['shortfall_units'], 0)
        self.assertEqual(receipt['lines'][1]['shortfall_units'], 0)

    def test_pooled_stock_insufficient_goes_manual_with_shortfall(self):
        desk = self.desk_with([
            # L1 needs 2 DN50 units but only 1 exists anywhere qualified.
            card('c1-l1', 'C01', part='WF-SHORT-50', on_hand=1, checks=10, quality=0.9),
            card('c2-l2', 'C02', part='BR-OK-25', profiles=('thread-25',), seals=('NBR',),
                 on_hand=5, checks=10, quality=0.9, zone='dock', rng=(0, 20)),
        ])
        receipt = self.run_order(desk)
        self.assertEqual(receipt['status'], 'manual-review')
        self.assertEqual(receipt['reason'], 'insufficient-qualified-stock')
        self.assertEqual(receipt['items'], [])
        self.assertTrue(receipt['audit']['manual'])
        l1 = next(line for line in receipt['lines'] if line['line_id'] == 'L1')
        self.assertEqual(l1['required_units'], 2)
        self.assertEqual(l1['qualified_units'], 1)
        self.assertEqual(l1['shortfall_units'], 1)
        l2 = next(line for line in receipt['lines'] if line['line_id'] == 'L2')
        self.assertEqual(l2['shortfall_units'], 0)
        self.assertEqual(receipt['cabinet_pickup'], {})
        self.assertEqual(receipt['reconciliation']['total_allocated_units'], 0)

    def test_spec_pressure_seal_mismatches_never_count(self):
        body = {'at': CLOCK, 'order_id': 'SPEC-1', 'lines': [
            {'id': 'L1', 'text': 'DN50',
             'context': {'fit': 'flange-50', 'pressure_bar': 16, 'seal': 'EPDM', 'quantity': 5}}]}
        desk = self.desk_with([
            card('m-fit', 'C09', part='WRONG-FIT', profiles=('thread-25',), seals=('NBR',),
                 pressure=20, on_hand=20, zone='dock', rng=(0, 20)),
            card('m-pressure', 'C09', part='LOW-PRESSURE', pressure=10, on_hand=20),
            card('m-seal', 'C09', part='WRONG-SEAL', seals=('NBR',), on_hand=20),
            card('m-zero', 'C09', part='ZERO-STOCK', on_hand=0, checks=40, quality=0.99),
            card('m-good', 'C04', part='GOOD-VALVE', on_hand=3, checks=12, quality=0.9),
        ])
        receipt = self.run_order(desk, body)
        self.assertEqual(receipt['status'], 'manual-review')
        self.assertEqual(receipt['exclusions'].get('fit-profile-missing'), 1)
        self.assertEqual(receipt['exclusions'].get('pressure-below-requirement'), 1)
        self.assertEqual(receipt['exclusions'].get('seal-mismatch'), 1)
        self.assertEqual(receipt['exclusions'].get('stock-below-issue-quantity'), 1)
        line = receipt['lines'][0]
        self.assertEqual(line['qualified_units'], 3)
        self.assertEqual(line['shortfall_units'], 2)
        # The mismatched C09 cabinet must never appear in any pickup.
        self.assertNotIn('C09', receipt['cabinet_pickup'])

    def test_invalid_line_is_rejected_clearly(self):
        desk = self.desk_with([card('c1', 'C01')])
        bad = {'at': CLOCK, 'lines': [{'id': 'L1', 'context': {'fit': 'flange-50',
                                                                'pressure_bar': 10,
                                                                'quantity': 0}}]}
        with self.assertRaisesRegex(ValueError, 'line quantity'):
            desk.requisition(bad, self.actor)
        with self.assertRaisesRegex(ValueError, 'non-empty lines'):
            desk.requisition({'at': CLOCK, 'lines': []}, self.actor)


class TestTruncationBypass(RequisitionCase):
    def test_all_admitted_cards_are_scanned_beyond_recall_capacity(self):
        records = [
            # Six text-matching fillers; the recall budget is pinned to 2.
            *[card(f'fill-{i}', f'C10', part=f'FILL-{i}', text='emergency valve replacement',
                   label='emergency valve replacement', on_hand=10, checks=0, quality=0.2)
              for i in range(6)],
            # The completing, best-inspected card shares no search terms.
            card('hidden-complete', 'C99', part='HIDDEN-COMPLETE', text='pump gasket kit',
                 label='pump gasket kit', on_hand=3, checks=20, quality=0.95),
        ]
        desk = self.desk_with(records, config={'retrieval': {'budget': 2}})
        frame, _ = desk.store.frame(CLOCK)
        single = {'text': 'emergency valve', 'at': CLOCK, 'limit': 20,
                  'context': {'fit': 'flange-50', 'pressure_bar': 10, 'seal': 'EPDM'}}
        query = prepare(single, self.actor, frame, CLOCK)
        source = resolve(frame, query)
        admitted, _denials = filter_records(query, source, frame)
        offers = retrieve(query, source, admitted, frame)
        self.assertLessEqual(len(offers), 2)
        self.assertNotIn('hidden-complete', {hit.record.key for hit in offers})

        body = {'at': CLOCK, 'order_id': 'TRAP-CAP', 'lines': [
            {'id': 'L1', 'text': 'emergency valve',
             'context': {'fit': 'flange-50', 'pressure_bar': 10, 'seal': 'EPDM', 'quantity': 2}}]}
        receipt = self.run_order(desk, body)
        self.assertEqual(receipt['status'], 'issue-requisition')
        self.assertEqual(receipt['retrieval']['truncation_bypassed'], True)
        self.assertEqual(receipt['items'][0]['record_id'], 'hidden-complete')
        self.assertPickup(receipt, {'C99': 2})

    def test_replay_and_restart_return_same_receipt(self):
        desk = self.desk_with([
            card('c1-l1', 'C01', on_hand=4),
            card('c1-l2', 'C01', profiles=('thread-25',), seals=('NBR',), zone='dock',
                 on_hand=4, rng=(0, 20)),
        ])
        body = two_line_order()
        first = self.run_order(desk, body)
        second = self.run_order(desk, body)
        self.assertEqual(second['receipt'], first['receipt'])
        restarted = ValveDesk(self.db, lambda: CLOCK)
        third = restarted.requisition(body, self.actor)
        self.assertEqual(third['receipt'], first['receipt'])


class TestDirectPlannerAPI(unittest.TestCase):
    def test_plan_requisition_accepts_cards_and_dicts(self):
        cards = [FittingCard.parse(card('v1', 'C04', part='WF-50', pressure=16, seals=('EPDM',),
                                        on_hand=5, checks=16, quality=0.92))]
        decision = plan_requisition(
            [{'id': 'L1', 'fit': 'flange-50', 'pressure_bar': 13, 'seal': 'EPDM', 'quantity': 2}],
            cards, at=None)
        self.assertTrue(decision.issued)
        self.assertEqual(decision.selected.cabinet_units, {'C04': 2})
        self.assertEqual(decision.selected.allocations[0].record_key, 'v1')

    def test_plan_requisition_manual_when_nothing_matches(self):
        cards = [FittingCard.parse(card('v1', 'C04', pressure=8, seals=('NBR',)))]
        decision = plan_requisition(
            [{'id': 'L1', 'fit': 'flange-50', 'pressure_bar': 13, 'seal': 'EPDM', 'quantity': 1}],
            cards)
        self.assertFalse(decision.issued)
        self.assertEqual(decision.reason, 'insufficient-qualified-stock')


class TestRequisitionHttp(RequisitionCase):
    def start_server(self, records, config=None):
        desk = self.desk_with(records, config)
        instance = server(desk, credentials({}, fixture(records, config)), '127.0.0.1', 0)
        worker = threading.Thread(target=instance.serve_forever, kwargs={'poll_interval': 0.02},
                                 daemon=True)
        worker.start()
        self.addCleanup(instance.server_close)
        self.addCleanup(worker.join, 3)
        self.addCleanup(instance.shutdown)
        return desk, instance

    def http(self, service, suffix, body=None, key='field-demo-local'):
        content = None if body is None else json.dumps(body).encode()
        headers = {'Content-Type': 'application/json'}
        if key:
            headers['Authorization'] = f'Bearer {key}'
        request = Request(f'http://127.0.0.1:{service.server_port}{suffix}', data=content,
                          headers=headers)
        opener = build_opener(ProxyHandler({}))
        try:
            response = opener.open(request, timeout=4)
        except HTTPError as exc:
            response = exc
        with response:
            return response.status, json.load(response)

    def test_http_endpoints_auth_and_existing_entry_routing(self):
        records = [
            card('c1-l1', 'C01', part='WF-WEAK-50', on_hand=12, checks=0, quality=0.2),
            card('c1-l2', 'C01', part='BR-WEAK-25', profiles=('thread-25',), seals=('NBR',),
                 on_hand=6, checks=0, quality=0.2, zone='dock', rng=(0, 20)),
            card('c2-l1', 'C02', part='WF-STRONG-50', on_hand=12, checks=24, quality=0.95),
        ]
        _desk, service = self.start_server(records)
        status, routes = self.http(service, '/routes', key=None)
        self.assertEqual(status, 200)
        self.assertIn('/requisition', routes['POST'])
        self.assertIn('/requisitions', routes['POST'])
        self.assertEqual(self.http(service, '/requisitions', two_line_order(), key='bad')[0], 401)
        status, receipt = self.http(service, '/requisitions', two_line_order())
        self.assertEqual(status, 200)
        self.assertEqual(receipt['status'], 'issue-requisition')
        self.assertEqual(receipt['cabinet_pickup']['C02']['collect_parts'], 2)
        # The existing retrieval entry routes multi-line bodies to the planner.
        status2, via_entry = self.http(service, '/replacement', two_line_order())
        self.assertEqual(status2, 200)
        self.assertEqual(via_entry['receipt'], receipt['receipt'])
        # The legacy single-item contract still works on the same endpoint.
        legacy = {'text': 'isolating valve', 'at': CLOCK, 'limit': 4,
                  'context': {'fit': 'flange-50', 'pressure_bar': 13, 'seal': 'EPDM'}}
        status3, legacy_receipt = self.http(service, '/replacement', legacy)
        self.assertEqual(status3, 200)
        self.assertEqual(legacy_receipt['status'], 'issue-spare')


class TestRequisitionCli(RequisitionCase):
    def test_cli_requisition_command(self):
        self.desk_with([
            card('c1-l1', 'C01', part='WF-50', on_hand=4),
            card('c1-l2', 'C01', part='BR-25', profiles=('thread-25',), seals=('NBR',),
                 zone='dock', on_hand=4, rng=(0, 20)),
        ])
        order_path = Path(self.scratch.name) / 'order.json'
        order_path.write_text(json.dumps(two_line_order()), encoding='utf-8')
        args = cli_module.options().parse_args(
            ['--db', str(self.db), '--actor', 'cli-operator', 'requisition', str(order_path)])
        result = cli_module.execute(args)
        self.assertEqual(result['status'], 'issue-requisition')
        self.assertEqual(result['cabinet_pickup']['C01']['collect_parts'], 3)


class TestShippedSampleAndEntryShapes(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.sample = fixture_at(Path(__file__).resolve().parents[1] / 'sample_data' / 'valve_cards.json')
        self.db = Path(self.scratch.name) / 'main.sqlite'
        self.desk = ValveDesk(self.db, lambda: self.sample['clock'])
        self.desk.seed(self.sample)
        self.actor = DepotOperator(self.sample['actor'], frozenset(self.sample['roles']), True)

    def test_shipped_sample_completes_cross_cabinet_order(self):
        body = {'at': self.sample['clock'], 'order_id': 'MAIN-DEMO', 'lines': [
            {'id': 'L1', 'text': '蓝标 ｄｎ５０',
             'context': {'fit': 'flange-50', 'range': [3, 12], 'pressure_bar': 13,
                         'seal': 'EPDM', 'quantity': 1, 'zone': 'river-east'}},
            {'id': 'L2', 'text': '1 inch',
             'context': {'fit': 'thread-25', 'range': [0, 20], 'pressure_bar': 10,
                         'seal': 'NBR', 'quantity': 1, 'zone': 'dock'}},
        ]}
        receipt = self.desk.requisition(body, self.actor)
        self.assertEqual(receipt['status'], 'issue-requisition')
        self.assertEqual(receipt['reason'], 'multi-cabinet-completes-order')
        self.assertEqual(receipt['collection_by_cabinet']['C04']['collect_parts'], 1)
        self.assertEqual(receipt['collection_by_cabinet']['A07']['collect_parts'], 1)
        self.assertEqual(receipt['collection_by_cabinet']['C04']['verified_codes'], ['WF-50-G'])
        self.assertEqual(receipt['collection_by_cabinet']['A07']['verified_codes'], ['BR-25'])

    def test_context_embedded_lines_route_through_existing_decide(self):
        order = two_line_order()
        body = {'text': '抢修领料', 'at': CLOCK, 'context': {'lines': order['lines']}}
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        desk = ValveDesk(Path(scratch.name) / 'r.sqlite', lambda: CLOCK)
        desk.seed(fixture([
            card('c1-l1', 'C01', part='WF-WEAK-50', on_hand=12, checks=0, quality=0.2),
            card('c1-l2', 'C01', part='BR-WEAK-25', profiles=('thread-25',), seals=('NBR',),
                 on_hand=6, checks=0, quality=0.2, zone='dock', rng=(0, 20)),
            card('c2-l1', 'C02', part='WF-STRONG-50', on_hand=12, checks=24, quality=0.95),
        ]))
        actor = DepotOperator('req-desk', frozenset({'depot'}), True)
        routed = desk.decide(body, actor)
        self.assertEqual(routed['status'], 'issue-requisition')
        self.assertEqual(routed['collection_by_cabinet']['C02']['collect_parts'], 2)
        # The same canonical body through the existing entry and the dedicated
        # entry yields the identical sealed receipt (same request identity).
        canonical = two_line_order()
        via_entry = desk.decide(canonical, actor)
        via_dedicated = desk.requisition(canonical, actor)
        self.assertEqual(via_entry['receipt'], via_dedicated['receipt'])

    def test_wrapper_envelope_and_flat_line_fields(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        desk = ValveDesk(Path(scratch.name) / 'w.sqlite', lambda: CLOCK)
        desk.seed(fixture([card('v1', 'C04', part='WF-50', pressure=16, seals=('EPDM',), on_hand=4)]))
        actor = DepotOperator('req-desk', frozenset({'depot'}), True)
        body = {'at': CLOCK, 'requisition': {'order_id': 'WRAP-1', 'items': [
            {'id': 'L1', 'profile': 'flange-50', 'pressure': 13, 'gasket': 'EPDM', 'qty': 2}]}}
        receipt = desk.requisition(body, actor)
        self.assertEqual(receipt['status'], 'issue-requisition')
        self.assertEqual(receipt['details']['order_id'], 'WRAP-1')
        self.assertEqual(receipt['collection_by_cabinet']['C04']['collect_parts'], 2)


if __name__ == '__main__':
    unittest.main()
