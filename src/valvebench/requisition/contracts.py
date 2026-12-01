"""Contracts for multi-item emergency repair requisitions.

A requisition carries one or more *line requirements* (each with its own
interface profile, certified pressure, gasket family and piece count) and the
planner turns the full qualified catalog into cabinet-level pickup plans.
"""

from dataclasses import dataclass, field
from ..domain import InputError, bounded_range, integer, number, wording


LINE_CEILING = 50
QUANTITY_MAX = 1000
PRESSURE_MAX = 200


@dataclass(frozen=True)
class LineSpec:
    line_id: str
    text: str
    fit: str
    pressure_bar: float
    seal: str
    quantity: int
    zone: str
    range: list | None = None

    @classmethod
    def parse(cls, row, index):
        if not isinstance(row, dict):
            raise InputError(f'requisition line {index}: expected object')
        spec = dict(row)
        nested = row.get('context') or row.get('spec') or row.get('requirements')
        if isinstance(nested, dict):
            # Flat keys on the line win over the nested context so a compact
            # {"fit": ..., "quantity": ...} line and the existing retrieval
            # context shape both work.
            spec = {**nested, **{key: value for key, value in row.items()
                                 if key not in ('context', 'spec', 'requirements')}}
        line_id = wording(row.get('id', row.get('line_id', row.get('line', f'L{index}'))),
                         'line id', 80)
        text = wording(row.get('text', row.get('query', '')), 'line text', 600)
        fit = wording(spec.get('fit', spec.get('profile', spec.get('interface', ''))),
                      'interface profile', 80)
        pressure = number(spec.get('pressure_bar', spec.get('pressure', 0)),
                           'line pressure bar', 0, PRESSURE_MAX)
        seal = wording(spec.get('seal', spec.get('gasket', '')), 'gasket family', 80)
        quantity = integer(spec.get('quantity', spec.get('qty', spec.get('units',
                                   spec.get('count', spec.get('demand', spec.get('amount',
                                                                                  spec.get('pieces', 1))))))),
                            'line quantity', 1, QUANTITY_MAX)
        zone = wording(spec.get('zone', ''), 'line zone', 64)
        requested_range = spec.get('range')
        if requested_range is not None:
            requested_range = bounded_range(requested_range, 'line working range', -10, PRESSURE_MAX)
        return cls(line_id, text, fit, pressure, seal, quantity, zone, requested_range)

    @property
    def total_units(self):
        return self.quantity


@dataclass(frozen=True)
class RequisitionOrder:
    order_id: str
    lines: tuple[LineSpec, ...]
    policy_overrides: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    @classmethod
    def parse(cls, raw):
        if not isinstance(raw, dict):
            raise InputError('requisition: expected request object')
        envelope = raw
        for wrapper in ('order', 'requisition', 'work_order', 'pick_list'):
            candidate = raw.get(wrapper)
            if isinstance(candidate, dict):
                envelope = candidate
                break
        lines_raw = envelope.get('lines', envelope.get('items', raw.get('lines', raw.get('items'))))
        context = raw.get('context') if envelope is raw else envelope.get('context', raw.get('context'))
        if (not isinstance(lines_raw, list) or not lines_raw) and isinstance(context, dict):
            lines_raw = context.get('lines', context.get('items'))
        if (not isinstance(lines_raw, list) or not lines_raw) and isinstance(context, list):
            lines_raw = context
        if not isinstance(lines_raw, list) or not lines_raw:
            raise InputError('requisition requires a non-empty lines list')
        if len(lines_raw) > LINE_CEILING:
            raise InputError(f'requisition supports at most {LINE_CEILING} lines')
        lines = tuple(LineSpec.parse(row, index) for index, row in enumerate(lines_raw, 1))
        ids = [line.line_id for line in lines]
        if len(set(ids)) != len(ids):
            raise InputError('requisition line ids must be unique')
        order_id = wording(envelope.get('order_id', envelope.get('id', raw.get('order_id', ''))),
                           'requisition id', 80)
        policy = envelope.get('policy', raw.get('policy', {}))
        if policy is None:
            policy = {}
        if not isinstance(policy, dict):
            raise InputError('requisition policy must be an object')
        return cls(order_id, lines, dict(policy), raw)

    @property
    def requested_units(self):
        return sum(line.quantity for line in self.lines)


@dataclass(frozen=True)
class Policy:
    """Trade-off between cabinet stops (departure speed) and inspection strength."""

    evidence_weight: float = 0.7
    departure_weight: float = 0.3
    stop_cost: float = 0.35
    evidence_gain_floor: float = 0.0
    max_cabinets: int = 8

    @classmethod
    def parse(cls, section, overrides=None):
        values = dict(section or {})
        if overrides:
            values.update({key: value for key, value in overrides.items() if value is not None})
        if not isinstance(values, dict):
            raise InputError('requisition policy must be an object')
        evidence_weight = number(values.get('evidence_weight', cls.evidence_weight),
                                 'evidence weight', 0, 10)
        departure_weight = number(values.get('departure_weight', cls.departure_weight),
                                  'departure weight', 0, 10)
        if evidence_weight + departure_weight <= 0:
            raise InputError('requisition policy needs a positive weight')
        total = evidence_weight + departure_weight
        stop_cost = number(values.get('stop_cost', cls.stop_cost), 'cabinet stop cost', 0, 1)
        gain_floor = number(values.get('evidence_gain_floor', cls.evidence_gain_floor),
                            'evidence gain floor', -1, 1)
        max_cabinets = integer(values.get('max_cabinets', cls.max_cabinets),
                               'maximum planned cabinets', 1, 20)
        return cls(round(evidence_weight / total, 6), round(departure_weight / total, 6),
                   stop_cost, gain_floor, max_cabinets)

    def departure_score(self, cabinet_count):
        if cabinet_count <= 1:
            return 1.0
        return max(0.0, 1.0 - self.stop_cost * (cabinet_count - 1))

    def utility(self, inspection_score, cabinet_count):
        return round(self.evidence_weight * inspection_score
                     + self.departure_weight * self.departure_score(cabinet_count), 6)

    def as_dict(self):
        return {'evidence_weight': self.evidence_weight,
                'departure_weight': self.departure_weight,
                'stop_cost': self.stop_cost,
                'evidence_gain_floor': self.evidence_gain_floor,
                'max_cabinets': self.max_cabinets}
