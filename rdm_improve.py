"""Regression-gated RDM configuration promotion and rollback CLI."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import rdm_store

ROOT = Path(__file__).resolve().parent


def _run_checks(candidate: Path) -> list[str]:
    env = os.environ.copy()
    env["RDM_ACTIVE_CONFIG"] = str(candidate)
    # Keep the candidate isolated while retaining repository evaluation data.
    env["RDM_DATA_DIR"] = str(rdm_store.data_dir())
    # 回归会加载本地语义模型，固定 BLAS 线程数，避免门禁进程争抢内存。
    for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        env[name] = "1"
    failures: list[str] = []
    for script in ("rdm_regress.py", "test_rdm_semantic.py"):
        result = subprocess.run([sys.executable, str(ROOT / script)], cwd=ROOT, env=env, capture_output=True, text=True)
        if result.returncode:
            failures.append(f"{script} failed ({result.returncode})\n{result.stdout[-3000:]}\n{result.stderr[-3000:]}")
            break
    if not failures:
        try:
            import self_improve
            report = self_improve.run_regression_tests()
            failed = [item for item in report if not item.get("ok")]
            if failed:
                failures.append("existing regression suite failed: " + json.dumps(failed, ensure_ascii=False))
        except Exception as exc:
            failures.append(f"existing regression suite unavailable: {exc}")
    return failures


def _config_from_result(result: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    # latest-best.json 使用标准覆盖层格式；旧版原始 GA 报告仍可直接晋升。
    if result.get("schema") == "rdm-overlay-candidate-v1":
        raw = result.get("ga_result")
        if isinstance(raw, dict) and raw.get("best"):
            source = raw
        else:
            source = result
        metrics = result.get("metrics") or {}
        saturation = source.get("saturation") or {}
        if "saturated" not in saturation and "saturated" in metrics:
            saturation = {"saturated": bool(metrics.get("saturated"))}
        best = source.get("best") or {}
        baseline = source.get("baseline") or {}
        genome = {
            "threshold": result.get("threshold", best.get("threshold")),
            "weights": result.get("weights") or {},
            "disabled": result.get("disabled_keywords") or {},
            "added": result.get("added_patterns") or {},
        }
        # 标准候选如果没有嵌入完整 GA 报告，使用 metrics 做门禁。
        best = {**best,
                "threshold": genome.get("threshold"),
                "genome": genome,
                "holdout": metrics.get("holdout_acc", best.get("holdout", 0)),
                "falsePositives": metrics.get("false_positives", best.get("falsePositives", 0))}
        baseline = {**baseline,
                    "holdout": metrics.get("baseline_holdout_acc", baseline.get("holdout", 0)),
                    "falsePositives": metrics.get("baseline_false_positives", baseline.get("falsePositives", 0))}
    else:
        source = result
        saturation = result.get("saturation") or {}
        best = result.get("best") or {}
        baseline = result.get("baseline") or {}
        genome = best.get("genome") or {}

    if saturation.get("saturated"):
        return None, "评估集饱和，拒绝晋升"
    if float(best.get("holdout", 0)) < float(baseline.get("holdout", 0)):
        return None, "holdout 准确率低于基线"
    if int(best.get("falsePositives", 0)) > int(baseline.get("falsePositives", 0)):
        return None, "误接管数量高于基线"

    config = rdm_store.load_active()
    config = {
        **config,
        "version": int(config.get("version", 1)) + 1,
        "threshold": best.get("threshold", config.get("threshold", 0.72)),
        "weights": {**config.get("weights", {}), **(genome.get("weights") or {})},
    }
    disabled = genome.get("disabled") or {}
    enabled_keywords: dict[str, dict[str, bool]] = {}
    rules: dict[str, Any] = {}
    try:
        import rdm_ga
        rules = {f"{node}/{rule.name}": rule for node, group in rdm_ga.BASE_RULES.items() for rule in group}
    except Exception as exc:
        return None, f"无法载入 RDM 基础规则：{exc}"
    for key, off in disabled.items():
        rule = rules.get(key)
        if rule is None:
            return None, f"候选配置引用未知规则：{key}"
        # disabled_keywords 只允许关闭基础关键词；旧版 genome.disabled 也按关键词处理。
        off_set = set(off or [])
        if not off_set.issubset(set(rule.keywords)):
            return None, f"候选配置试图关闭未知关键词：{key}"
        enabled_keywords[key] = {keyword: keyword not in off_set for keyword in rule.keywords}
    config["enabled_keywords"] = {**config.get("enabled_keywords", {}), **enabled_keywords}

    added_entries = []
    for key, patterns in (genome.get("added") or {}).items():
        for pattern in patterns or []:
            added_entries.append({"rule": key, "pattern": pattern})
    if not added_entries:
        added_entries = source.get("addedPatterns", [])
    for entry in added_entries:
        pattern, key = entry.get("pattern"), entry.get("rule")
        if entry.get("risk"):
            return None, f"新增正则有风险：{entry['risk']}"
        if key not in rules or not isinstance(pattern, str) or not pattern or len(pattern) > 240:
            return None, "新增正则或所属规则无效"
        try:
            import re
            re.compile(pattern)
        except re.error as exc:
            return None, f"新增正则无法编译：{exc}"
        # The live classifier must be able to apply a new pattern, so add it to
        # the rule's base pattern tuple under the matching process-local layer.
        config.setdefault("enabled_patterns", {}).setdefault(key, {})[pattern] = True
        config.setdefault("added_patterns", {}).setdefault(key, []).append(pattern)
    try:
        return rdm_store._normalize(config), ""
    except (TypeError, ValueError) as exc:
        return None, str(exc)


def promote_result(result: dict[str, Any]) -> dict[str, Any]:
    config, reason = _config_from_result(result)
    if config is None:
        return {"promoted": False, "reason": reason}
    active = rdm_store.active_path()
    active.parent.mkdir(parents=True, exist_ok=True)
    candidate = active.with_name(f".{active.name}.{uuid.uuid4().hex}.candidate")
    with rdm_store._store_lock():
        current = rdm_store.load_active()
        if config["version"] != int(current.get("version", 1)) + 1:
            return {"promoted": False, "reason": "配置版本已变化，请重新评估候选结果"}
        candidate.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            failures = _run_checks(candidate)
            if failures:
                return {"promoted": False, "reason": "候选配置未通过回归门禁，线上配置未改变", "details": failures[0]}
            current_version = str(current.get("version", "base"))
            saved = rdm_store._save_active_locked(config, backup=True)
            rdm_store._append_audit("PROMOTE", str(saved.get("version", "?")), current_version, "GA candidate passed regression gates")
            return {"promoted": True, "version": saved["version"], "active": str(active)}
        finally:
            candidate.unlink(missing_ok=True)


def run_ga(population: int, generations: int, seed: int, lock_threshold: bool, allow_patterns: bool) -> dict[str, Any]:
    import rdm_ga
    result = rdm_ga.run(population, generations, seed, lock_threshold=lock_threshold, allow_patterns=allow_patterns)
    genome = (result.get("best") or {}).get("genome") or {}
    rule_map = {f"{node}/{rule.name}": rule for node, rules in rdm_ga.BASE_RULES.items() for rule in rules}
    result["disabledKeywords"] = {
        key: sorted(set(values or []) & set(rule_map[key].keywords))
        for key, values in (genome.get("disabled") or {}).items() if key in rule_map and values
    }
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="RDM 配置评估、门禁晋升与回滚")
    sub = parser.add_subparsers(dest="command", required=True)
    evaluate = sub.add_parser("evaluate", help="运行 GA 评估并输出候选 JSON")
    evaluate.add_argument("--pop", type=int, default=40)
    evaluate.add_argument("--gen", type=int, default=25)
    evaluate.add_argument("--seed", type=int, default=42)
    evaluate.add_argument("--lock-threshold", action="store_true")
    evaluate.add_argument("--no-add-patterns", action="store_true")
    evaluate.add_argument("--output", type=Path, help="候选结果 JSON 输出路径；省略时只写标准输出")
    evaluate.add_argument("--auto-promote", action="store_true", help="评估后立即运行回归门禁，门禁通过才晋升")
    promote = sub.add_parser("promote", help="对候选结果执行回归门禁并晋升")
    promote.add_argument("result", type=Path, nargs="?", default=ROOT / "data" / "rdm_ga" / "latest-best.json", help="rdm_ga 结果文件；默认 latest-best.json")
    rollback = sub.add_parser("rollback", help="回滚到历史版本或清空覆盖层")
    rollback.add_argument("version", nargs="?", help="历史版本号；填写 none 回到源码基线；省略则回滚上一版")
    sub.add_parser("status", help="查看活跃配置、历史版本与审计记录")
    args = parser.parse_args()

    if args.command == "status":
        audit = rdm_store.audit_path()
        recent = audit.read_text(encoding="utf-8").splitlines()[-10:] if audit.is_file() else []
        print(json.dumps({"active": rdm_store.load_active(), "versions": rdm_store.list_versions(), "recentAudit": [json.loads(line) for line in recent]}, ensure_ascii=False, indent=2))
        return 0
    if args.command == "rollback":
        if args.version == "none":
            result = rdm_store.reset_to_base("CLI rollback to base")
        else:
            version = int(args.version) if args.version is not None else None
            result = rdm_store.rollback(version)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("rolledBack") else 1
    if args.command == "promote":
        result = json.loads(args.result.read_text(encoding="utf-8"))
        result = promote_result(result)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("promoted") else 1

    result = run_ga(args.pop, args.gen, args.seed, args.lock_threshold, not args.no_add_patterns)
    if args.output:
        output = args.output if args.output.is_absolute() else ROOT / args.output
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.auto_promote:
        promotion = promote_result(result)
        result["promotion"] = promotion
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if promotion.get("promoted") else 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
