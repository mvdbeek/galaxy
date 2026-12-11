"""Integration tests for workflow loops.

Tests named after a CWL v1.3 loop test id translate that test, with the CWL inputs and expected
values. The others test rules that only Galaxy has: the iteration limit, cancellation, failed
body jobs, the nesting depth, collection feedback, export and import, and other job runners.

The workflows are Format 2 and Galaxy converts them on upload. A test builds a native workflow
only where Format 2 cannot express what it tests.
"""

import hashlib
import json
import os
import zipfile
from collections import Counter
from textwrap import indent
from typing import Any
from unittest.mock import patch

import yaml
from gxformat2 import python_to_workflow
from gxformat2.diff import diff_workflows
from sqlalchemy import select

from galaxy.model import Job
from galaxy_test.base.api import UsesCeleryTasks
from galaxy_test.base.populators import (
    DatasetCollectionPopulator,
    DatasetPopulator,
    RunJobsSummary,
    wait_on,
    WorkflowPopulator,
)
from galaxy_test.driver import integration_util

SCRIPT_DIRECTORY = os.path.abspath(os.path.dirname(__file__))
EMBEDDED_PULSAR_JOB_CONFIG_FILE = os.path.join(SCRIPT_DIRECTORY, "embedded_pulsar_job_conf.yml")

# Body of most loops: adds 1 to the integer i1.
ADD_ONE_BODY = """
class: GalaxyWorkflow
inputs:
  i1: int
outputs:
  o1:
    outputSource: add/sum
steps:
  add:
    tool_id: expression_add_int
    in:
      a: i1
"""

# Body that adds i2 to i1 and passes i2 on.
ADD_TWO_BODY = """
class: GalaxyWorkflow
inputs:
  i1: int
  i2: int
outputs:
  o1:
    outputSource: add/sum
  o2:
    outputSource: i2
steps:
  add:
    tool_id: expression_add_int
    in:
      a: i1
      b: i2
"""

# Body that adds 3 to i1 when i1 is at least 5, and is skipped below.
BIG_VALUES_BODY = """
class: GalaxyWorkflow
inputs:
  i1: int
outputs:
  o1:
    outputSource: big_values/sum
steps:
  big_values:
    tool_id: expression_add_int
    when: $(inputs.a >= 5)
    state:
      b: 3
    in:
      a: i1
"""


def single_loop_workflow(
    when: str, body: str = ADD_ONE_BODY, loop: str = "i1: o1", output_method: str | None = None
) -> str:
    """A workflow with one loop step over ``body``; by default the loop feeds o1 back into i1."""
    output_method_line = f"\n    outputMethod: {output_method}" if output_method else ""
    return f"""
class: GalaxyWorkflow
inputs:
  i1: int
outputs:
  o1:
    outputSource: loop/o1
steps:
  loop:
    in:
      i1: i1
    when: {when!r}
    loop:
{indent(loop, " " * 6)}{output_method_line}
    run:
{indent(body, " " * 6)}
"""


def nested_loops_workflow(depth: int) -> str:
    body = ADD_ONE_BODY
    for level in range(depth):
        body = f"""
class: GalaxyWorkflow
inputs:
  i1: int
outputs:
  o1:
    outputSource: loop{level}/o1
steps:
  loop{level}:
    in:
      i1: i1
    when: $(inputs.i1 < 3)
    loop:
      i1: o1
    run:
{indent(body, " " * 6)}
"""
    return body


def to_native(format2: str) -> dict[str, Any]:
    """The native form of a Format 2 workflow, for the tests whose point Format 2 cannot express."""
    return python_to_workflow(yaml.safe_load(format2), galaxy_interface=None, workflow_directory=None)


# Workflows for the round trips: every loop field, the shorthand, an explicit default output
# method, defaults that are falsy and a loop inside a loop.
ROUND_TRIP_WORKFLOWS = {
    "rules": """
class: GalaxyWorkflow
inputs:
  i1: int
  i2: int
outputs:
  osmall:
    outputSource: loop/osmall
steps:
  loop:
    in:
      i1: i1
      i2: i2
    when: $(inputs.i1 < 20)
    loop:
      i1:
        outputSource: [osmall, obig]
        pickValue: first_non_null
        linkMerge: merge_nested
        default: 5
        valueFrom: $(self + inputs.i2)
      i2: o2
    outputMethod: last_iteration
    run:
      class: GalaxyWorkflow
      inputs:
        i1: int
        i2: int
      outputs:
        osmall:
          outputSource: small_values/sum
        obig:
          outputSource: big_values/sum
        o2:
          outputSource: i2
      steps:
        small_values:
          tool_id: expression_add_int
          when: $(inputs.a < 5)
          in:
            a: i1
        big_values:
          tool_id: expression_add_int
          when: $(inputs.a >= 5)
          in:
            a: i1
            b: i2
""",
    "falsy_defaults": """
class: GalaxyWorkflow
inputs:
  i1: int
  go_on: boolean
outputs:
  o1:
    outputSource: loop/o1
steps:
  loop:
    in:
      i1: i1
      go_on: go_on
    when: $(inputs.go_on)
    loop:
      i1:
        outputSource: o1
        default: 0
      go_on:
        outputSource: go_on
        default: false
    run:
      class: GalaxyWorkflow
      inputs:
        i1: int
        go_on: boolean
      outputs:
        o1:
          outputSource: add/sum
        go_on:
          outputSource: add/below_limit
      steps:
        add:
          tool_id: expression_add_int
          in:
            a: i1
""",
    "nested": """
class: GalaxyWorkflow
inputs:
  i1: int
  i2: int
outputs:
  o1:
    outputSource: loop1/o1
steps:
  loop1:
    in:
      i1: i1
      i2: i2
    when: $(inputs.i2 < 4)
    loop:
      i2:
        valueFrom: $(inputs.i2 + 1)
    outputMethod: all_iterations
    run:
      class: GalaxyWorkflow
      inputs:
        i1: int
        i2: int
      outputs:
        o1:
          outputSource: loop2/o1
      steps:
        loop2:
          in:
            i1: i1
            i2: i2
          when: $(inputs.i1 <= inputs.i2)
          loop:
            i1: o1
          run:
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
""",
}


def _format2_step(workflow: dict[str, Any], label: str) -> dict[str, Any]:
    steps = workflow["steps"]
    if isinstance(steps, dict):
        return steps[label]
    return next(step for step in steps if step.get("label") == label or step.get("id") == label)


def _step_by_label(steps: dict[str, Any], label: str) -> dict[str, Any]:
    return next(step for step in steps.values() if step.get("label") == label)


def _native_loops(workflow: dict[str, Any], prefix: str = "") -> dict[str, tuple[Any, Any]]:
    """The ``when`` and ``loop`` of every step of a native workflow, by label path."""
    loops = {}
    for step in workflow["steps"].values():
        label = f"{prefix}{step['label']}"
        loops[label] = (step.get("when"), step.get("loop"))
        if step.get("subworkflow"):
            loops.update(_native_loops(step["subworkflow"], f"{label}/"))
    return loops


class BaseWorkflowLoopIntegrationTestCase(integration_util.IntegrationTestCase):
    framework_tool_and_types = True
    dataset_populator: DatasetPopulator
    dataset_collection_populator: DatasetCollectionPopulator
    workflow_populator: WorkflowPopulator

    @classmethod
    def handle_galaxy_config_kwds(cls, config):
        super().handle_galaxy_config_kwds(config)
        config["enable_beta_workflow_loop"] = True

    def setUp(self):
        super().setUp()
        self.dataset_populator = DatasetPopulator(self.galaxy_interactor)
        self.dataset_collection_populator = DatasetCollectionPopulator(self.galaxy_interactor)
        self.workflow_populator = WorkflowPopulator(self.galaxy_interactor)

    def _run(
        self,
        workflow: str | dict[str, Any],
        test_data: dict[str, Any] | str,
        assert_ok: bool = True,
        wait: bool = True,
    ) -> RunJobsSummary:
        # Galaxy, not the test client, converts the Format 2 workflow.
        history_id = self.dataset_populator.new_history()
        return self.workflow_populator.run_workflow(
            workflow, test_data=test_data, history_id=history_id, client_convert=False, assert_ok=assert_ok, wait=wait
        )

    def _run_failing(self, workflow: str | dict[str, Any], test_data: dict[str, Any]) -> dict[str, Any]:
        summary = self._run(workflow, test_data, assert_ok=False, wait=False)
        self.workflow_populator.wait_for_invocation(None, summary.invocation_id, assert_ok=False)
        invocation = self.workflow_populator.get_invocation(summary.invocation_id, step_details=True)
        assert invocation["state"] == "failed", invocation
        return invocation

    def _create(self, format2: str | dict[str, Any]) -> str:
        return self.workflow_populator.upload_yaml_workflow(format2, client_convert=False)

    def _create_response(self, format2: str):
        return self._post("workflows", data={"workflow": json.dumps({"yaml_content": format2})})

    def _assert_refused(self, format2: str, message: str, status_code: int = 400) -> None:
        response = self._create_response(format2)
        self._assert_status_code_is(response, status_code)
        assert message in response.json()["err_msg"], response.json()

    def _output_value(self, summary: RunJobsSummary, label: str) -> Any:
        invocation = self.workflow_populator.get_invocation(summary.invocation_id)
        output = invocation["outputs"][label]
        content = self.dataset_populator.get_history_dataset_content(summary.history_id, dataset_id=output["id"])
        return yaml.safe_load(content)

    def _output_collection_values(self, summary: RunJobsSummary, label: str) -> dict[str, Any]:
        invocation = self.workflow_populator.get_invocation(summary.invocation_id)
        hdca = self.dataset_populator.get_history_collection_details(
            summary.history_id, content_id=invocation["output_collections"][label]["id"]
        )
        return {
            element["element_identifier"]: yaml.safe_load(
                self.dataset_populator.get_history_dataset_content(
                    summary.history_id, dataset_id=element["object"]["id"]
                )
            )
            for element in hdca["elements"]
        }

    def _output_list(self, summary: RunJobsSummary, label: str) -> tuple[str, list[Any]]:
        """The collection type of a collection output and its values, nested lists for nested collections."""
        invocation = self.workflow_populator.get_invocation(summary.invocation_id)
        hdca = self.dataset_populator.get_history_collection_details(
            summary.history_id, content_id=invocation["output_collections"][label]["id"]
        )

        def values(elements: list[dict[str, Any]]) -> list[Any]:
            return [
                (
                    values(element["object"]["elements"])
                    if element["element_type"] == "dataset_collection"
                    else yaml.safe_load(
                        self.dataset_populator.get_history_dataset_content(
                            summary.history_id, dataset_id=element["object"]["id"]
                        )
                    )
                )
                for element in elements
            ]

        # The iterations are the elements, identified by their number.
        identifiers = [element["element_identifier"] for element in hdca["elements"]]
        assert identifiers == [str(iteration) for iteration in range(len(identifiers))]
        return hdca["collection_type"], values(hdca["elements"])

    def _all_iterations_collections(self, history_id: str) -> list[tuple[str, bool]]:
        contents = self._get(f"histories/{history_id}/contents").json()
        return [
            (item["name"], item["visible"])
            for item in contents
            if item["history_content_type"] == "dataset_collection" and item["name"].endswith("(all iterations)")
        ]

    def _rounds(self, invocation_id: str, label: str = "loop") -> list[dict[str, Any]]:
        """The rounds of a loop step of an invocation, with their steps."""
        step = self._loop_step(invocation_id, label)
        response = self._get(f"invocations/{step['subworkflow_invocation_id']}/loop_rounds")
        self._assert_status_code_is(response, 200)
        return response.json()

    def _round_output(self, loop_round: dict[str, Any], step_label: str, output: str) -> str:
        step = next(step for step in loop_round["steps"] if step["workflow_step_label"] == step_label)
        return step["outputs"][output]["id"]

    def _loop_step(self, invocation_id: str, label: str = "loop") -> dict[str, Any]:
        invocation = self.workflow_populator.get_invocation(invocation_id, step_details=True)
        return next(step for step in invocation["steps"] if step["workflow_step_label"] == label)

    def _iterations(self, invocation_id: str, label: str = "loop") -> list[dict[str, Any]]:
        invocation = self.workflow_populator.get_invocation(invocation_id, step_details=True)
        step = next(step for step in invocation["steps"] if step["workflow_step_label"] == label)
        return step["iterations"]

    def _outcomes(self, invocation_id: str, label: str = "loop") -> list[str | None]:
        return [iteration["loop_outcome"] for iteration in self._iterations(invocation_id, label)]

    def _iteration_states(self, invocation_id: str, label: str = "loop") -> list[str]:
        return [
            self.workflow_populator.get_invocation(iteration["subworkflow_invocation_id"])["state"]
            for iteration in self._iterations(invocation_id, label)
        ]


class TestWorkflowLoop(BaseWorkflowLoopIntegrationTestCase):
    def test_configuration_tells_the_editor_loops_are_enabled(self):
        response = self._get("configuration")
        self._assert_status_code_is(response, 200)
        assert response.json()["enable_beta_workflow_loop"] is True

    def test_loop_condition_compares_with_a_connected_input_the_body_does_not_take(self):
        # `limit` is connected to the loop step but is no input of the subworkflow, as the editor's condition port.
        workflow = f"""
class: GalaxyWorkflow
inputs:
  i1: int
  limit: int
outputs:
  o1:
    outputSource: loop/o1
steps:
  loop:
    in:
      i1: i1
      limit: limit
    when: $(inputs.i1 < inputs.limit)
    loop:
      i1: o1
    run:
{indent(ADD_ONE_BODY, " " * 6)}
"""
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}, "limit": {"value": 5, "type": "raw"}})
        assert self._output_value(summary, "o1") == 5
        assert self._outcomes(summary.invocation_id) == ["continue"] * 3 + ["stop"]

    def test_loop_single_variable(self):
        summary = self._run(single_loop_workflow("$(inputs.i1 < 10)"), {"i1": {"value": 1, "type": "raw"}})
        assert self._output_value(summary, "o1") == 10
        iterations = self._iterations(summary.invocation_id)
        assert [iteration["iteration"] for iteration in iterations] == list(range(9))
        assert self._outcomes(summary.invocation_id) == ["continue"] * 8 + ["stop"]
        # However many iterations, they belong to one subworkflow invocation.
        (body_id,) = {iteration["subworkflow_invocation_id"] for iteration in iterations}
        assert self._loop_step(summary.invocation_id)["subworkflow_invocation_id"] == body_id
        assert (
            len(self._get("invocations", {"history_id": summary.history_id, "include_nested_invocations": True}).json())
            == 2
        )
        # It shows each step once, and its rounds have their own steps.
        assert len(self.workflow_populator.get_invocation(body_id)["steps"]) == 2
        assert [len(loop_round["steps"]) for loop_round in self._rounds(summary.invocation_id)] == [2] * 9
        step_jobs = self.dataset_populator.history_jobs_for_tool(summary.history_id, "expression_add_int")
        assert len(step_jobs) == 9

    def test_loop_feeds_back_an_unlabelled_output(self):
        # An unlabelled subworkflow output is named "N:output_name" on the subworkflow step, as the editor offers it.
        # Native: every output of a Format 2 workflow has a label.
        workflow = to_native(single_loop_workflow("$(inputs.i1 < 10)"))
        loop_step = workflow["steps"]["1"]
        loop_step["subworkflow"]["steps"]["1"]["workflow_outputs"] = [{"output_name": "sum", "label": None}]
        loop_step["workflow_outputs"] = [{"output_name": "1:sum", "label": "o1"}]
        loop_step["loop"] = {"inputs": {"i1": {"output_source": "1:sum"}}}
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        assert self._output_value(summary, "o1") == 10
        assert self._outcomes(summary.invocation_id) == ["continue"] * 8 + ["stop"]

    def test_loop_single_variable_boolean_feedback(self):
        # The `when` of this loop is a plain reference to a boolean the body computes, no JavaScript.
        workflow = """
class: GalaxyWorkflow
inputs:
  i1: int
  go_on: boolean
outputs:
  o1:
    outputSource: loop/o1
steps:
  loop:
    in:
      i1: i1
      go_on: go_on
    when: $(inputs.go_on)
    loop:
      i1: o1
      go_on: go_on
    run:
      class: GalaxyWorkflow
      inputs:
        i1: int
        go_on: boolean
      outputs:
        o1:
          outputSource: add/sum
        go_on:
          outputSource: add/below_limit
      steps:
        add:
          tool_id: expression_add_int
          in:
            a: i1
"""
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}, "go_on": {"value": True, "type": "raw"}})
        assert self._output_value(summary, "o1") == 10
        assert self._outcomes(summary.invocation_id) == ["continue"] * 8 + ["stop"]

    def test_loop_single_variable_no_iteration(self):
        workflow = f"""
class: GalaxyWorkflow
inputs:
  i1: int
outputs:
  picked:
    outputSource: pick/integer_param
steps:
  loop:
    in:
      i1: i1
    when: $(inputs.i1 < 1)
    loop:
      i1: o1
    run:
{indent(ADD_ONE_BODY, " " * 6)}
  pick:
    tool_id: pick_value
    state:
      style_cond:
        pick_style: first_or_default
        type_cond:
          param_type: integer
          default_value: 42
    in:
      style_cond|type_cond|pick_from_0|value: loop/o1
"""
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        # pick_value saw the loop's skipped output.
        assert self._output_value(summary, "picked") == 42
        assert self._outcomes(summary.invocation_id) == ["skipped"]
        body_jobs = self.dataset_populator.history_jobs_for_tool(summary.history_id, "expression_add_int")
        assert [job["state"] for job in body_jobs] == ["skipped"]

    def _two_variable_loop(self, loop: str, output_method: str = "last_iteration") -> str:
        return f"""
class: GalaxyWorkflow
inputs:
  i1: int
  i2: int
outputs:
  o1:
    outputSource: loop/o1
steps:
  loop:
    in:
      i1: i1
      i2: i2
    when: $(inputs.i1 < 10)
    loop:
{indent(loop, " " * 6)}
    outputMethod: {output_method}
    run:
{indent(ADD_TWO_BODY, " " * 6)}
"""

    def test_loop_two_variables(self):
        workflow = self._two_variable_loop("i1: o1\ni2: o2")
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}, "i2": {"value": 1, "type": "raw"}})
        assert self._output_value(summary, "o1") == 10

    def test_loop_two_variables_single_backpropagation(self):
        workflow = self._two_variable_loop("i1: o1")
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}, "i2": {"value": 1, "type": "raw"}})
        assert self._output_value(summary, "o1") == 10

    def test_loop_value_from(self):
        workflow = self._two_variable_loop("i1:\n  valueFrom: $(inputs.i1 + 1)")
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}, "i2": {"value": 1, "type": "raw"}})
        assert self._output_value(summary, "o1") == 10
        assert len(self._iterations(summary.invocation_id)) == 9
        downloaded = self.workflow_populator.download_workflow(summary.workflow_id, style="ga")
        assert _step_by_label(downloaded["steps"], "loop")["loop"]["inputs"] == {
            "i1": {"value_from": "$(inputs.i1 + 1)"}
        }

    def test_loop_defaultvalue(self):
        # The feedback part of loop_defaultvalue, with the last iteration's output: the first
        # iteration's body step is skipped, its null output is fed back as the rule's default 5.
        workflow = single_loop_workflow(
            "$(inputs.i1 < 20)", body=BIG_VALUES_BODY, loop="i1:\n  outputSource: o1\n  default: 5"
        )
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        # 1 (skipped, default 5), 5 -> 8, 8 -> 11, 11 -> 14, 14 -> 17, 17 -> 20.
        assert self._output_value(summary, "o1") == 20
        assert len(self._iterations(summary.invocation_id)) == 6

    def test_loop_value_from_with_output_source(self):
        # self is the body output: o1 = i1 + 1, next i1 = 2 * o1; 1 -> 4 -> 10 stops with o1 = 5.
        workflow = single_loop_workflow("$(inputs.i1 < 10)", loop="i1:\n  outputSource: o1\n  valueFrom: $(self * 2)")
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        assert self._output_value(summary, "o1") == 5
        assert len(self._iterations(summary.invocation_id)) == 2

    def test_loop_default_and_value_from(self):
        # The skipped first output becomes the default 5 before value_from adds 1:
        # i1 = 1, 6, 10, 14, 18; the last iteration's output is 18 + 3.
        workflow = single_loop_workflow(
            "$(inputs.i1 < 20)",
            body=BIG_VALUES_BODY,
            loop="i1:\n  outputSource: o1\n  default: 5\n  valueFrom: $(self + 1)",
        )
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        assert self._output_value(summary, "o1") == 21
        assert len(self._iterations(summary.invocation_id)) == 5

    def test_loop_value_from_reads_other_input(self):
        # i2 has no rule and keeps its value: i1 = 1, 3, 5, 7, 9; the last output is 9 + 2.
        workflow = self._two_variable_loop("i1:\n  valueFrom: $(inputs.i1 + inputs.i2)")
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}, "i2": {"value": 2, "type": "raw"}})
        assert self._output_value(summary, "o1") == 11
        assert len(self._iterations(summary.invocation_id)) == 5

    def test_loop_fail_value_from_exception_second_iteration(self):
        value_from = '${ if (inputs.i1 >= 2) { throw new Error("failed"); } return inputs.i1 + 1; }'
        workflow = single_loop_workflow("$(inputs.i1 < 10)", loop=f"i1:\n  valueFrom: {value_from!r}")
        invocation = self._run_failing(workflow, {"i1": {"value": 1, "type": "raw"}})
        # The same failure reason as an expression in ``when`` that throws.
        assert invocation["messages"][0]["reason"] == "expression_evaluation_failed"
        assert self._outcomes(invocation["id"]) == ["continue", "failed"]

    def test_validate_loop_fail_default_for_dataset_input(self):
        workflow = """
class: GalaxyWorkflow
inputs:
  i1:
    type: collection
    collection_type: list
steps:
  loop:
    in:
      i1: i1
    when: $(true)
    loop:
      i1:
        outputSource: o1
        default: 5
    run:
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
        self._assert_refused(workflow, "a dataset or collection input, is not supported")

    def test_loop_opt_var(self):
        body = """
class: GalaxyWorkflow
inputs:
  i1: int
  i2:
    type: int
    optional: true
    default: 3
outputs:
  o1:
    outputSource: add/sum
steps:
  add:
    tool_id: expression_add_int
    in:
      a: i1
      b: i2
"""
        # i2 is never connected; its default reaches every iteration: 1, 4, 7, 10.
        summary = self._run(single_loop_workflow("$(inputs.i1 < 10)", body=body), {"i1": {"value": 1, "type": "raw"}})
        assert self._output_value(summary, "o1") == 10
        assert len(self._iterations(summary.invocation_id)) == 3

    def test_loop_output_read_by_next_step(self):
        workflow = f"""
class: GalaxyWorkflow
inputs:
  i1: int
outputs:
  o1:
    outputSource: next/sum
steps:
  loop:
    in:
      i1: i1
    when: $(inputs.i1 < 10)
    loop:
      i1: o1
    run:
{indent(ADD_ONE_BODY, " " * 6)}
  next:
    tool_id: expression_add_int
    state:
      b: 90
    in:
      a: loop/o1
"""
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        assert self._output_value(summary, "o1") == 100
        jobs = self.dataset_populator.history_jobs_for_tool(summary.history_id, "expression_add_int")
        # Nine iterations and a single run of the next step.
        assert len(jobs) == 10

    def _scatter_inside_loop(self, when: str, output_method: str = "last_iteration") -> str:
        return f"""
class: GalaxyWorkflow
inputs:
  i1:
    type: collection
    collection_type: list
  i2: int
outputs:
  o1:
    outputSource: loop/o1
steps:
  loop:
    in:
      i1: i1
      i2: i2
    when: {when}
    loop:
      i1: o1
    outputMethod: {output_method}
    run:
      class: GalaxyWorkflow
      inputs:
        i1:
          type: collection
          collection_type: list
        i2: int
      outputs:
        o1:
          outputSource: add/sum
      steps:
        add:
          tool_id: expression_add_int
          in:
            a: i1
            b: i2
"""

    def test_scatter_inside_loop(self):
        workflow = self._scatter_inside_loop("$(inputs.i1[0] < 10)")
        elements = [
            {"identifier": f"e{value}", "content": str(value), "ext": "expression.json"} for value in range(1, 6)
        ]
        summary = self._run(
            workflow, {"i1": {"collection_type": "list", "elements": elements}, "i2": {"value": 1, "type": "raw"}}
        )
        assert self._output_collection_values(summary, "o1") == {f"e{value}": value + 9 for value in range(1, 6)}
        assert len(self._iterations(summary.invocation_id)) == 9

    def test_loop_nested_last_iteration(self):
        # The last-iteration variant of loop_nested: the outer loop feeds back a counter from a body
        # step, as Galaxy has no feedback valueFrom yet. The inner loop starts again at i1 in every
        # outer iteration.
        workflow = """
class: GalaxyWorkflow
inputs:
  i1: int
  i2: int
outputs:
  o1:
    outputSource: loop1/o1
steps:
  loop1:
    in:
      i1: i1
      i2: i2
    when: $(inputs.i2 < 4)
    loop:
      i2: o2
    run:
      class: GalaxyWorkflow
      inputs:
        i1: int
        i2: int
      outputs:
        o1:
          outputSource: loop2/o1
        o2:
          outputSource: next_i2/sum
      steps:
        next_i2:
          tool_id: expression_add_int
          in:
            a: i2
        loop2:
          in:
            i1: i1
            i2: i2
          when: $(inputs.i1 <= inputs.i2)
          loop:
            i1: o1
          run:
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
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}, "i2": {"value": 1, "type": "raw"}})
        assert self._output_value(summary, "o1") == 4
        outer_iterations = self._iterations(summary.invocation_id, "loop1")
        assert [iteration["loop_outcome"] for iteration in outer_iterations] == ["continue", "continue", "stop"]
        inner_rounds = self._rounds(outer_iterations[0]["subworkflow_invocation_id"], "loop2")
        inner_round_counts = Counter(loop_round["parent_round_id"] for loop_round in inner_rounds)
        assert list(inner_round_counts.values()) == [1, 2, 3]

    def test_loop_with_all_output_method(self):
        workflow = single_loop_workflow("$(inputs.i1 < 10)", output_method="all_iterations")
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        assert self._output_list(summary, "o1") == ("list", list(range(2, 11)))
        downloaded = self.workflow_populator.download_workflow(summary.workflow_id, style="ga")
        assert _step_by_label(downloaded["steps"], "loop")["loop"]["output_method"] == "all_iterations"

    def test_loop_with_all_output_method_no_iteration(self):
        workflow = single_loop_workflow("$(inputs.i1 < 1)", output_method="all_iterations")
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        assert self._output_list(summary, "o1") == ("list", [])
        assert self._outcomes(summary.invocation_id) == ["skipped"]

    def test_loop_defaultvalue_all_iterations(self):
        # loop_defaultvalue: the skipped first iteration contributes a null, as in CWL before pickValue.
        workflow = single_loop_workflow(
            "$(inputs.i1 < 20)",
            body=BIG_VALUES_BODY,
            loop="i1:\n  outputSource: o1\n  default: 5",
            output_method="all_iterations",
        )
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        collection_type, values = self._output_list(summary, "o1")
        assert collection_type == "list"
        assert values == [None, 8, 11, 14, 17, 20]
        assert [value for value in values if value is not None] == [8, 11, 14, 17, 20]

    def _nested_loops(self, outer_method: str, inner_method: str) -> RunJobsSummary:
        # loop_nested: the outer loop counts i2 up with value_from, the inner loop starts again
        # from i1 in every outer iteration and counts i1 up to i2.
        workflow = f"""
class: GalaxyWorkflow
inputs:
  i1: int
  i2: int
outputs:
  o1:
    outputSource: loop1/o1
steps:
  loop1:
    in:
      i1: i1
      i2: i2
    when: $(inputs.i2 < 4)
    loop:
      i2:
        valueFrom: $(inputs.i2 + 1)
    outputMethod: {outer_method}
    run:
      class: GalaxyWorkflow
      inputs:
        i1: int
        i2: int
      outputs:
        o1:
          outputSource: loop2/o1
      steps:
        loop2:
          in:
            i1: i1
            i2: i2
          when: $(inputs.i1 <= inputs.i2)
          loop:
            i1: o1
          outputMethod: {inner_method}
          run:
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
        return self._run(workflow, {"i1": {"value": 1, "type": "raw"}, "i2": {"value": 1, "type": "raw"}})

    def test_loop_nested(self):
        summary = self._nested_loops("all_iterations", "last_iteration")
        assert self._output_list(summary, "o1") == ("list", [2, 3, 4])

    def test_loop_nested_all(self):
        summary = self._nested_loops("all_iterations", "all_iterations")
        assert self._output_list(summary, "o1") == ("list:list", [[2], [2, 3], [2, 3, 4]])

    def test_loop_nested_all_inside_last_iteration(self):
        # The outer loop publishes the list the inner loop collected in its last iteration.
        summary = self._nested_loops("last_iteration", "all_iterations")
        assert self._output_list(summary, "o1") == ("list", [2, 3, 4])

    def test_scatter_inside_loop_all_iterations(self):
        workflow = self._scatter_inside_loop("$(inputs.i1[0] < 4)", "all_iterations")
        elements = [{"identifier": f"e{value}", "content": str(value), "ext": "expression.json"} for value in (1, 5)]
        summary = self._run(
            workflow, {"i1": {"collection_type": "list", "elements": elements}, "i2": {"value": 1, "type": "raw"}}
        )
        # Each iteration's list becomes one element of a list:list.
        assert self._output_list(summary, "o1") == ("list:list", [[2, 6], [3, 7], [4, 8]])

    def _all_iterations_then(self, when: str, next_step: str = "", outputs: str = "") -> str:
        return f"""
class: GalaxyWorkflow
inputs:
  i1: int
outputs:
{outputs or "  {}"}
steps:
  loop:
    in:
      i1: i1
    when: {when!r}
    loop:
      i1: o1
    outputMethod: all_iterations
    run:
{indent(ADD_ONE_BODY, " " * 6)}
{next_step}
"""

    def test_loop_all_iterations_mapped_over_downstream(self):
        next_step = """  next:
    tool_id: expression_add_int
    state:
      b: 90
    in:
      a: loop/o1
"""
        outputs = "  next:\n    outputSource: next/sum"
        workflow = self._all_iterations_then("$(inputs.i1 < 10)", next_step, outputs)
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        assert self._output_list(summary, "next") == ("list", list(range(92, 101)))

    def test_loop_all_iterations_no_iteration_mapped_over_downstream(self):
        next_step = """  next:
    tool_id: expression_add_int
    in:
      a: loop/o1
"""
        outputs = "  next:\n    outputSource: next/sum"
        workflow = self._all_iterations_then("$(inputs.i1 < 1)", next_step, outputs)
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        assert self._output_list(summary, "next") == ("list", [])
        assert self.workflow_populator.get_invocation(summary.invocation_id)["state"] in ("scheduled", "completed")

    def test_loop_all_iterations_visibility(self):
        # Shown unless the workflow marks outputs and not this one, as the editor hides step outputs.
        cases = [
            ("", True),
            ("  o1:\n    outputSource: loop/o1", True),
            ("  i1_again:\n    outputSource: i1", False),
        ]
        for outputs, visible in cases:
            summary = self._run(
                self._all_iterations_then("$(inputs.i1 < 3)", outputs=outputs), {"i1": {"value": 1, "type": "raw"}}
            )
            assert self._all_iterations_collections(summary.history_id) == [("o1 (all iterations)", visible)], outputs

    def test_loop_all_iterations_failure_in_third_iteration_builds_nothing(self):
        when = '${ if (inputs.i1 >= 3) { throw new Error("failed"); } return true; }'
        invocation = self._run_failing(self._all_iterations_then(when), {"i1": {"value": 1, "type": "raw"}})
        assert self._outcomes(invocation["id"]) == ["continue", "failed"]
        assert self._all_iterations_collections(invocation["history_id"]) == []

    def test_loop_last_iteration_feeding_back_all_iterations_list(self):
        # The inner list is identified 0, 1, 2; the outer loop's first collection a, b: rule 15 refuses it.
        workflow = """
class: GalaxyWorkflow
inputs:
  c:
    type: collection
    collection_type: list
  i1: int
steps:
  outer:
    in:
      c: c
      i1: i1
    when: $(true)
    loop:
      c: numbers
    run:
      class: GalaxyWorkflow
      inputs:
        c:
          type: collection
          collection_type: list
        i1: int
      outputs:
        numbers:
          outputSource: inner/o1
      steps:
        inner:
          in:
            i1: i1
          when: $(inputs.i1 < 4)
          loop:
            i1: o1
          outputMethod: all_iterations
          run:
            class: GalaxyWorkflow
            inputs:
              i1: int
            outputs:
              o1:
                outputSource: add/sum
            steps:
              add:
                tool_id: expression_add_int
                in:
                  a: i1
"""
        elements = [{"identifier": identifier, "content": "1", "ext": "expression.json"} for identifier in ("a", "b")]
        invocation = self._run_failing(
            workflow, {"c": {"collection_type": "list", "elements": elements}, "i1": {"value": 1, "type": "raw"}}
        )
        assert invocation["messages"][0]["details"] == (
            "Loop input 'c' must keep its collection type, element identifiers and their order."
        )
        assert self._outcomes(invocation["id"], "outer") == ["failed"]

    def _two_branch_loop(self, rule: str, small_when: str, big_when: str, method: str) -> str:
        # Of the two body steps, small adds 1 and big adds 3; each runs only when its test is true.
        return f"""
class: GalaxyWorkflow
inputs:
  i1: int
outputs:
  osmall:
    outputSource: loop/osmall
  obig:
    outputSource: loop/obig
steps:
  loop:
    in:
      i1: i1
    when: $(inputs.i1 < 20)
    loop:
      i1: {rule}
    outputMethod: {method}
    run:
      class: GalaxyWorkflow
      inputs:
        i1: int
      outputs:
        osmall:
          outputSource: small_values/sum
        obig:
          outputSource: big_values/sum
      steps:
        small_values:
          tool_id: expression_add_int
          when: {small_when!r}
          in:
            a: i1
        big_values:
          tool_id: expression_add_int
          when: {big_when!r}
          state:
            b: 3
          in:
            a: i1
"""

    def test_loop_multi_source_input(self):
        rule = "{outputSource: [osmall, obig], pickValue: the_only_non_null}"
        workflow = self._two_branch_loop(rule, "$(inputs.a < 5)", "$(inputs.a >= 5)", "all_iterations")
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        _, small = self._output_list(summary, "osmall")
        _, big = self._output_list(summary, "obig")
        # CWL merges the two lists with merge_flattened and all_non_null; one is null in each iteration.
        assert [s if s is not None else b for s, b in zip(small, big)] == [2, 3, 4, 5, 8, 11, 14, 17, 20]
        assert all((s is None) != (b is None) for s, b in zip(small, big))
        downloaded = self.workflow_populator.download_workflow(summary.workflow_id, style="ga")
        assert _step_by_label(downloaded["steps"], "loop")["loop"]["inputs"]["i1"] == {
            "output_source": ["osmall", "obig"],
            "pick_value": "the_only_non_null",
        }

    def test_loop_multi_source_input_first_non_null(self):
        rule = "{outputSource: [osmall, obig], pickValue: first_non_null}"
        workflow = self._two_branch_loop(rule, "$(inputs.a < 5)", "$(inputs.a >= 5)", "last_iteration")
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        assert self._output_value(summary, "obig") == 20
        assert len(self._iterations(summary.invocation_id)) == 9

    def test_loop_multi_source_input_the_only_non_null_fails_with_two_values(self):
        # At i1 = 3 both branches run.
        rule = "{outputSource: [osmall, obig], pickValue: the_only_non_null}"
        workflow = self._two_branch_loop(rule, "$(inputs.a < 5)", "$(inputs.a >= 3)", "last_iteration")
        invocation = self._run_failing(workflow, {"i1": {"value": 1, "type": "raw"}})
        assert invocation["messages"][0]["reason"] == "loop_failed"
        assert invocation["messages"][0]["details"] == (
            "Loop input 'i1': more than one output it is fed from is not null, the_only_non_null needs one."
        )
        assert self._outcomes(invocation["id"]) == ["continue", "continue", "failed"]

    def test_loop_multi_source_input_datasets(self):
        workflow = """
class: GalaxyWorkflow
inputs:
  i1: int
  d: data
steps:
  loop:
    in:
      i1: i1
      d: d
    when: $(inputs.i1 < 5)
    loop:
      i1: o1
      d:
        outputSource: [oa, ob]
        pickValue: first_non_null
    run:
      class: GalaxyWorkflow
      inputs:
        i1: int
        d: data
      outputs:
        o1:
          outputSource: count/sum
        oa:
          outputSource: small/out_file1
        ob:
          outputSource: big/out_file1
      steps:
        count:
          tool_id: expression_add_int
          in:
            a: i1
        small:
          tool_id: cat1
          when: $(inputs.n < 3)
          in:
            input1: d
            n: i1
        big:
          tool_id: cat1
          when: $(inputs.n >= 3)
          in:
            input1: d
            n: i1
"""
        summary = self._run(
            workflow, {"i1": {"value": 1, "type": "raw"}, "d": {"value": "simple_line.txt", "type": "File"}}
        )
        iterations = self._rounds(summary.invocation_id)
        assert len(iterations) == 4
        # Each iteration's d is the dataset of the branch that ran in the iteration before it.
        for previous, iteration, branch in zip(iterations, iterations[1:], ["small", "small", "big"]):
            assert self._round_output(iteration, "d", "output") == self._round_output(previous, branch, "out_file1")

    def test_loop_default_and_pick_value_wait_for_the_datasets_they_read(self):
        # The test reads only the counter n, so nothing else waits for the job whose output is null.
        loops = {
            "default": "{outputSource: onull, default: 10}",
            "first": "{outputSource: [onull, o1], pickValue: first_non_null}",
            "only": "{outputSource: [onull, o1], pickValue: the_only_non_null}",
        }
        body = """
class: GalaxyWorkflow
inputs:
  i1: int
  n: int
outputs:
  o1:
    outputSource: add/sum
  onull:
    outputSource: nothing/int_out
steps:
  add:
    tool_id: expression_add_int
    in:
      a: i1
  nothing:
    tool_id: expression_null_handling_integer
"""
        outputs = "".join(f"  {label}:\n    outputSource: {label}/o1\n" for label in loops)
        steps = "".join(f"""
  {label}:
    in:
      i1: i1
      n: n
    when: $(inputs.n < 2)
    loop:
      i1: {rule}
      n:
        valueFrom: $(inputs.n + 1)
    run:
{indent(body, " " * 6)}
""" for label, rule in loops.items())
        workflow = f"class: GalaxyWorkflow\ninputs:\n  i1: int\n  n: int\noutputs:\n{outputs}steps:{steps}"
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}, "n": {"value": 0, "type": "raw"}})
        assert {label: self._output_value(summary, label) for label in loops} == {"default": 11, "first": 3, "only": 3}

    def test_loop_pick_value_of_datasets_does_not_wait(self):
        # A dataset that is not a parameter value is never null, so nothing is read from it.
        workflow = """
class: GalaxyWorkflow
inputs:
  i1: int
  d: data
outputs:
  od:
    outputSource: loop/od
steps:
  loop:
    in:
      i1: i1
      d: d
    when: $(inputs.i1 < 3)
    loop:
      i1:
        valueFrom: $(inputs.i1 + 1)
      d: {outputSource: [od, od2], pickValue: first_non_null}
    run:
      class: GalaxyWorkflow
      inputs:
        i1: int
        d: data
      outputs:
        od:
          outputSource: slow/out_file1
        od2:
          outputSource: other/out_file1
      steps:
        slow:
          tool_id: cat_data_and_sleep
          state:
            sleep_time: 8
          in:
            input1: d
        other:
          tool_id: cat1
          in:
            input1: d
"""
        summary = self._run(
            workflow,
            {"i1": {"value": 1, "type": "raw"}, "d": {"type": "File", "content": "x\n", "file_type": "txt"}},
        )
        jobs = self.dataset_populator.history_jobs(summary.history_id)
        first, second = sorted(
            (job for job in jobs if job["tool_id"] == "cat_data_and_sleep"), key=lambda job: job["create_time"]
        )
        assert second["create_time"] < first["update_time"]

    def test_loop_feeds_back_a_discovered_list(self):
        self._assert_feeds_back_a_discovered_list("$(inputs.i1 < 3)")

    def test_loop_reads_the_length_of_a_discovered_list(self):
        # The job that finds the elements of the list has not run when the round is scheduled.
        self._assert_feeds_back_a_discovered_list("$(inputs.i1 < 3 && inputs.c.length == 2)")

    def _assert_feeds_back_a_discovered_list(self, when: str) -> None:
        workflow = f"""
class: GalaxyWorkflow
inputs:
  i1: int
  c:
    type: collection
    collection_type: list
outputs:
  oc:
    outputSource: loop/oc
steps:
  loop:
    in:
      i1: i1
      c: c
    when: {when!r}
    loop:
      i1:
        valueFrom: $(inputs.i1 + 1)
      c: oc
    run:
      class: GalaxyWorkflow
      inputs:
        i1: int
        c:
          type: collection
          collection_type: list
      outputs:
        oc:
          outputSource: split/split_output
      steps:
        reduce:
          tool_id: cat_list
          in:
            input1: c
        split:
          tool_id: collection_split_on_column
          in:
            input1: reduce/out_file1
"""
        elements = [{"identifier": name, "content": f"{name}\t{name}\n", "ext": "tabular"} for name in ("s1", "s2")]
        summary = self._run(
            workflow,
            {"i1": {"value": 1, "type": "raw"}, "c": {"collection_type": "list", "elements": elements}},
        )
        assert self._outcomes(summary.invocation_id) == ["continue", "stop"]
        assert list(self._output_collection_values(summary, "oc")) == ["s1", "s2"]

    def test_validate_loop_fail_list_output_source(self):
        for rule, message in (
            ("{outputSource: [osmall, missing], pickValue: first_non_null}", "'missing', which is not an output"),
            ("{outputSource: osmall, linkMerge: merge_nested}", "need a list of outputs to feed it from"),
        ):
            workflow = self._two_branch_loop(rule, "$(inputs.a < 5)", "$(inputs.a >= 5)", "last_iteration")
            self._assert_refused(workflow, message)
        # gxformat2 refuses an unknown pickValue or a native key in a Format 2 rule, naming the field.
        for rule, message in (
            (
                "{outputSource: [osmall, obig], pickValue: any_non_null}",
                "Step loop: loop input 'i1': pickValue is 'any_non_null'; it must be one of",
            ),
            (
                "{outputSource: osmall, pick_value: first_non_null}",
                "Step loop: loop input 'i1': unknown key 'pick_value' (Format 2 spells it 'pickValue')",
            ),
        ):
            self._assert_refused(
                self._two_branch_loop(rule, "$(inputs.a < 5)", "$(inputs.a >= 5)", "last_iteration"), message
            )

    def test_loop_fail_loop_when_exception(self):
        invocation = self._run_failing(
            single_loop_workflow('${ throw new Error("failed"); }'), {"i1": {"value": 1, "type": "raw"}}
        )
        assert invocation["messages"][0]["reason"] == "expression_evaluation_failed"
        assert self._outcomes(invocation["id"]) == ["failed"]
        # The first iteration never ran; its invocation must not be left waiting to be scheduled.
        assert self._iteration_states(invocation["id"]) == ["failed"]

    def test_loop_fail_loop_when_exception_third_iteration(self):
        when = '${ if (inputs.i1 >= 3) { throw new Error("failed"); } return true; }'
        invocation = self._run_failing(single_loop_workflow(when), {"i1": {"value": 1, "type": "raw"}})
        assert invocation["messages"][0]["reason"] == "expression_evaluation_failed"
        # The first two iterations ran and stay recorded.
        assert self._outcomes(invocation["id"]) == ["continue", "failed"]

    def test_loop_fail_non_boolean_loop_when(self):
        invocation = self._run_failing(single_loop_workflow("$(inputs.i1)"), {"i1": {"value": 1, "type": "raw"}})
        assert invocation["messages"][0]["reason"] == "when_not_boolean"
        assert self._outcomes(invocation["id"]) == ["failed"]

    def test_loop_fail_non_boolean_loop_when_third_iteration(self):
        invocation = self._run_failing(
            single_loop_workflow('$(inputs.i1 < 3 ? true : "I am a string")'), {"i1": {"value": 1, "type": "raw"}}
        )
        assert invocation["messages"][0]["reason"] == "when_not_boolean"
        assert self._outcomes(invocation["id"]) == ["continue", "failed"]

    def test_validate_loop_fail_no_loop_when(self):
        workflow = single_loop_workflow("$(inputs.i1 < 10)").replace("    when: '$(inputs.i1 < 10)'\n", "")
        assert "when:" not in workflow
        self._assert_refused(workflow, "needs a 'when' expression")

    def test_validate_loop_fail_on_tool_step(self):
        # gxformat2 keeps a loop on any step, as CWL allows; Galaxy refuses it on a tool step.
        body = ADD_ONE_BODY + "    when: $(true)\n    loop:\n      a: sum\n"
        self._assert_refused(
            single_loop_workflow("$(inputs.i1 < 10)", body=body), "a loop is only allowed on a subworkflow step"
        )

    def test_validate_loop_fail_all_iterations_of_parameter(self):
        # The body's o2 passes the parameter i2 through; a list of parameters is not supported yet.
        self._assert_refused(self._two_variable_loop("i1: o1", "all_iterations"), "output 'o2' is a parameter")

    def test_validate_loop(self):
        workflow_id = self._create(single_loop_workflow("$(inputs.i1 < 10)"))
        downloaded = self.workflow_populator.download_workflow(workflow_id, style="ga")
        loop_step = _step_by_label(downloaded["steps"], "loop")
        assert loop_step["loop"] == {"inputs": {"i1": {"output_source": "o1"}}, "output_method": "last_iteration"}
        assert loop_step["when"] == "$(inputs.i1 < 10)"
        reimported_id = self.workflow_populator.create_workflow(downloaded)
        reimported = self.workflow_populator.download_workflow(reimported_id, style="ga")
        assert _step_by_label(reimported["steps"], "loop")["loop"] == loop_step["loop"]
        format2 = self.workflow_populator.download_workflow(workflow_id, style="format2")
        assert _format2_step(format2, "loop")["loop"] == {"i1": {"outputSource": "o1"}}
        assert "outputMethod" not in _format2_step(format2, "loop")

    def test_format2_round_trip(self):
        # Galaxy adds tool versions and fills in tool state; the steps, their conditions, loops
        # and connections come back as written, up to gxformat2's normalisations of a loop.
        # gxformat2 exports every subworkflow step, loop or not, with ``type: tool`` beside its ``run``.
        subworkflow_exported_as_tool = {"type": ("subworkflow", "tool")}
        for name, workflow in ROUND_TRIP_WORKFLOWS.items():
            exported = self.workflow_populator.download_workflow(self._create(workflow), style="format2")
            diff = diff_workflows(yaml.safe_load(workflow), exported)
            assert not (diff.inputs.added or diff.inputs.removed or diff.inputs.changed), (name, diff)
            assert not (diff.outputs.added or diff.outputs.removed or diff.outputs.changed), (name, diff)
            assert not (diff.steps.added or diff.steps.removed), (name, diff)
            for key, change in diff.steps.changed.items():
                fields = {field: (value.before, value.after) for field, value in change.fields.items()}
                fields.pop("tool_version", None)
                assert fields in ({}, subworkflow_exported_as_tool), (name, key, change)
                assert change.connections_in.is_empty and change.connections_out.is_empty, (name, key, change)
                assert not (change.in_defaults or change.out_actions), (name, key, change)
            if name == "rules":
                # The explicit default is left out, and the shorthand comes back in the full form.
                loop_step = _format2_step(exported, "loop")
                assert "outputMethod" not in loop_step
                assert loop_step["loop"]["i2"] == {"outputSource": "o2"}
            if name == "falsy_defaults":
                assert _format2_step(exported, "loop")["loop"] == {
                    "i1": {"outputSource": "o1", "default": 0},
                    "go_on": {"outputSource": "go_on", "default": False},
                }

    def test_native_round_trip(self):
        # A native workflow exported to Format 2 and imported again keeps every loop and condition.
        for name, workflow in ROUND_TRIP_WORKFLOWS.items():
            native = self.workflow_populator.download_workflow(self._create(workflow), style="ga")
            native_id = self.workflow_populator.create_workflow(native)
            format2 = self.workflow_populator.download_workflow(native_id, style="format2")
            round_tripped = self.workflow_populator.download_workflow(self._create(format2), style="ga")
            assert _native_loops(round_tripped) == _native_loops(native), name

    def test_format2_import_refusals(self):
        # Galaxy's own checks of the feedback rule, reached through the server's Format 2 conversion.
        loop_step = f"""
class: GalaxyWorkflow
inputs:
  i1: int
steps:
  loop:
    in:
      i1: i1
    when: $(inputs.i1 < 10)
{{loop}}
    run:
{indent(ADD_TWO_BODY, " " * 6)}
"""
        for loop, message in (
            ("    loop:\n      i1: {outputSource: [o1, o2], pickValue: all_non_null}", "need pickValue (pick_value)"),
            ("    loop:\n      i1: [o1, o2]", "need pickValue (pick_value) 'first_non_null' or 'the_only_non_null'"),
            (
                "    loop:\n      i1: {outputSource: [o1, o2], pickValue: first_non_null, linkMerge: merge_flattened}",
                "linkMerge (link_merge) 'merge_flattened' is not supported yet",
            ),
            ("    loop:\n      i1: missing", "names 'missing', which is not an output of the subworkflow"),
            ("    outputMethod: all_iterations", "outputMethod is only valid with a loop"),
        ):
            self._assert_refused(loop_step.replace("{loop}", loop), message)

    def test_validate_loop_fail_no_ext(self):
        workflow = single_loop_workflow("$(inputs.i1 < 10)")
        workflow_id = self._create(workflow)
        with patch.object(self._app.config, "enable_beta_workflow_loop", False):
            self._assert_refused(workflow, "workflow loops are not enabled", status_code=403)
            # Native: the switch is checked before the loop's contents, which Format 2 cannot get wrong.
            native = to_native(workflow)
            _step_by_label(native["steps"], "loop")["loop"] = {"unknown": True}
            response = self.workflow_populator.create_workflow_response(native)
            self._assert_status_code_is(response, 403)
            assert "workflow loops are not enabled" in response.json()["err_msg"]
            history_id = self.dataset_populator.new_history()
            response = self.workflow_populator.invoke_workflow_raw(
                workflow_id, {"history_id": history_id, "inputs": {"0": 1}, "inputs_by": "step_index"}
            )
            self._assert_status_code_is(response, 403)
            assert "workflow loops are not enabled" in response.json()["err_msg"]

    def test_loop_nesting_depth_limit(self):
        self._create(nested_loops_workflow(4))
        self._assert_refused(nested_loops_workflow(5), "nested at most 4 deep")

    def test_loop_iteration_limit(self):
        with patch.object(self._app.config, "workflow_loop_max_iterations", 3):
            invocation = self._run_failing(
                single_loop_workflow("$(inputs.i1 < 10)"), {"i1": {"value": 1, "type": "raw"}}
            )
        assert invocation["messages"][0]["reason"] == "loop_failed"
        assert invocation["messages"][0]["details"] == "Loop reached the limit of 3 iterations set by the server."
        assert self._outcomes(invocation["id"]) == ["continue", "continue", "limit"]

    def test_loop_failed_body_job(self):
        # What the loop doesn't read doesn't stop it, as in a workflow without a loop.
        body = """
class: GalaxyWorkflow
inputs:
  i1: int
outputs:
  o1:
    outputSource: add/sum
steps:
  add:
    tool_id: expression_add_int
    in:
      a: i1
  fail:
    tool_id: job_properties
    state:
      thebool: true
      failbool: true
"""
        summary = self._run(
            single_loop_workflow("$(inputs.i1 < 4)", body=body), {"i1": {"value": 1, "type": "raw"}}, assert_ok=False
        )
        self.workflow_populator.wait_for_invocation_and_jobs(
            summary.history_id, summary.workflow_id, summary.invocation_id, assert_ok=False
        )
        assert self._outcomes(summary.invocation_id) == ["continue", "continue", "stop"]
        output = self.workflow_populator.get_invocation(summary.invocation_id)["outputs"]["o1"]["id"]
        content = self.dataset_populator.get_history_dataset_content(
            summary.history_id, dataset_id=output, wait=False, assert_ok=False
        )
        assert content.strip() == "4"
        failed_jobs = self.dataset_populator.history_jobs_for_tool(summary.history_id, "job_properties")
        assert [job["state"] for job in failed_jobs] == ["error"] * 3

    def test_loop_reading_the_output_of_a_failed_body_job(self):
        body = """
class: GalaxyWorkflow
inputs:
  i1: data
outputs:
  o1:
    outputSource: fail/out_file1
steps:
  fail:
    tool_id: job_properties
    state:
      thebool: true
      failbool: true
"""
        workflow = f"""
class: GalaxyWorkflow
inputs:
  i1: data
outputs:
  o1:
    outputSource: loop/o1
steps:
  loop:
    in:
      i1: i1
    when: $(inputs.i1.path !== null)
    loop:
      i1: o1
    run:
{indent(body, " " * 6)}
"""
        invocation = self._run_failing(workflow, {"i1": {"value": "1.txt", "type": "File"}})
        assert invocation["messages"][0]["reason"] == "dataset_failed"
        assert self._outcomes(invocation["id"]) == ["failed"]

    def _collection_loop(self, body_step: str) -> str:
        return f"""
class: GalaxyWorkflow
inputs:
  i1:
    type: collection
    collection_type: list
outputs:
  o1:
    outputSource: loop/o1
steps:
  loop:
    in:
      i1: i1
    when: $(true)
    loop:
      i1: o1
    run:
      class: GalaxyWorkflow
      inputs:
        i1:
          type: collection
          collection_type: list
      outputs:
        o1:
          outputSource: change/output
      steps:
        change:
{indent(body_step, " " * 10)}
"""

    def _run_collection_feedback(self, body_step: str, elements: list[dict[str, Any]]) -> dict[str, Any]:
        workflow = self._collection_loop(body_step)
        invocation = self._run_failing(workflow, {"i1": {"collection_type": "list", "elements": elements}})
        assert invocation["messages"][0]["reason"] == "loop_failed"
        assert self._outcomes(invocation["id"]) == ["failed"]
        return invocation["messages"][0]

    def test_loop_collection_feedback_must_keep_order(self):
        message = self._run_collection_feedback(
            "tool_id: __SORTLIST__\nin:\n  input: i1\n",
            [{"identifier": identifier, "content": "1"} for identifier in ("b", "a")],
        )
        assert (
            message["details"] == "Loop input 'i1' must keep its collection type, element identifiers and their order."
        )

    def test_loop_collection_feedback_must_keep_identifiers(self):
        # The empty element is dropped.
        message = self._run_collection_feedback(
            "tool_id: __FILTER_EMPTY_DATASETS__\nin:\n  input: i1\n",
            [{"identifier": "a", "content": "1"}, {"identifier": "b", "content": ""}],
        )
        assert (
            message["details"] == "Loop input 'i1' must keep its collection type, element identifiers and their order."
        )

    def test_loop_collection_feedback_must_stay_a_collection(self):
        message = self._run_collection_feedback(
            "tool_id: __EXTRACT_DATASET__\nin:\n  input: i1\n",
            [{"identifier": "a", "content": "1"}],
        )
        assert message["details"] == "Loop input 'i1' takes a dataset collection, output 'o1' is not one."

    def test_loop_default_stepinput(self):
        # The step input's default is the first iteration's i1, which the loop's valueFrom then counts up:
        # i1 = 5, 10, 15, then 20 stops. CWL picks the non-null values; none is null here.
        workflow = f"""
class: GalaxyWorkflow
outputs:
  o1:
    outputSource: loop/o1
steps:
  loop:
    in:
      i1:
        default: 5
    when: $(inputs.i1 < 20)
    loop:
      i1:
        valueFrom: $(inputs.i1 + 5)
    outputMethod: all_iterations
    run:
{indent(BIG_VALUES_BODY, " " * 6)}
"""
        summary = self._run(workflow, {})
        assert self._output_list(summary, "o1") == ("list", [8, 13, 18])

    def _file_contents_loop(self, contents_rule: str = "") -> str:
        # CWL builds a File from valueFrom; Galaxy has no File values, so valueFrom makes its contents,
        # a text, and gx_text writes it to a dataset. counter is no input of the CWL tool, but a
        # Galaxy loop only feeds back inputs of the subworkflow. contents gets a default because a
        # valueFrom alone does not satisfy a required subworkflow input; the valueFrom ignores it.
        return f"""
class: GalaxyWorkflow
inputs:
  limit: int
outputs:
  result:
    outputSource: step1/result
steps:
  step1:
    in:
      counter:
        default: 0
      limit: limit
      contents:
        default: ""
        valueFrom: "$('first,' + inputs.counter)"
    when: $(inputs.counter < inputs.limit)
    loop:
      counter:
        valueFrom: $(inputs.counter + 1)
{contents_rule}
    outputMethod: all_iterations
    run:
      class: GalaxyWorkflow
      inputs:
        counter: int
        contents: text
      outputs:
        result:
          outputSource: write/output
      steps:
        write:
          tool_id: gx_text
          in:
            parameter: contents
"""

    def _file_results(self, summary: RunJobsSummary) -> list[str]:
        """The CWL outputEval of each iteration's file: its contents, then its sha1 checksum."""
        _, contents = self._output_list(summary, "result")
        return [f"{content}-sha1${hashlib.sha1(str(content).encode()).hexdigest()}" for content in contents]

    def test_loop_and_value_from(self):
        # The step input's valueFrom applies to the first iteration's inputs, with counter 0: every
        # iteration sees "first,0", although counter counts up. Evaluating it again on those inputs
        # would give the same value; test_loop_step_input_value_from_on_constant_input catches that.
        summary = self._run(self._file_contents_loop(), {"limit": {"value": 5, "type": "raw"}})
        assert self._file_results(summary) == ["first,0-sha1$e445e7ebf0b1e19e5eb7f3e8e4d86f5424c4b103"] * 5
        assert self._outcomes(summary.invocation_id, "step1") == ["continue"] * 4 + ["stop"]

    def test_loop_value_from_2(self):
        # loop_value_from-2: the step input's valueFrom makes the first iteration's contents, the loop's
        # valueFrom those of the next iterations from the previous iteration's counter.
        contents_rule = "      contents:\n        valueFrom: \"$('first,' + (inputs.counter + 1))\""
        summary = self._run(self._file_contents_loop(contents_rule), {"limit": {"value": 5, "type": "raw"}})
        assert self._file_results(summary) == [
            "first,0-sha1$e445e7ebf0b1e19e5eb7f3e8e4d86f5424c4b103",
            "first,1-sha1$c2ee1cb0abf988529ae1d67c5a6798a9db9e133a",
            "first,2-sha1$7663c0076cdf1dbe14373237e8c2eea8735b04f2",
            "first,3-sha1$83b77de68c3c6cce92a381adc9159d6e59332545",
            "first,4-sha1$eb74efd51e4399144f465534f4077f515d996d57",
        ]

    def test_loop_when_reads_default_only_input(self):
        # limit has only a default on the step and is no input of the body; the when reads it.
        workflow = f"""
class: GalaxyWorkflow
inputs:
  i1: int
outputs:
  o1:
    outputSource: loop/o1
steps:
  loop:
    in:
      i1: i1
      limit:
        default: 7
    when: $(inputs.i1 < inputs.limit)
    loop:
      i1: o1
    run:
{indent(ADD_ONE_BODY, " " * 6)}
"""
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        assert self._output_value(summary, "o1") == 7
        assert len(self._iterations(summary.invocation_id)) == 6

    def _default_and_feedback_loop(self, output_method: str) -> str:
        return f"""
class: GalaxyWorkflow
outputs:
  o1:
    outputSource: loop/o1
steps:
  loop:
    in:
      i1:
        default: 5
    when: $(inputs.i1 < 10)
    loop:
      i1: o1
    outputMethod: {output_method}
    run:
{indent(ADD_ONE_BODY, " " * 6)}
"""

    def test_loop_step_input_default_and_feedback(self):
        # i1 starts from the step's default 5 and is then fed back: 5, 6, 7, 8, 9, then 10 stops.
        summary = self._run(self._default_and_feedback_loop("last_iteration"), {})
        assert self._output_value(summary, "o1") == 10
        assert len(self._iterations(summary.invocation_id)) == 5

    def test_loop_step_input_default_and_feedback_all_iterations(self):
        summary = self._run(self._default_and_feedback_loop("all_iterations"), {})
        assert self._output_list(summary, "o1") == ("list", [6, 7, 8, 9, 10])

    def test_loop_step_input_value_from_on_looped_input(self):
        # The valueFrom applies once, to the connected 1: i1 = 11, then fed back 12, 13, 14, and 15 stops.
        # Applied to each fed-back value it would give 11 -> 22 after one iteration; evaluated on
        # the connection again, 11 in every iteration until the limit.
        workflow = f"""
class: GalaxyWorkflow
inputs:
  i1: int
outputs:
  o1:
    outputSource: loop/o1
steps:
  loop:
    in:
      i1:
        source: i1
        valueFrom: $(self + 10)
    when: $(inputs.i1 < 15)
    loop:
      i1: o1
    run:
{indent(ADD_ONE_BODY, " " * 6)}
"""
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        assert self._output_value(summary, "o1") == 15
        assert len(self._iterations(summary.invocation_id)) == 4
        format2 = self.workflow_populator.download_workflow(summary.workflow_id, style="format2")
        assert _format2_step(format2, "loop")["in"]["i1"] == {"source": "i1", "valueFrom": "$(self + 10)"}

    def test_loop_step_input_value_from_on_constant_input(self):
        # i2 has no feedback rule: its valueFrom, a random number, is evaluated once and every
        # iteration adds the same i2. The iterations run over several scheduling passes, so an
        # evaluation per pass or per iteration would give the iterations different values.
        workflow = f"""
class: GalaxyWorkflow
inputs:
  i1: int
outputs:
  o1:
    outputSource: loop/o1
steps:
  loop:
    in:
      i1: i1
      i2:
        default: 0
        valueFrom: $(self + 1 + Math.floor(Math.random() * 1000000))
    when: $(inputs.i1 < 3 * inputs.i2)
    loop:
      i1: o1
    run:
{indent(ADD_TWO_BODY, " " * 6)}
"""
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        iterations = self._rounds(summary.invocation_id)
        i2_values = {loop_round["output_values"]["o2"] for loop_round in iterations}
        assert len(i2_values) == 1, i2_values
        (i2,) = i2_values
        assert len(iterations) == 3
        assert self._output_value(summary, "o1") == 1 + 3 * i2

    def test_loop_step_input_value_from_throws(self):
        # The valueFrom fails before the first test, as a when that throws does.
        workflow = single_loop_workflow("$(inputs.i1 < 10)").replace(
            "    in:\n      i1: i1\n",
            "    in:\n      i1:\n        source: i1\n        valueFrom: '${ throw new Error(\"failed\"); }'\n",
        )
        assert "valueFrom" in workflow
        invocation = self._run_failing(workflow, {"i1": {"value": 1, "type": "raw"}})
        assert invocation["messages"][0]["reason"] == "expression_evaluation_failed"
        assert invocation["messages"][0]["details"] == "value_from of step input 'i1' failed"
        assert self._outcomes(invocation["id"]) == ["failed"]
        assert self._iteration_states(invocation["id"]) == ["failed"]

    def test_loop_step_input_value_from_makes_first_when_false(self):
        # i1 = 1 + 100 fails the first test: no iteration runs, the outputs are skipped.
        workflow = single_loop_workflow("$(inputs.i1 < 10)", output_method="all_iterations").replace(
            "    in:\n      i1: i1\n", "    in:\n      i1:\n        source: i1\n        valueFrom: $(self + 100)\n"
        )
        assert "valueFrom" in workflow
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        assert self._outcomes(summary.invocation_id) == ["skipped"]
        assert self._output_list(summary, "o1") == ("list", [])
        body_jobs = self.dataset_populator.history_jobs_for_tool(summary.history_id, "expression_add_int")
        assert [job["state"] for job in body_jobs] == ["skipped"]

    def test_loop_step_input_value_from_on_inner_loop(self):
        # The inner loop's valueFrom gives its i1 10 * i2 once in each outer iteration; the inner
        # loop then counts it up twice. Evaluated once for all outer iterations, every list element
        # would be 12; applied per inner iteration, the inner loop would not end.
        workflow = """
class: GalaxyWorkflow
inputs:
  i1: int
  i2: int
outputs:
  o1:
    outputSource: loop1/o1
steps:
  loop1:
    in:
      i1: i1
      i2: i2
    when: $(inputs.i2 < 4)
    loop:
      i2:
        valueFrom: $(inputs.i2 + 1)
    outputMethod: all_iterations
    run:
      class: GalaxyWorkflow
      inputs:
        i1: int
        i2: int
      outputs:
        o1:
          outputSource: loop2/o1
      steps:
        loop2:
          in:
            i1:
              source: i1
              valueFrom: $(inputs.i2 * 10)
            i2: i2
          when: $(inputs.i1 < inputs.i2 * 10 + 2)
          loop:
            i1: o1
          run:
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
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}, "i2": {"value": 1, "type": "raw"}})
        assert self._output_list(summary, "o1") == ("list", [12, 22, 32])
        outer_iterations = self._iterations(summary.invocation_id, "loop1")
        inner_rounds = self._rounds(outer_iterations[0]["subworkflow_invocation_id"], "loop2")
        inner_round_counts = Counter(loop_round["parent_round_id"] for loop_round in inner_rounds)
        assert list(inner_round_counts.values()) == [2, 2, 2]

    def test_validate_loop_fail_step_input_on_data(self):
        # A default or a valueFrom on a dataset input of the loop step is not supported.
        data_body = """
class: GalaxyWorkflow
inputs:
  i1: int
  d: data
outputs:
  o1:
    outputSource: add/sum
steps:
  add:
    tool_id: expression_add_int
    in:
      a: i1
"""
        for step_input, message in (
            (
                "d:\n  default:\n    class: File\n    location: https://example.org/1.bed",
                "a default on input 'd' of a loop step, a dataset or collection input, is not supported",
            ),
            (
                "d:\n  source: d\n  valueFrom: $(self)",
                "valueFrom (value_from) is supported on parameter inputs only, not on data or collection inputs",
            ),
        ):
            workflow = f"""
class: GalaxyWorkflow
inputs:
  i1: int
  d: data
steps:
  loop:
    in:
      i1: i1
{indent(step_input, " " * 6)}
    when: $(inputs.i1 < 10)
    loop:
      i1: o1
    run:
{indent(data_body, " " * 6)}
"""
            self._assert_refused(workflow, message)

    def test_validate_loop_fail_value_from_on_when_only_input(self):
        workflow = f"""
class: GalaxyWorkflow
inputs:
  i1: int
steps:
  loop:
    in:
      i1: i1
      limit:
        default: 1
        valueFrom: $(self + 9)
    when: $(inputs.i1 < inputs.limit)
    loop:
      i1: o1
    run:
{indent(ADD_ONE_BODY, " " * 6)}
"""
        self._assert_refused(
            workflow, "a valueFrom (value_from) on input 'limit' of a loop step, which is not an input"
        )

    def _run_sleeping_loop(self, output_method: str = "last_iteration") -> RunJobsSummary:
        workflow = f"""
class: GalaxyWorkflow
inputs:
  i1: int
  data: data
steps:
  loop:
    in:
      i1: i1
      data: data
    when: $(inputs.i1 < 10)
    loop:
      i1: o1
    outputMethod: {output_method}
    run:
      class: GalaxyWorkflow
      inputs:
        i1: int
        data: data
      outputs:
        o1:
          outputSource: add/sum
      steps:
        add:
          tool_id: expression_add_int
          in:
            a: i1
        sleep:
          tool_id: cat_data_and_sleep
          state:
            sleep_time: 15
          in:
            input1: data
"""
        summary = self._run(
            workflow,
            {"i1": {"value": 1, "type": "raw"}, "data": {"value": "1.txt", "type": "File"}},
            assert_ok=False,
            wait=False,
        )

        def second_iteration_started():
            invocation = self.workflow_populator.get_invocation(summary.invocation_id, step_details=True)
            steps = [step for step in invocation["steps"] if step["workflow_step_label"] == "loop"]
            return steps[0]["iterations"] if steps and len(steps[0]["iterations"]) >= 2 else None

        wait_on(second_iteration_started, "second loop iteration")
        return summary

    def _assert_newest_iteration_cancelled(self, summary: RunJobsSummary, iterations_at_cancel: int) -> None:
        iterations = self._iterations(summary.invocation_id)
        # The iteration allocated in the pass during which the cancellation arrived may exist.
        assert iterations_at_cancel <= len(iterations) <= iterations_at_cancel + 1
        newest = iterations[-1]["subworkflow_invocation_id"]
        assert self.workflow_populator.get_invocation(newest)["state"] == "cancelled"
        body_jobs = self.dataset_populator.invocation_jobs(newest)
        assert "deleted" in {job["state"] for job in body_jobs}, body_jobs
        for job in self.dataset_populator.history_jobs(summary.history_id):
            assert job["state"] in ("ok", "skipped", "deleted"), job

    def test_cancel_loop(self):
        summary = self._run_sleeping_loop()
        iterations_at_cancel = len(self._iterations(summary.invocation_id))
        self.workflow_populator.cancel_invocation(summary.invocation_id)
        self.workflow_populator.wait_for_invocation(None, summary.invocation_id, assert_ok=False)
        self.dataset_populator.wait_for_history_jobs(summary.history_id)
        assert self.workflow_populator.get_invocation(summary.invocation_id)["state"] == "cancelled"
        self._assert_newest_iteration_cancelled(summary, iterations_at_cancel)

    def test_cancel_all_iterations_loop_builds_nothing(self):
        summary = self._run_sleeping_loop("all_iterations")
        self.workflow_populator.cancel_invocation(summary.invocation_id)
        self.workflow_populator.wait_for_invocation(None, summary.invocation_id, assert_ok=False)
        self.dataset_populator.wait_for_history_jobs(summary.history_id)
        assert self.workflow_populator.get_invocation(summary.invocation_id)["state"] == "cancelled"
        assert self._all_iterations_collections(summary.history_id) == []

    def test_cancel_loop_iteration(self):
        # Cancelling the subworkflow invocation of the running iteration cancels the loop.
        summary = self._run_sleeping_loop()
        iterations = self._iterations(summary.invocation_id)
        self.workflow_populator.cancel_invocation(iterations[-1]["subworkflow_invocation_id"])
        self.workflow_populator.wait_for_invocation(None, summary.invocation_id, assert_ok=False)
        self.dataset_populator.wait_for_history_jobs(summary.history_id)
        assert self.workflow_populator.get_invocation(summary.invocation_id)["state"] == "cancelled"
        self._assert_newest_iteration_cancelled(summary, len(iterations))


class TestWorkflowLoopExport(BaseWorkflowLoopIntegrationTestCase, UsesCeleryTasks):
    @classmethod
    def handle_galaxy_config_kwds(cls, config):
        super().handle_galaxy_config_kwds(config)
        UsesCeleryTasks.handle_galaxy_config_kwds(config)

    def test_ro_crate_main_entity_has_the_loop(self):
        summary = self._run(single_loop_workflow("$(inputs.i1 < 4)"), {"i1": {"value": 1, "type": "raw"}})
        crate_path = self.workflow_populator.download_invocation_to_store(
            summary.invocation_id, extension="rocrate.zip"
        )
        with zipfile.ZipFile(crate_path) as crate:
            metadata = json.loads(crate.read("ro-crate-metadata.json"))
            root = next(entity for entity in metadata["@graph"] if entity["@id"] == "./")
            main_entity = root["mainEntity"]["@id"]
            assert main_entity.endswith(".gxwf.yml")
            workflow = yaml.safe_load(crate.read(main_entity))
        assert _format2_step(workflow, "loop")["loop"] == {"i1": {"outputSource": "o1"}}

    def test_export_import_keeps_iterations(self):
        summary = self._run(single_loop_workflow("$(inputs.i1 < 4)"), {"i1": {"value": 1, "type": "raw"}})
        store_path = self.workflow_populator.download_invocation_to_store(summary.invocation_id, extension="tgz")
        history_id = self.dataset_populator.new_history()
        imported = self.workflow_populator.create_invocation_from_store(history_id, store_path=store_path)
        # The store holds the invocation and the one of its loop's body.
        assert len(imported) == 2
        imported_root = next(
            invocation
            for invocation in imported
            if any(
                step["workflow_step_label"] == "loop"
                for step in self.workflow_populator.get_invocation(invocation["id"], step_details=True)["steps"]
            )
        )
        imported_iterations = self._iterations(imported_root["id"])
        original_iterations = self._iterations(summary.invocation_id)
        assert [(iteration["iteration"], iteration["loop_outcome"]) for iteration in imported_iterations] == [
            (iteration["iteration"], iteration["loop_outcome"]) for iteration in original_iterations
        ]
        assert {iteration["subworkflow_invocation_id"] for iteration in imported_iterations}.isdisjoint(
            iteration["subworkflow_invocation_id"] for iteration in original_iterations
        )

    def test_export_import_keeps_all_iterations_output(self):
        workflow = single_loop_workflow("$(inputs.i1 < 4)", output_method="all_iterations")
        summary = self._run(workflow, {"i1": {"value": 1, "type": "raw"}})
        store_path = self.workflow_populator.download_invocation_to_store(summary.invocation_id, extension="tgz")
        history_id = self.dataset_populator.new_history()
        imported = self.workflow_populator.create_invocation_from_store(history_id, store_path=store_path)
        imported_root = next(
            invocation
            for invocation in imported
            if self.workflow_populator.get_invocation(invocation["id"])["output_collections"]
        )
        output = self.workflow_populator.get_invocation(imported_root["id"])["output_collections"]["o1"]
        # The archive holds no files, so the imported datasets are not ok; read the collection as it is.
        hdca = self._get(f"histories/{history_id}/contents/dataset_collections/{output['id']}").json()
        assert hdca["collection_type"] == "list"
        assert [element["element_identifier"] for element in hdca["elements"]] == ["0", "1", "2"]


class TestWorkflowLoopEmbeddedPulsar(BaseWorkflowLoopIntegrationTestCase):
    @classmethod
    def handle_galaxy_config_kwds(cls, config):
        super().handle_galaxy_config_kwds(config)
        config["job_config_file"] = EMBEDDED_PULSAR_JOB_CONFIG_FILE

    def test_loop_on_pulsar(self):
        # Feeds a dataset made on the Pulsar destination back into the next iteration.
        workflow = """
class: GalaxyWorkflow
inputs:
  i1: int
  data: data
outputs:
  o1:
    outputSource: loop/o1
  data:
    outputSource: loop/data
steps:
  loop:
    in:
      i1: i1
      data: data
    when: $(inputs.i1 < 4)
    loop:
      i1: o1
      data: data
    run:
      class: GalaxyWorkflow
      inputs:
        i1: int
        data: data
      outputs:
        o1:
          outputSource: add/sum
        data:
          outputSource: cat/out_file1
      steps:
        add:
          tool_id: expression_add_int
          in:
            a: i1
        cat:
          tool_id: cat
          in:
            input1: data
            queries_0|input2: data
"""
        summary = self._run(
            workflow, {"i1": {"value": 1, "type": "raw"}, "data": {"value": "simple_line.txt", "type": "File"}}
        )
        assert self._output_value(summary, "o1") == 4
        invocation = self.workflow_populator.get_invocation(summary.invocation_id)
        content = self.dataset_populator.get_history_dataset_content(
            summary.history_id, dataset_id=invocation["outputs"]["data"]["id"]
        )
        assert content == "This is a line of text.\n" * 8
        # Expression tools always run in the Galaxy process, the cat jobs run on Pulsar.
        history_id = self._app.security.decode_id(summary.history_id)
        destinations = self._app.model.session.scalars(
            select(Job.destination_id).where(Job.tool_id == "cat", Job.history_id == history_id)
        ).all()
        assert destinations == ["pulsar_embed"] * 3
