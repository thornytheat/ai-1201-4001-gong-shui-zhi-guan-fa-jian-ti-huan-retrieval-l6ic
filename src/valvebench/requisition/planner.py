"""Full-catalog allocation and cabinet plan arbitration.

Unlike the online replacement path, this planner never consumes the term
recall budget or the ranking ``limit``: every gate-admitted card is visible to
the matcher, so stock that would have been cut off by retrieval capacity can
still complete the whole emergency order.

Hard countability rules (the only rules that decide whether a valve counts):

* interface specification: the requested profile must be among the card's
  certified profiles (and a requested working range must be covered);
* pressure: certified pressure must be at least the requested pressure;
* seal: the requested gasket family must be offered;
* stock: at least one unit is on hand and a cabinet (shelf) is recorded.

Inspection-record strength (``checks`` / ``quality``) never disqualifies a
card; it drives the choice between a single-cabinet and a two-cabinet plan.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from ..domain import InputError, live, string_set
from ..pressure_order.ordering import corroboration
from ..coupling_gate.restrictions import range_pair
from .contracts import LineSpec, Policy, RequisitionOrder


SCHEME_SINGLE = 'single-cabinet'
SCHEME_SPLIT = 'split-cabinet'
SCHEME_MULTI = 'multi-cabinet'
STATUS_ISSUED = 'issue-requisition'
STATUS_MANUAL = 'manual-review'

REASON_SHORTFALL = 'insufficient-qualified-stock'
REASON_SINGLE_CHOSEN = 'single-cabinet-earlier-departure'
REASON_SPLIT_CHOSEN = 'split-cabinet-stronger-inspection'
REASON_MULTI_CHOSEN = 'multi-cabinet-completes-order'


@dataclass(frozen=True)
class Candidate:
    line_id: str
    record_key: str
    part_no: str
    cabinet: str
    rated_bar: float
    stock: int
    reliability: float
    checks: int
    record: object


@dataclass(frozen=True)
class Allocation:
    line_id: str
    record_key: str
    part_no: str
    cabinet: str
    quantity: int
    rated_bar: float
    margin: float
    reliability: float
    checks: int

    def as_dict(self):
        return {'line_id': self.line_id, 'record_id': self.record_key,
                'id': f'{self.line_id}@{self.record_key}',
                'part_no': self.part_no, 'shelf': self.cabinet, 'cabinet': self.cabinet,
                'quantity': self.quantity, 'rated_bar': self.rated_bar,
                'capacity_margin': self.margin, 'inspection_support': self.reliability,
                'checks': self.checks}


@dataclass(frozen=True)
class Plan:
    scheme: str
    allocations: tuple[Allocation, ...]
    cabinet_units: dict
    cabinet_codes: dict
    cabinet_margin: dict
    inspection_score: float
    min_checks: int | None
    utility: float
    cabinet_count: int
    rationale: tuple[str, ...] = ()
    selected: bool = False

    def summary(self):
        return {'scheme': self.scheme, 'cabinet_count': self.cabinet_count,
                'cabinet_pickup': {cab: units for cab, units in sorted(self.cabinet_units.items())},
                'verified_codes': {cab: list(codes) for cab, codes in sorted(self.cabinet_codes.items())},
                'narrowest_margin': {cab: round(margin, 3) for cab, margin in sorted(self.cabinet_margin.items())},
                'inspection_score': self.inspection_score, 'min_checks': self.min_checks,
                'utility': self.utility, 'rationale': list(self.rationale),
                'selected': self.selected,
                'allocated_units': sum(a.quantity for a in self.allocations)}


@dataclass(frozen=True)
class LineReport:
    line_id: str
    required: int
    qualified_units: int
    allocated: int
    shortfall: int
    cabinets: dict
    rejection_counts: dict

    def as_dict(self):
        return {'line_id': self.line_id, 'required_units': self.required,
                'qualified_units': self.qualified_units, 'allocated_units': self.allocated,
                'shortfall_units': self.shortfall,
                'cabinet_stock': dict(sorted(self.cabinets.items())),
                'rejection_counts': dict(sorted(self.rejection_counts.items()))}


@dataclass(frozen=True)
class Decision:
    status: str
    reason: str
    lines: tuple[LineReport, ...]
    plans: tuple[Plan, ...]
    selected: Plan | None
    exclusion_counts: dict
    considered_cards: int
    alternative_candidates: int
    policy: Policy
    comparison: dict = field(default_factory=dict)

    @property
    def issued(self):
        return self.status == STATUS_ISSUED


class _ZoneBrief:
    def __init__(self, zone):
        self.repair_specs = {'zone': zone}


def inspection_signal(card, zone):
    reliability, _agrees, checks = corroboration(card, _ZoneBrief(zone))
    return round(float(reliability), 5), int(checks)


def qualify_line(line, records, at=None):
    """Apply the hard countability rules to raw or gate-admitted cards."""
    candidates = []
    rejections = Counter()
    requested_low = requested_high = None
    if line.range is not None:
        requested_low, requested_high = line.range
    for card in records:
        if at is not None and not live(card, at):
            rejections['not-live'] += 1
            continue
        specs = card.fitting_specs
        try:
            profiles = string_set(specs.get('profiles', []), 'allowed profiles')
        except InputError:
            rejections['invalid-card-metadata'] += 1
            continue
        if line.fit and line.fit not in profiles:
            rejections['fit-profile-missing'] += 1
            continue
        if requested_low is not None:
            try:
                certified_range = specs.get('range')
                if certified_range is None:
                    raise InputError('range-uncertified')
                safe_low, safe_high = range_pair(certified_range, 'certified working range')
                if safe_low > requested_low or safe_high < requested_high:
                    rejections['range-insufficient'] += 1
                    continue
            except InputError:
                rejections['range-uncertified'] += 1
                continue
        try:
            rated = float(specs.get('pressure_bar', 0) or 0)
            stock = int(specs.get('on_hand', 0) or 0)
            seals = string_set(specs.get('seals', []), 'gasket families')
            part_no = str(specs.get('part_no', card.key)).strip() or card.key
            cabinet = str(specs.get('shelf', '')).strip()
        except (InputError, TypeError, ValueError):
            rejections['invalid-card-metadata'] += 1
            continue
        if rated <= 0:
            rejections['invalid-pressure-rating'] += 1
            continue
        if rated < line.pressure_bar:
            rejections['pressure-below-requirement'] += 1
            continue
        if line.seal and line.seal not in seals:
            rejections['seal-mismatch'] += 1
            continue
        if stock <= 0 or not cabinet:
            rejections['no-certified-stock'] += 1
            continue
        reliability, checks = inspection_signal(card, line.zone)
        candidates.append(Candidate(line.line_id, card.key, part_no, cabinet, rated, stock,
                                    reliability, checks, card))
    candidates.sort(key=lambda c: (-c.reliability, -c.checks, c.record_key, c.cabinet))
    return tuple(candidates), dict(rejections)


def _fresh_remaining(candidates_by_line):
    remaining = {}
    for candidates in candidates_by_line.values():
        for candidate in candidates:
            remaining.setdefault(candidate.record_key, candidate.stock)
    return remaining


def _allocate(order, candidates_by_line, cabinet_scope=None, remaining=None):
    """Evidence-greedy allocation for every line within an optional cabinet set.

    Stock is consumed from a shared remaining map so one physical card can never
    be allocated more units than it holds across the whole order.
    """
    if remaining is None:
        remaining = _fresh_remaining(candidates_by_line)
    scope = frozenset(cabinet_scope) if cabinet_scope is not None else None
    allocations = []
    allocated_by_line = {line.line_id: 0 for line in order.lines}
    for line in order.lines:
        need = line.quantity
        for candidate in candidates_by_line.get(line.line_id, ()):
            if need <= 0:
                break
            if scope is not None and candidate.cabinet not in scope:
                continue
            available = remaining.get(candidate.record_key, candidate.stock)
            take = min(need, available)
            if take <= 0:
                continue
            remaining[candidate.record_key] = available - take
            need -= take
            allocated_by_line[line.line_id] += take
            allocations.append(Allocation(
                line.line_id, candidate.record_key, candidate.part_no, candidate.cabinet, take,
                candidate.rated_bar, round(candidate.rated_bar - line.pressure_bar, 3),
                candidate.reliability, candidate.checks))
    return tuple(allocations), allocated_by_line


def _summarize(scheme, allocations, order, policy, rationale=()):
    cabinet_units = Counter()
    cabinet_codes = defaultdict(list)
    cabinet_margin = {}
    evidence_units = 0.0
    units_total = 0
    used_checks = []
    for allocation in allocations:
        cabinet_units[allocation.cabinet] += allocation.quantity
        cabinet_codes[allocation.cabinet].append(allocation.part_no)
        previous = cabinet_margin.get(allocation.cabinet)
        cabinet_margin[allocation.cabinet] = (allocation.margin if previous is None
                                              else min(previous, allocation.margin))
        evidence_units += allocation.reliability * allocation.quantity
        units_total += allocation.quantity
        used_checks.append(allocation.checks)
    inspection_score = round(evidence_units / units_total, 6) if units_total else 0.0
    cabinet_count = len(cabinet_units)
    return Plan(scheme=scheme, allocations=allocations,
                cabinet_units=dict(cabinet_units),
                cabinet_codes={cab: tuple(sorted(set(codes))) for cab, codes in cabinet_codes.items()},
                cabinet_margin=cabinet_margin, inspection_score=inspection_score,
                min_checks=min(used_checks) if used_checks else None,
                utility=policy.utility(inspection_score, cabinet_count),
                cabinet_count=cabinet_count, rationale=tuple(rationale))


def _complete(order, allocated_by_line):
    return all(allocated_by_line[line.line_id] >= line.quantity for line in order.lines)


def _scope_plan(order, candidates_by_line, cabinets, scheme, policy, rationale):
    remaining = _fresh_remaining(candidates_by_line)
    allocations, allocated = _allocate(order, candidates_by_line, cabinets, remaining)
    if not _complete(order, allocated):
        return None
    return _summarize(scheme, allocations, order, policy, rationale)


def _plan_rank_key(plan):
    return (plan.utility, -plan.cabinet_count, plan.inspection_score, -len(plan.allocations))


def _best_single(order, candidates_by_line, policy):
    cabinets = sorted({candidate.cabinet for candidates in candidates_by_line.values()
                       for candidate in candidates})
    best = None
    for cabinet in cabinets:
        plan = _scope_plan(order, candidates_by_line, {cabinet}, SCHEME_SINGLE, policy,
                           ('one cabinet covers every line',
                            'fewer cabinet stops lets the repair crew depart earlier'))
        if plan is None or plan.cabinet_count != 1:
            continue
        if best is None or _plan_rank_key(plan) > _plan_rank_key(best):
            best = plan
    return best


def _best_pair(order, candidates_by_line, policy):
    cabinets = sorted({candidate.cabinet for candidates in candidates_by_line.values()
                       for candidate in candidates})
    cabinets = cabinets[:max(2, policy.max_cabinets * 4)]
    best = None
    for index, first in enumerate(cabinets):
        for second in cabinets[index + 1:]:
            plan = _scope_plan(order, candidates_by_line, {first, second}, SCHEME_SPLIT, policy,
                               ('two-cabinet split can use valves with stronger inspection records',))
            if plan is None or plan.cabinet_count != 2:
                continue
            if best is None or _plan_rank_key(plan) > _plan_rank_key(best):
                best = plan
    return best


def _minimal_cabinet_plan(order, candidates_by_line, policy):
    """Greedy cabinet set cover for the case where no single cabinet suffices."""
    cabinets = sorted({candidate.cabinet for candidates in candidates_by_line.values()
                       for candidate in candidates})
    remaining_demand = {line.line_id: line.quantity for line in order.lines}
    chosen = []
    while any(value > 0 for value in remaining_demand.values()):
        best_cabinet = None
        best_cover = -1
        for cabinet in cabinets:
            if cabinet in chosen:
                continue
            cover = 0
            for line in order.lines:
                available = sum(candidate.stock for candidate in candidates_by_line.get(line.line_id, ())
                                if candidate.cabinet == cabinet)
                cover += min(remaining_demand[line.line_id], available)
            if cover > best_cover or (cover == best_cover
                                      and (best_cabinet is None or cabinet < best_cabinet)):
                best_cover, best_cabinet = cover, cabinet
        if best_cabinet is None or best_cover <= 0:
            return None
        chosen.append(best_cabinet)
        for line in order.lines:
            available = sum(candidate.stock for candidate in candidates_by_line.get(line.line_id, ())
                            if candidate.cabinet == best_cabinet)
            remaining_demand[line.line_id] = max(0, remaining_demand[line.line_id] - available)
        if len(chosen) > policy.max_cabinets:
            return None
    plan = _scope_plan(order, candidates_by_line, set(chosen), SCHEME_MULTI, policy,
                       ('qualified stock across cabinets completes the order',))
    if plan is None:
        return None
    scheme = SCHEME_SPLIT if plan.cabinet_count == 2 else SCHEME_MULTI
    return replace(plan, scheme=scheme)


def _build_reports(order, qualified_by_line, rejection_totals, winner, allocated_override=None):
    if allocated_override is not None:
        allocated_by_line = dict(allocated_override)
    else:
        allocated_by_line = {line.line_id: 0 for line in order.lines}
        if winner is not None:
            for allocation in winner.allocations:
                allocated_by_line[allocation.line_id] += allocation.quantity
    reports = []
    for line in order.lines:
        candidates = qualified_by_line[line.line_id]
        cabinet_stock = Counter()
        for candidate in candidates:
            cabinet_stock[candidate.cabinet] += candidate.stock
        qualified_units = sum(candidate.stock for candidate in candidates)
        line_codes = {code: count for (line_id, code), count in rejection_totals.items()
                      if line_id == line.line_id}
        allocated = allocated_by_line[line.line_id]
        reports.append(LineReport(
            line.line_id, line.quantity, qualified_units, allocated,
            max(0, line.quantity - allocated),
            dict(cabinet_stock), line_codes))
    return tuple(reports)


def solve_order(order, candidates_by_line, policy=None):
    """Plan a parsed order from per-line cards (gate-admitted or raw)."""
    policy = policy or Policy.parse({})
    rejection_counts = Counter()
    tagged = Counter()
    qualified_by_line = {}
    for line in order.lines:
        qualified, rejections = qualify_line(line, candidates_by_line.get(line.line_id, ()))
        qualified_by_line[line.line_id] = qualified
        for code, count in rejections.items():
            rejection_counts[code] += count
            tagged[(line.line_id, code)] += count

    considered = sum(len(candidates) for candidates in qualified_by_line.values())
    single = _best_single(order, qualified_by_line, policy)

    if single is not None:
        pair = _best_pair(order, qualified_by_line, policy)
        candidates_plans = [single] + ([pair] if pair is not None else [])
        chosen_source = max(candidates_plans, key=_plan_rank_key)
        # A configured materiality floor can veto the split upgrade when the
        # inspection gain is too small to justify opening a second cabinet.
        if (chosen_source.scheme == SCHEME_SPLIT and pair is not None
                and pair.inspection_score - single.inspection_score < policy.evidence_gain_floor):
            chosen_source = single
        if chosen_source is single:
            reason = REASON_SINGLE_CHOSEN
            suffix = (REASON_SINGLE_CHOSEN,)
        else:
            reason = REASON_SPLIT_CHOSEN
            suffix = (REASON_SPLIT_CHOSEN,)
        winner = replace(chosen_source, selected=True,
                         rationale=tuple(dict.fromkeys((*chosen_source.rationale, *suffix))))
        plans = tuple(replace(plan, selected=plan.allocations == winner.allocations)
                      for plan in candidates_plans)
        comparison = {'decision': reason,
                      'single_utility': single.utility,
                      'split_utility': pair.utility if pair else None,
                      'single_inspection': single.inspection_score,
                      'split_inspection': pair.inspection_score if pair else None,
                      'evidence_gain': (round(pair.inspection_score - single.inspection_score, 6)
                                        if pair else None),
                      'policy': policy.as_dict()}
        reports = _build_reports(order, qualified_by_line, tagged, winner)
        used_pairs = {(a.line_id, a.record_key) for a in winner.allocations}
        alternative = considered - len(used_pairs)
        return Decision(STATUS_ISSUED, reason, reports, plans, winner, dict(rejection_counts),
                         considered, max(0, alternative), policy, comparison)

    # No single cabinet covers the whole order: two cabinets first, then more.
    pair = _best_pair(order, qualified_by_line, policy)
    multi = pair or _minimal_cabinet_plan(order, qualified_by_line, policy)
    if multi is not None:
        reason = REASON_MULTI_CHOSEN
        # This branch is forced by insufficient single-cabinet coverage, not the
        # optional one-vs-two trade-off, so label the scheme multi-cabinet even
        # when exactly two cabinets carry the pieces.
        multi = replace(multi, scheme=SCHEME_MULTI)
        winner = replace(multi, selected=True,
                         rationale=tuple(dict.fromkeys((*multi.rationale, reason))))
        plans = (replace(multi, selected=True),)
        comparison = {'decision': reason, 'policy': policy.as_dict()}
        reports = _build_reports(order, qualified_by_line, tagged, winner)
        used_pairs = {(a.line_id, a.record_key) for a in winner.allocations}
        alternative = considered - len(used_pairs)
        return Decision(STATUS_ISSUED, reason, reports, plans, winner, dict(rejection_counts),
                        considered, max(0, alternative), policy, comparison)

    # No complete plan exists: still report a best-effort allocation so the
    # manual desk sees exactly which lines are short and by how many pieces.
    _best_effort, best_effort_by_line = _allocate(order, qualified_by_line)
    reports = _build_reports(order, qualified_by_line, tagged, None,
                             allocated_override=best_effort_by_line)
    return Decision(STATUS_MANUAL, REASON_SHORTFALL, reports, (), None, dict(rejection_counts),
                    considered, considered, policy, {'decision': REASON_SHORTFALL,
                                                      'policy': policy.as_dict()})


def plan_requisition(lines, records, *, at=None, config=None, policy_overrides=None):
    """Self-contained entry point for tests and direct use.

    ``lines`` may be :class:`LineSpec` instances or raw line dictionaries;
    ``records`` are :class:`valvebench.domain.FittingCard` cards from the
    catalog. Liveness is applied only when ``at`` is supplied.
    """
    if isinstance(lines, RequisitionOrder):
        order = lines
    else:
        parsed_lines = tuple(row if isinstance(row, LineSpec) else LineSpec.parse(row, index)
                             for index, row in enumerate(lines, 1))
        order = RequisitionOrder('', parsed_lines, dict(policy_overrides or {}), {})
    policy = Policy.parse(config or {}, policy_overrides or order.policy_overrides)
    by_line = {line.line_id: tuple(records) for line in order.lines}
    return solve_order(order, by_line, policy)
