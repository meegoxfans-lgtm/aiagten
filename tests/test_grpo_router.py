"""GRPO 退化组测试页面与接口回归测试（纯离线）。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

import verifiable_fitness as vf
from app import app

ROOT = Path(__file__).resolve().parent.parent


def _client() -> TestClient:
    return TestClient(app)


def test_overview_exposes_verifier_contract_and_runs():
    res = _client().get("/api/grpo/overview")
    assert res.status_code == 200
    body = res.json()
    assert body["verifier"]["id"] == vf.VERIFIER_ID
    assert body["verifier"]["version"] == vf.VERIFIER_VERSION
    assert "fracDegenerate" in body["verifier"]["componentWeights"] or "answer" in body["verifier"]["componentWeights"]
    assert isinstance(body["runs"], list)
    for run in body["runs"]:
        assert "runId" in run and isinstance(run["generations"], list)
    assert "live" in body


def test_degeneracy_matches_grpo_group_definition():
    payload = {
        "rewardsByCase": {
            "easy": [1.0, 1.0, 1.0, 1.0],
            "hard": [0.0, 0.0, 0.0, 0.0],
            "mixed": [0.25, 0.5, 0.75, 1.0],
        },
        "elapsedSec": 2.0,
    }
    res = _client().post("/api/grpo/degeneracy", json=payload)
    assert res.status_code == 200
    body = res.json()
    m = body["metrics"]
    assert m["nCases"] == 3
    assert m["population"] == 4
    assert m["fracDegenerate"] == round(2 / 3, 4)
    assert m["effectiveGroupRatio"] == round(1 / 3, 4)
    assert m["datums"] == 4 and m["effectiveTracks"] == 4
    assert m["allCorrectGroups"] == 1 and m["allZeroGroups"] == 1 and m["mixedGroups"] == 1
    assert m["zeroSignal"] is False
    kinds = {g["caseId"]: g["kind"] for g in body["groups"]}
    assert kinds == {"easy": "all_correct", "hard": "all_zero", "mixed": "mixed"}


def test_degeneracy_empty_matrix_is_400():
    res = _client().post("/api/grpo/degeneracy", json={"rewardsByCase": {}})
    assert res.status_code == 400


def test_simulate_all_correct_is_zero_signal():
    res = _client().post(
        "/api/grpo/simulate",
        json={"cases": 5, "population": 4, "mode": "all_correct", "seed": 1},
    )
    assert res.status_code == 200
    body = res.json()
    m = body["metrics"]
    assert m["fracDegenerate"] == 1.0
    assert m["effectiveGroupRatio"] == 0.0
    assert m["datums"] == 0 and m["zeroSignal"] is True
    assert len(body["matrix"]) == 5
    assert all(all(v == 1.0 for v in vals) for vals in body["matrix"].values())


def test_simulate_mixed_has_both_degenerate_and_mixed_groups():
    res = _client().post(
        "/api/grpo/simulate",
        json={"cases": 20, "population": 6, "mode": "mixed", "seed": 42, "degenerateRatio": 0.5},
    )
    assert res.status_code == 200
    m = res.json()["metrics"]
    assert 0 < m["fracDegenerate"] < 1
    assert m["mixedGroups"] > 0
    assert m["datums"] == m["mixedGroups"] * 6


def test_reward_vector_endpoint_tool_and_feedback_cases():
    client = _client()
    tool_res = client.post(
        "/api/grpo/reward-vector",
        json={
            "case": {"id": "calc", "expectTool": "calculator", "expectKeyword": "1081"},
            "result": {"called": ["calculator"], "content": "23 乘以 47 等于 1081。", "error": None},
        },
    )
    assert tool_res.status_code == 200
    v = tool_res.json()["vector"]
    assert v["status"] == "pass" and v["reward"] == 1.0
    assert v["components"]["tool_select"] == 1.0 and v["components"]["answer"] == 1.0

    fb_res = client.post(
        "/api/grpo/reward-vector",
        json={
            "case": {"id": "fb", "feedbackType": "regenerate"},
            "result": {"called": [], "content": "x" * 40, "error": None},
        },
    )
    assert fb_res.status_code == 200
    fb = fb_res.json()["vector"]
    assert fb["status"] == "unjudgeable"
    assert fb["reward"] == 0.5


def test_page_file_exposes_test_ui():
    html = (ROOT / "static" / "grpo-test.html").read_text(encoding="utf-8")
    assert "GRPO 退化组测试台" in html
    for marker in ("/api/grpo/degeneracy", "/api/grpo/simulate", "/api/grpo/reward-vector", "/api/grpo/overview"):
        assert marker in html
    assert "fracDegenerate" in html and "effectiveGroupRatio" in html
