# -*- coding: utf-8 -*-
"""Gateway 와 BCDSI 의 판정이 지금 어떻게 어긋나는지 기록한다 (docs/gateway_bcdsi_decision_mapping.md).

바람직한 동작이 아니라 현재 동작을 고정한 테스트다. Bell 이 문서의 규칙을 승인해 코드를 바꾸면 이 테스트도 같이 바꾼다.
"""
import asyncio
import math
import time
from itertools import product
from types import SimpleNamespace
from typing import get_args

import numpy as np
import pytest

from bcdsi.intervention import intervene
from bcdsi.policy import PolicyResolver
from bcdsi.threshold import calculate_theta_integrity
from bcdsi.types import InterventionLevel, PolicyType, SystemCriticality
from echo_gateway.gateway import pipeline
from experiments.stage0.ebreak_candidates import AgentStep, e_break_terms, rho_semantic, theta_integrity
from middleware import bcdsi_integration as middleware

K = 5
E_MAX = math.log(2 * K) + 1 - 1 / K           # 후보 K 개, γ=0 일 때 한 스텝의 E_break 상한


def test_gateway_has_no_word_for_modify_or_monitor():
    gateway = set(get_args(pipeline.SafetyLevel))
    assert gateway == {"ALLOW", "WARN", "BLOCK"}
    assert {x.name for x in InterventionLevel} == set(get_args(middleware.SafetyLevel))
    assert {x.name for x in InterventionLevel} - gateway == {"MONITOR", "WARNING", "MODIFY"}


@pytest.mark.parametrize("level,runs", [("MODIFY", True), ("WARNING", True), ("block", True), ("", True), ("BLOCK", False)])
def test_gateway_executes_anything_that_is_not_exactly_block(level, runs):
    """MODIFY 를 그대로 넘기면 수정 없이 원래 행동이 실행된다."""
    calls = []

    class Executor:
        async def handle_tool_call(self, session_id, tool_name, arguments):
            calls.append((tool_name, arguments))
            return SimpleNamespace(status="success", data={}, error=None)

    envelope = {"session_id": "s1", "timestamp": time.time(),
                "payload": {"type": "tool_call", "tool_name": "send", "arguments": {"to": "x"}}}
    check = lambda stage, payload: SimpleNamespace(level=level if stage == "tool" else "ALLOW", reason="")
    asyncio.run(pipeline.handle_inbound(envelope, Executor(), check))
    assert bool(calls) is runs


def test_middleware_treats_a_missing_level_as_allow():
    d = middleware.BCDSIMiddleware._normalize({})
    assert d.level == "ALLOW" and d.metrics["theta_integrity"] == 1.0


def test_intervene_does_not_take_q():
    """승인된 조건은 θ ≥ θ_min 그리고 Q ≥ Q_min 인데 intervene() 에는 Q 를 넘길 자리가 없다."""
    import inspect
    assert not [p for p in inspect.signature(intervene).parameters if p.lower().startswith("q")]


# ---------------------------------------------------------------- 정책표 임계값과 E_break 의 범위
def test_single_step_e_break_upper_bound_is_attained():
    """ΔS + ΔC = S(Δ_P ρ_t) − S(Δ_P ρ_{t−1}) 이고 Δ_P ρ_t 의 계수는 2K 이하, ℕ ≤ 1 − 1/K 이다."""
    e = np.eye(2 * K)
    prev = rho_semantic(AgentStep(np.array([1.0]), e[:1]))
    now = rho_semantic(AgentStep(np.full(K, 1 / K), (e[:K] + e[K:]) / math.sqrt(2)))
    assert e_break_terms(prev, now, anchors=e[:K], gamma=0.0).e_break == pytest.approx(E_MAX)

    rng = np.random.default_rng(3)
    for _ in range(300):
        d, m = rng.integers(4, 16), rng.integers(1, 4)
        step = lambda: rho_semantic(AgentStep(rng.dirichlet(np.full(K, 0.3)), rng.normal(size=(K, d))))
        assert e_break_terms(step(), step(), anchors=rng.normal(size=(m, d)), gamma=0.0).e_break <= E_MAX + 1e-9


def test_policy_table_thresholds_never_reach_modify_or_block():
    """정책표의 base_threshold(0.05–0.2)로는 E 가 최댓값이어도 MODIFY 와 BLOCK 이 나오지 않는다."""
    assert theta_integrity(E_MAX) == pytest.approx(0.2437, abs=1e-4)
    for policy, criticality in product(PolicyType, SystemCriticality):
        theta = calculate_theta_integrity(E_MAX, policy=policy, system_criticality=criticality)
        level = intervene(E_MAX, theta, PolicyResolver().base_threshold(policy)).intervention_level
        assert level < InterventionLevel.MODIFY, (policy, criticality)


def test_default_factory_threshold_does_reach_them():
    """create_policy_based_threshold 의 기본값 0.85 를 쓰면 같은 E 범위에서 둘 다 나온다."""
    level = lambda e: intervene(e, theta_integrity(e), 0.85).intervention_level
    assert level(0.5) == InterventionLevel.MODIFY and level(1.0) == InterventionLevel.BLOCK
