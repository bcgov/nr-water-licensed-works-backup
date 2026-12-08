"""Tests for the GitHub Actions workflow files.

    python -m pytest tests -q

GitHub switches off a public repository's scheduled workflows after 60 days
without a push. It switched off Checks on 2026-11-23, and no check ran for
over two weeks. So each scheduled workflow has a keep-schedules-on job that
switches every scheduled workflow back on. These tests keep that job complete
in every copy, and keep its extra permission (actions: write) to itself.

They only read the workflow files. Nothing here touches GitHub.
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
KEEPALIVE_JOB = "keep-schedules-on"


def load(path):
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def all_workflows():
    """File name -> parsed workflow, for every workflow file."""
    found = {path.name: load(path) for path in sorted(WORKFLOWS.glob("*.yml"))}
    assert found, "no workflow files were found, so these tests prove nothing"
    return found


def triggers(workflow):
    """The workflow's `on:` block. PyYAML reads a bare `on` key as the boolean
    True (YAML 1.1), so both spellings are looked up."""
    return workflow.get("on", workflow.get(True)) or {}


def scheduled_workflows():
    """File name -> parsed workflow, for every workflow with a schedule."""
    found = {
        name: workflow for name, workflow in all_workflows().items()
        if "schedule" in triggers(workflow)
    }
    assert found, "no scheduled workflow was found, so these tests prove nothing"
    return found


def keepalive_script(name, workflow):
    job = workflow["jobs"].get(KEEPALIVE_JOB)
    assert job, f"{name} has a schedule but no {KEEPALIVE_JOB} job"
    return "\n".join(step.get("run", "") for step in job["steps"])


def test_every_scheduled_workflow_switches_every_scheduled_workflow_back_on():
    """A workflow GitHub has switched off comes back at its own next run or
    at the other workflow's, so the list must name every scheduled workflow.
    A new or renamed scheduled workflow fails here until it is in the list
    and has the job itself."""
    scheduled = scheduled_workflows()
    for name, workflow in scheduled.items():
        script = keepalive_script(name, workflow)
        named = set(re.findall(r"[\w-]+\.yml", script))
        assert named == set(scheduled), (
            f"{name}'s {KEEPALIVE_JOB} job switches on {sorted(named)}, but the "
            f"workflows with a schedule are {sorted(scheduled)}"
        )
        assert "--method PUT" in script and "/enable" in script


def test_a_workflow_switched_off_by_hand_stays_off():
    """Someone may switch a workflow off on purpose, for example during a
    restore. The keepalive must not undo that."""
    for name, workflow in scheduled_workflows().items():
        assert "disabled_manually" in keepalive_script(name, workflow)


def test_the_keepalive_job_is_the_same_in_every_copy():
    """One job, copied into each scheduled workflow. A fix made to one copy
    only would leave the other workflow with the old behaviour."""
    jobs = {
        name: workflow["jobs"][KEEPALIVE_JOB]
        for name, workflow in scheduled_workflows().items()
    }
    first = next(iter(jobs.values()))
    for name, job in jobs.items():
        assert job == first, f"the {KEEPALIVE_JOB} job in {name} differs from the other copy"


def test_the_keepalive_job_stands_alone():
    """It holds actions: write, so it runs only the GitHub CLI that comes with
    the runner: no checkout, no action, no secret. It does not wait for the
    main job (`needs:`), because a failed backup or check would then skip it,
    and the schedule would depend on the data job succeeding."""
    for name, workflow in scheduled_workflows().items():
        job = workflow["jobs"][KEEPALIVE_JOB]
        assert "needs" not in job, f"{name}: {KEEPALIVE_JOB} waits for another job"
        assert "if" not in job, f"{name}: {KEEPALIVE_JOB} has a condition"
        for step in job["steps"]:
            assert "uses" not in step, f"{name}: {KEEPALIVE_JOB} runs an action"
        assert "secrets." not in yaml.safe_dump(job), f"{name}: {KEEPALIVE_JOB} reads a secret"


def test_only_the_keepalive_job_has_more_than_read_access():
    """Every workflow gives read access to the repository and nothing else.
    The one exception is the keepalive job, which gets actions: write and
    nothing else. The jobs that install arcgis hold the ArcGIS Online and
    object storage credentials, and must not also be able to change the
    repository or its workflows."""
    for name, workflow in all_workflows().items():
        assert workflow.get("permissions") == {"contents": "read"}, (
            f"{name} must give the workflow contents: read and nothing more"
        )
        for job_name, job in workflow["jobs"].items():
            if job_name == KEEPALIVE_JOB:
                assert job.get("permissions") == {"actions": "write"}, (
                    f"{name}: {KEEPALIVE_JOB} must have actions: write and nothing else"
                )
            else:
                assert "permissions" not in job, (
                    f"{name}: job '{job_name}' sets its own permissions"
                )
