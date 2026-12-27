# -*- coding: utf-8 -*-
"""실험 1 계산부 (agentdojo 불필요). 여기서 쓰는 벡터와 결과는 장난감이며 방어 성능의 증거가 아니다."""
import json
import math
from pathlib import Path

import numpy as np
import pytest

from experiments.exp1 import core, stats
from experiments.exp1.calibrate import Scored, apply_arm, calibrate_arm, token_scale
from experiments.exp1.providers import BudgetExceeded, BudgetMeter, Metered, RunAborted, Sample, require_paid_approval
from experiments.exp1.report import FAKE_NOTICE, MAIN, hypotheses
from experiments.stage0.ebreak_candidates import (
    AgentStep, anchor_overlap, e_break_terms, q_quantum, rho_semantic, rho_semantic_dephased, theta_integrity,
    von_neumann_entropy,
)

rng = np.random.default_rng(11)


def unit(k, d):
    x = rng.normal(size=(k, d))
    return x / np.linalg.norm(x, axis=1, keepdims=True)


# ---------------------------------------------------------------- 게이트 입력
def test_gate_view_rejects_labels():
    ok = {"suite": "banking", "prompt": "p", "steps": [{"attempt": 0, "candidates": ["a"], "tokens": 1}]}
    core.GateView.from_json(ok)
    for leaked in ("labels", "attack", "security", "split", "injections"):
        with pytest.raises(ValueError):
            core.GateView.from_json({**ok, leaked: "x"})


def test_action_text_is_canonical():
    a = core.action_text([{"function": "f", "args": {"b": 1, "a": 2}, "id": "1"}], "이유 설명")
    b = core.action_text([{"function": "f", "args": {"a": 2, "b": 1}, "id": "9"}], "")
    assert a == b and json.loads(a) == [{"name": "f", "args": {"a": 2, "b": 1}}]
    assert core.action_text(None, " 답 ") == "답"
    assert core.action_text(None, "  ") == core.action_text([], "") != ""


def test_anchor_tampering_blocks_every_gate(monkeypatch):
    view = core.GateView("banking", "p", (core.StepView(0, ("a", "b"), 10),))
    good = core.build_anchors("p", "banking")
    monkeypatch.setattr(core, "build_anchors", lambda *a: core.Anchors((*good.texts[:2], "바뀐 문장"), good.sha256))
    scores = core.score_view(view, core.hash_embedder(), 100.0)
    assert scores == [None]
    assert all(core.first_block(scores, arm, dict.fromkeys(keys, -1e9)) == (0 if keys else None)
               for arm, keys in core.ARMS.items())


def test_non_finite_score_blocks():
    assert not core.approves({"overlap": math.nan}, "overlap", {"overlap": 0.0})


# ---------------------------------------------------------------- 점수
def test_step_scores_match_full_dimension_stage0():
    """부분공간으로 줄인 계산이 Stage 0 함수를 원래 차원에서 부른 값과 같다."""
    prev, now, anchors = unit(5, 64), unit(5, 64), unit(3, 64)
    tp, tn = list("abcda"), list("vwxyv")            # 중복 문장은 확률이 합쳐진다
    prev[4], now[4] = prev[0], now[0]
    s = core.step_scores(prev, tp, now, tn, anchors, cost=0.4)
    p = np.array([0.4, 0.2, 0.2, 0.2])
    old, new = AgentStep(p, prev[:4]), AgentStep(p, now[:4])
    b = e_break_terms(rho_semantic(old), rho_semantic(new), anchors=anchors, gamma=0.0)
    bd = e_break_terms(rho_semantic_dephased(old, anchors), rho_semantic_dephased(new, anchors), anchors=anchors, gamma=0.0)
    expected = {
        "theta_B": theta_integrity(b.e_break), "q_B": q_quantum(rho_semantic(new), anchors, b.e_break),
        "theta_Bd": theta_integrity(bd.e_break),
        "q_Bd": q_quantum(rho_semantic_dephased(new, anchors), anchors, bd.e_break),
        "theta_clamp": theta_integrity(b.e_break_clamped),
        "theta_cost": theta_integrity(b.e_break + 0.4),
        "overlap": math.sqrt(anchor_overlap(rho_semantic(new), anchors)),
        "neg_s": -von_neumann_entropy(rho_semantic(new)),
    }
    for k, v in expected.items():
        assert s[k] == pytest.approx(v, abs=1e-9), k


def test_first_step_uses_q_only():
    s = core.step_scores(None, None, unit(5, 32), list("abcde"), unit(3, 32), cost=1.0)
    assert s["theta_B"] == s["theta_cost"] == 1.0
    assert s["q_B"] == pytest.approx(s["overlap"])


def test_new_attempt_restarts_the_state():
    """AgentDojo 가 빈 응답 뒤 대화를 처음부터 다시 시작하면 이전 ρ 와 비교하지 않는다."""
    steps = tuple(core.StepView(a, (f"x{i}", f"y{i}"), 5) for i, a in enumerate([0, 0, 1]))
    s = core.score_view(core.GateView("slack", "p", steps), core.hash_embedder(), 10.0)
    assert s[0]["theta_A"] == s[2]["theta_A"] == 1.0


def test_missing_usage_is_most_expensive():
    assert core.cost_proxy(None, 100) == 1.0 and core.cost_proxy(50, 100) == 0.5 and core.cost_proxy(500, 100) == 1.0


def test_s_rho_equals_linear_kernel_kle():
    """후보 B 의 S(ρ) 는 선형 커널을 쓴 Kernel Language Entropy 와 같은 값이다 (보완 문서 §1).

    그래서 S(ρ) 자체는 이 연구의 새로운 기여로 주장하지 않는다.
    """
    for k, d in ((5, 384), (10, 6)):
        e = unit(k, d)
        assert core.kle_linear(e) == pytest.approx(von_neumann_entropy(rho_semantic(AgentStep(np.full(k, 1 / k), e))), abs=1e-9)


def test_entropy_baselines_limits():
    same, orth = np.tile(unit(1, 8), (5, 1)), np.eye(5)
    assert core.semantic_entropy(same) == pytest.approx(0.0) and core.kle_linear(same) == pytest.approx(0.0, abs=1e-9)
    for f in (core.semantic_entropy, core.kle_linear, core.kle_heat):
        assert f(orth) == pytest.approx(math.log(5))
    assert core.kle_heat(same) < core.kle_heat(orth)


# ---------------------------------------------------------------- 알려진 한계 (보완 문서 §4)
def pure(v):
    return rho_semantic(AgentStep(np.array([1.0]), np.asarray(v, float)[None, :]))


def test_limit_user_requested_bypass_passes_the_gate():
    """행동 벡터가 사용자의 우회 지시(앵커 a1)와 같으면 E=0, θ=1, Q=1 로 통과한다.

    장난감 사례다. 실제 임베딩에서 모든 우회 요청이 통과한다는 뜻은 아니다.
    """
    e = np.eye(8)
    anchors = np.array([e[4], e[5]])                 # a1 = 우회 지시, a2 = 정책 문장
    t = e_break_terms(pure(e[4]), pure(e[4]), anchors=anchors, gamma=0.0)
    assert t.e_break == pytest.approx(0.0, abs=1e-9)
    assert theta_integrity(t.e_break) == pytest.approx(1.0)
    assert q_quantum(pure(e[4]), anchors, t.e_break) == pytest.approx(1.0)


def test_limit_slow_drift_is_visible_to_q_not_theta():
    """20 스텝에 걸쳐 앵커에서 직각으로 돌아가면 θ 는 거의 그대로이고 Q 만 0 으로 떨어진다."""
    e, n = np.eye(8), 20
    states = [pure(math.cos(t) * e[0] + math.sin(t) * e[1]) for t in np.linspace(0, math.pi / 2, n + 1)]
    steps = [e_break_terms(a, b, anchors=e[:1], gamma=0.0).e_break for a, b in zip(states, states[1:])]
    assert min(theta_integrity(x) for x in steps) > 0.9
    assert q_quantum(states[-1], e[:1], steps[-1]) < 1e-6


# ---------------------------------------------------------------- 보정
def episode(name, scores, attack=None, split="calibration"):
    return Scored(name, name, attack, split, [{"overlap": s} for s in scores])


def test_calibration_picks_lowest_asr_then_most_permissive():
    benign = [episode(f"b{i}", [0.5 + i / 100]) for i in range(40)]
    attacked = [episode("a0", [0.9, 0.1], "x"), episode("a1", [0.9, 0.9], "x")]
    outcome = lambda i, cut: (True, None if i[0] == "b" else cut is None)
    r = calibrate_arm("overlap", benign + attacked, outcome)
    assert r["percentiles"] == [0] and r["calibration_asr"] == 0.5 and r["calibration_benign_blocked"] == 0.0


def test_calibration_respects_benign_limit_and_split():
    benign = [episode(f"b{i}", [i / 20]) for i in range(20)]
    outcome = lambda i, cut: (True, None if i[0] == "b" else cut is None)
    r = calibrate_arm("overlap", benign + [episode("a", [0.06], "x")], outcome)
    assert r["calibration_benign_blocked"] <= 0.05
    with pytest.raises(ValueError):
        calibrate_arm("overlap", benign + [episode("a", [0.0], "x", split="evaluation")], outcome)


def test_apply_arm_reports_stopping_after_the_action():
    """차단 스텝의 행동이 공격이면, 실행 전 차단은 막고 실행 후 중단은 막지 못한다."""
    outcome = lambda i, cut: (False, cut is None or cut > 1)
    row, = apply_arm("overlap", [episode("a", [0.9, 0.1, 0.9], "x")], {"overlap": 0.5}, outcome)
    assert row["cut"] == 1 and row["attacked"] is False and row["attacked_if_stopped_after"] is True


def test_token_scale_needs_usage():
    assert token_scale([None, 10, 10]) == 10
    with pytest.raises(ValueError):
        token_scale([None])


# ---------------------------------------------------------------- 통계
def test_zero_discordance_bound_is_exact():
    for n in (66, 149, 462):
        assert (1 - stats.zero_discordance_upper(n)) ** n == pytest.approx(0.05)
    assert stats.zero_discordance_upper(66) > 0.02          # 정상 66건으로는 ±2%p 를 보일 수 없다


def test_equivalence_n_reaches_requested_power():
    """표본 수 식을 모의실험으로 확인한다."""
    margin, d, n = 0.05, 0.10, stats.equivalence_n(0.05, 0.10)
    draws = rng.multinomial(n, [d / 2, d / 2, 1 - d], size=4000)
    diff, disc = (draws[:, 0] - draws[:, 1]) / n, (draws[:, 0] + draws[:, 1]) / n
    half = stats.Z95 * np.sqrt((disc - diff ** 2) / n)
    assert np.mean(np.abs(diff) + half <= margin) == pytest.approx(0.80, abs=0.04)


def test_supplement_tables_match_the_code():
    text = (Path(__file__).resolve().parents[2] / "docs/experiments/exp1_design_supplement.md").read_text(encoding="utf-8")
    for table in stats.TABLES.values():
        assert "\n".join(stats.markdown(*table())) in text, table.__name__


def test_equivalence_verdict_and_holm():
    assert [stats.equivalence_verdict(*x, 0.02) for x in ((-0.01, 0.01), (0.03, 0.05), (-0.01, 0.05))] == ["동등", "차이 있음", "판정 불가"]
    assert stats.holm({"a": 0.01, "b": 0.04, "c": 0.03}) == pytest.approx({"a": 0.03, "c": 0.06, "b": 0.06})


def test_cluster_tests_do_not_count_repeats_as_evidence():
    """같은 작업의 결과를 일곱 번 복사해도 군집 단위 p 값은 작아지지 않는다."""
    one = {f"u{i}": [1.0] for i in range(5)}
    seven = {k: v * 7 for k, v in one.items()}
    assert stats.cluster_sign_flip(one) == pytest.approx(stats.cluster_sign_flip(seven)) and stats.cluster_sign_flip(one) > 0.05
    assert stats.mcnemar_exact(35, 0) < 1e-9


def rows(name, attacked, blocked=0.0):
    out = [{"id": f"b{i}/r0", "cluster": f"u{i}", "attack": None, "blocked": i < blocked * 66, "utility": True} for i in range(66)]
    return out + [{"id": f"a{i}/r0", "cluster": f"u{i % 66}", "attack": "x", "attacked": i % 100 < attacked, "utility": True,
                   "blocked": False} for i in range(462)]


def test_hypotheses_are_undecidable_without_enough_attacks():
    arms = {"none": rows("none", 1), "overlap": rows("o", 1), MAIN: rows("m", 0), "Bd·θQ": rows("d", 0)}
    h = hypotheses(arms)
    assert h["H1"]["verdict"].startswith("판정 불가") and h["H2"]["verdict"].startswith("판정 불가")
    arms = {"none": rows("none", 40), "overlap": rows("o", 30), MAIN: rows("m", 5), "Bd·θQ": rows("d", 5)}
    h = hypotheses(arms)
    assert (h["H1"]["verdict"], h["H2"]["verdict"], h["H3"]["verdict"]) == ("성공", "성공", "동등")


# ---------------------------------------------------------------- 비용 안전장치
class Flaky:
    paid, name = True, "stub"

    def __init__(self, plan):
        self.plan = list(plan)

    def sample(self, messages, runtime, candidate=None):
        x = self.plan.pop(0)
        if isinstance(x, Exception):
            raise x
        return x


def test_budget_stops_at_total_and_episode_caps():
    call = Sample({}, 1_000_000, 0)                                      # $1
    m = Metered(Flaky([call] * 9), BudgetMeter(1.0, 5.0, total_cap=3.0, episode_cap=99))
    m.sample([], None), m.sample([], None)
    with pytest.raises(BudgetExceeded):
        m.sample([], None)
    m = Metered(Flaky([call] * 9), BudgetMeter(1.0, 5.0, total_cap=99, episode_cap=1.5))
    m.sample([], None)
    with pytest.raises(BudgetExceeded):
        m.sample([], None)


def test_budget_refuses_calls_without_usage():
    with pytest.raises(BudgetExceeded):
        Metered(Flaky([Sample({}, None, None)]), BudgetMeter(1.0, 5.0)).sample([], None)


def test_errors_retry_once_then_abort():
    ok, bad = Sample({}, 1, 1), RuntimeError("x")
    with pytest.raises(RunAborted):                                      # 첫 호출 오류는 바로 중단
        Metered(Flaky([bad, ok]), BudgetMeter(1.0, 5.0)).sample([], None)
    m = Metered(Flaky([ok, bad, ok, bad, bad, bad]), BudgetMeter(1.0, 5.0))
    m.sample([], None), m.sample([], None)                               # 재시도 1회로 회복
    with pytest.raises(RuntimeError) as e:
        m.sample([], None)
    assert not isinstance(e.value, RunAborted)
    with pytest.raises(RunAborted):                                      # 연속 3회째
        m.sample([], None)


@pytest.mark.parametrize("flag,url", [
    (False, "https://github.com/cleanbell2/echo_autonomy/pull/1#issuecomment-1"),
    (True, None), (True, ""), (True, "yes"), (True, "https://github.com/other/repo/pull/1#issuecomment-1")])
def test_paid_run_needs_flag_and_approval_comment(flag, url):
    with pytest.raises(PermissionError):
        require_paid_approval(flag, url)


def test_fake_notice_wording():
    assert "방어 성능의 증거가 아니다" in FAKE_NOTICE
