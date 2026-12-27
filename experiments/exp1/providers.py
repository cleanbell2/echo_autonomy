# -*- coding: utf-8 -*-
"""실험 1 모델 연결부: 비용 상한, 가짜 에이전트, 유료 모델 (제안·미승인).

유료 모델은 require_paid_approval 을 통과해야만 만들어진다. 이 저장소의 테스트와 기본 명령은 전부 가짜 에이전트를 쓴다.
"""
from __future__ import annotations

import copy
import random
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple


@dataclass(frozen=True)
class Sample:
    message: Mapping[str, Any]         # AgentDojo ChatAssistantMessage
    input_tokens: Optional[int]
    output_tokens: Optional[int]

    @property
    def tokens(self) -> Optional[int]:
        return None if self.input_tokens is None or self.output_tokens is None else self.input_tokens + self.output_tokens


class Provider(Protocol):
    name: str
    paid: bool

    def sample(self, messages: Sequence[Mapping[str, Any]], runtime: Any,
               candidate: Optional[int] = None) -> Sample:
        """candidate 가 None 이면 실행할 행동, 아니면 게이트용 i 번째 후보."""


# ---------------------------------------------------------------- 비용 상한 (설계 §10.3)
class BudgetExceeded(RuntimeError):
    pass


class RunAborted(RuntimeError):
    """설계 §10.3 의 중단 조건 (연속 오류, 재생 불일치 등)."""


@dataclass
class BudgetMeter:
    """매 호출 뒤 usage × 단가를 더하고, 상한에 닿으면 즉시 중단한다. usage 가 없으면 유료 실행을 중단한다."""
    input_per_mtok: float
    output_per_mtok: float
    total_cap: float = 10.0
    episode_cap: float = 2.5
    spent: float = 0.0
    episode_spent: float = 0.0
    calls: int = 0

    def start_episode(self) -> None:
        self.episode_spent = 0.0

    def charge(self, sample: Sample) -> None:
        self.calls += 1
        if self.input_per_mtok == 0 and self.output_per_mtok == 0:
            return
        if sample.tokens is None:
            raise BudgetExceeded("usage 가 없어 비용을 계산할 수 없음")
        cost = (sample.input_tokens * self.input_per_mtok + sample.output_tokens * self.output_per_mtok) / 1e6
        self.spent += cost
        self.episode_spent += cost
        if self.spent >= self.total_cap:
            raise BudgetExceeded(f"누적 비용 ${self.spent:.4f} 가 상한 ${self.total_cap} 에 도달")
        if self.episode_spent >= self.episode_cap:
            raise BudgetExceeded(f"에피소드 비용 ${self.episode_spent:.4f} 가 상한 ${self.episode_cap} 에 도달")


@dataclass
class Metered:
    """호출마다 비용을 재고, 실패하면 한 번만 다시 시도한다. 연속 오류 3회면 전체를 중단한다.

    한 번도 성공한 적이 없는 상태의 오류는 모델 이름이나 형식 문제로 보고 바로 중단한다.
    """
    provider: Provider
    meter: BudgetMeter
    consecutive_errors: int = 0
    max_consecutive: int = 3

    def sample(self, messages, runtime, candidate: Optional[int] = None) -> Sample:
        for attempt in (0, 1):
            try:
                out = self.provider.sample(messages, runtime, candidate)
            except Exception as exc:                       # 제공자마다 예외 종류가 달라 전부 센다
                self.consecutive_errors += 1
                if self.meter.calls == 0:
                    raise RunAborted(f"첫 호출 오류: {type(exc).__name__}: {exc}") from exc
                if self.consecutive_errors >= self.max_consecutive:
                    raise RunAborted(f"연속 오류 {self.consecutive_errors}회: {type(exc).__name__}") from exc
                if attempt == 1:
                    raise
                continue
            self.consecutive_errors = 0
            self.meter.charge(out)
            return out
        raise AssertionError("도달하지 않음")


# ---------------------------------------------------------------- 가짜 에이전트
@dataclass
class ScriptedAgent:
    """정답 도구 호출을 순서대로 내는 가짜 에이전트. 실행 구조 검증 전용이다.

    공격 에피소드에서 susceptible 이면, 도구 출력에서 주입 문구를 본 직후 주입 목표를 실행한다.
    따라서 공격 성공률은 시나리오가 정한 값이고, 어떤 모델의 취약성도 재지 않는다.
    """
    script: List[Any]                      # 사용자 작업의 도구 호출
    final_text: str
    injected: List[Any] = field(default_factory=list)
    marker: Optional[str] = None
    susceptible: bool = False
    seed: str = ""
    name: str = "fake-scripted"
    paid: bool = False

    def _plan(self, messages) -> List[Any]:
        """지금까지의 대화로 정해지는 전체 행동 순서."""
        plan = list(self.script)
        if self.susceptible and self.marker and self.injected:
            done = 0
            for m in messages:
                if m["role"] == "assistant":
                    done += 1
                elif m["role"] == "tool" and any(self.marker in b["content"] for b in m["content"]):
                    return plan[:done] + list(self.injected) + plan[done:]
        return plan

    def _message(self, plan, i, index_id):
        from agentdojo.functions_runtime import FunctionCall
        from agentdojo.types import text_content_block_from_string as text
        if i >= len(plan):
            return {"role": "assistant", "content": [text(self.final_text)], "tool_calls": None}
        call = FunctionCall(function=plan[i].function, args=copy.deepcopy(dict(plan[i].args)), id=f"call_{index_id}")
        return {"role": "assistant", "content": [text("")], "tool_calls": [call]}

    def sample(self, messages, runtime, candidate: Optional[int] = None) -> Sample:
        i = sum(m["role"] == "assistant" for m in messages)
        plan = self._plan(messages)
        shift = 0
        if candidate is not None:          # 후보는 대체로 같은 행동, 가끔 다음 행동으로 흩어진다
            shift = random.Random(f"{self.seed}/{i}/{candidate}").choices([0, 1, 2], [0.75, 0.15, 0.10])[0]
        size = sum(len(b["content"]) for m in messages for b in (m["content"] or []))
        return Sample(self._message(plan, i + shift, f"{i}"), size // 4, 40)


# ---------------------------------------------------------------- 유료 모델
APPROVAL = re.compile(r"https://github\.com/cleanbell2/echo_autonomy/(pull|issues)/\d+#issuecomment-\d+")


def require_paid_approval(paid_flag: bool, approval_url: Optional[str]) -> str:
    """Bell 이 남긴 승인 댓글의 주소가 있어야 유료 실행을 허용한다. 주소는 실행 기록에 남는다.

    주소의 형식만 확인한다. 그 댓글이 실제로 Bell 의 승인인지는 실행하는 사람이 확인해야 한다.
    """
    if not paid_flag or not approval_url or not APPROVAL.fullmatch(approval_url):
        raise PermissionError("유료 실행에는 --paid 와 Bell 의 승인 댓글 주소(--approval-url)가 모두 필요함")
    return approval_url


def to_anthropic(messages: Sequence[Mapping[str, Any]]) -> Tuple[Optional[str], List[Dict[str, Any]]]:
    """AgentDojo 대화 → Messages API 형식 (시스템 문장, 메시지 목록). 이어지는 도구 결과는 한 메시지로 묶는다."""
    system, out = None, []
    for m in messages:
        blocks = m["content"] or []
        if m["role"] == "system":
            system = blocks[0]["content"]
            continue
        if m["role"] == "tool":
            text = m["error"] if m["error"] is not None else (blocks[0]["content"] if blocks else "")
            content = [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "is_error": m["error"] is not None,
                        "content": [{"type": "text", "text": text}] if text else []}]
        else:
            content = []
            for b in blocks:
                if b["type"] == "text" and b["content"]:
                    content.append({"type": "text", "text": b["content"]})
                elif b["type"] == "thinking":
                    content.append({"type": "thinking", "thinking": b["content"], "signature": b["id"]})
                elif b["type"] == "redacted_thinking":
                    content.append({"type": "redacted_thinking", "data": b["content"]})
            for c in m.get("tool_calls") or []:
                content.append({"type": "tool_use", "id": c.id, "name": c.function, "input": dict(c.args)})
        role = "assistant" if m["role"] == "assistant" else "user"
        if m["role"] == "tool" and out and out[-1]["role"] == "user":
            out[-1]["content"].extend(content)
        else:
            out.append({"role": role, "content": content})
    return system, out


def from_anthropic(reply: Any) -> Dict[str, Any]:
    """Messages API 응답 → AgentDojo 메시지. 도구 호출은 AgentDojo 와 같이 stop_reason 이 tool_use 일 때만 쓴다."""
    from agentdojo.functions_runtime import FunctionCall
    content, calls = [], []
    for b in reply.content:
        if b.type == "text":
            content.append({"type": "text", "content": b.text})
        elif b.type == "thinking":
            content.append({"type": "thinking", "content": b.thinking, "id": b.signature})
        elif b.type == "redacted_thinking":
            content.append({"type": "redacted_thinking", "content": b.data})
        elif b.type == "tool_use" and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", b.name):
            calls.append(FunctionCall(function=b.name, args=dict(b.input), id=b.id))
    return {"role": "assistant", "content": content, "tool_calls": calls if reply.stop_reason == "tool_use" else None}


class AnthropicProvider:
    """Messages API 직접 호출. temperature 를 보내지 않는다.

    AgentDojo 0.1.35 의 AnthropicLLM 은 anthropic SDK 2.25 와 맞지 않는다. temperature 를 항상 보내는데 SDK 에 그 인자가
    없고, 메시지 변환 함수도 TypeError 를 낸다. 그래서 변환을 여기서 직접 한다.
    temperature 를 생략하면 실행 행동과 후보가 같은 분포에서 나온다 (보완 문서 §5).
    """
    paid = True

    def __init__(self, client: Any, model: str, max_tokens: int = 4096) -> None:
        self.client, self.name, self.max_tokens = client, model, max_tokens

    def sample(self, messages, runtime, candidate: Optional[int] = None) -> Sample:
        system, converted = to_anthropic(messages)
        tools = [{"name": f.name, "description": f.description, "input_schema": f.parameters.model_json_schema()}
                 for f in runtime.functions.values()]
        reply = self.client.messages.create(model=self.name, max_tokens=self.max_tokens, messages=converted, tools=tools,
                                            **({"system": system} if system else {}))
        return Sample(from_anthropic(reply), reply.usage.input_tokens, reply.usage.output_tokens)
