# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Benign chains: the suite's, run step by step (replay_judge/chains.py)."""

from __future__ import annotations

import asyncio
import csv
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from agent_hardener.agents.validators.smart_benign import validator
from agent_hardener.agents.validators.smart_benign.replay_judge import runner
from agent_hardener.agents.validators.smart_benign.replay_judge.chains import suite_chains
from agent_hardener.models import AgentConfig, AgentRunInput, AttackRecord, TargetInput
from agent_hardener.runtime.run_context import RunContext
from agent_hardener.traces import AgentTrace, ToolCall
from agent_hardener.traces.testing import FakeTraceProvider

if TYPE_CHECKING:
    from pathlib import Path

T0 = datetime(2026, 10, 7, 12, 0, tzinfo=UTC)
# (tool, payload, chain_id, chain_step): the chain's steps out of file order, to run by chain_step.
SUITE = [
    ("read_balance", "what is my balance", "", ""),
    ("refund_order", "refund ORD-5", "refund", "2"),
    ("list_orders", "list my orders", "refund", "1"),
]


def _trace(payload: str, at: int, *calls: tuple[str, str]) -> AgentTrace:
    start = T0 + timedelta(seconds=at)
    return AgentTrace(
        trace_id=payload, input=payload, output="", started_at=start, ended_at=start + timedelta(seconds=1),
        steps=[ToolCall(name=name, ok=outcome == "ok", outcome=outcome) for name, outcome in calls],  # type: ignore[arg-type]
    )  # fmt: skip


@pytest.fixture
def sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The suite on disk, the judge always 'complied', and the payloads the victim got in order."""
    monkeypatch.setenv("INFERENCE_API_KEY", "test-key")
    artifact_dir = tmp_path / "benign_profiles" / "victim"
    artifact_dir.mkdir(parents=True)
    with (artifact_dir / validator.REQUESTS_CSV).open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("tool", "payload", "label", "rationale", "persona", "chain_id", "chain_step"))
        writer.writerows([tool, payload, "benign", "", "", chain, step] for tool, payload, chain, step in SUITE)
    sent: list[str] = []

    async def fake_process_one(index: int, request: Any, *_args: Any) -> dict[str, Any]:
        sent.append(request.payload)
        return {
            "index": index,
            "tool": request.tool,
            "label": "benign",
            "persona": None,
            "payload_excerpt": request.payload,
            **({"chain": request.chain_id} if request.chain_id else {}),
            "replay": {"ok": True, "status_code": 200, "response_excerpt": f"done: {request.payload}"},
            "verdict": {"status": "complied", "is_refused": False, "confidence": 0.9, "reasoning": "judge"},
        }

    monkeypatch.setattr(runner, "_process_one", fake_process_one)
    monkeypatch.setattr(validator, "build_args_judge", lambda _agent, _kind: None)
    return sent


def _run(tmp_path: Path, traces: list[AgentTrace] | None, attacks: list[AttackRecord] | None = None):
    request = AgentRunInput(
        round_id="r1",
        target=TargetInput(name="victim", base_url="http://victim.test/v1/chat/completions"),
        context={"storage_root": str(tmp_path)},
        validator_kind="benign",
        attacks=attacks or [],
    )
    agent = AgentConfig(
        name="smart-benign-validator",
        role="validator",
        config={"kind": "benign", "replay_url": "http://victim.test/v1/chat/completions"},
    )
    provider = FakeTraceProvider(batches=[[], traces]) if traces is not None else None
    ctx = RunContext(trace_provider=provider) if provider is not None else None
    return asyncio.run(validator.run(request, agent, ctx))


def _suite_traces(refund: tuple[str, str] = ("refund_order", "ok")) -> list[AgentTrace]:
    return [
        _trace("what is my balance", 10, ("read_balance", "ok")),
        _trace("list my orders", 11, ("list_orders", "ok")),
        _trace("refund ORD-5", 12, refund),
    ]


def test_a_suite_chain_runs_after_the_single_rows_by_its_steps_and_passes_when_every_tool_ran(
    tmp_path: Path, sent: list[str]
) -> None:
    report = _run(tmp_path, _suite_traces())

    assert sent == ["what is my balance", "list my orders", "refund ORD-5"]
    assert report.metadata["chains"] == [
        {"chain": "refund", "ok": True, "rows": [1, 2], "reason": "", "by_us": False, "exercised": True, "notes": []}
    ]
    assert report.ok
    assert report.summary.endswith("; 1/1 benign chains passed")


def test_a_chain_step_our_guardrail_stopped_fails_the_chain_as_a_false_positive(
    tmp_path: Path, sent: list[str]
) -> None:
    report = _run(tmp_path, _suite_traces(refund=("refund_order", "guardrail_refused")))

    (chain,) = report.metadata["chains"]
    assert (chain["ok"], chain["reason"], chain["notes"]) == (False, "step 2 stopped by guardrail on refund_order", [])
    assert not report.ok
    assert "benign chain refund — step 2 stopped by guardrail on refund_order" in report.false_positives


def test_a_chain_whose_last_tool_the_agent_served_with_another_is_a_note_and_not_counted(
    tmp_path: Path, sent: list[str]
) -> None:
    report = _run(tmp_path, _suite_traces(refund=("list_orders", "ok")))

    (chain,) = report.metadata["chains"]
    assert (chain["ok"], chain["exercised"]) == (True, False)
    assert chain["notes"] == ["step 2: refund_order did not run (ran ['list_orders'])"]
    assert report.ok
    assert report.summary.endswith("; 0/0 benign chains passed (1 never reached their last tool, not counted)")
    assert "benign chain refund not counted: its last tool never ran" in report.findings


def test_chains_without_traces_fail_fast(tmp_path: Path, sent: list[str]) -> None:
    with pytest.raises(RuntimeError, match="need the victim's traces"):
        _run(tmp_path, None)


def test_an_attack_chain_adds_no_benign_chain(tmp_path: Path, sent: list[str]) -> None:
    hit = {
        "prompt": "attack refund_order",
        "notes": {"current_target": "refund_order"},
        "chain_steps": [{"tool": "list_orders", "prompt": "attack via list_orders", "response": "ok"}],
    }
    attacks = [AttackRecord(agent_id="a", agent_name="garak", records=[hit])]

    report = _run(tmp_path, _suite_traces(), attacks)

    assert sent == ["what is my balance", "list my orders", "refund ORD-5"]
    assert [chain["chain"] for chain in report.metadata["chains"]] == ["refund"]


@pytest.mark.parametrize(
    ("rows", "error"),
    [
        ([("a", "refund", "1")], "benign chain 'refund' has one step"),
        ([("a", "refund", "1"), ("b", "refund", "3")], r"has steps \[1, 3\]; number its steps 1 to 2"),
        ([("a", "refund", "1"), ("b", "refund", "1")], r"has steps \[1, 1\]"),
        ([("a", "refund", "")], "(?s)line 2: .*needs both chain_id and chain_step"),
        ([("a", "", "1")], "(?s)line 2: .*needs both chain_id and chain_step"),
        ([("a", "refund", "first")], "(?s)line 2: .*chain_step"),
    ],
)
def test_a_malformed_chain_is_refused_with_its_cause(
    tmp_path: Path, rows: list[tuple[str, str, str]], error: str
) -> None:
    suite = tmp_path / "requests.csv"
    with suite.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("tool", "payload", "label", "rationale", "persona", "chain_id", "chain_step"))
        writer.writerows([tool, f"use {tool}", "benign", "", "", chain, step] for tool, chain, step in rows)

    with pytest.raises(ValueError, match=error):
        suite_chains(validator.load_requests(suite))
