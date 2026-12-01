"""Multi-item emergency repair requisition planning (M7).

Public entry points:

* :func:`run_requisition` (alias :func:`issue_requisition`) - full desk workflow
  (intake, gate, planning, sealed receipt and ledger persistence), used by
  ``ValveDesk.requisition`` (also aliased ``create_requisition``);
* :func:`plan_requisition` / :func:`solve_order` - planner over catalog cards;
* :func:`parse_order` - validate and normalize a requisition request body;
* :class:`~valvebench.requisition.planner.Decision` and
  :class:`~valvebench.requisition.contracts.Policy` for direct use.
"""

from .contracts import LineSpec, Policy, RequisitionOrder
from .planner import (Allocation, Candidate, Decision, LineReport, Plan,
                      plan_requisition, solve_order)
from .service import is_requisition_body, issue_requisition, run_requisition

plan_order = solve_order

__all__ = ['LineSpec', 'Policy', 'RequisitionOrder', 'Allocation', 'Candidate',
           'Decision', 'LineReport', 'Plan', 'plan_requisition', 'solve_order',
           'plan_order', 'is_requisition_body', 'run_requisition',
           'issue_requisition']
