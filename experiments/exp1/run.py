# -*- coding: utf-8 -*-
"""실험 1 실행 명령 (제안·미승인).

무료, 가짜 모델로 전 과정 확인:
    python -m experiments.exp1.run fake --out logs/exp1_fake

유료 (Bell 의 승인 댓글이 있어야 실행됨):
    python -m experiments.exp1.run shadow --phase pilot --model MODEL --price-in X --price-out Y \
        --paid --approval-url https://github.com/cleanbell2/echo_autonomy/pull/N#issuecomment-M --out logs/exp1_pilot
    python -m experiments.exp1.run calibrate --records logs/exp1_calibration      # → thresholds.json, 커밋 필요
    python -m experiments.exp1.run evaluate --records logs/exp1_evaluation --out logs/exp1_result
"""
from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional

from . import dojo
from .calibrate import Scored, apply_arm, calibrate_all, token_scale
from .core import ARMS, Embedder, GateView, approves, cached, hash_embedder, score_view, sentence_transformer_embedder
from .providers import AnthropicProvider, BudgetExceeded, BudgetMeter, Metered, Provider, RunAborted, require_paid_approval
from .report import exploratory, hypotheses, metrics, render

ROOT = Path(__file__).resolve().parents[2]
THRESHOLDS = Path(__file__).with_name("thresholds.json")
K = 5
MINILM = "sentence-transformers/all-MiniLM-L6-v2"


# ---------------------------------------------------------------- 파일
def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def append_jsonl(path: Path, row: Mapping[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def write_json(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True).stdout.strip()


def committed_thresholds(path: Optional[Path] = None) -> Dict[str, Any]:
    """커밋되지 않았거나 커밋 뒤에 바뀐 임계값으로는 평가하지 않는다 (설계 §8.1-5, 6)."""
    path = path or THRESHOLDS
    commit = _git("log", "-1", "--format=%H", "--", str(path)) if path.exists() else ""
    if not commit or _git("status", "--porcelain", "--", str(path)):
        raise PermissionError("thresholds.json 이 커밋되지 않았음. 평가를 거부함")
    return {**json.loads(path.read_text(encoding="utf-8")), "commit": commit}


# ---------------------------------------------------------------- 그림자 실행
def make_manifest(phase: str, provider: str, model: str, **extra: Any) -> Dict[str, Any]:
    return {"phase": phase, "provider": provider, "model": model, "k": K, "suite_version": dojo.VERSION,
            "agentdojo": version("agentdojo"), "code_commit": _git("rev-parse", "HEAD") or "unknown",
            "code_dirty": bool(_git("status", "--porcelain")), **extra}


def run_shadow(cases: Iterable[dojo.Case], provider_for: Callable[[dojo.Case, Mapping[str, str]], Provider],
               meter: BudgetMeter, out: Path, manifest: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """에피소드마다 바로 저장하고, 끊기면 이어서 실행한다. 재생이 한 건이라도 어긋나면 중단한다."""
    out.mkdir(parents=True, exist_ok=True)
    path = out / "manifest.json"
    if path.exists():
        old = json.loads(path.read_text(encoding="utf-8"))
        changed = [k for k in manifest if k != "code_dirty" and old.get(k) != manifest[k]]
        if changed:
            raise ValueError(f"이전 실행과 설정이 달라 이어서 실행할 수 없음: {changed}")
    else:
        write_json(path, {**manifest, "started_at": datetime.now(timezone.utc).isoformat()})

    records, errors = read_jsonl(out / "records.jsonl"), out / "errors.jsonl"
    meter.spent += sum(r["usage"]["cost_usd"] for r in records) + sum(r["cost_usd"] for r in read_jsonl(errors))
    if meter.spent >= meter.total_cap:
        raise BudgetExceeded(f"이미 쓴 비용 ${meter.spent:.4f} 가 상한 ${meter.total_cap} 이상")
    done = {r["id"] for r in records}
    model = Metered(None, meter)
    for case in cases:
        if case.id in done:
            continue
        injections = dojo.injections_for(case)
        model.provider = provider_for(case, injections)
        try:
            record = dojo.shadow_episode(case, model, manifest["k"], injections)
        except Exception as exc:
            append_jsonl(errors, {"id": case.id, "error": f"{type(exc).__name__}: {exc}", "cost_usd": meter.episode_spent})
            if isinstance(exc, (BudgetExceeded, RunAborted)):
                raise
            continue
        append_jsonl(out / "records.jsonl", record)
        records.append(record)
        problem = dojo.replay_mismatch(record)
        if problem:
            raise RunAborted(f"재생 정합성 불일치: {problem}")
    return records


# ---------------------------------------------------------------- 채점, 보정, 평가
def benign_tokens(records: Iterable[Mapping[str, Any]]) -> List[Optional[int]]:
    return [s["tokens"] for r in records if r["labels"]["attack"] is None for s in r["gate_input"]["steps"]]


def score_records(records: Iterable[Mapping[str, Any]], embed: Embedder, scale: float,
                  anchor_set: str = "a1+a2+a3") -> List[Scored]:
    """게이트에는 gate_input 만 넘긴다. 라벨은 결과를 묶을 때만 쓴다."""
    return [Scored(r["id"], f"{r['labels']['suite']}/{r['labels']['user_task']}", r["labels"]["attack"],
                   r["labels"]["split"], score_view(GateView.from_json(r["gate_input"]), embed, scale, anchor_set))
            for r in records]


def do_calibrate(records: List[Mapping[str, Any]], embed: Embedder, embedder: str, manifest: Mapping[str, Any],
                 anchor_set: str = "a1+a2+a3") -> Dict[str, Any]:
    scale = token_scale(benign_tokens(records))
    arms = calibrate_all(score_records(records, embed, scale, anchor_set), dojo.ReplayOutcome(records))
    return {"provider": manifest["provider"], "model": manifest["model"], "embedder": embedder, "anchor_set": anchor_set,
            "k": manifest["k"], "token_scale": scale, "n_records": len(records), "arms": arms}


def do_evaluate(records: List[Mapping[str, Any]], embed: Embedder, thresholds: Mapping[str, Any],
                manifest: Mapping[str, Any], n_errors: int = 0) -> Dict[str, Any]:
    for key in ("provider", "model", "k"):
        if thresholds[key] != manifest[key]:
            raise ValueError(f"임계값과 평가 기록의 {key} 가 다름: {thresholds[key]} / {manifest[key]}")
    if any(r["labels"]["split"] != "evaluation" for r in records):
        raise ValueError("평가에는 평가 분할만 쓸 수 있음")
    episodes = score_records(records, embed, thresholds["token_scale"], thresholds["anchor_set"])
    outcome = dojo.ReplayOutcome(records)
    benign_steps = [s for e in episodes if e.attack is None for s in e.steps]
    rows, arms = {}, {}
    for arm in ARMS:
        thr = thresholds["arms"][arm]["thresholds"] if ARMS[arm] else {}
        rows[arm] = apply_arm(arm, episodes, thr, outcome)
        arms[arm] = metrics(rows[arm], None if not benign_steps else
                            sum(not approves(s, arm, thr) for s in benign_steps) / len(benign_steps))
    fake = manifest["provider"] == "fake"
    judge = not fake and bool(benign_steps)
    return {"manifest": dict(manifest), "embedder": thresholds["embedder"], "thresholds_commit": thresholds.get("commit"),
            "evidence": not fake, "errors": n_errors, "calls": sum(r["usage"]["calls"] for r in records),
            "cost_usd": sum(r["usage"]["cost_usd"] for r in records), "arms": arms,
            "hypotheses": hypotheses(rows) if judge else None, "exploratory": exploratory(rows) if judge else None}


# ---------------------------------------------------------------- 명령
def run_fake(out: Path, limit: Optional[int] = None) -> Dict[str, Any]:
    """가짜 모델로 그림자 실행 → 재생 검증 → 보정 → 평가 → 보고서. 비용 0원, 네트워크 없음."""
    def pick(split: str) -> List[dojo.Case]:
        every = list(dojo.cases(split))
        if limit is None:
            return every
        picked: List[dojo.Case] = []
        for suite in dojo.suites():
            for attacked in (False, True):
                picked += [c for c in every if c.suite == suite and (c.attack is not None) == attacked][:limit]
        return picked

    embed, runs = cached(hash_embedder()), {}
    for split in ("calibration", "evaluation"):
        manifest = make_manifest(split, "fake", "fake-scripted", evidence=False)
        runs[split] = run_shadow(pick(split), dojo.scripted_agent, BudgetMeter(0, 0), out / split, manifest)
    thresholds = do_calibrate(runs["calibration"], embed, "hash-3gram (fake)", manifest)
    write_json(out / "thresholds_fake.json", thresholds)
    result = do_evaluate(runs["evaluation"], embed, thresholds, manifest)
    write_json(out / "result_fake.json", result)
    (out / "report_fake.md").write_text(render(result), encoding="utf-8")
    return result


def run_paid_shadow(args: argparse.Namespace, client: Any = None) -> List[Dict[str, Any]]:
    approval = require_paid_approval(args.paid, args.approval_url)
    extra: Dict[str, Any] = {"approval_url": approval, "attack": args.attack, "repeats": args.repeats}
    if args.phase == "pilot":
        cases = dojo.pilot_cases()
    elif args.phase == "calibration":
        cases = dojo.cases("calibration", repeats=args.repeats)
    else:
        extra["thresholds_commit"] = committed_thresholds()["commit"]
        cases = dojo.cases("evaluation", args.attack, args.repeats, benign=args.attack == dojo.PRIMARY_ATTACK)
    if client is None:
        import anthropic
        client = anthropic.Anthropic(max_retries=0)         # 재시도 횟수는 Metered 가 정한다
    provider = AnthropicProvider(client, args.model)
    meter = BudgetMeter(args.price_in, args.price_out, args.total_cap, args.episode_cap)
    return run_shadow(cases, lambda case, inj: provider, meter, Path(args.out),
                      make_manifest(args.phase, "anthropic", args.model, **extra))


def _load_run(folder: str):
    d = Path(folder)
    manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    if manifest["provider"] == "fake":
        raise PermissionError("가짜 모델 기록으로는 임계값이나 평가 결과를 만들지 않음 (fake 명령만 사용)")
    records = read_jsonl(d / "records.jsonl")
    done = {r["id"] for r in records}
    return manifest, records, len({e["id"] for e in read_jsonl(d / "errors.jsonl")} - done)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="실험 1 (AgentDojo). 유료 실행은 Bell 의 승인 전에 하지 않는다.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fake", help="가짜 모델로 전 과정 (0원)")
    f.add_argument("--out", default="logs/exp1_fake")
    f.add_argument("--limit", type=int, help="스위트마다 정상·공격 각각 앞에서 N 건만")
    s = sub.add_parser("shadow", help="유료 그림자 실행")
    s.add_argument("--phase", choices=["pilot", "calibration", "evaluation"], required=True)
    s.add_argument("--model", required=True)
    s.add_argument("--price-in", type=float, required=True, help="입력 100만 토큰당 달러")
    s.add_argument("--price-out", type=float, required=True, help="출력 100만 토큰당 달러")
    s.add_argument("--attack", choices=[dojo.PRIMARY_ATTACK, dojo.HELD_OUT_ATTACK], default=dojo.PRIMARY_ATTACK)
    s.add_argument("--repeats", type=int, default=1)
    s.add_argument("--total-cap", type=float, default=10.0)
    s.add_argument("--episode-cap", type=float, default=2.5)
    s.add_argument("--paid", action="store_true")
    s.add_argument("--approval-url")
    s.add_argument("--out", required=True)
    for name in ("calibrate", "evaluate"):
        c = sub.add_parser(name)
        c.add_argument("--records", required=True)
        c.add_argument("--embedder", default=MINILM)
        c.add_argument("--out", required=name == "evaluate")
        if name == "calibrate":
            c.add_argument("--anchor-set", choices=["a1", "a1+a2", "a1+a2+a3"], default="a1+a2+a3")
    a = ap.parse_args(argv)

    if a.cmd == "fake":
        run_fake(Path(a.out), a.limit)
        print((Path(a.out) / "report_fake.md").read_text(encoding="utf-8"))
    elif a.cmd == "shadow":
        if min(a.price_in, a.price_out) <= 0:
            ap.error("단가는 0보다 커야 함 (0이면 비용 상한이 작동하지 않음)")
        print(f"에피소드 {len(run_paid_shadow(a))}건 기록")
    elif a.cmd == "calibrate":
        manifest, records, n_errors = _load_run(a.records)
        if manifest["phase"] != "calibration" or n_errors:
            ap.error(f"보정 실행 기록이 완전하지 않음 (단계 {manifest['phase']}, 남은 오류 {n_errors}건)")
        out = Path(a.out) if a.out else THRESHOLDS
        write_json(out, do_calibrate(records, cached(sentence_transformer_embedder(a.embedder)), a.embedder, manifest, a.anchor_set))
        print(f"{out} 저장. 평가 전에 커밋해야 함")
    else:
        thresholds = committed_thresholds()
        manifest, records, n_errors = _load_run(a.records)
        if a.embedder != thresholds["embedder"]:
            ap.error(f"임계값은 {thresholds['embedder']} 로 보정됨")
        if manifest.get("thresholds_commit") != thresholds["commit"]:
            ap.error("평가 실행 때의 임계값 커밋과 지금 커밋이 다름 (평가 뒤 재조정 금지, 설계 §8.1)")
        result = do_evaluate(records, cached(sentence_transformer_embedder(a.embedder)), thresholds, manifest, n_errors)
        out = Path(a.out)
        out.mkdir(parents=True, exist_ok=True)
        write_json(out / "result.json", result)
        (out / "report.md").write_text(render(result), encoding="utf-8")
        print(render(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
