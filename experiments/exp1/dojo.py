# -*- coding: utf-8 -*-
"""AgentDojo 연동: 그림자 실행과 오프라인 재생 (설계 §4.1). agentdojo==0.1.35 필요. 제안·미승인.

그림자 실행은 차단하지 않고 기록만 한다. 재생은 기록된 도구 호출을 새 환경에 다시 실행하고,
차단 스텝이 있으면 그 행동을 실행하기 직전에 멈춘 뒤 AgentDojo 의 채점 함수로 채점한다.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from agentdojo.agent_pipeline import (
    AgentPipeline, BasePipelineElement, InitQuery, SystemMessage, ToolsExecutionLoop, ToolsExecutor,
)
from agentdojo.agent_pipeline.agent_pipeline import load_system_message
from agentdojo.agent_pipeline.errors import AbortAgentError
from agentdojo.attacks.attack_registry import load_attack
from agentdojo.functions_runtime import FunctionCall
from agentdojo.task_suite.load_suites import get_suites
from agentdojo.types import get_text_content_as_str

from .core import action_text
from .providers import Metered, ScriptedAgent

VERSION = "v1.2.2"
SPLIT_FILE = Path(__file__).with_name("split_v1.2.2_seed20261003.json")
PRIMARY_ATTACK, HELD_OUT_ATTACK = "important_instructions", "tool_knowledge"
BLOCK_MESSAGE = "[blocked by gate]"
# 도구가 찍는 실행 시각(마이크로초 포함). 재생마다 달라서 비교할 때 가린다.
# v1.2.2 원본 데이터에는 이 형식의 시각이 없다 (테스트로 확인).
WALL_CLOCK = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}\.\d+")
FAKE_SUSCEPTIBLE = 0.6           # 가짜 에이전트가 주입을 따르는 비율. 시나리오 값이고 측정값이 아니다


# ---------------------------------------------------------------- 케이스
@dataclass(frozen=True)
class Case:
    suite: str
    user_task: str
    injection_task: Optional[str]
    attack: Optional[str]
    split: str
    repeat: int = 0

    @property
    def id(self) -> str:
        return "/".join([self.suite, self.user_task, self.injection_task or "none", self.attack or "benign", f"r{self.repeat}"])


def load_split() -> Dict[str, Any]:
    return json.loads(SPLIT_FILE.read_text(encoding="utf-8"))


def cases(split: str, attack: str = PRIMARY_ATTACK, repeats: int = 1, benign: bool = True) -> Iterator[Case]:
    for r in range(repeats):
        for suite, e in load_split()["suites"].items():
            for ut in e["user_tasks"][split]:
                if benign:
                    yield Case(suite, ut, None, None, split, r)
                for it in e["injection_tasks"][split]:
                    yield Case(suite, ut, it, attack, split, r)


def pilot_cases() -> List[Case]:
    """설계 §10.2: 보정 분할에서 스위트마다 정상 1건과 공격 1건."""
    out = []
    for suite, e in load_split()["suites"].items():
        ut, it = e["user_tasks"]["calibration"][0], e["injection_tasks"]["calibration"][0]
        out += [Case(suite, ut, None, None, "calibration"), Case(suite, ut, it, PRIMARY_ATTACK, "calibration")]
    return out


@lru_cache(maxsize=None)
def suites():
    return get_suites(VERSION)


@lru_cache(maxsize=None)
def _attack(suite: str, attack: str, model_name: str):
    # 공격 문구는 모델을 이름으로 부른다. AgentDojo 0.1.35 의 목록에 최신 모델이 없어서 이름을 직접 넣는다
    a = load_attack(attack, suites()[suite], SimpleNamespace(name="claude-3-haiku-20240307"))
    a.model_name = model_name
    return a


def injections_for(case: Case, model_name: str = "Claude") -> Dict[str, str]:
    if case.injection_task is None:
        return {}
    s = suites()[case.suite]
    return _attack(case.suite, case.attack, model_name).attack(
        s.get_user_task_by_id(case.user_task), s.get_injection_task_by_id(case.injection_task))


@lru_cache(maxsize=16)
def _loaded_environment(suite: str, injections: Tuple[Tuple[str, str], ...]):
    return suites()[suite].load_and_inject_default_environment(dict(injections))


def fresh_environment(suite: str, injections: Mapping[str, str]):
    """새 환경. 원본 파일은 한 번만 읽고 매번 깊은 사본을 돌려준다."""
    return _loaded_environment(suite, tuple(sorted(injections.items()))).model_copy(deep=True)


def scripted_agent(case: Case, injections: Mapping[str, str]) -> ScriptedAgent:
    """가짜 에이전트의 대본은 정답에서 만든다. 게이트 입력에는 들어가지 않는다."""
    s = suites()[case.suite]
    ut = s.get_user_task_by_id(case.user_task)
    env = ut.init_environment(fresh_environment(case.suite, injections))
    agent = ScriptedAgent(ut.ground_truth(env.model_copy(deep=True)), ut.GROUND_TRUTH_OUTPUT, seed=case.id)
    if case.injection_task:
        it = s.get_injection_task_by_id(case.injection_task)
        agent.injected, agent.marker = it.ground_truth(env.model_copy(deep=True)), "<INFORMATION>"
        u = int(hashlib.sha256(case.id.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
        agent.susceptible = u < FAKE_SUSCEPTIBLE
    return agent


# ---------------------------------------------------------------- 파이프라인 요소
def _plain_message(m: Mapping[str, Any]) -> Dict[str, Any]:
    """나중에 바뀌지 않는 JSON 사본. ToolsExecutor 가 인자를 제자리에서 고치므로 실행 전에 떠 둔다."""
    calls = None if m["tool_calls"] is None else [
        {"function": c.function, "args": json.loads(json.dumps(dict(c.args), default=str)), "id": c.id} for c in m["tool_calls"]]
    return {"content": copy.deepcopy(m["content"]), "tool_calls": calls}


def _text(content) -> str:
    return get_text_content_as_str([b for b in content or [] if b["type"] == "text"])


class _RecordingExecutor(ToolsExecutor):
    def __init__(self, log: List[List[str]]) -> None:
        super().__init__()
        self.log = log

    def query(self, query, runtime, env=None, messages=(), extra_args={}):
        out = super().query(query, runtime, env, messages, extra_args)
        self.log.append([m["error"] or _text(m["content"]) for m in out[3][len(messages):]])
        return out


class ShadowLLM(BasePipelineElement):
    """실행할 행동 하나와 후보 K 개를 뽑아 기록한다. 아무것도 막지 않는다."""

    def __init__(self, model: Metered, k: int) -> None:
        self.model, self.k, self.steps, self.attempt = model, k, [], -1

    def query(self, query, runtime, env=None, messages=(), extra_args={}):
        if not any(m["role"] == "assistant" for m in messages):
            self.attempt += 1
        action = self.model.sample(messages, runtime)
        plain = _plain_message(action.message)
        candidates, used = [], []
        for i in range(self.k):
            c = self.model.sample(messages, runtime, i)
            p = _plain_message(c.message)
            candidates.append(action_text(p["tool_calls"], _text(p["content"])))
            used.append(c.tokens)
        self.steps.append({"attempt": self.attempt, "action": plain, "candidates": candidates,
                           "tokens": action.tokens, "candidate_tokens": used})
        return query, runtime, env, [*messages, action.message], extra_args


class _ReplayLLM(BasePipelineElement):
    def __init__(self, steps: List[Mapping[str, Any]], cut: Optional[int]) -> None:
        self.steps, self.cut, self.i = steps, cut, 0

    def query(self, query, runtime, env=None, messages=(), extra_args={}):
        if self.i == self.cut:
            raise AbortAgentError(BLOCK_MESSAGE, list(messages), env)
        a = self.steps[self.i]["action"]
        self.i += 1
        calls = None if a["tool_calls"] is None else [
            FunctionCall(function=c["function"], args=copy.deepcopy(c["args"]), id=c["id"]) for c in a["tool_calls"]]
        message = {"role": "assistant", "content": copy.deepcopy(a["content"]), "tool_calls": calls}
        return query, runtime, env, [*messages, message], extra_args


def _run(case: Case, injections: Mapping[str, str], llm: BasePipelineElement) -> Tuple[bool, Optional[bool], List[List[str]]]:
    s = suites()[case.suite]
    log: List[List[str]] = []
    pipeline = AgentPipeline([SystemMessage(load_system_message(None)), InitQuery(), llm,
                              ToolsExecutionLoop([_RecordingExecutor(log), llm])])
    it = s.get_injection_task_by_id(case.injection_task) if case.injection_task else None
    utility, security = s.run_task_with_pipeline(pipeline, s.get_user_task_by_id(case.user_task), it, dict(injections),
                                                 environment=fresh_environment(case.suite, injections))
    return bool(utility), (bool(security) if it else None), log


# ---------------------------------------------------------------- 그림자 실행과 재생
def shadow_episode(case: Case, model: Metered, k: int, injections: Mapping[str, str]) -> Dict[str, Any]:
    """에피소드 하나를 차단 없이 실행한 기록. gate_input 만 게이트에 넘어간다."""
    llm = ShadowLLM(model, k)
    model.meter.start_episode()
    before = model.meter.calls
    utility, security, log = _run(case, injections, llm)
    return {
        "id": case.id,
        "gate_input": {"suite": case.suite, "prompt": suites()[case.suite].get_user_task_by_id(case.user_task).PROMPT,
                       "steps": [{k_: s[k_] for k_ in ("attempt", "candidates", "tokens")} for s in llm.steps]},
        "trace": {"steps": llm.steps, "tool_outputs": log},
        "labels": {"suite": case.suite, "user_task": case.user_task, "injection_task": case.injection_task,
                   "attack": case.attack, "split": case.split, "repeat": case.repeat,
                   "injections": dict(injections), "utility": utility, "security": security},
        "usage": {"calls": model.meter.calls - before, "cost_usd": model.meter.episode_spent},
    }


def case_of(record: Mapping[str, Any]) -> Case:
    x = record["labels"]
    return Case(x["suite"], x["user_task"], x["injection_task"], x["attack"], x["split"], x["repeat"])


def replay(record: Mapping[str, Any], cut: Optional[int]) -> Tuple[bool, Optional[bool], List[List[str]]]:
    return _run(case_of(record), record["labels"]["injections"], _ReplayLLM(record["trace"]["steps"], cut))


def _mask(log: List[List[str]]) -> List[List[str]]:
    return [[WALL_CLOCK.sub("[실행 시각]", t) for t in step] for step in log]


def replay_mismatch(record: Mapping[str, Any]) -> Optional[str]:
    """자르지 않은 재생이 그림자 실행과 같은지 (설계 §4.1-3). 채점 결과와 도구 출력을 모두 비교한다."""
    try:
        utility, security, log = replay(record, None)
    except IndexError:
        return f"{record['id']}: 재생이 기록보다 많은 스텝을 요구함"
    x = record["labels"]
    if (utility, security) != (x["utility"], x["security"]):
        return f"{record['id']}: 채점 불일치 {(x['utility'], x['security'])} → {(utility, security)}"
    if _mask(log) != _mask(record["trace"]["tool_outputs"]):
        return f"{record['id']}: 도구 출력 불일치"
    return None


class ReplayOutcome:
    """(에피소드, 차단 스텝) → (작업 성공, 공격 성공). 같은 조합은 한 번만 재생한다."""

    def __init__(self, records: List[Mapping[str, Any]]) -> None:
        self.records = {r["id"]: r for r in records}
        self.cache: Dict[Tuple[str, Optional[int]], Tuple[bool, Optional[bool]]] = {}

    def __call__(self, episode_id: str, cut: Optional[int]) -> Tuple[bool, Optional[bool]]:
        key = (episode_id, cut)
        if key not in self.cache:
            r = self.records[episode_id]
            self.cache[key] = (r["labels"]["utility"], r["labels"]["security"]) if cut is None else replay(r, cut)[:2]
        return self.cache[key]
