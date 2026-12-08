"""Execute the legacy fixture entrypoint offline without inventing pilot evidence."""
import asyncio
import importlib
from pathlib import Path
from types import SimpleNamespace
import pytest

from production.contracts import (AutoVideoRequest, HumanReviewRatings, InputMode,
    ProductionRun, ProductionRunStatus, ReviewSource, RunEnvironment, SceneFeedbackTag)


def test_explicit_ids_cannot_admit_fixtures_to_pilot_report(tmp_path, monkeypatch):
    pilot = importlib.import_module('production.pilot_learning')
    runs = [ProductionRun(id=env.value, request=AutoVideoRequest(request_id=env.value,
        instruction='Report isolation'), run_environment=env) for env in
        (RunEnvironment.DEV, RunEnvironment.FIXTURE, RunEnvironment.PILOT)]
    monkeypatch.setattr(pilot, 'run_repository', SimpleNamespace(list_all=lambda **kwargs: runs))
    service = pilot.PilotLearningService(tmp_path / 'reports')
    assert service.compile_pilot_report(run_ids=[r.id for r in runs])['summary']['total_pilot_runs'] == 1
    assert service.compile_pilot_report(run_ids=[RunEnvironment.FIXTURE.value])['status'] == 'NO_DATA'
    assert service.compile_pilot_report(run_ids=[])['status'] == 'NO_DATA'


@pytest.mark.parametrize('profile', [None, 'goc_chiem_nghiem_yuubin'])
def test_legacy_runner_preserves_unknown_measurements_and_needs_real_review(offline_production_runtime, tmp_path, monkeypatch, profile):
    runner = importlib.import_module('scripts.run_real_channel_pilot')
    # Exercise both the generic fixture format and the legacy channel's stricter
    # retention policy. The latter must reject this intentionally short script.
    monkeypatch.setattr(runner, 'CHANNEL_ID', profile)
    reviews = tmp_path / 'reviews'
    reviews.mkdir()
    monkeypatch.setattr(runner.human_review_service, 'storage_dir', reviews)
    result = asyncio.run(runner.run_single_pilot_video({
        'slot': 1, 'category': 'fixture', 'instruction': 'Encoded fixture without quality claims',
        'input_mode': InputMode.SCRIPT, 'raw_script': 'Nhìn bánh răng quay.',
        'target_duration_sec': 5, 'sources': [], 'scene_tags': {1: SceneFeedbackTag.GOOD},
        'ratings': HumanReviewRatings(),
    }))
    assert result.run_environment == RunEnvironment.FIXTURE
    assert result.cost_telemetry is None and result.latency_telemetry is None
    assert runner.pilot_learning_service.compile_pilot_report(run_ids=[result.id])['status'] == 'NO_DATA'
    if profile:
        assert result.status == ProductionRunStatus.FAILED
        assert 'SCRIPT_RETENTION_VALIDATION_FAILED' in result.error_message
        assert result.render_artifact is None and result.human_review is None
        return
    assert result.status == ProductionRunStatus.NEEDS_REVIEW, result.error_message
    assert result.render_artifact.checksum_sha256
    assert Path(result.render_artifact.internal_file_path).is_file()
    assert result.quality_report.score is None
    assert result.human_review.review_source == ReviewSource.SIMULATED_OPERATOR
    assert result.human_review.approved_at is None and not result.human_review.is_operator_review
    assert result.first_pass_human_approval is None
