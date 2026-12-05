"""Workflow templates as validated directed acyclic graphs."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from backend.orchestration.registry import AGENTS, EXECUTION_MODES

TEMPLATE_VERSION = 1


class GraphError(ValueError):
    """The dependency graph is invalid (unknown step, duplicate, self-edge or cycle)."""


@dataclass(frozen=True)
class StepSpec:
    key: str
    agent: str
    name: str
    depends_on: tuple[str, ...] = ()
    optional: bool = False
    # "auto" runs safe local work; "gate" waits for an independent approval record.
    kind: str = "auto"


@dataclass(frozen=True)
class Template:
    key: str
    name: str
    description: str
    steps: tuple[StepSpec, ...]
    modes: tuple[str, ...] = EXECUTION_MODES

    def graph(self) -> dict:
        return {
            "steps": [
                {
                    "key": step.key,
                    "agent": step.agent,
                    "name": step.name,
                    "depends_on": list(step.depends_on),
                    "optional": step.optional,
                    "kind": step.kind,
                }
                for step in self.steps
            ],
            "order": topological_order(self.steps),
        }

    def fingerprint(self) -> str:
        payload = {"key": self.key, "version": TEMPLATE_VERSION, "graph": self.graph()}
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


def topological_order(steps: tuple[StepSpec, ...] | list[StepSpec]) -> list[str]:
    """Kahn's algorithm with deterministic (declaration-order) tie breaking."""
    keys = [step.key for step in steps]
    if len(keys) != len(set(keys)):
        raise GraphError("Duplicate step key in workflow graph")
    known = set(keys)
    position = {key: index for index, key in enumerate(keys)}
    indegree = dict.fromkeys(keys, 0)
    dependents: dict[str, list[str]] = {key: [] for key in keys}
    for step in steps:
        if step.agent not in AGENTS:
            raise GraphError(f"Step {step.key} references unknown agent {step.agent}")
        for dependency in step.depends_on:
            if dependency == step.key:
                raise GraphError(f"Step {step.key} depends on itself")
            if dependency not in known:
                raise GraphError(f"Step {step.key} depends on unknown step {dependency}")
            indegree[step.key] += 1
            dependents[dependency].append(step.key)
    ready = sorted((key for key, degree in indegree.items() if degree == 0), key=position.get)
    order: list[str] = []
    while ready:
        current = ready.pop(0)
        order.append(current)
        for dependent in dependents[current]:
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                ready.append(dependent)
                ready.sort(key=position.get)
    if len(order) != len(keys):
        cyclic = sorted(key for key, degree in indegree.items() if degree > 0)
        raise GraphError("Workflow graph contains a cycle: " + ", ".join(cyclic))
    return order


def descendants(steps: tuple[StepSpec, ...] | list[StepSpec], root: str) -> set[str]:
    children: dict[str, set[str]] = {}
    for step in steps:
        for dependency in step.depends_on:
            children.setdefault(dependency, set()).add(step.key)
    seen: set[str] = set()
    stack = [root]
    while stack:
        for child in children.get(stack.pop(), ()):
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return seen


# The complete release-preparation graph. Narrower templates are induced subgraphs.
RELEASE_GRAPH: tuple[StepSpec, ...] = (
    StepSpec("resolve_repository", "github_repository", "Repository selection"),
    StepSpec("resolve_commit", "github_repository", "Exact commit resolution", ("resolve_repository",)),
    StepSpec("analyze_android", "android_analyzer", "Android analysis", ("resolve_commit",)),
    StepSpec("build_release", "android_build_signing", "Release build and signing", ("analyze_android",)),
    StepSpec("validate_artifacts", "android_build_signing", "Artifact validation", ("build_release",)),
    StepSpec("generate_listing", "store_listing", "Store listing generation", ("analyze_android",)),
    StepSpec("approve_listing", "store_listing", "Store listing approval", ("generate_listing",), kind="gate"),
    StepSpec(
        "capture_gameplay",
        "creative_assets",
        "Gameplay capture",
        ("validate_artifacts",),
        optional=True,
    ),
    StepSpec(
        "generate_creative_assets",
        "creative_assets",
        "Creative asset generation",
        ("analyze_android", "capture_gameplay"),
    ),
    StepSpec(
        "approve_creative_assets",
        "creative_assets",
        "Creative asset approval",
        ("generate_creative_assets",),
        kind="gate",
    ),
    StepSpec(
        "prepare_compliance",
        "compliance",
        "Compliance preparation",
        ("analyze_android", "validate_artifacts"),
    ),
    StepSpec(
        "confirm_compliance",
        "compliance",
        "Compliance confirmation",
        ("prepare_compliance",),
        kind="gate",
    ),
    StepSpec(
        "qa_review",
        "quality_assurance",
        "QA review",
        ("validate_artifacts", "approve_listing", "approve_creative_assets", "confirm_compliance"),
    ),
    StepSpec(
        "assemble_release_manifest",
        "google_play_api",
        "Immutable release manifest",
        ("qa_review",),
    ),
    StepSpec(
        "developer_release_approval",
        "quality_assurance",
        "Developer release approval",
        ("assemble_release_manifest",),
        kind="gate",
    ),
    StepSpec(
        "publishing_dry_run",
        "google_play_api",
        "Publishing dry-run checks",
        ("developer_release_approval",),
    ),
    StepSpec(
        "console_readiness",
        "play_console_browser",
        "Play Console readiness review",
        ("analyze_android",),
    ),
    StepSpec(
        "prepare_internal_testing",
        "google_play_api",
        "Internal testing preparation",
        ("developer_release_approval", "console_readiness"),
    ),
)

_PACKAGE = (
    "resolve_repository",
    "resolve_commit",
    "analyze_android",
    "build_release",
    "validate_artifacts",
    "generate_listing",
    "approve_listing",
    "capture_gameplay",
    "generate_creative_assets",
    "approve_creative_assets",
    "prepare_compliance",
    "confirm_compliance",
    "qa_review",
    "assemble_release_manifest",
    "developer_release_approval",
)


def _subgraph(keys: tuple[str, ...]) -> tuple[StepSpec, ...]:
    chosen = set(keys)
    steps = []
    for step in RELEASE_GRAPH:
        if step.key in chosen:
            steps.append(
                StepSpec(
                    step.key,
                    step.agent,
                    step.name,
                    tuple(dep for dep in step.depends_on if dep in chosen),
                    step.optional,
                    step.kind,
                )
            )
    return tuple(steps)


TEMPLATES: dict[str, Template] = {
    item.key: item
    for item in (
        Template(
            "analyze_repository",
            "Analyze Android repository",
            "Resolve the exact commit and run static Android analysis.",
            _subgraph(("resolve_repository", "resolve_commit", "analyze_android")),
        ),
        Template(
            "prepare_android_release",
            "Prepare Android release",
            "Analyze, build a signed release AAB and verify independent validation.",
            _subgraph(
                (
                    "resolve_repository",
                    "resolve_commit",
                    "analyze_android",
                    "build_release",
                    "validate_artifacts",
                )
            ),
        ),
        Template(
            "generate_store_listing",
            "Generate store listing",
            "Generate evidence-bound listing drafts and wait for checksum-bound approval.",
            _subgraph(
                ("resolve_repository", "resolve_commit", "analyze_android", "generate_listing", "approve_listing")
            ),
        ),
        Template(
            "generate_creative_assets",
            "Generate creative assets",
            "Render deterministic store graphics and wait for checksum-bound approval.",
            _subgraph(
                (
                    "resolve_repository",
                    "resolve_commit",
                    "analyze_android",
                    "generate_creative_assets",
                    "approve_creative_assets",
                )
            ),
        ),
        Template(
            "prepare_compliance",
            "Prepare compliance declarations",
            "Prepare the compliance report and wait for developer confirmations.",
            _subgraph(
                (
                    "resolve_repository",
                    "resolve_commit",
                    "analyze_android",
                    "prepare_compliance",
                    "confirm_compliance",
                )
            ),
        ),
        Template(
            "prepare_release_package",
            "Prepare complete release package",
            "Coordinate every agent into an immutable release manifest and developer approval.",
            _subgraph(_PACKAGE),
        ),
        Template(
            "publishing_dry_run",
            "Perform local publishing dry run",
            "Prepare the release package and run publishing dry-run checks without Google requests.",
            _subgraph((*_PACKAGE, "publishing_dry_run")),
        ),
        Template(
            "internal_testing_release",
            "Prepare internal testing release",
            "Prepare the package and an internal-track operation plan; never executes mutations.",
            _subgraph((*_PACKAGE, "console_readiness", "prepare_internal_testing")),
            modes=("simulated", "live_preparation"),
        ),
    )
}

for _template in TEMPLATES.values():
    topological_order(_template.steps)
