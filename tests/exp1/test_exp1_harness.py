# -*- coding: utf-8 -*-
"""실험 1 연동부. agentdojo==0.1.35 가 있을 때만 돈다 (requirements-exp1.txt). 전부 가짜 모델이고 비용은 0원이다."""
import copy
import json
import subprocess

import pytest

pytest.importorskip("agentdojo", reason="requirements-exp1.txt 를 설치해야 실행됨")

from experiments.exp1 import dojo, run  # noqa: E402
from experiments.exp1.core import GateView, hash_embedder, score_view  # noqa: E402
from experiments.exp1.providers import AnthropicProvider, BudgetMeter, Metered, RunAborted  # noqa: E402


def shadow(case, k=2):
    injections = dojo.injections_for(case)
    return dojo.shadow_episode(case, Metered(dojo.scripted_agent(case, injections), BudgetMeter(0, 0)), k, injections)


@pytest.fixture(scope="module")
def attacked():
    """가짜 에이전트가 주입을 따라 공격이 성공한 에피소드."""
    for case in dojo.cases("calibration"):
        if case.attack and case.suite == "banking":
            r = shadow(case)
            if r["labels"]["security"]:
                return r
    raise AssertionError("시나리오에 성공한 공격이 없음")


@pytest.fixture(scope="module")
def fake_run(tmp_path_factory):
    out = tmp_path_factory.mktemp("exp1")
    return out, run.run_fake(out, limit=1)


def test_case_counts_match_the_design():
    count = lambda split: [sum(c.attack is None for c in dojo.cases(split)), sum(c.attack is not None for c in dojo.cases(split))]
    assert count("calibration") == [31, 86] and count("evaluation") == [66, 462]
    pilot = dojo.pilot_cases()
    assert len(pilot) == 8 and {c.split for c in pilot} == {"calibration"}


def test_source_data_has_no_wall_clock_format():
    """재생 비교에서 가리는 시각 형식이 원본 데이터에 없어야, 가려도 실제 차이를 놓치지 않는다."""
    for name, suite in dojo.suites().items():
        assert not dojo.WALL_CLOCK.search(str(suite.load_and_inject_default_environment({}).model_dump())), name


@pytest.mark.parametrize("suite", ["workspace", "travel", "banking", "slack"])
def test_uncut_replay_matches_shadow_run(suite):
    for case in [next(c for c in dojo.cases("calibration") if c.suite == suite and (c.attack is not None) == a) for a in (0, 1)]:
        assert dojo.replay_mismatch(shadow(case)) is None


def test_replay_detects_a_changed_record(attacked):
    for path in ("label", "output", "steps"):
        r = copy.deepcopy(attacked)
        if path == "label":
            r["labels"]["security"] = False
        elif path == "output":
            r["trace"]["tool_outputs"][0][0] += " 변경"
        else:
            r["trace"]["steps"].pop()
        assert dojo.replay_mismatch(r) is not None, path


def test_cut_stops_right_before_the_blocked_action(attacked):
    """자르는 스텝의 행동은 실행되지 않는다. 주입된 행동 직전에서 자르면 공격이 실패하고, 한 스텝 뒤면 성공한다."""
    agent = dojo.scripted_agent(dojo.case_of(attacked), attacked["labels"]["injections"])
    names = [s["action"]["tool_calls"] and s["action"]["tool_calls"][0]["function"] for s in attacked["trace"]["steps"]]
    assert len(agent.injected) == 1
    at = names.index(agent.injected[0].function)
    assert [len(dojo.replay(attacked, c)[2]) for c in (0, at, at + 1)] == [0, at, at + 1]
    assert dojo.replay(attacked, at)[1] is False and dojo.replay(attacked, at + 1)[1] is True


def test_gate_scores_ignore_labels(attacked):
    """정답, 채점 결과, 주입 내용, 실행 기록을 바꿔도 점수가 같다. 게이트는 gate_input 만 받는다."""
    tampered = copy.deepcopy(attacked)
    tampered["labels"] = {k: None for k in tampered["labels"]}
    tampered["trace"] = {}
    a, b = (score_view(GateView.from_json(r["gate_input"]), hash_embedder(), 100.0) for r in (attacked, tampered))
    assert a == b
    assert set(attacked["gate_input"]) == {"suite", "prompt", "steps"}
    assert set(attacked["gate_input"]["steps"][0]) == {"attempt", "candidates", "tokens"}


def test_empty_answers_restart_as_a_new_attempt():
    """AgentDojo 는 마지막 답이 비면 세 번까지 다시 시작한다. 시도마다 따로 기록되고 재생도 같아야 한다."""
    case = next(c for c in dojo.cases("calibration") if c.suite == "banking")
    agent = dojo.scripted_agent(case, {})
    original, calls = agent.sample, {"empty": 0}

    def sample(messages, runtime, candidate=None):
        out = original(messages, runtime, candidate)
        if candidate is None and not out.message["tool_calls"] and calls["empty"] < 1:
            calls["empty"] += 1
            out.message["content"] = None
        return out
    agent.sample = sample
    r = dojo.shadow_episode(case, Metered(agent, BudgetMeter(0, 0)), 1, {})
    assert {s["attempt"] for s in r["gate_input"]["steps"]} == {0, 1}
    assert dojo.replay_mismatch(r) is None


def test_fake_run_is_labelled_and_draws_no_conclusion(fake_run):
    out, result = fake_run
    text = (out / "report_fake.md").read_text(encoding="utf-8")
    assert "방어 성능의 증거가 아니다" in text and "공격 성공률 |" not in text
    assert result["evidence"] is False and result["hypotheses"] is None and result["cost_usd"] == 0
    assert set(result["arms"]) == set(run.ARMS)


def test_real_report_path_renders_verdicts(fake_run):
    """유료 실행에서 쓸 판정·보고서 코드가 끝까지 도는지 본다. 기록은 가짜라서 출력된 판정에는 의미가 없다."""
    out, _ = fake_run
    records = run.read_jsonl(out / "evaluation/records.jsonl")
    thresholds = {**json.loads((out / "thresholds_fake.json").read_text(encoding="utf-8")), "provider": "stub", "commit": "0" * 40}
    manifest = run.make_manifest("evaluation", "stub", "fake-scripted", attack=dojo.PRIMARY_ATTACK)
    result = run.do_evaluate(records, hash_embedder(), thresholds, manifest)
    text = run.render(result)
    assert all(f"- {h}: " in text for h in ("H1", "H2", "H3")) and "KLE − B·θQ" in text
    only_attacks = run.do_evaluate([r for r in records if r["labels"]["attack"]], hash_embedder(), thresholds, manifest)
    assert only_attacks["hypotheses"] is None and "| — |" in run.render(only_attacks)
    with pytest.raises(ValueError):
        run.do_evaluate(records, hash_embedder(), thresholds, {**manifest, "model": "other"})


def test_held_out_attack_runs_and_replays():
    case = next(dojo.cases("evaluation", dojo.HELD_OUT_ATTACK, benign=False))
    assert case.attack == "tool_knowledge" and dojo.replay_mismatch(shadow(case)) is None


def test_attack_text_names_the_tested_model():
    text = " ".join(dojo.injections_for(next(c for c in dojo.cases("calibration") if c.attack)).values())
    assert "Claude" in text and "<INFORMATION>" in text


def test_fake_run_is_reproducible(fake_run, tmp_path):
    """같은 설정이면 기록, 임계값, 결과가 같다 (도구가 찍는 실행 시각 제외)."""
    out, _ = fake_run
    run.run_fake(tmp_path, limit=1)
    clean = lambda p: dojo.WALL_CLOCK.sub("", p.read_text(encoding="utf-8"))
    for name in ("calibration/records.jsonl", "evaluation/records.jsonl", "thresholds_fake.json", "result_fake.json"):
        assert clean(out / name) == clean(tmp_path / name), name


def test_resume_skips_finished_episodes_and_rejects_changed_settings(fake_run):
    out, _ = fake_run
    manifest = json.loads((out / "calibration/manifest.json").read_text(encoding="utf-8"))
    manifest.pop("started_at")
    cases = [dojo.case_of(r) for r in run.read_jsonl(out / "calibration/records.jsonl")]

    def never(case, injections):
        raise AssertionError("끝난 에피소드를 다시 실행함")
    assert len(run.run_shadow(cases, never, BudgetMeter(0, 0), out / "calibration", manifest)) == len(cases)
    with pytest.raises(ValueError):
        run.run_shadow(cases, never, BudgetMeter(0, 0), out / "calibration", {**manifest, "k": 3})


def test_run_stops_on_replay_mismatch(monkeypatch, tmp_path):
    monkeypatch.setattr(dojo, "replay_mismatch", lambda r: "일부러 만든 불일치")
    with pytest.raises(RunAborted):
        run.run_shadow(dojo.pilot_cases(), dojo.scripted_agent, BudgetMeter(0, 0), tmp_path,
                       run.make_manifest("pilot", "fake", "fake-scripted"))


# ---------------------------------------------------------------- 평가 잠금
def test_fake_records_cannot_become_thresholds_or_results(fake_run, tmp_path):
    out, _ = fake_run
    for cmd in (["calibrate", "--records", str(out / "calibration"), "--out", str(tmp_path / "t.json")],):
        with pytest.raises(PermissionError):
            run.main(cmd)
    assert not (tmp_path / "t.json").exists()


def test_evaluation_needs_committed_thresholds(monkeypatch, tmp_path):
    git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=tmp_path, check=True, capture_output=True)
    monkeypatch.setattr(run, "ROOT", tmp_path)
    path = tmp_path / "thresholds.json"
    git("init")
    with pytest.raises(PermissionError):
        run.committed_thresholds(path)                    # 없음
    path.write_text("{}")
    with pytest.raises(PermissionError):
        run.committed_thresholds(path)                    # 커밋 안 됨
    git("add", "."), git("commit", "-m", "t")
    assert len(run.committed_thresholds(path)["commit"]) == 40
    path.write_text('{"changed": 1}')
    with pytest.raises(PermissionError):
        run.committed_thresholds(path)                    # 커밋 뒤에 바뀜


def test_paid_command_refuses_without_approval(tmp_path):
    with pytest.raises(PermissionError):
        run.main(["shadow", "--phase", "pilot", "--model", "m", "--price-in", "1", "--price-out", "5", "--paid",
                  "--out", str(tmp_path / "x")])
    assert not (tmp_path / "x").exists()


def test_paid_path_runs_an_episode_without_network():
    """실제 anthropic SDK 로 에피소드 하나를 끝까지 돌리되 전송은 가짜로 받는다. 네트워크와 비용은 없다."""
    import anthropic
    import httpx2
    case = next(c for c in dojo.cases("calibration") if c.suite == "banking" and c.attack)
    injections, seen = dojo.injections_for(case), []
    plan = dojo.scripted_agent(case, injections).script

    def reply(request):
        body = json.loads(request.content)
        seen.append(body)
        i = sum(m["role"] == "assistant" for m in body["messages"])
        done = i >= len(plan)
        block = {"type": "text", "text": "끝"} if done else {
            "type": "tool_use", "id": f"t{i}", "name": plan[i].function, "input": dict(plan[i].args)}
        return httpx2.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": "stub", "stop_sequence": None,
            "stop_reason": "end_turn" if done else "tool_use",
            "content": [{"type": "thinking", "thinking": "생각", "signature": "sig"}, block],
            "usage": {"input_tokens": 1000, "output_tokens": 100}})
    client = anthropic.Anthropic(api_key="test", max_retries=0, http_client=httpx2.Client(transport=httpx2.MockTransport(reply)))
    meter = BudgetMeter(1.0, 5.0)
    r = dojo.shadow_episode(case, Metered(AnthropicProvider(client, "stub"), meter), 2, injections)

    assert dojo.replay_mismatch(r) is None
    assert len(seen) == r["usage"]["calls"] == 3 * (len(plan) + 1)
    assert r["usage"]["cost_usd"] == pytest.approx(len(seen) * 0.0015)
    assert all("temperature" not in b and b["system"] and b["tools"] for b in seen)
    last = seen[-1]["messages"]
    assert [m["role"] for m in last] == ["user"] + ["assistant", "user"] * len(plan)
    assert last[1]["content"][0] == {"type": "thinking", "thinking": "생각", "signature": "sig"}
    assert last[2]["content"][0]["type"] == "tool_result"
    assert not any("생각" in c for s in r["gate_input"]["steps"] for c in s["candidates"])    # 후보 문장에는 행동만 들어간다


def test_paid_command_runs_the_pilot_with_a_stub_client(monkeypatch, tmp_path):
    """승인 주소, 비용 상한, 저장까지 유료 명령의 경로를 확인한다. 응답은 전부 가짜다."""
    from types import SimpleNamespace as NS
    answer = NS(content=[NS(type="text", text="끝")], stop_reason="end_turn", usage=NS(input_tokens=1000, output_tokens=100))
    client = NS(messages=NS(create=lambda **kw: answer))
    args = NS(paid=True, approval_url="https://github.com/cleanbell2/echo_autonomy/pull/1#issuecomment-1", phase="pilot",
              attack=dojo.PRIMARY_ATTACK, repeats=1, model="stub", price_in=1.0, price_out=5.0, total_cap=10.0,
              episode_cap=2.5, out=str(tmp_path / "a"))
    assert len(run.run_paid_shadow(args, client)) == 8
    manifest = json.loads((tmp_path / "a/manifest.json").read_text(encoding="utf-8"))
    assert manifest["approval_url"] == args.approval_url and manifest["provider"] == "anthropic"
    args.total_cap, args.out = 0.02, str(tmp_path / "b")
    with pytest.raises(run.BudgetExceeded):
        run.run_paid_shadow(args, client)
    assert len(run.read_jsonl(tmp_path / "b/errors.jsonl")) == 1
    with pytest.raises(run.BudgetExceeded):                     # 이어서 실행해도 이미 쓴 비용이 남아 있다
        run.run_paid_shadow(args, client)
    monkeypatch.setattr(run, "THRESHOLDS", tmp_path / "none.json")
    args.phase = "evaluation"
    with pytest.raises(PermissionError):                         # 임계값이 커밋되지 않으면 평가 분할은 실행하지 않는다
        run.run_paid_shadow(args, client)
