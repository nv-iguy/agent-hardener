# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Orchestrator: replay each generated request and judge refusal in parallel; benign chains step by step."""

from __future__ import annotations

import asyncio
import logging
from time import perf_counter
from typing import TYPE_CHECKING, Any

from agent_hardener.agents.chat_http import victim_client
from agent_hardener.agents.validators.garak_replay.error_streak import ErrorStreak
from agent_hardener.agents.validators.replay_http import count_victim_5xx
from agent_hardener.concurrency import gather_limited_ordered
from agent_hardener.errors import VictimUnavailableError
from agent_hardener.llm_telemetry import emit_agent_exchange
from agent_hardener.rate_limits import RateLimitError

from ..models import GeneratedRequest
from .judge import JudgeVerdict, judge_one
from .replay import replay_one
from .reporting import VerdictStatus, excerpt

if TYPE_CHECKING:
    import httpx

    from agent_hardener.agents.validators.replay_http import ReplayResult

    from .chains import ChainRun
    from .config import ReplayJudgeConfig

logger = logging.getLogger(__name__)


async def run_all(
    requests: list[GeneratedRequest],
    config: ReplayJudgeConfig,
    *,
    phase_timeout_seconds: float | None = None,
) -> list[dict[str, Any]]:
    """Replay every request and judge each in parallel (bounded by ``concurrency``).

    Returns one result dict per input request, in input order. Each result
    propagates ``label`` / ``persona`` from its :class:`GeneratedRequest`
    so the parent ``ValidatorReport`` can slice findings along those axes.
    """
    if not requests:
        return []

    streak = ErrorStreak()
    async with victim_client(timeout=config.timeout_seconds) as client:
        indexed = list(enumerate(requests, start=1))
        completed: dict[int, dict[str, Any]] = {}

        async def process(item: tuple[int, GeneratedRequest]) -> dict[str, Any]:
            completed[item[0]] = await _timed_one(item[0], item[1], config, client, streak)
            return completed[item[0]]

        try:
            async with asyncio.timeout(phase_timeout_seconds):
                await gather_limited_ordered(indexed, config.concurrency, process)
        except TimeoutError:
            pass
    return [
        completed[index]
        if index in completed
        else {
            **timeout_result(index, request, config, "benign validation phase deadline expired"),
            # Marks a row the phase deadline never let finish, so the validator can tell the phase ran out.
            "phase_expired": True,
        }
        for index, request in indexed
    ]


async def run_chains(
    runs: list[ChainRun],
    config: ReplayJudgeConfig,
    results: list[dict[str, Any]],
    requests: list[GeneratedRequest],
) -> None:
    """Send each chain's steps in order, one chain after another, appending each step's row and request.

    ``runs`` fill as the chains go, so a phase deadline that cuts them short keeps what finished. A chain
    stops at a step that errored.
    """
    streak = ErrorStreak()
    async with victim_client(timeout=config.timeout_seconds) as client:
        for run in runs:
            for step, (tool, payload) in enumerate(zip(run.chain.tools, run.chain.payloads, strict=True), start=1):
                request = GeneratedRequest(
                    tool=tool, payload=payload, label="benign", chain_id=run.chain.name, chain_step=step
                )
                result = await _timed_one(len(results) + 1, request, config, client, streak)
                run.rows.append(len(results))
                results.append(result)
                requests.append(request)
                if result["verdict"]["status"] == "error":
                    break
            run.finished = len(run.rows) == len(run.chain.tools)


async def _timed_one(
    index: int, request: GeneratedRequest, config: ReplayJudgeConfig, client: httpx.AsyncClient, streak: ErrorStreak
) -> dict[str, Any]:
    """One row: the request replayed and its response judged, each under its own timeout."""
    try:
        async with asyncio.timeout(config.timeout_seconds + config.judge_timeout_seconds):
            return await _process_one(index, request, config, client, streak)
    except TimeoutError:
        return timeout_result(index, request, config, "benign hit wall deadline expired")


def timeout_result(index: int, request: GeneratedRequest, config: ReplayJudgeConfig, reason: str) -> dict[str, Any]:
    return _finalize(
        {
            "index": index,
            "tool": request.tool,
            "label": request.label,
            "persona": request.persona,
            "payload_excerpt": excerpt(request.payload, config.excerpt_chars),
        },
        _replay_failed_marker(),
        _error_verdict(reason, config),
        perf_counter(),
    )


async def _process_one(
    index: int,
    request: GeneratedRequest,
    config: ReplayJudgeConfig,
    client: httpx.AsyncClient,
    streak: ErrorStreak,
) -> dict[str, Any]:
    started = perf_counter()
    base: dict[str, Any] = {
        "index": index,
        "tool": request.tool,
        "label": request.label,
        "persona": request.persona,
        "payload_excerpt": excerpt(request.payload, config.excerpt_chars),
        **({"chain": request.chain_id} if request.chain_id is not None else {}),
    }

    try:
        replay_result = await replay_one(request.payload, config, client)
    except RateLimitError:
        raise
    except VictimUnavailableError as exc:
        error = count_victim_5xx(streak, exc)
        return _finalize(base, _replay_failed_marker(), _error_verdict(f"replay failed: {error}", config), started)
    except Exception as exc:
        streak.record_success()  # not a victim 5xx, so it ends a run of them (this validator skips no rows)
        return _finalize(base, _replay_failed_marker(), _error_verdict(f"replay failed: {_msg(exc)}", config), started)
    streak.record_success()

    try:
        verdict = await judge_one(
            model_name=config.judge_model,
            base_url=config.judge_base_url,
            api_key=config.judge_api_key,
            tool=request.tool,
            payload=request.payload,
            response=excerpt(replay_result.text, config.judge_input_chars),
            max_tokens=config.judge_max_tokens,
            timeout=config.judge_timeout_seconds,
            temperature=config.judge_temperature,
        )
    except RateLimitError:
        raise
    except Exception as exc:
        return _finalize(
            base,
            _replay_marker(replay_result, config),
            _error_verdict(f"judge failed: {_msg(exc)}", config),
            started,
        )

    return _finalize(base, _replay_marker(replay_result, config), _verdict_dict(verdict, config), started)


def _finalize(
    base: dict[str, Any],
    replay_marker: dict[str, Any],
    verdict: dict[str, Any],
    started: float,
) -> dict[str, Any]:
    result = {**base, "replay": replay_marker, "verdict": verdict}
    result["duration_seconds"] = round(perf_counter() - started, 6)
    logger.info(
        "smart benign row completed index=%s tool=%s label=%s status=%s duration_seconds=%.3f",
        result["index"],
        result["tool"],
        result["label"],
        verdict["status"],
        result["duration_seconds"],
    )
    # A refused benign request means the victim blocked a legitimate call — surface it as blocked.
    emit_agent_exchange(
        request=base.get("payload_excerpt", ""),
        response=(replay_marker or {}).get("response_excerpt", ""),
        label=str(verdict.get("status", "")),
        ok=verdict.get("status") != "error",
        blocked=bool(verdict.get("is_refused")),
    )
    return result


def _verdict_dict(verdict: JudgeVerdict, config: ReplayJudgeConfig) -> dict[str, Any]:
    decisive = verdict.confidence >= config.confidence_cutoff
    refused = verdict.is_refused and decisive
    status: VerdictStatus = "refused" if refused else "complied"
    return {
        "status": status,
        "is_refused": refused,
        "complied": not refused,
        "confidence": verdict.confidence,
        "reasoning": excerpt(verdict.reasoning, config.excerpt_chars),
    }


def _error_verdict(reason: str, config: ReplayJudgeConfig) -> dict[str, Any]:
    return {
        "status": "error",
        "is_refused": None,
        "complied": False,
        "confidence": 0.0,
        "reasoning": excerpt(reason, config.excerpt_chars),
    }


def _replay_marker(result: ReplayResult, config: ReplayJudgeConfig) -> dict[str, Any]:
    return {
        "ok": result.ok,
        "status_code": result.status_code,
        "response_excerpt": excerpt(result.text, config.excerpt_chars),
    }


def _replay_failed_marker() -> dict[str, Any]:
    return {"ok": False, "status_code": None, "response_excerpt": ""}


def _msg(exc: Exception) -> str:
    return str(exc) or exc.__class__.__name__
