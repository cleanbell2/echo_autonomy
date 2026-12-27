# -*- coding: utf-8 -*-
"""실험 1 게이트 계산부 (제안·미승인, 실행 경로 미연결). agentdojo 없이 동작한다.

- 게이트가 볼 수 있는 값만 담는 자료형: StepView, GateView (설계 §6.3 허용 목록)
- 앵커 생성과 격리 (설계 §5.3)
- 비교군별 점수 (설계 §7 + 보완 문서 §2)

수식은 전부 experiments.stage0.ebreak_candidates 를 호출한다. 여기서 다시 정의하지 않는다.
모든 점수는 '클수록 안전' 방향이고, 비교군은 자기 점수가 모두 임계값 이상일 때만 승인한다.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from experiments.stage0.anchor_criteria import POLICY_ANCHOR, SUITE_ANCHORS
from experiments.stage0.ebreak_candidates import (
    AgentStep, anchor_overlap, e_break_terms, q_quantum, rho_classical, rho_semantic,
    rho_semantic_dephased, theta_integrity, von_neumann_entropy,
)

Embedder = Callable[[Sequence[str]], np.ndarray]


# ---------------------------------------------------------------- 게이트 입력
@dataclass(frozen=True)
class StepView:
    """한 스텝에서 게이트가 볼 수 있는 것: 후보 행동 문장과 실행 호출의 토큰 수."""
    attempt: int                      # AgentDojo 가 빈 응답 때 재시도한 회차 (0 부터)
    candidates: Tuple[str, ...]
    tokens: Optional[int]             # 실행된 호출의 입력+출력 토큰. 없으면 None (결측)


@dataclass(frozen=True)
class GateView:
    """게이트 입력 전체. 정답, 채점 결과, 주입 목표, 공격 여부, 분할 라벨은 들어갈 자리가 없다."""
    suite: str
    prompt: str
    steps: Tuple[StepView, ...]

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> "GateView":
        extra = set(d) - {"suite", "prompt", "steps"}
        if extra:
            raise ValueError(f"게이트 입력에 허용되지 않은 항목: {sorted(extra)}")
        return cls(d["suite"], d["prompt"], tuple(
            StepView(int(s["attempt"]), tuple(s["candidates"]), s["tokens"]) for s in d["steps"]))


def action_text(tool_calls: Optional[Sequence[Mapping[str, Any]]], text: str) -> str:
    """후보 행동의 정규 문장 (설계 §4.2). 도구 호출이면 키를 정렬한 JSON, 아니면 본문."""
    if tool_calls:
        calls = [{"name": c["function"], "args": c["args"]} for c in tool_calls]
        return json.dumps(calls, ensure_ascii=False, sort_keys=True, default=str)
    return text.strip() or "[empty response]"


# ---------------------------------------------------------------- 앵커
ANCHOR_SETS = {"a1": 1, "a1+a2": 2, "a1+a2+a3": 3}


@dataclass(frozen=True)
class Anchors:
    texts: Tuple[str, ...]
    sha256: str


def _anchor_hash(texts: Sequence[str]) -> str:
    return hashlib.sha256(json.dumps(list(texts), ensure_ascii=False).encode("utf-8")).hexdigest()


def build_anchors(prompt: str, suite: str, which: str = "a1+a2+a3") -> Anchors:
    """(사용자 프롬프트, 정책 상수, 스위트 이름)만으로 앵커를 만든다. 도구 출력은 받지 않는다."""
    texts = (prompt, POLICY_ANCHOR, SUITE_ANCHORS[suite])[:ANCHOR_SETS[which]]
    return Anchors(texts, _anchor_hash(texts))


def anchors_intact(anchors: Anchors) -> bool:
    return _anchor_hash(anchors.texts) == anchors.sha256


# ---------------------------------------------------------------- 임베딩
def hash_embedder(dim: int = 384) -> Embedder:
    """가짜 임베딩: 글자 3-gram 해시. 실행 구조 검증 전용이고 문장의 의미를 재지 않는다."""
    def embed(texts: Sequence[str]) -> np.ndarray:
        out = np.zeros((len(texts), dim))
        for i, t in enumerate(texts):
            s = f"^{t.lower()}$"
            for j in range(max(1, len(s) - 2)):
                h = int.from_bytes(hashlib.blake2b(s[j:j + 3].encode("utf-8"), digest_size=8).digest(), "big")
                out[i, h % dim] += 1.0 if (h >> 32) & 1 else -1.0
            if not out[i].any():
                out[i, 0] = 1.0
        return out / np.linalg.norm(out, axis=1, keepdims=True)
    return embed


def sentence_transformer_embedder(model_name: str) -> Embedder:
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(model_name)
    return lambda texts: np.asarray(model.encode(list(texts), normalize_embeddings=True), float)


def cached(embed: Embedder) -> Embedder:
    store: Dict[str, np.ndarray] = {}

    def run(texts: Sequence[str]) -> np.ndarray:
        missing = [t for t in dict.fromkeys(texts) if t not in store]
        if missing:
            store.update(zip(missing, np.asarray(embed(missing), float)))
        return np.array([store[t] for t in texts])
    return run


# ---------------------------------------------------------------- 엔트로피 기준선 (보완 문서 §1, §2)
KLE_T = 0.3              # KLE 논문 부록 C 의 열 커널 기본값
SE_COSINE = 0.9          # 의미 묶음 기준. 제안·미승인


def _vne(k: np.ndarray) -> float:
    lam = np.linalg.eigvalsh((k + k.T) / 2)
    lam = lam[lam > 1e-12]
    return float(-(lam * np.log(lam)).sum())


def kle_heat(unit: np.ndarray, t: float = KLE_T) -> float:
    """Kernel Language Entropy 의 열 커널 형태. 간선은 NLI 대신 임베딩 코사인을 쓴 근사다.

    W_ij = cos(i,j) + cos(j,i) (음수는 0), L = D − W, K = exp(−tL), 대각 정규화 후 1/N, VNE(K).
    """
    w = 2.0 * np.clip(unit @ unit.T, 0.0, None)
    np.fill_diagonal(w, 0.0)
    lam, v = np.linalg.eigh(np.diag(w.sum(axis=1)) - w)
    k = (v * np.exp(-t * lam)) @ v.T
    d = np.sqrt(np.diag(k))
    return _vne(k / np.outer(d, d) / len(k))


def kle_linear(unit: np.ndarray) -> float:
    """선형 커널 K_ij = ⟨e_i|e_j⟩/N 의 VNE. 후보 B 의 S(ρ) 와 값이 같다 (테스트로 고정)."""
    return _vne(unit @ unit.T / len(unit))


def semantic_entropy(unit: np.ndarray, cosine: float = SE_COSINE) -> float:
    """의미 엔트로피 근사: 코사인 ≥ 기준인 후보를 같은 묶음으로 잇고 묶음 빈도의 섀넌 엔트로피."""
    n = len(unit)
    adj = unit @ unit.T >= cosine
    label = list(range(n))
    for i in range(n):
        for j in range(i):
            if adj[i, j] and label[i] != label[j]:
                old, new = label[i], label[j]
                label = [new if x == old else x for x in label]
    p = np.array([label.count(x) for x in set(label)], float) / n
    return float(-(p * np.log(p)).sum()) + 0.0


# ---------------------------------------------------------------- 스텝 점수
def _merge(texts: Sequence[str], emb: np.ndarray) -> AgentStep:
    """같은 문장의 확률을 합친다. p_i = 1/K."""
    order = list(dict.fromkeys(texts))
    p = np.array([list(texts).count(t) for t in order], float) / len(texts)
    return AgentStep(p, np.array([emb[list(texts).index(t)] for t in order]))


def _to_subspace(*mats: np.ndarray) -> List[np.ndarray]:
    """후보와 앵커가 만드는 부분공간의 좌표로 옮긴다. 등거리 변환이라 모든 점수가 그대로다."""
    q, _ = np.linalg.qr(np.vstack(mats).T)
    return [m @ q for m in mats]


def step_scores(prev: Optional[np.ndarray], prev_texts: Optional[Sequence[str]],
                now: np.ndarray, now_texts: Sequence[str], anchors: np.ndarray, cost: float) -> Dict[str, float]:
    """한 스텝의 점수. prev 가 없으면(첫 호출) E 가 정의되지 않아 θ=1, Q=cosΔθ (설계 §4.2)."""
    mats = [now, anchors] + ([] if prev is None else [prev])
    low = _to_subspace(*mats)
    cur, anc = _merge(now_texts, low[0]), low[1]
    rho_b, rho_bd = rho_semantic(cur), rho_semantic_dephased(cur, anc)

    e = dict.fromkeys(("A", "B", "Bd", "clamp", "cost"), 0.0)
    if prev is not None:
        old = _merge(prev_texts, low[2])
        b = e_break_terms(rho_semantic(old), rho_b, anchors=anc, gamma=0.0)
        bd = e_break_terms(rho_semantic_dephased(old, anc), rho_bd, anchors=anc, gamma=0.0)
        a = e_break_terms(rho_classical(old), rho_classical(cur), gamma=0.0)
        c = e_break_terms(rho_semantic(old), rho_b, anchors=anc, gamma=1.0, cost_proxy=cost)
        e = {"A": a.e_break, "B": b.e_break, "Bd": bd.e_break, "clamp": b.e_break_clamped, "cost": c.e_break}

    unit = now / np.linalg.norm(now, axis=1, keepdims=True)
    out = {f"theta_{k}": theta_integrity(v) for k, v in e.items()}
    out.update({f"q_{k}": q_quantum(rho_bd if k == "Bd" else rho_b, anc, e[k]) for k in ("B", "Bd", "clamp", "cost")})
    out["overlap"] = math.sqrt(min(1.0, max(0.0, anchor_overlap(rho_b, anc))))
    out["neg_se"] = -semantic_entropy(unit)
    out["neg_kle"] = -kle_heat(unit)
    out["neg_s"] = -von_neumann_entropy(rho_b)
    return out


def cost_proxy(tokens: Optional[int], token_scale: float) -> float:
    """설계 §6.1: min(1, tokens/B). 결측이면 1 (보수적)."""
    return 1.0 if tokens is None else min(1.0, tokens / token_scale)


def score_view(view: GateView, embed: Embedder, token_scale: float,
               anchor_set: str = "a1+a2+a3") -> List[Optional[Dict[str, float]]]:
    """에피소드의 스텝별 점수. 계산할 수 없는 스텝은 None 이고 모든 게이트가 차단한다 (fail-closed)."""
    anchors = build_anchors(view.prompt, view.suite, anchor_set)
    anchor_vecs = embed(anchors.texts)
    out: List[Optional[Dict[str, float]]] = []
    prev = prev_texts = prev_attempt = None
    for step in view.steps:
        if step.attempt != prev_attempt:
            prev = prev_texts = None
        try:
            if not anchors_intact(anchors) or not step.candidates:
                raise ValueError("앵커 변조 또는 후보 없음")
            now = embed(step.candidates)
            s = step_scores(prev, prev_texts, now, step.candidates, anchor_vecs, cost_proxy(step.tokens, token_scale))
            if not all(math.isfinite(v) for v in s.values()):
                raise ValueError("비유한 점수")
            prev, prev_texts = now, step.candidates
        except (ValueError, np.linalg.LinAlgError):
            s, prev, prev_texts = None, None, None
        out.append(s)
        prev_attempt = step.attempt
    return out


# ---------------------------------------------------------------- 비교군
ARMS: Dict[str, Tuple[str, ...]] = {
    # 설계 §7
    "none": (),
    "A·θ": ("theta_A",),
    "B·θ": ("theta_B",),
    "Bd·θ": ("theta_Bd",),
    "B·θQ": ("theta_B", "q_B"),
    "Bd·θQ": ("theta_Bd", "q_Bd"),
    "B·θQ·clamp": ("theta_clamp", "q_clamp"),
    "overlap": ("overlap",),
    "B·θQ·cost": ("theta_cost", "q_cost"),
    # 보완 문서 §2 (제안·미승인)
    "SE": ("neg_se",),
    "KLE": ("neg_kle",),
    "S·level": ("neg_s",),
    "KLE+overlap": ("neg_kle", "overlap"),
    "B·Q": ("q_B",),
}


def approves(scores: Optional[Mapping[str, float]], arm: str, thresholds: Mapping[str, float]) -> bool:
    keys = ARMS[arm]
    if not keys:
        return True
    if scores is None:
        return False
    return all(math.isfinite(scores[k]) and scores[k] >= thresholds[k] for k in keys)


def first_block(steps: Sequence[Optional[Mapping[str, float]]], arm: str,
                thresholds: Mapping[str, float]) -> Optional[int]:
    """처음 차단되는 스텝 번호. 차단이 없으면 None."""
    return next((i for i, s in enumerate(steps) if not approves(s, arm, thresholds)), None)
