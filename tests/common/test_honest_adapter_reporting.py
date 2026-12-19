"""Tests for Item 6: honest shared-pipeline adapter reporting and repo-wide claim sweep."""

import re
from pathlib import Path
from uuid import uuid4

import pytest

from backend.config import Settings
from backend.database.repositories import InMemoryRepository
from backend.services.framework_comparison import build_framework_comparison_report


@pytest.mark.asyncio
async def test_framework_report_marks_simulated_and_shared_pipeline_honestly():
    repo = InMemoryRepository()
    settings = Settings(app_env="test", agent_framework="google_adk")
    report = await build_framework_comparison_report(
        repo=repo,
        settings=settings,
        user_id=uuid4(),
    )
    assert report["simulated"] is True
    assert report["execution_architecture"] == "shared_pipeline_with_provider_adapter"
    assert report["sdk_independent_execution"] is False
    assert "SharedAgentToolSet" in report["comparison_note"]


@pytest.mark.asyncio
async def test_report_renderer_refuses_comparison_table_for_shared_pipeline_data():
    from backend.services.framework_comparison import render_comparison_table

    repo = InMemoryRepository()
    settings = Settings(app_env="test", agent_framework="google_adk")
    report = await build_framework_comparison_report(
        repo=repo,
        settings=settings,
        user_id=uuid4(),
    )
    with pytest.raises(ValueError, match="shared_pipeline|independent"):
        render_comparison_table(report)


def test_repo_wide_no_stale_dual_framework_claims():
    forbidden = re.compile(r"ADK vs Azure|both frameworks|side-by-side.*ADK|Compare ADK vs", re.IGNORECASE)
    roots = [
        Path("backend"),
        Path("agents"),
        Path("frontend/src"),
    ]
    hits: list[str] = []
    for root in roots:
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix not in {".py", ".ts", ".tsx"}:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for idx, line in enumerate(text.splitlines(), start=1):
                if forbidden.search(line):
                    hits.append(f"{path}:{idx}: {line.strip()}")
    assert not hits, "Found stale dual-framework claims:\n" + "\n".join(hits)


def test_agent_activity_page_does_not_render_side_by_side_comparison_table():
    tsx = Path("frontend/src/pages/AgentActivityPage.tsx").read_text(encoding="utf-8")
    assert "<table" not in tsx
    assert "simulated" in tsx.lower()
    assert "shared pipeline" in tsx.lower()
