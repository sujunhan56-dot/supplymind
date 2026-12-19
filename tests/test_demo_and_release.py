"""SM-013 release readiness: demo loop + Docker static checks.

The Docker checks are static file assertions only -- this environment
has no Docker, so no image build is claimed or implied (BLOCKERS.md).
"""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_demo():
    spec = importlib.util.spec_from_file_location(
        "supplymind_demo", ROOT / "scripts" / "demo.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_demo_full_loop_numbers():
    s = _load_demo().run_demo()
    assert s["planned_qty"] == 200
    assert s["producible_qty"] == 140
    assert s["leaf_shortages"] == ["M001", "M400"]
    assert s["delay_14d_producible_after"] == 64
    assert "140→64" in s["agent_answer"]
    assert s["recommended_strategy"] == "combined"
    assert s["recommended_producible_after"] == 200
    assert s["executed_status"] == "EXECUTED"
    assert s["execute_replay_idempotent"] is True
    assert s["inventory_changed_by_execute"] is True
    assert s["rolled_back_status"] == "ROLLED_BACK"
    assert s["inventory_restored_by_rollback"] is True
    assert s["audit_entries"] >= 5


def test_dockerignore_excludes_local_state():
    lines = {ln.strip() for ln in
             (ROOT / ".dockerignore").read_text().splitlines() if ln.strip()}
    assert {".git", ".venv", "*.db", "__pycache__"} <= lines


def test_dockerfile_non_root_and_healthcheck():
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "USER appuser" in dockerfile
    assert "HEALTHCHECK" in dockerfile
    assert "/health" in dockerfile
    # Image must contain the dashboard static assets.
    assert "COPY app ./app" in dockerfile


def test_compose_matches_app_contract():
    # Static only (no Docker here): compose must build this repo, publish
    # the port the Dockerfile exposes, and set the env var app/db.py reads.
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "build: ." in compose
    assert '"8000:8000"' in compose
    assert "SUPPLYMIND_DATABASE_URL" in compose
    assert "SUPPLYMIND_DATABASE_URL" in (ROOT / "app" / "db.py").read_text()


def test_ci_runs_full_suite_on_python312():
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert 'python-version: "3.12"' in ci
    assert "pip install -r requirements-dev.txt" in ci
    assert "python -m pytest -q" in ci


def test_readme_release_claims_stay_honest():
    # Guard the release wording: synthetic data, non-React dashboard and
    # unverified Docker must stay explicit until actually verified.
    readme = (ROOT / "README.md").read_text()
    assert "合成数据" in readme
    assert "不是 React" in readme
    assert "镜像未实测" in readme
    assert "LLM 不算库存/缺口" in readme


def test_dashboard_screenshots_present_and_referenced():
    # Real captures of the running operations UI; guard against
    # deletion / broken references.
    import struct
    readme = (ROOT / "README.md").read_text()
    for name in ("dashboard-home.png", "dashboard-exception.png",
                 "dashboard-bom.png", "dashboard-plans.png"):
        data = (ROOT / "screenshots" / name).read_bytes()
        assert data[:8] == b"\x89PNG\r\n\x1a\n"
        width, height = struct.unpack(">II", data[16:24])
        assert width >= 1000 and height >= 800
        assert len(data) > 50_000
        assert f"screenshots/{name}" in readme
