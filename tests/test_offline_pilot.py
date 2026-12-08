"""Reproducible SCRIPT input -> HTTP create/retry/video -> retained review artifact."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import pytest

from test_production_tenant_boundary import boundary, ORG_A


def test_missing_caption_font_fails_without_success_artifact(tmp_path, monkeypatch):
    from production import canonical_renderer as canonical
    monkeypatch.setattr(canonical, 'CAPTION_FONT', tmp_path / 'missing.ttf')
    spec = canonical.CanonicalRenderSpec(run_id='missing-font', output_path=tmp_path / 'must-not-exist.mp4',
        duration_seconds=1, subtitle_chunks=[{'text': 'Tiếng Việt', 'start': 0, 'end': 1}])
    with pytest.raises(canonical.CanonicalRenderError, match='CAPTION_FONT_MISSING'):
        canonical.CanonicalFFmpegRenderer().render(spec)
    assert not spec.output_path.exists()


def test_script_api_render_recovery_and_review_artifact(offline_production_runtime, tmp_path, monkeypatch):
    executor, voice, renderer, resolver = offline_production_runtime
    api_root = tmp_path / 'api'
    api_root.mkdir()
    app, client, login = boundary.__wrapped__(api_root, monkeypatch)
    login()
    headers = {'X-Organization-ID': ORG_A}
    payload = {'instruction': 'Offline pipeline demonstration', 'input_mode': 'SCRIPT',
        'raw_script': 'Nhìn bánh răng quay.', 'language': 'vi', 'format': 'short', 'target_duration_sec': 5}
    actual_render = renderer.render.side_effect
    renderer.render.side_effect = RuntimeError('PILOT_INJECTED_RENDER_FAILURE')
    with client:
        response = client.post('/api/v1/production/runs', headers=headers, json=payload)
        assert response.status_code == 201, response.text
        run_id = response.json()['id']
        route = '/api/v1/production/runs/' + run_id
        def wait_for(expected):
            for _ in range(300):
                value = client.get(route, headers=headers).json()
                if value['status'] == expected:
                    return value
                time.sleep(.1)
            raise AssertionError(value)
        failed = wait_for('FAILED')
        assert failed.get('render_artifact') is None
        voice_count = voice.synthesize_script.call_count
        renderer.render.side_effect = actual_render
        retried = client.post(route + '/retry', headers=headers, json={'stage_name': 'render_handoff'})
        assert retried.status_code == 200, retried.text
        result = wait_for('NEEDS_REVIEW')
        assert voice.synthesize_script.call_count == voice_count == 1
        assert renderer.render.call_count == 2
        assert result['quality_report']['score'] is None
        assert result.get('human_review') is None
        media = client.get(route + '/video', headers=headers)
        assert media.status_code == 200 and media.headers['content-type'].startswith('video/mp4')
        digest = hashlib.sha256(media.content).hexdigest()
        assert digest == result['render_artifact']['checksum_sha256']
    output = Path(os.getenv('VISIONFLOW_PILOT_OUTPUT_DIR', str(tmp_path / 'evidence'))).resolve()
    if 'VISIONFLOW_PILOT_OUTPUT_DIR' in os.environ:
        workspace = Path(__file__).resolve().parents[2]
        assert output.is_relative_to(workspace / '.tools'), 'Evidence must be within workspace .tools'
    output.mkdir(parents=True, exist_ok=False)
    (output / 'video.mp4').write_bytes(media.content)
    (output / 'input.json').write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    (output / 'receipt.json').write_text(json.dumps({'run': result, 'sha256': digest,
        'recovery': {'initial_status': failed['status'], 'retry_http': retried.status_code,
                     'render_attempts': renderer.render.call_count, 'tts_calls': voice_count},
        'scope': 'Offline providers and fixture identity; actual HTTP/shared executor/encoded media. Not live account or quality verification.'},
        ensure_ascii=False, indent=2), encoding='utf-8')
    import imageio_ffmpeg
    subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), '-y', '-i', str(output / 'video.mp4'),
        '-frames:v', '1', str(output / 'poster.png')], check=True, capture_output=True, timeout=30)
    (output / 'preview.html').write_text('''<!doctype html><meta charset="utf-8"><title>VisionFlow offline pilot</title>
<body style="background:#0f172a;color:white;font:18px system-ui;max-width:900px;margin:32px auto">
<h1>VisionFlow — Offline pilot</h1><p>NEEDS_REVIEW · Chưa duyệt thủ công</p>
<p>Nguồn video là test pattern, giọng đọc giả lập. Video được encode thật; factual/semantic/editorial quality chưa được xác minh.</p>
<video controls preload="metadata" poster="poster.png" src="video.mp4" style="max-height:65vh;max-width:100%"></video>
<p>Mở video và nghe âm thanh để duyệt thủ công. Trang này không ghi approval hoặc publish.</p>
<p><a style="color:cyan" href="receipt.json">Execution receipt và recovery</a> · <a style="color:cyan" href="input.json">Input</a></p>''', encoding='utf-8')
    assert (output / 'poster.png').stat().st_size > 100
    print('PILOT_EVIDENCE=' + str(output))
