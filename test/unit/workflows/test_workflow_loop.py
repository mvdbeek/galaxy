import json
from textwrap import indent
from typing import Any

import pytest

from galaxy import model
from galaxy.exceptions import (
    ConfigDoesNotAllowException,
    RequestParameterInvalidException,
)
from galaxy.schema.invocation import FailureReason
from galaxy.tools.parameters.workflow_utils import NO_REPLACEMENT
from galaxy.workflow import modules
from galaxy.workflow.loop import (
    check_feedback,
    copy_invocation_request,
    iteration_outputs,
    next_iteration_inputs,
    parse_loop,
    validate_loop_request,
    validate_workflow_loops,
    WorkflowLoop,
)
from .workflow_support import (
    expression_json_hda,
    format2_to_model,
)

# Adds 1 to i1; i2 is an input of the body that the loop step leaves unconnected.
ADD_ONE_BODY = """
class: GalaxyWorkflow
inputs:
  i1: int
  i2: int
outputs:
  o1:
    outputSource: add/sum
steps:
  add:
    tool_id: expression_add_int
    in:
      a: i1
"""

COLLECTION_BODY = """
class: GalaxyWorkflow
inputs:
  i1:
    type: collection
    collection_type: list
outputs:
  o1:
    outputSource: sort/output
steps:
  sort:
    tool_id: __SORTLIST__
    in:
      input: i1
"""

COLLECTION_INPUT = "{type: collection, collection_type: list}"


def loop_workflow(
    loop: dict[str, Any] | None = None,
    when: str | None = "$(inputs.i1 < 10)",
    body: str = ADD_ONE_BODY,
    input_type: str = "int",
    output_method: str | None = None,
    step_in: str = "i1: i1",
) -> str:
    """A Format 2 workflow whose step ``loop`` runs ``body`` in a loop; by default o1 feeds i1.

    ``step_in`` is the Format 2 ``in`` of the loop step.
    """
    fields: dict[str, Any] = {"loop": loop if loop is not None else {"i1": "o1"}}
    if when is not None:
        fields["when"] = when
    if output_method is not None:
        fields["outputMethod"] = output_method
    step_fields = "\n".join(f"{key}: {json.dumps(value)}" for key, value in fields.items())
    return f"""
class: GalaxyWorkflow
inputs:
  i1: {input_type}
outputs:
  o1:
    outputSource: loop/o1
steps:
  loop:
    in:
{indent(step_in, " " * 6)}
{indent(step_fields, " " * 4)}
    run:
{indent(body, " " * 6)}
"""


def loop_model(**kwds) -> model.Workflow:
    return format2_to_model(loop_workflow(**kwds))


def assert_refused(workflow: model.Workflow, message: str, enabled: bool = True) -> None:
    with pytest.raises(RequestParameterInvalidException) as exc_info:
        validate_workflow_loops(workflow, enabled)
    assert message in str(exc_info.value)


def test_valid_loop():
    validate_workflow_loops(loop_model(), True)


def test_workflow_without_loop_does_not_need_the_feature():
    workflow = loop_model()
    workflow.steps[1].loop = None
    validate_workflow_loops(workflow, False)


def test_loop_refused_when_feature_is_off():
    with pytest.raises(ConfigDoesNotAllowException) as exc_info:
        validate_workflow_loops(loop_model(), False)
    assert "workflow loops are not enabled" in str(exc_info.value)


def test_loop_step_input_default_and_value_from():
    # CWL v1.3: evaluated once, for the first iteration.
    workflow = loop_model(step_in="i1:\n  default: 5\n  valueFrom: $(self + 1)")
    step_input = workflow.steps[1].inputs_by_name["i1"]
    assert (step_input.default_value, step_input.value_from) == (5, "$(self + 1)")
    validate_workflow_loops(workflow, True)


def test_loop_step_input_default_on_dataset_input_refused():
    workflow = loop_model(
        step_in="i1:\n  default:\n    class: File\n    location: https://example.org/1.bed",
        body=COLLECTION_BODY,
        when="$(true)",
    )
    assert_refused(workflow, "a default on input 'i1' of a loop step, a dataset or collection input, is not supported")


def test_loop_step_input_value_from_on_input_not_of_subworkflow_refused():
    workflow = loop_model(
        step_in="i1: i1\nlimit:\n  default: 1\n  valueFrom: $(self + 9)", when="$(inputs.i1 < inputs.limit)"
    )
    assert_refused(
        workflow,
        "a valueFrom (value_from) on input 'limit' of a loop step, which is not an input of the subworkflow, "
        "is not supported yet",
    )


def test_loop_when_may_use_inputs_with_a_default_or_value_from():
    for step_in in ("i1: i1\ni2:\n  default: 3", "i1: i1\ni2:\n  valueFrom: $(3)"):
        validate_workflow_loops(loop_model(step_in=step_in, when="$(inputs.i1 < inputs.i2)"), True)
    # A null default leaves the input without a value.
    assert_refused(
        loop_model(step_in="i1: i1\ni2:\n  default: null", when="$(inputs.i1 < inputs.i2)"),
        "uses input 'i2', which is not connected",
    )


def test_loop_needs_when():
    assert_refused(loop_model(when=None), "needs a 'when' expression")


def test_loop_when_must_use_connected_inputs():
    assert_refused(loop_model(when="$(inputs.i2 < 10)"), "uses input 'i2', which is not connected")
    assert_refused(loop_model(when='$(inputs["i2"] < 10)'), "uses input 'i2', which is not connected")


def test_loop_only_on_subworkflow_step():
    # gxformat2 keeps a loop on any step, as CWL allows.
    body = ADD_ONE_BODY + "    when: $(true)\n    loop:\n      a: sum\n"
    assert_refused(loop_model(body=body), "a loop is only allowed on a subworkflow step")


def test_loop_input_must_be_a_subworkflow_input():
    assert_refused(loop_model(loop={"missing": "o1"}), "loop input 'missing' is not an input of the subworkflow")


def test_loop_output_source_must_be_a_subworkflow_output():
    assert_refused(
        loop_model(loop={"i1": "missing"}),
        "the outputSource (output_source) of loop input 'i1' names 'missing', which is not an output of the subworkflow",
    )


def test_loop_output_source_may_be_an_unlabelled_output():
    # Every output of a Format 2 workflow has a label; the editor leaves one out.
    workflow = loop_model()
    loop_step = workflow.steps[1]
    assert loop_step.subworkflow
    loop_step.subworkflow.steps[2].workflow_outputs[0].label = None
    loop_step.loop = {"inputs": {"i1": {"output_source": "2:sum"}}}
    validate_workflow_loops(workflow, True)
    loop_step.loop = {"inputs": {"i1": {"output_source": "o1"}}}
    assert_refused(
        workflow,
        "the outputSource (output_source) of loop input 'i1' names 'o1', which is not an output of the subworkflow",
    )


def test_loop_all_iterations():
    validate_workflow_loops(loop_model(output_method="all_iterations"), True)


def _body_with_o2(o2_steps: str, o2_source: str, inputs: str = "") -> str:
    """ADD_ONE_BODY plus an output o2 fed from ``o2_source``."""
    return f"""
class: GalaxyWorkflow
inputs:
  i1: int
  i2: int
{inputs}
outputs:
  o1:
    outputSource: add/sum
  o2:
    outputSource: {o2_source}
steps:
  add:
    tool_id: expression_add_int
    in:
      a: i1
{o2_steps}
"""


PARAMETER_PASSTHROUGH = _body_with_o2("", "i3", inputs="  i3: int")

NESTED_PARAMETER = _body_with_o2(
    """  nested:
    in:
      x: i1
    run:
      class: GalaxyWorkflow
      inputs:
        x: int
      outputs:
        x:
          outputSource: x
      steps: {}
""",
    "nested/x",
)

PICKED_PARAMETER = _body_with_o2(
    """  pick:
    type: pick_value
    state:
      mode: first_non_null
    in:
      input_0: i1
""",
    "pick/output",
)


@pytest.mark.parametrize("body", [PARAMETER_PASSTHROUGH, NESTED_PARAMETER, PICKED_PARAMETER])
def test_loop_all_iterations_of_parameter_output_refused(body):
    workflow = loop_model(output_method="all_iterations", body=body)
    assert_refused(workflow, "output 'o2' is a parameter; collecting parameters of all iterations is not supported yet")


def test_loop_needs_feedback():
    assert_refused(loop_model(loop={}), "Invalid loop definition")


def test_loop_unknown_key_refused():
    with pytest.raises(RequestParameterInvalidException):
        parse_loop({"inputs": {"i1": {"output_source": "o1", "source": "o2"}}})


def test_loop_input_needs_a_value():
    with pytest.raises(RequestParameterInvalidException) as exc_info:
        parse_loop({"inputs": {"i1": {}}})
    assert "needs outputSource (output_source), default or valueFrom (value_from)" in str(exc_info.value)


def test_loop_value_from_without_output_source():
    validate_workflow_loops(loop_model(loop={"i1": {"valueFrom": "$(inputs.i1 + 1)"}}), True)


def test_loop_value_from_must_use_connected_inputs():
    # The first value_from sees the first iteration's inputs, which hold only connected inputs.
    for value_from in ("$(inputs.i2 + 1)", '$(inputs["i2"])'):
        assert_refused(
            loop_model(loop={"i1": {"valueFrom": value_from}}),
            "the valueFrom (value_from) of loop input 'i1' uses input 'i2', which is not connected",
        )


def test_loop_value_from_of_unconnected_input_may_not_read_itself():
    loop = {"i2": {"valueFrom": "$(inputs.i2 + 1)"}, "i1": "o1"}
    assert_refused(
        loop_model(loop=loop), "the valueFrom (value_from) of loop input 'i2' uses input 'i2', which is not connected"
    )


def test_loop_value_from_must_parse():
    assert_refused(loop_model(loop={"i1": {"valueFrom": "$(inputs.i1 + 1"}}), "loop input 'i1'")


def test_loop_default_must_match_parameter_type():
    for default in (5, -1):
        validate_workflow_loops(loop_model(loop={"i1": {"outputSource": "o1", "default": default}}), True)
    wrong_defaults: list[Any] = ["five", 1.5, True]
    for wrong_default in wrong_defaults:
        assert_refused(
            loop_model(loop={"i1": {"outputSource": "o1", "default": wrong_default}}),
            "of loop input 'i1' is not a valid integer value",
        )


def test_loop_default_for_dataset_input_refused():
    workflow = loop_model(loop={"i1": {"outputSource": "o1", "default": 5}}, body=COLLECTION_BODY)
    assert_refused(workflow, "a default for loop input 'i1', a dataset or collection input, is not supported")


def test_map_over_loop_step_refused():
    assert_refused(loop_model(input_type=COLLECTION_INPUT), "mapping over a loop step is not supported")


def test_map_over_subworkflow_containing_loop_refused():
    workflow = format2_to_model(f"""
class: GalaxyWorkflow
inputs:
  i1: {COLLECTION_INPUT}
steps:
  outer:
    in:
      i1: i1
    run:
{indent(loop_workflow(), " " * 6)}
""")
    assert_refused(workflow, "mapping over a subworkflow that contains a loop is not supported")


def nested_loops(depth: int) -> str:
    body = ADD_ONE_BODY
    for _ in range(depth):
        body = loop_workflow(body=body)
    return body


def test_loop_nesting_depth():
    validate_workflow_loops(format2_to_model(nested_loops(4)), True)
    assert_refused(format2_to_model(nested_loops(5)), "nested at most 4 deep")


def test_copy_invocation_request_restarts_inner_loop():
    workflow = format2_to_model(nested_loops(2))
    outer_step = workflow.steps[1]
    assert outer_step.subworkflow
    inner_step = outer_step.subworkflow.steps[1]
    template = model.WorkflowInvocation()
    template.history = model.History()
    template.workflow = outer_step.subworkflow
    template.input_parameters = [model.WorkflowRequestInputParameter(name="use_cached_job", value="false", type="meta")]
    template.step_states = [model.WorkflowRequestStepState(workflow_step=inner_step, value={"a": 1})]
    for iteration in range(3):
        inner_invocation = model.WorkflowInvocation()
        inner_invocation.workflow_id = 7 + iteration
        template.attach_subworkflow_invocation_for_step(inner_step, inner_invocation).iteration = iteration

    copy = copy_invocation_request(template)

    assert copy.state == model.WorkflowInvocation.states.NEW
    assert copy.uuid != template.uuid
    assert copy.history is template.history
    assert copy.workflow is template.workflow
    assert [(p.name, p.value, p.type) for p in copy.input_parameters] == [("use_cached_job", "false", "meta")]
    assert copy.step_states[0].workflow_step is inner_step
    assert copy.step_states[0].value == {"a": 1}
    assert copy.step_states[0].value is not template.step_states[0].value
    # Only the first iteration of the inner loop is copied, so the inner loop starts again.
    assert [association.iteration for association in copy.subworkflow_invocations] == [0]
    inner_copy = copy.subworkflow_invocations[0].subworkflow_invocation
    assert inner_copy is not template.subworkflow_invocations[0].subworkflow_invocation
    assert inner_copy.state == model.WorkflowInvocation.states.NEW


def _list(identifiers: list[str]) -> model.HistoryDatasetCollectionAssociation:
    collection = model.DatasetCollection(collection_type="list")
    for identifier in identifiers:
        hda = model.HistoryDatasetAssociation(create_dataset=True, flush=False)
        model.DatasetCollectionElement(collection=collection, element=hda, element_identifier=identifier)
    return model.HistoryDatasetCollectionAssociation(collection=collection)


def _loop_step(body: str = ADD_ONE_BODY, loop: dict[str, Any] | None = None) -> tuple[model.WorkflowStep, WorkflowLoop]:
    step = loop_model(body=body, loop=loop).steps[1]
    return step, parse_loop(step.loop)


def _no_value_from(expression: str, inputs: dict[str, Any], value: Any) -> Any:
    raise AssertionError("no value_from in this loop")


def _next_inputs(
    rule: dict[str, Any] | str,
    previous_inputs: dict[str, Any],
    previous_outputs: dict[str, Any],
    evaluate=_no_value_from,
):
    step, loop = _loop_step(loop={"i1": rule})
    return next_iteration_inputs(step, loop, previous_inputs, previous_outputs, evaluate)


def test_next_iteration_inputs_feed_back_looped_inputs_only():
    assert _next_inputs("o1", {"i1": 1, "i2": 5}, {"o1": 2}) == {"i1": 2, "i2": 5}


def test_next_iteration_inputs_pass_skipped_output_on():
    assert _next_inputs("o1", {"i1": 1}, {"o1": NO_REPLACEMENT})["i1"] is NO_REPLACEMENT


def test_next_iteration_inputs_missing_output_fails():
    with pytest.raises(modules.FailWorkflowEvaluation) as exc_info:
        _next_inputs("o1", {"i1": 1}, {})
    assert exc_info.value.why.reason == FailureReason.output_not_found


def test_default_replaces_null_or_skipped_feedback(tmp_path):
    skipped = expression_json_hda(tmp_path / "skipped.json", "null")
    for fed_back in (None, NO_REPLACEMENT, skipped):
        assert _next_inputs({"outputSource": "o1", "default": 5}, {"i1": 1}, {"o1": fed_back})["i1"] == 5
    assert _next_inputs({"outputSource": "o1", "default": 5}, {"i1": 1}, {"o1": 0})["i1"] == 0


def test_value_from_sees_previous_inputs_and_value_after_default():
    calls = []

    def evaluate(expression: str, inputs: dict[str, Any], value: Any) -> Any:
        calls.append((expression, inputs, value))
        return 42

    rule = {"outputSource": "o1", "default": 5, "valueFrom": "$(self + inputs.i1)"}
    assert _next_inputs(rule, {"i1": 1, "i2": 7}, {"o1": None}, evaluate)["i1"] == 42
    # CWL v1.3 LoopInput: default first, then valueFrom with self and the previous iteration's inputs.
    assert calls == [("$(self + inputs.i1)", {"i1": 1, "i2": 7}, 5)]


def test_value_from_without_output_source_gets_null_self():
    calls = []

    def evaluate(expression: str, inputs: dict[str, Any], value: Any) -> Any:
        calls.append(value)
        return 2

    assert _next_inputs({"valueFrom": "$(inputs.i1 + 1)"}, {"i1": 1}, {}, evaluate)["i1"] == 2
    assert calls == [None]


def test_iteration_outputs_read_recorded_outputs():
    step, _ = _loop_step()
    assert step.subworkflow
    workflow_output = step.subworkflow.steps[2].workflow_outputs[0]
    iteration = model.WorkflowInvocation()
    iteration.add_output(workflow_output, workflow_output.workflow_step, {"__class__": "NoReplacement"})
    assert iteration_outputs(iteration) == {"o1": NO_REPLACEMENT}


def _feedback_failure(first: Any, fed_back: Any) -> str:
    step, loop = _loop_step(COLLECTION_BODY)
    with pytest.raises(modules.FailWorkflowEvaluation) as exc_info:
        check_feedback(step, loop, {"i1": first}, {"i1": fed_back})
    assert exc_info.value.why.reason == FailureReason.loop_failed
    return exc_info.value.why.model_dump()["details"]


def test_fed_back_collection_keeps_identifiers_and_order():
    step, loop = _loop_step(COLLECTION_BODY)
    check_feedback(step, loop, {"i1": _list(["a", "b"])}, {"i1": _list(["a", "b"])})
    message = "Loop input 'i1' must keep its collection type, element identifiers and their order."
    assert _feedback_failure(_list(["a", "b"]), _list(["b", "a"])) == message
    assert _feedback_failure(_list(["a", "b"]), _list(["a", "c"])) == message
    assert _feedback_failure(_list(["a", "b"]), _list(["a"])) == message


def test_fed_back_collection_must_stay_a_collection():
    hda = model.HistoryDatasetAssociation(create_dataset=True, flush=False)
    assert _feedback_failure(_list(["a"]), hda) == "Loop input 'i1' takes a dataset collection, output 'o1' is not one."


def test_fed_back_dataset_must_not_become_a_collection():
    step, loop = _loop_step()
    with pytest.raises(modules.FailWorkflowEvaluation) as exc_info:
        check_feedback(step, loop, {"i1": 1}, {"i1": _list(["a"])})
    assert exc_info.value.why.model_dump()["details"] == (
        "Loop input 'i1' does not take a dataset collection, output 'o1' is one."
    )


def test_skipped_feedback_is_not_checked():
    step, loop = _loop_step(COLLECTION_BODY)
    check_feedback(step, loop, {"i1": _list(["a"])}, {"i1": NO_REPLACEMENT})


def test_run_request_refuses_collection_mapping_over_loop_step():
    # The connected input expects a list, as does the loop body, so the workflow saves.
    workflow = loop_model(body=COLLECTION_BODY, input_type=COLLECTION_INPUT)
    validate_workflow_loops(workflow, True)
    nested = model.DatasetCollection(collection_type="list:list")
    model.DatasetCollectionElement(collection=nested, element=_list(["a"]).collection, element_identifier="outer")
    input_step = workflow.steps[0]
    with pytest.raises(RequestParameterInvalidException) as exc_info:
        validate_loop_request(workflow, {input_step.id: model.HistoryDatasetCollectionAssociation(collection=nested)})
    assert "mapping over a loop step is not supported" in str(exc_info.value)
    validate_loop_request(workflow, {input_step.id: _list(["a"])})


def _body_with_outputs(count: int) -> str:
    """A body whose outputs o1 to o<count> each add 1 to i1."""
    outputs = "".join(f"  o{n}:\n    outputSource: add{n}/sum\n" for n in range(1, count + 1))
    steps = "".join(f"  add{n}:\n    tool_id: expression_add_int\n    in:\n      a: i1\n" for n in range(1, count + 1))
    return f"""
class: GalaxyWorkflow
inputs:
  i1: int
outputs:
{outputs}steps:
{steps}"""


TWO_OUTPUT_BODY = _body_with_outputs(2)
THREE_OUTPUT_BODY = _body_with_outputs(3)


def _two_source_loop(rule: Any) -> model.Workflow:
    return loop_model(loop={"i1": rule}, body=TWO_OUTPUT_BODY)


def test_list_output_source_with_pick_value():
    for pick_value in ("first_non_null", "the_only_non_null"):
        validate_workflow_loops(_two_source_loop({"outputSource": ["o1", "o2"], "pickValue": pick_value}), True)
    rule = {"outputSource": ["o1", "o2"], "linkMerge": "merge_nested", "pickValue": "first_non_null"}
    validate_workflow_loops(_two_source_loop(rule), True)


@pytest.mark.parametrize(
    "rule,message",
    [
        ({"outputSource": ["o1", "missing"], "pickValue": "first_non_null"}, "'missing', which is not an output"),
        (["o1", "o2"], "several outputs to feed it from need pickValue (pick_value)"),
        (
            {"outputSource": ["o1", "o2"], "pickValue": "all_non_null"},
            "several outputs to feed it from need pickValue (pick_value)",
        ),
        (
            {"outputSource": ["o1", "o2"], "linkMerge": "merge_flattened", "pickValue": "first_non_null"},
            "linkMerge (link_merge) 'merge_flattened' is not supported yet",
        ),
        (
            {"outputSource": "o1", "linkMerge": "merge_nested"},
            "linkMerge (link_merge) and pickValue (pick_value) need a list of outputs to feed it from",
        ),
        (
            {"outputSource": "o1", "pickValue": "first_non_null"},
            "linkMerge (link_merge) and pickValue (pick_value) need a list of outputs to feed it from",
        ),
        (
            {"outputSource": ["o1"], "pickValue": "first_non_null"},
            "a list of outputs to feed it from needs two or more",
        ),
        ({"outputSource": [], "pickValue": "first_non_null"}, "a list of outputs to feed it from needs two or more"),
    ],
)
def test_list_output_source_refused(rule, message):
    assert_refused(_two_source_loop(rule), message)


def test_unknown_pick_value_refused():
    # gxformat2 refuses an unknown pickValue in Format 2, so Galaxy's own check sees a native loop.
    workflow = _two_source_loop({"outputSource": ["o1", "o2"], "pickValue": "first_non_null"})
    workflow.steps[1].loop = {"inputs": {"i1": {"output_source": ["o1", "o2"], "pick_value": "last_non_null"}}}
    assert_refused(workflow, "Invalid loop definition")


def _picked(pick_value: str, previous_outputs: dict[str, Any], evaluate=_no_value_from, **rule_fields) -> Any:
    rule = {"outputSource": list(previous_outputs), "pickValue": pick_value, **rule_fields}
    step, loop = _loop_step(body=THREE_OUTPUT_BODY, loop={"i1": rule})
    return next_iteration_inputs(step, loop, {"i1": 1}, previous_outputs, evaluate)["i1"]


def test_first_non_null_with_every_output_null_fails_even_with_a_default():
    # CWL v1.3 and cwltool: pickValue comes before default, and fails when every value is null.
    for rule_fields in ({}, {"default": 5}):
        with pytest.raises(modules.FailWorkflowEvaluation) as exc_info:
            _picked("first_non_null", {"o1": None, "o2": NO_REPLACEMENT}, **rule_fields)
        assert "every output it is fed from is null" in exc_info.value.why.model_dump()["details"]


def test_pick_among_three_outputs():
    assert _picked("first_non_null", {"o1": None, "o2": 7, "o3": 9}) == 7
    assert _picked("the_only_non_null", {"o1": None, "o2": None, "o3": 9}) == 9
    with pytest.raises(modules.FailWorkflowEvaluation):
        _picked("the_only_non_null", {"o1": 1, "o2": None, "o3": 9})


def test_value_from_sees_the_picked_value():
    calls = []

    def evaluate(expression: str, inputs: dict[str, Any], value: Any) -> Any:
        calls.append(value)
        return value + 1

    assert _picked("first_non_null", {"o1": None, "o2": 7}, evaluate, valueFrom="$(self + 1)") == 8
    assert calls == [7]


def test_first_non_null_picks_the_first_value_that_is_not_null(tmp_path):
    skipped = expression_json_hda(tmp_path / "skipped.json", "null")
    assert _picked("first_non_null", {"o1": skipped, "o2": 8}) == 8
    assert _picked("first_non_null", {"o1": 5, "o2": 8}) == 5


def test_the_only_non_null_needs_exactly_one_value():
    assert _picked("the_only_non_null", {"o1": NO_REPLACEMENT, "o2": 8}) == 8
    with pytest.raises(modules.FailWorkflowEvaluation) as exc_info:
        _picked("the_only_non_null", {"o1": 5, "o2": 8})
    assert "more than one output it is fed from is not null" in exc_info.value.why.model_dump()["details"]
    with pytest.raises(modules.FailWorkflowEvaluation) as exc_info:
        _picked("the_only_non_null", {"o1": None, "o2": NO_REPLACEMENT})
    assert "every output it is fed from is null" in exc_info.value.why.model_dump()["details"]
