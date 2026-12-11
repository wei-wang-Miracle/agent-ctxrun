import pytest

from core.execution import (
    CompletionScope,
    CoordinationPhase,
    InterventionAction,
    parse_intervention_action,
)


def test_intervention_action_parser_accepts_only_known_actions():
    assert parse_intervention_action('{"action":"stage_pause"}') is InterventionAction.STAGE_PAUSE

    with pytest.raises(ValueError, match="action"):
        parse_intervention_action('{"action":"resume_now"}')


def test_completion_scopes_and_coordination_phases_are_persistable_values():
    assert CompletionScope.GOAL_DELIVERY.value == "goal_delivery"
    assert CompletionScope.STAGE_DELIVERY.value == "stage_delivery"
    assert CompletionScope.CONTROL_ACTION.value == "control_action"

    assert CoordinationPhase.NONE.value == "none"
    assert CoordinationPhase.PENDING_INTENT.value == "pending_intent"
    assert CoordinationPhase.WAITING_HANDOVER.value == "waiting_handover"
    assert CoordinationPhase.EXECUTING.value == "executing"
    assert CoordinationPhase.COMPLETED_CONTROL.value == "completed_control"
