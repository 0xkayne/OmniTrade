# Intent-level states. See docs/developer-guide/design/base-state-machine.md
INTENT_STATES = [
    ("PENDING", "Intent created, not yet processed"),
    ("VALIDATED", "Passed validation, about to execute"),
    ("EXECUTING", "Orders being sent/polled"),
    ("EXECUTE_TIMEOUT", "Execution deadline elapsed; reconcile possible exposure"),
    ("ALL_FILLED", "All legs filled — terminal"),
    ("PARTIAL_FILLED", "Some legs filled, some failed — entering reconciliation"),
    ("ROLLING_BACK", "Reverse orders being sent for filled legs"),
    ("ROLLED_BACK", "Compensation succeeded — terminal"),
    ("ROLLED_BACK_FAILED", "Unresolved execution or compensation — terminal, blocks further Intents"),
    ("RESOLVED_MANUAL", "Operator-acknowledged after ROLLED_BACK_FAILED — terminal, not blocking"),
    ("REJECTED", "Plan or validation rejected before any orders — terminal"),
    ("RESIDUAL_DUST", "Confirmed spot close retains untradeable owned inventory"),
    ("DRY_RUN", "Preview completed without any orders — terminal"),
]

TERMINAL_STATES = {
    "ALL_FILLED",
    "ROLLED_BACK",
    "ROLLED_BACK_FAILED",
    "RESOLVED_MANUAL",
    "REJECTED",
    "DRY_RUN",
    "RESIDUAL_DUST",
}
BLOCKING_STATE = "ROLLED_BACK_FAILED"  # also referred to as NEEDS_MANUAL

# Leg-level states
LEG_STATES = [
    ("PENDING_SEND", "Leg created, not yet sent"),
    ("SENT", "Order sent, awaiting fill"),
    ("UNKNOWN", "Submission or fill status is ambiguous; query before any further action"),
    ("FILLED", "Fully filled"),
    ("RESIDUAL_DUST", "Known normal spot close retains untradeable owned inventory"),
    ("PARTIAL_FILLED", "Partially filled"),
    ("REJECTED", "Order rejected by venue"),
    ("TIMEOUT", "Fill polling timed out"),
    ("CANCELLED", "Canceled before fill"),
    ("COMPENSATING", "Reverse order in flight to flatten this leg"),
    ("COMPENSATED", "Reverse order filled"),
    ("COMPENSATION_FAILED", "Reverse order failed"),
]

# Transition table: from_state -> set of allowed to_state values
_TRANSITIONS: dict[str, set[str]] = {
    "PENDING": {"VALIDATED", "REJECTED", "DRY_RUN", "RESIDUAL_DUST", "ROLLING_BACK", "ROLLED_BACK_FAILED"},
    "VALIDATED": {"EXECUTING", "REJECTED", "ROLLING_BACK", "ROLLED_BACK_FAILED"},
    "EXECUTING": {
        "ALL_FILLED",
        "RESIDUAL_DUST",
        "PARTIAL_FILLED",
        "EXECUTE_TIMEOUT",
        "ROLLING_BACK",
        "ROLLED_BACK_FAILED",
    },
    "PARTIAL_FILLED": {"ROLLING_BACK", "ALL_FILLED", "RESIDUAL_DUST", "ROLLED_BACK_FAILED"},
    "EXECUTE_TIMEOUT": {"ROLLING_BACK", "ALL_FILLED", "RESIDUAL_DUST", "ROLLED_BACK_FAILED"},
    "ROLLING_BACK": {"ROLLED_BACK", "ROLLED_BACK_FAILED"},
    # Terminal states — most have no outgoing transitions:
    "ALL_FILLED": set(),
    "RESIDUAL_DUST": set(),
    "ROLLED_BACK": set(),
    # ROLLED_BACK_FAILED is terminal but blocking; the operator can ack it via
    # `omnitrade-quant onefill ack` transitions to RESOLVED_MANUAL and unblocks the system.
    "ROLLED_BACK_FAILED": {"RESOLVED_MANUAL"},
    "RESOLVED_MANUAL": set(),
    "REJECTED": set(),
    "DRY_RUN": set(),
}


def is_valid_transition(from_state: str, to_state: str) -> bool:
    """Check whether the state machine allows this transition."""
    valid_targets = _TRANSITIONS.get(from_state)
    if valid_targets is None:
        raise ValueError(f"Unknown from_state: {from_state!r}")
    return to_state in valid_targets
