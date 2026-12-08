"""Operations shared by initial execution, resume and explicit retry.

Only the orchestrator commits stage success. These functions use the existing
production services; they do not publish, enqueue a second workflow or own state.
"""
from pathlib import Path
import re
import unicodedata

from production.contracts import (
    AssetResolutionResult, AutoVideoRequest, EditorPlan, FactPack, InputMode,
    ProductionRunStatus, QualityReport, QualityStatus, RenderArtifact,
    SceneSearchResult, ScriptPlan, ScriptQualityGateReport, SourceAssetRecord,
    SourceSceneRecord, StoryPlan, VisualPlan,
)
from production.blocking import run_blocking
from production.remote_manifest import sha256_file
from production.tts_service import SceneTTSResult, measure_audio_duration_ffprobe

STAGE_VERSION = 'production-stage-v2'


class ScheduledIdeaAlreadyUsed(ValueError):
    code = 'SCHEDULED_IDEA_ALREADY_USED'

    def __init__(self):
        super().__init__(f'{self.code}: Chọn góc nội dung khác trước khi tạo kịch bản.')


_HOW_FRAMINGS = (
    ("tìm", "hiểu", "cách"),
    ("khám", "phá", "cách"),
    ("giải", "thích", "cách"),
    ("how", "does"),
    ("how", "do"),
    ("how", "a"),
    ("how", "an"),
    ("how", "the"),
)


def _angle_words(value: str) -> tuple[str, ...]:
    words = tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold()))
    # Normalize only known introductory phrases. Keep word order, negation and
    # qualifiers so a different explanation of the same topic can still run.
    for framing in _HOW_FRAMINGS:
        if words[:len(framing)] == framing:
            prefix = "cách" if framing[-1] == "cách" else "how"
            return (prefix, *words[len(framing):])
    return words


def direct_editor(run):
    payload = run.request.structured_payload or {}
    return run.request.input_mode == InputMode.JSON and 'plan_id' in payload and 'scenes' in payload


def validate_supplied_media(plan):
    """Client-supplied paths cannot turn rendering into a filesystem reader."""
    from production.tenant_scope import current_scope
    from production.source_ingest import UploadedFileProvider
    from production.contracts import SourceInput, SourceKind
    if current_scope() is None:
        return
    references = []
    for scene in plan.scenes:
        if scene.audio_file_path:
            references.append((scene.audio_asset_id or '', scene.audio_file_path))
        for shot in scene.shots:
            for path in (shot.asset_file_path, shot.media_url):
                if path:
                    references.append((shot.source_id or '', path))
            if shot.resolved_asset:
                candidate = shot.resolved_asset
                if candidate.storage_ref:
                    raise ValueError('SUPPLIED_STORAGE_REFERENCE_REQUIRES_AUTHORIZED_MEDIA_IMPORT')
                if candidate.media_url:
                    references.append((candidate.source_id, candidate.media_url))
    if plan.audio_track:
        clips = list(plan.audio_track.clips)
        if plan.audio_track.music_clip:
            clips.append(plan.audio_track.music_clip)
        for clip in clips:
            for path in (clip.file_path, clip.source_file_path):
                if path:
                    references.append((clip.audio_asset_id or '', path))
    for source_id, path in references:
        if str(path).startswith(('http:', 'https:')):
            raise ValueError('SUPPLIED_MEDIA_MUST_BE_INGESTED_BEFORE_RENDERING')
        UploadedFileProvider().resolve_to_local_file(SourceInput(source_id=source_id, kind=SourceKind.VIDEO, file_ref=path))


def skip_reason(run, stage):
    if stage == 'research_story' and run.request.input_mode in (InputMode.SCRIPT, InputMode.JSON):
        return 'SKIPPED_BY_INPUT_MODE'
    if direct_editor(run) and stage in {
        'script_generation', 'script_quality_gate', 'visual_planning',
        'asset_resolution', 'editor_planning', 'tts_timing',
    }:
        return 'EDITOR_PLAN_SUPPLIED'
    if not run.request.sources and stage in {'source_ingest', 'scene_indexing', 'scene_analysis', 'scene_embedding'}:
        return 'NO_SOURCE_INPUTS'
    return None


def prior_items(run, stage):
    checkpoint = next((s for s in run.stages if s.stage_name == stage), None)
    return checkpoint.output_json.get('items', []) if checkpoint and checkpoint.output_json else []


def hydrate(run, stage, output):
    fields = {
        'script_generation': ('script_plan', ScriptPlan),
        'script_quality_gate': ('script_gate_report', ScriptQualityGateReport),
        'visual_planning': ('visual_plan', VisualPlan),
        'asset_resolution': ('resolved_assets', AssetResolutionResult),
        'editor_planning': ('editor_plan', EditorPlan),
        'final_qc': ('quality_report', QualityReport),
    }
    if stage in fields:
        name, model = fields[stage]
        setattr(run, name, model.model_validate(output))
    elif stage == 'research_story':
        run.fact_pack = FactPack.model_validate(output['fact_pack'])
        run.story_plan = StoryPlan.model_validate(output['story_plan'])
    elif stage == 'timeline_compose':
        run.editor_plan = EditorPlan.model_validate(output['editor_plan'])
    elif stage == 'render_handoff' and 'artifact' in output:
        previous = run.render_artifact
        artifact = RenderArtifact.model_validate(output['artifact'])
        if previous and previous.run_id == artifact.run_id and previous.checksum_sha256 == artifact.checksum_sha256:
            artifact.internal_file_path = previous.internal_file_path
        run.render_artifact = artifact
        run.output_video_url = run.render_artifact.output_path_ref


def validate_output(run, stage, output):
    if not isinstance(output, dict):
        raise ValueError('STAGE_OUTPUT_NOT_AN_OBJECT')
    hydrate(run, stage, output)
    if stage == 'input_normalization':
        AutoVideoRequest.model_validate(output)
    models = {'source_ingest': SourceAssetRecord, 'scene_indexing': SourceSceneRecord,
              'scene_analysis': SourceSceneRecord, 'scene_retrieval': SceneSearchResult}
    if stage in models:
        if not isinstance(output.get('items'), list):
            raise ValueError('STAGE_ITEMS_MISSING')
        for item in output['items']:
            models[stage].model_validate(item)
    if stage == 'source_ingest' and len(output['items']) != len(run.request.sources):
        raise ValueError('SOURCE_INGEST_COVERAGE_MISMATCH')
    if stage == 'scene_indexing':
        if {s['source_id'] for s in output['items']} != {s['id'] for s in prior_items(run, 'source_ingest')}:
            raise ValueError('SCENE_INDEXING_COVERAGE_MISMATCH')
    if stage == 'scene_analysis':
        if {s['id'] for s in output['items']} != {s['id'] for s in prior_items(run, 'scene_indexing')}:
            raise ValueError('SCENE_ANALYSIS_COVERAGE_MISMATCH')
    if stage == 'asset_resolution':
        expected = {(v.scene_id, v.shot_order) for v in run.visual_plan.intents}
        actual = {(r.scene_id, r.shot_order) for r in run.resolved_assets.resolutions}
        if not expected or actual != expected or len(actual) != len(run.resolved_assets.resolutions):
            raise ValueError('ASSET_RESOLUTION_COVERAGE_MISMATCH')
    if stage == 'scene_embedding' and output.get('embedded_scenes') != len(prior_items(run, 'scene_analysis')):
        raise ValueError('EMBEDDING_COVERAGE_MISMATCH')
    if stage == 'tts_timing':
        results = [SceneTTSResult.model_validate(item) for item in output['items']]
        expected = {scene.scene_id or f'scene_{scene.scene_index:03d}' for scene in run.script_plan.scenes}
        if {r.scene_id for r in results} != expected or len(results) != len(expected):
            raise ValueError('TTS_SCENE_COVERAGE_MISMATCH')
        for item, result in zip(output['items'], results):
            path = Path(result.audio_file_path)
            if not path.is_file() or not item.get('checksum_sha256') or sha256_file(path) != item['checksum_sha256']:
                raise ValueError('TTS_ARTIFACT_MISSING_OR_CHANGED')
            if result.actual_duration_seconds <= 0 or abs(measure_audio_duration_ffprobe(path) - result.actual_duration_seconds) > .1:
                raise ValueError('TTS_DURATION_MISMATCH')
    if stage in {'editor_planning', 'timeline_compose'}:
        if not run.editor_plan.scenes:
            raise ValueError('EDITOR_PLAN_EMPTY')
    if stage == 'timeline_compose' and not isinstance(output.get('project'), dict):
        raise ValueError('TIMELINE_MISSING')
    if stage == 'render_handoff':
        if 'artifact' in output:
            artifact = run.render_artifact
            path = Path(artifact.internal_file_path or '')
            if artifact.run_id != run.id or not path.is_file() or not artifact.checksum_sha256:
                raise ValueError('RENDER_ARTIFACT_MISSING')
            if path.stat().st_size != artifact.file_size_bytes or sha256_file(path) != artifact.checksum_sha256:
                raise ValueError('RENDER_ARTIFACT_CHANGED')
            from production.canonical_renderer import CanonicalFFmpegRenderer
            probe = CanonicalFFmpegRenderer().probe(path)
            if not probe.has_video or not probe.has_audio or abs(probe.duration_seconds - artifact.duration_seconds) > .1:
                raise ValueError('RENDER_MEDIA_INVALID')
        elif not output.get('remote_job_id') or output.get('state') != 'HANDOFF_ACCEPTED':
            raise ValueError('RENDER_HANDOFF_RECEIPT_MISSING')
    if stage == 'final_qc' and run.quality_report.run_id != run.id:
        raise ValueError('QC_RUN_MISMATCH')


async def execute_stage(run, stage, owner, *, remote_handoff=None):
    # Imports resolve the same service objects used by existing callers/tests.
    from production import orchestrator as module
    request = run.request
    target = float(request.target_duration_sec or 55)
    if stage == 'input_normalization':
        if direct_editor(run):
            run.editor_plan = EditorPlan.model_validate(request.structured_payload)
            if str(getattr(run.editor_plan.plan_type, 'value', run.editor_plan.plan_type)) != 'FINAL_EDITOR_PLAN':
                raise ValueError('SUPPLIED_EDITOR_PLAN_MUST_BE_FINAL')
            run.editor_plan.run_id = run.id
            validate_supplied_media(run.editor_plan)
        return request.model_dump(mode='json')
    if stage == 'source_ingest':
        records = [await run_blocking(module.source_ingest_service.ingest_source, source.model_copy(deep=True)) for source in request.sources]
        return {'items': [r.model_dump(mode='json') for r in records]}
    if stage in {'scene_indexing', 'scene_analysis'}:
        service = module.scene_indexer.index_source if stage == 'scene_indexing' else module.source_analyzer.analyze_source_scenes
        scenes = [scene for item in prior_items(run, 'source_ingest')
                  for scene in await run_blocking(service, SourceAssetRecord.model_validate(item))]
        return {'items': [s.model_dump(mode='json') for s in scenes]}
    if stage == 'scene_embedding':
        scenes = [SourceSceneRecord.model_validate(item) for item in prior_items(run, 'scene_analysis')]
        for scene in scenes:
            vector = await run_blocking(module.embedding_service.index_scene_embedding, scene)
            if not vector:
                raise ValueError('EMBEDDING_EMPTY')
        return {'embedded_scenes': len(scenes)}
    if stage == 'scene_retrieval':
        results = await run_blocking(module.embedding_service.search_scenes, request.instruction, top_k=5) if request.instruction else []
        return {'items': [r.model_dump(mode='json') for r in results]}
    if stage == 'research_story':
        transcripts = [s['transcript'] for s in prior_items(run, 'scene_analysis') if s.get('transcript')]
        scheduled = request.overrides.get('editorial_schedule')
        history = request.overrides.get('recent_scheduled_angles', []) if scheduled else []
        recent = [angle for angle in history[:7] if isinstance(angle, str)] if isinstance(history, list) else []
        blocked_angles = {_angle_words(angle) for angle in recent}
        research_options = {'context_metadata': {'recent_scheduled_angles': recent}} if recent else {}
        facts = await run_blocking(module.research_agent.generate_fact_pack, instruction=request.instruction,
                                   source_transcripts=transcripts, **research_options)
        planning_facts = facts.model_copy(update={'suggested_angles': [angle for angle in facts.suggested_angles
                                                                      if _angle_words(angle) not in blocked_angles]})
        story = await run_blocking(module.story_planner.generate_story_plan, fact_pack=planning_facts, target_duration_sec=target,
                    tone='curiosity', format_type=getattr(request.format, 'value', str(request.format)))
        if scheduled and _angle_words(story.angle) in blocked_angles:
            raise ScheduledIdeaAlreadyUsed()
        output = {'fact_pack': facts.model_dump(mode='json'), 'story_plan': story.model_dump(mode='json')}
        if scheduled:
            output['idea_selection'] = {
                'topic': facts.topic, 'proposed_angles': facts.suggested_angles, 'selected_angle': story.angle,
                'audience_promise': story.audience_promise, 'selection_method': 'story_planner',
                'evidence_refs': [item.source_ref for item in facts.evidence_items],
                'external_verification_performed': facts.external_verification_performed,
                'recent_angles_checked': len(blocked_angles),
                'duplicate_check': 'normalized_words_and_how_framing_v1',
            }
        return output
    if stage == 'script_generation':
        if request.input_mode == InputMode.SCRIPT:
            plan = module.ScriptParser.parse(raw_text=request.raw_script or request.instruction or '',
                                            default_title=f'Kịch bản {(request.instruction or "Tự động")[:25]}')
        elif request.input_mode == InputMode.JSON:
            from copy import deepcopy
            plan = ScriptPlan.model_validate(deepcopy(request.structured_payload or {}))
        else:
            feedback = []
            for attempt in range(4):
                plan = await run_blocking(module.script_engine.generate_script_plan, story_plan=run.story_plan, fact_pack=run.fact_pack,
                            language=request.language or 'vi', editorial_feedback=feedback)
                gate = await run_blocking(module.script_quality_gate.evaluate, script_plan=plan, fact_pack=run.fact_pack,
                            target_duration_sec=target, run_id=run.id, enforce_retention=owner._retention_policy_enabled(run))
                if gate.status != QualityStatus.FAIL or not owner._retention_policy_enabled(run):
                    break
                feedback = [f'{v.rule_id}: {v.message}' for v in gate.violations if v.severity == 'BLOCKER']
                if attempt == 3:
                    raise ValueError('SCRIPT_RETENTION_VALIDATION_FAILED_AFTER_3_REWRITES')
        if not plan.scenes:
            raise ValueError('SCRIPT_EMPTY')
        return plan.model_dump(mode='json')
    if stage == 'script_quality_gate':
        gate = await run_blocking(module.script_quality_gate.evaluate, script_plan=run.script_plan, fact_pack=run.fact_pack,
                    target_duration_sec=target, run_id=run.id, enforce_retention=owner._retention_policy_enabled(run))
        if owner._retention_policy_enabled(run) and gate.status == QualityStatus.FAIL:
            raise ValueError('SCRIPT_RETENTION_VALIDATION_FAILED')
        # Preserve the optional thumbnail flow, now inside a real checkpoint.
        if not run.thumbnail_urls and run.script_plan:
            import asyncio
            import logging
            from production.thumbnail_generator import thumbnail_generator
            try:
                title = run.script_plan.title
                hook = run.script_plan.scenes[0].narration if run.script_plan.scenes else ''
                topic = (request.instruction or title).lower()
                category = ('history' if any(t in topic for t in ('lịch sử', 'chiến', 'vua', 'triều', 'history', 'cổ đại'))
                    else 'mystery' if 'bí ẩn' in topic
                    else 'science' if any(t in topic for t in ('khoa học', 'vũ trụ', 'science'))
                    else 'viral' if any(t in topic for t in ('viral', 'hot', 'tin tức', 'news', 'trend')) else 'general')
                urls = await run_blocking(thumbnail_generator.generate_thumbnails,
                            title=title, hook=hook, category=category, run_id=run.id)
                run.thumbnail_urls = urls
                if urls and not run.selected_thumbnail_url:
                    run.selected_thumbnail_url = urls[0]
            except Exception as error:
                logging.getLogger(__name__).warning('Optional thumbnail generation failed (%s)', type(error).__name__)
        return gate.model_dump(mode='json')
    profile = None
    if request.overrides.get('editorial_schedule'):
        profile = request.overrides['channel_profile_snapshot']
    elif request.channel_profile_id:
        from production.channel_profile import channel_profile_registry
        profile = channel_profile_registry.get_profile(request.channel_profile_id).model_dump(mode='json')
    if stage == 'visual_planning':
        plan = await run_blocking(module.visual_planner.generate_visual_plan, script_plan=run.script_plan, story_plan=run.story_plan,
                    fact_pack=run.fact_pack, channel_profile=profile, run_id=run.id)
        return plan.model_dump(mode='json')
    if stage == 'asset_resolution':
        result = await module.asset_resolver.resolve_visual_plan(visual_plan=run.visual_plan,
                    user_sources=request.sources, channel_profile=profile, run_id=run.id)
        if any(not r.selected_candidate or not r.selected_candidate.renderable for r in result.resolutions):
            reasons = sorted({
                str(reason)
                for r in result.resolutions
                if not r.selected_candidate or not r.selected_candidate.renderable
                for reason in (
                    list((r.retrieval_diagnostics or {}).get('errors') or [])
                    + ([r.selected_candidate.preview_error] if r.selected_candidate and r.selected_candidate.preview_error else [])
                )
                if reason
            })
            detail = f"VISUAL_MEDIA_UNAVAILABLE ({', '.join(reasons[:5])})" if reasons else "VISUAL_MEDIA_UNAVAILABLE"
            raise ValueError(detail)
        return result.model_dump(mode='json')
    if stage == 'editor_planning':
        plan = await run_blocking(module.editor_planner.build_draft_editor_plan, script_plan=run.script_plan,
                    visual_plan=run.visual_plan, resolved_assets=run.resolved_assets, run_id=run.id)
        return plan.model_dump(mode='json')
    if stage == 'tts_timing':
        from worker.services.visionflow_tts import resolve_voice
        language = (request.language or 'vi').lower()
        voice = (request.overrides or {}).get('voice') or (request.overrides or {}).get('voice_code')
        voice = voice or ('en-US-ChristopherNeural' if language.startswith('en') else 'vi-VN-NamMinhNeural')
        voice_rate = profile['voice_rate'] if request.overrides.get('editorial_schedule') else owner._voice_rate_for_run(run)
        results = await module.tts_service.synthesize_script(scenes=run.script_plan.scenes,
                    voice_code=resolve_voice(voice, language=language), voice_rate=voice_rate, run_id=run.id)
        providers = {r.provider for r in results}
        run.provider_execution['tts'] = 'MOCK' if 'deterministic_mock' in providers else ','.join(sorted(providers))
        return {'items': [{**r.model_dump(mode='json'), 'checksum_sha256': sha256_file(Path(r.audio_file_path))} for r in results]}
    if stage == 'timeline_compose':
        if not direct_editor(run):
            results = [SceneTTSResult.model_validate(item) for item in prior_items(run, 'tts_timing')]
            run.editor_plan = await run_blocking(module.editor_planner.build_final_editor_plan, script_plan=run.script_plan,
                        resolved_assets=run.resolved_assets, tts_results=results, visual_plan=run.visual_plan, run_id=run.id)
        project = await run_blocking(module.editor_planner.export_opencut_timeline, editor_plan=run.editor_plan,
                        project_name=run.script_plan.title if run.script_plan else 'VisionFlow Master Project')
        return {'editor_plan': run.editor_plan.model_dump(mode='json'), 'project': project}
    if stage == 'render_handoff':
        import asyncio
        from production.remote_render import remote_render_enabled, enqueue_remote_render
        if remote_render_enabled():
            job = await run_blocking(remote_handoff or enqueue_remote_render, run)
            return {'remote_job_id': str(job.id), 'state': 'HANDOFF_ACCEPTED'}
        if run.request.overrides.get('require_remote_render'):
            raise RuntimeError('REMOTE_RENDER_CONFIGURATION_REQUIRED')
        run.status = ProductionRunStatus.RENDERING
        artifact = await run_blocking(module.render_handoff.render, run.editor_plan, run_id=run.id)
        run.render_artifact = artifact
        run.output_video_url = artifact.output_path_ref
        run.status = ProductionRunStatus.RENDERED
        run.provider_execution['render'] = 'LOCAL_DIRECT'
        return {'artifact': artifact.model_dump(mode='json')}
    if stage == 'final_qc':
        if not run.render_artifact:
            raise ValueError('QC_ARTIFACT_MISSING')
        # Rendering is its own checkpoint: fixes requiring a new render go through
        # render_handoff again instead of changing the accepted bytes invisibly.
        report = await run_blocking(module.quality_orchestrator.run_post_render_qc, run, run.render_artifact, allow_auto_render=False)
        if run.status == ProductionRunStatus.READY:
            run.status = ProductionRunStatus.HUMAN_REVIEW_PENDING
        run.quality_score = report.score
        run.blocker_count = report.blocker_count
        run.provider_execution['semantic_qc'] = 'NOT_EVALUATED'
        return report.model_dump(mode='json')
    raise ValueError(f'No operation for stage {stage}')
