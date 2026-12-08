"""Decode actual output: later timeline shots must not repeat the first clip."""
import subprocess
import imageio_ffmpeg
from production.canonical_renderer import CanonicalFFmpegRenderer, CanonicalRenderSpec


def test_two_sources_render_in_order_for_planned_duration(tmp_path):
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    files = []
    for color in ('blue', 'red'):
        p = tmp_path / (color + '.mp4')
        subprocess.run([ffmpeg, '-y', '-f', 'lavfi', '-i', f'color=c={color}:s=160x90:d=0.5',
            '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(p)], check=True, capture_output=True, timeout=15)
        files.append(p)
    output = tmp_path / 'sequence.mp4'
    spec = CanonicalRenderSpec(run_id='two-scenes', output_path=output, duration_seconds=2.4,
        width=160, height=90, video_sources=[{'file_path': str(p), 'duration': 1.2} for p in files])
    result = CanonicalFFmpegRenderer().render(spec)
    assert result.has_video and result.duration_seconds >= 2.3
    def rgb(at):
        raw = subprocess.run([ffmpeg, '-ss', str(at), '-i', str(output), '-frames:v', '1',
            '-vf', 'scale=1:1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
            check=True, capture_output=True, timeout=15).stdout
        assert len(raw) == 3
        return tuple(raw)
    before, after = rgb(.6), rgb(1.8)
    assert before[2] > before[0] + 100, before
    assert after[0] > after[2] + 100, after
