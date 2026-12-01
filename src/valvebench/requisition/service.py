"""Orchestrate a multi-item emergency requisition through the existing desk.

The same intake (Unicode/alias/budget), edition pinning, visibility and safety
gate chain as ``POST /replacement`` is used per line.  Allocation, however,
runs over the *full admitted catalog* instead of the truncated recall/rank
lists, and the sealed receipt reports cabinet pickup quantities derived solely
from the plan actually selected for this order.
"""

from collections import Counter

from ..domain import InputError, fingerprint, integer
from ..plate_alias import service as intake
from ..water_catalog import service as sources
from ..coupling_gate import service as gate
from ..depot_issue.service import seal_receipt
from .contracts import RequisitionOrder, Policy
from .planner import STATUS_ISSUED, solve_order


def requisition_identity(raw, order, actor, revision, at):
    return fingerprint({'request': raw, 'order_id': order.order_id,
                        'actor': actor.key, 'roles': sorted(actor.roles),
                        'operator': actor.operator, 'at': at,
                        'cursor': revision.cursor})


def _cabinet_manifests(winner):
    manifests = {}
    if winner is None:
        return manifests
    for cabinet, units in sorted(winner.cabinet_units.items()):
        manifests[cabinet] = {
            'collect_parts': units,
            'verified_codes': list(winner.cabinet_codes.get(cabinet, ())),
            'narrowest_bar': winner.cabinet_margin.get(cabinet),
        }
    return manifests


def _payload(order, decision, frame, notes, exclusions, quarantine):
    winner = decision.selected
    manifests = _cabinet_manifests(winner)
    items = [allocation.as_dict() for allocation in winner.allocations] if winner else []
    allocated_units = sum(item['quantity'] for item in items)
    if decision.issued:
        checks = ('verify-interface-pressure-and-seal-before-picking',
                  'reconcile-cabinet-pickup-against-actual-allocation')
        operational_checks = {
            'by_shelf': {cabinet: list(codes) for cabinet, codes in winner.cabinet_codes.items()},
            'minimum_margin': (min(winner.cabinet_margin.values())
                               if winner.cabinet_margin else None),
            'allocated_units': allocated_units,
            'cabinet_count': winner.cabinet_count,
        }
    else:
        checks = ('contact-depot',)
        operational_checks = {'by_shelf': {}, 'minimum_margin': None,
                              'allocated_units': 0, 'cabinet_count': 0}

    config = frame.data.get('config', {})
    retrieval_config = config.get('retrieval', {}) if isinstance(config, dict) else {}
    recall_budget = retrieval_config.get('budget', 40) if isinstance(retrieval_config, dict) else 40

    payload = {
        'status': decision.status,
        'items': items,
        'checks': checks,
        'details': {
            'order_id': order.order_id,
            'line_count': len(order.lines),
            'requested_units': order.requested_units,
            'allocated_units': allocated_units,
            'selected_scheme': winner.scheme if winner else None,
            'decision_reason': decision.reason,
            'cabinet_count': winner.cabinet_count if winner else 0,
            'considered_qualified_cards': decision.considered_cards,
            'alternative_candidate_occurrences': decision.alternative_candidates,
            'policy': decision.policy.as_dict(),
        },
        'operational_checks': operational_checks,
        'shift_readiness': {'collection_by_cabinet': manifests,
                            'requested_units': order.requested_units},
        'collection_by_cabinet': manifests,
        'cabinet_pickup': manifests,
        'lines': [report.as_dict() for report in decision.lines],
        'requisition': {
            'order_id': order.order_id,
            'decision': decision.reason,
            'selected_scheme': winner.scheme if winner else None,
            'comparison': decision.comparison,
            'plans': [plan.summary() for plan in decision.plans],
        },
        'reconciliation': {
            'rule': 'each cabinet is reconciled only on pieces actually allocated to this order; alternative cards are not counted',
            'cabinet_totals': {cabinet: {'collect_parts': manifest['collect_parts'],
                                         'verified_codes': manifest['verified_codes']}
                               for cabinet, manifest in manifests.items()},
            'total_allocated_units': allocated_units,
            'allocation_rows': len(items),
            'alternative_candidate_occurrences': decision.alternative_candidates,
        },
        'cursor': frame.catalog_revision.cursor,
        'generation': frame.catalog_revision.generation,
        'edition_digest': frame.catalog_revision.digest,
        'notes': tuple(sorted(set(notes))),
        'exclusions': dict(exclusions),
        'retrieval': {
            'entry': 'valve-retrieval',
            'mode': 'full-admitted-catalog-allocation',
            'line_count': len(order.lines),
            'recall_budget': recall_budget,
            'rank_limit_ceiling': 20,
            'truncation_bypassed': True,
            'explanation': 'all safety-admitted cards are matched; the recall budget and ranking limit that truncate the single-item search do not cap requisition allocation',
        },
        'ordering': {'issue_summary': {'stock_by_rack': {cab: manifest['collect_parts']
                                                         for cab, manifest in manifests.items()}},
                     'cause': decision.reason},
        'reason': decision.reason,
        'source_quarantine_count': quarantine,
    }
    return payload


def run_requisition(desk, raw, actor):
    order = RequisitionOrder.parse(raw)
    now = desk.clock()
    at = integer(raw.get('at', now), 'as-of time')
    if not actor.operator and at != now:
        raise InputError('only operators can replay a historical or future view')
    frame, _head = desk.store.frame(at)

    config = frame.data.get('config', {})
    policy_section = config.get('requisition', {}) if isinstance(config, dict) else {}
    policy = Policy.parse(policy_section, order.policy_overrides)

    admitted_by_line = {}
    exclusions = Counter()
    notes = []
    quarantine = 0
    for line in order.lines:
        line_context = {'fit': line.fit, 'pressure_bar': line.pressure_bar,
                         'seal': line.seal, 'zone': line.zone, 'quantity': line.quantity}
        if line.range is not None:
            line_context['range'] = line.range
        line_raw = {'text': line.text or raw.get('text', ''), 'at': at,
                    'context': line_context, 'limit': 20}
        query = intake.prepare(line_raw, actor, frame, at)
        source = sources.resolve(frame, query)
        admitted, denials = gate.filter_records(query, source, frame)
        admitted_by_line[line.line_id] = admitted
        exclusions.update(denials)
        notes.extend(query.plate_diagnostics)
        quarantine = max(quarantine, len(source.ingest_findings))

    decision = solve_order(order, admitted_by_line, policy)
    # Planner-side matching reasons (pressure/seal are not enforced by the
    # safety gate's over-rating check) join the receipt's exclusion tally.
    for code, count in decision.exclusion_counts.items():
        exclusions[code] += count

    payload = _payload(order, decision, frame, notes, exclusions, quarantine)
    request_id = requisition_identity(raw, order, actor, frame.catalog_revision, at)
    receipt = seal_receipt(payload, request_id)
    return desk.store.record(actor.key, request_id, frame.catalog_revision, receipt, None)


# Alternative verb alias used by some workflow entry points.
issue_requisition = run_requisition


def is_requisition_body(raw):
    """Detect a multi-line order posted through the existing retrieval entry."""
    if not isinstance(raw, dict):
        return False
    for key in ('lines', 'items'):
        value = raw.get(key)
        if isinstance(value, list) and value and all(isinstance(row, dict) for row in value):
            return True
    context = raw.get('context')
    if isinstance(context, dict):
        for key in ('lines', 'items'):
            value = context.get(key)
            if isinstance(value, list) and value and all(isinstance(row, dict) for row in value):
                return True
    if isinstance(context, list) and context and all(isinstance(row, dict) for row in context):
        return True
    return False
