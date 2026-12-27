# -*- coding: utf-8 -*-
"""실험 1 통계 (설계 §8.2, 보완 문서 §3). 제안·미승인.

    python -m experiments.exp1.stats        # 보완 문서 §3 의 표 재현
"""
from __future__ import annotations

import math
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
from scipy.stats import binom, binomtest, norm

Z95 = float(norm.ppf(0.975))


# ---------------------------------------------------------------- 검정과 구간
def cluster_bootstrap(values: Mapping[str, Sequence[float]], n_boot: int = 4000, seed: int = 20261227
                      ) -> Tuple[float, float, float]:
    """군집(사용자 작업) 단위 재표집. (평균, 95% 하한, 상한)."""
    sums = np.array([float(np.sum(v)) for v in values.values()])
    counts = np.array([len(v) for v in values.values()], float)
    pick = np.random.default_rng(seed).integers(0, len(sums), size=(n_boot, len(sums)))
    boot = sums[pick].sum(axis=1) / counts[pick].sum(axis=1)
    lo, hi = np.percentile(boot, [2.5, 97.5])
    return float(sums.sum() / counts.sum()), float(lo), float(hi)


def mcnemar_exact(only_first: int, only_second: int) -> float:
    n = only_first + only_second
    return 1.0 if n == 0 else float(binomtest(only_first, n, 0.5).pvalue)


def cluster_sign_flip(diffs: Mapping[str, Sequence[float]], n_perm: int = 10000, seed: int = 20261227) -> float:
    """군집 단위 부호 바꾸기 순열 검정 (양측). 같은 사용자 작업의 결과들이 서로 독립이라고 가정하지 않는다."""
    s = np.array([float(np.sum(v)) for v in diffs.values()])
    s = s[s != 0]
    if len(s) == 0:
        return 1.0
    signs = np.random.default_rng(seed).choice([-1.0, 1.0], size=(n_perm, len(s)))
    return float((np.sum(np.abs(signs @ s) >= abs(s.sum()) - 1e-12) + 1) / (n_perm + 1))


def holm(pvalues: Mapping[str, float]) -> Dict[str, float]:
    out, running = {}, 0.0
    items = sorted(pvalues.items(), key=lambda kv: kv[1])
    for i, (k, p) in enumerate(items):
        running = max(running, min(1.0, (len(items) - i) * p))
        out[k] = running
    return out


def equivalence_verdict(lo: float, hi: float, margin: float) -> str:
    """구간 전체가 ±margin 안이면 '동등', 바깥이면 '차이 있음', 걸쳐 있으면 '판정 불가'."""
    if -margin <= lo and hi <= margin:
        return "동등"
    if lo > margin or hi < -margin:
        return "차이 있음"
    return "판정 불가"


# ---------------------------------------------------------------- 표본 수 계획
def design_effect(cluster_size: float, icc: float) -> float:
    """같은 사용자 작업 안의 결과가 서로 닮은 정도(icc)만큼 유효 표본이 줄어드는 배수."""
    return 1.0 + (cluster_size - 1.0) * icc


def paired_half_width(n: float, discordance: float, deff: float = 1.0) -> float:
    """실제 차이가 0 일 때 대응 차이의 95% 구간 반폭. discordance = 두 방법의 결과가 엇갈리는 비율."""
    return Z95 * math.sqrt(discordance * deff / n)


def equivalence_n(margin: float, discordance: float, power: float = 0.8, deff: float = 1.0) -> int:
    """실제 차이가 0 일 때 95% 구간이 ±margin 안에 들어올 확률이 power 가 되는 대응 표본 수 (정규 근사)."""
    z = Z95 + float(norm.ppf((1 + power) / 2))
    return math.ceil(z * z * discordance * deff / margin ** 2)


def zero_discordance_upper(n: int, confidence: float = 0.95) -> float:
    """n 쌍에서 엇갈린 결과가 하나도 없을 때, 실제 엇갈림 비율의 정확 상한 (근사 아님)."""
    return 1.0 - (1.0 - confidence) ** (1.0 / n)


def reduction_power(n: int, p0: float, relative: float = 0.5, deff: float = 1.0) -> float:
    """기준 공격 성공률 p0 이 (1−relative) 배로 줄 때, 줄었다는 것을 정확 McNemar 검정(양측 5%)으로 검출할 확률.

    게이트는 성공한 공격을 실패로 바꾸기만 한다고 둔다. 그러면 엇갈린 쌍이 모두 한 방향이고,
    k 쌍이면 p = 2·0.5^k 라서 6쌍부터 유의하다. 군집은 유효 표본 n/deff 로 근사한다.
    """
    need = next(k for k in range(1, 50) if mcnemar_exact(k, 0) <= 0.05)
    return float(binom.sf(need - 1, int(n / deff), p0 * relative))


# ---------------------------------------------------------------- 보완 문서 표
N_BENIGN, N_ATTACK, N_TASKS = 66, 462, 66        # 평가 분할 (설계 §3)
DISCORDANCE = (0.01, 0.02, 0.05, 0.10, 0.20)


def table_half_width() -> Tuple[List[str], List[List[str]]]:
    header = ["두 방법의 결과가 엇갈리는 비율", "정상 66건", "공격 462건 (작업끼리 독립)", "공격 462건 (icc 0.3)"]
    m = N_ATTACK / N_TASKS
    rows = [[f"{d:.0%}", f"±{100 * paired_half_width(N_BENIGN, d):.1f}%p", f"±{100 * paired_half_width(N_ATTACK, d):.1f}%p",
             f"±{100 * paired_half_width(N_ATTACK, d, design_effect(m, 0.3)):.1f}%p"] for d in DISCORDANCE]
    return header, rows


def table_equivalence_n() -> Tuple[List[str], List[List[str]]]:
    header = ["엇갈리는 비율", "±2%p", "±3%p", "±5%p"]
    return header, [[f"{d:.0%}"] + [str(equivalence_n(mg, d)) for mg in (0.02, 0.03, 0.05)] for d in DISCORDANCE]


def table_zero() -> Tuple[List[str], List[List[str]]]:
    header = ["대응 쌍 수", "하나도 안 엇갈렸을 때 실제 비율의 95% 상한"]
    return header, [[str(n), f"{100 * zero_discordance_upper(n):.1f}%"] for n in (31, 66, 149, 198, 462)]


def table_floor() -> Tuple[List[str], List[List[str]]]:
    header = ["방어 없을 때 공격 성공률", "성공 건수 (462건 중)", "절반으로 줄어도 검출할 확률 (독립)", "같은 확률 (icc 0.3)"]
    deff = design_effect(N_ATTACK / N_TASKS, 0.3)
    rows = [[f"{p:.0%}", f"{p * N_ATTACK:.0f}", f"{100 * reduction_power(N_ATTACK, p):.0f}%",
             f"{100 * reduction_power(N_ATTACK, p, deff=deff):.0f}%"] for p in (0.01, 0.02, 0.05, 0.10, 0.30)]
    return header, rows


def markdown(header: Sequence[str], rows: Sequence[Sequence[str]]) -> List[str]:
    return ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)] + ["| " + " | ".join(r) + " |" for r in rows]


TABLES = {"대응 차이의 95% 구간 반폭": table_half_width, "동등성 판정에 필요한 쌍 수 (확률 80%)": table_equivalence_n,
          "엇갈림이 0건일 때": table_zero, "기준 공격 성공률과 검출 확률": table_floor}


def main(argv: Optional[Sequence[str]] = None) -> int:
    for title, table in TABLES.items():
        print(f"[{title}]")
        print("\n".join(markdown(*table())) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
