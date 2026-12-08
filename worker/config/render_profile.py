"""
VisionFlow Unified Cross-Platform Render Engine Profile
======================================================
Đảm bảo 100% kết quả Render Video đồng nhất (Deterministic Parity)
giữa máy tính cá nhân (Local Windows) và GitHub Actions CI/CD Runner (Ubuntu Linux).
"""
import os
import sys
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

# ─────────────────────────────────────────────────────────────────────────────
# 1. CORE UNIFIED ENCODING PARAMETERS (CRF 18 / 30 FPS / BT.709 Color Space)
# ─────────────────────────────────────────────────────────────────────────────
UNIFIED_CRF = 18                    # Visually Lossless 1080p Quality
UNIFIED_PRESET = "medium"           # High-Efficiency Compression Ratio
UNIFIED_FPS = 30                    # Standard Mobile Smooth Frame Rate (Shorts/Reels/TikTok)
UNIFIED_PIX_FMT = "yuv420p"         # Universal H.264 Player Compatibility
UNIFIED_AUDIO_SAMPLE_RATE = 44100   # 44.1kHz Studio Audio Rate
UNIFIED_AUDIO_BITRATE = "192k"      # High-fidelity AAC Audio Bitrate

# ─────────────────────────────────────────────────────────────────────────────
# 2. CROSS-PLATFORM FONT RESOLVER (Windows & Linux Ubuntu)
# ─────────────────────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent.parent
FONTS_DIR = BASE_DIR / "assets" / "fonts"

def ensure_fonts_dir() -> Path:
    """Tự động tạo thư mục chứa Font chữ dùng chung nếu chưa tồn tại"""
    FONTS_DIR.mkdir(parents=True, exist_ok=True)
    return FONTS_DIR

def get_font_file_path(font_name: str = "BeVietnamPro-Bold.ttf") -> str:
    """Trả về đường dẫn tuyệt đối đến tệp Font chữ dùng chung"""
    font_path = FONTS_DIR / font_name
    if font_path.exists():
        return str(font_path).replace("\\", "/")
    return font_name

# ─────────────────────────────────────────────────────────────────────────────
# 3. UNIVERSAL FFMPEG / FFPROBE BINARY RESOLVER
# ─────────────────────────────────────────────────────────────────────────────
def resolve_ffmpeg_exe() -> str:
    """Tự động tìm đường dẫn FFmpeg hoạt động 100% trên cả Windows và Linux (ưu tiên modern FFmpeg 7.1)"""
    # 1. Ưu tiên kiểm tra gói imageio_ffmpeg Python (modern FFmpeg 7.1)
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.exists(exe):
            return f'"{exe}"' if " " in exe else exe
    except Exception:
        pass

    # 2. Kiểm tra trong PATH hệ thống
    ffmpeg_in_path = shutil.which("ffmpeg")
    if ffmpeg_in_path:
        return f'"{ffmpeg_in_path}"' if " " in ffmpeg_in_path else ffmpeg_in_path

    # 3. Fallback theo hệ điều hành
    return "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"

@lru_cache(maxsize=32)
def _ffprobe_works(path: str, modified_ns: int, size: int) -> bool:
    """Cache validation by file identity, so replacement binaries are rechecked."""
    try:
        result = subprocess.run(
            [path, "-version"], capture_output=True, text=True,
            timeout=3, check=False,
        )
        return result.returncode == 0 and result.stdout.lstrip().startswith("ffprobe version ")
    except (OSError, subprocess.SubprocessError):
        return False


def _validated_ffprobe(candidate: str) -> str | None:
    path = Path(candidate.strip('"')).expanduser()
    try:
        stat = path.stat()
        resolved = str(path.resolve())
        if path.is_file() and _ffprobe_works(resolved, stat.st_mtime_ns, stat.st_size):
            return f'"{resolved}"' if " " in resolved else resolved
    except OSError:
        pass
    return None


def resolve_ffprobe_exe() -> str:
    """Select a working FFmpeg ffprobe, not an unrelated executable on PATH.

    A configured override is authoritative: invalid configuration fails rather
    than silently selecting a different binary. No downloads occur at runtime.
    """
    configured = os.getenv("VISIONFLOW_FFPROBE_PATH")
    if configured:
        validated = _validated_ffprobe(configured)
        if validated:
            return validated
        raise RuntimeError("VISIONFLOW_FFPROBE_PATH must point to a working FFmpeg ffprobe binary")

    tool_name = "ffprobe.exe" if sys.platform == "win32" else "ffprobe"
    candidates = []
    # Workspace-managed tools are optional, never downloaded by the application.
    workspace = Path(__file__).resolve().parents[3]
    candidates.append(str(workspace / ".tools" / "ffmpeg" / tool_name))
    try:
        import imageio_ffmpeg
        candidates.append(str(Path(imageio_ffmpeg.get_ffmpeg_exe()).parent / tool_name))
    except Exception:
        pass
    # Examine every PATH entry; a broken first launcher must not mask a valid
    # installation later in PATH. Skip empty entries (implicit current directory).
    for directory in os.get_exec_path():
        if directory.strip():
            found = shutil.which("ffprobe", path=directory.strip('"'))
            if found:
                candidates.append(found)
    for candidate in dict.fromkeys(candidates):
        validated = _validated_ffprobe(candidate)
        if validated:
            return validated
    raise RuntimeError(
        "FFPROBE_UNAVAILABLE: Install FFmpeg ffprobe or set VISIONFLOW_FFPROBE_PATH; "
        "no working binary was found."
    )

def build_unified_ffmpeg_args(
    input_path: str,
    output_path: str,
    duration: float | None = None,
    filter_graph: str | None = None,
    extra_args: list[str] | None = None
) -> list[str]:
    """
    Xây dựng chuỗi lệnh FFmpeg chuẩn hóa đồng nhất 100% giữa Windows Local và Linux GitHub Actions.
    """
    ffmpeg_bin = resolve_ffmpeg_exe().replace('"', '')
    cmd = [ffmpeg_bin, "-y"]

    if duration and duration > 0:
        cmd.extend(["-t", f"{duration:.3f}"])

    cmd.extend(["-i", str(input_path)])

    if filter_graph:
        cmd.extend(["-vf", filter_graph])

    cmd.extend([
        "-r", str(UNIFIED_FPS),
        "-c:v", "libx264",
        "-preset", UNIFIED_PRESET,
        "-crf", str(UNIFIED_CRF),
        "-pix_fmt", UNIFIED_PIX_FMT,
        "-colorspace", "bt709",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-movflags", "+faststart"
    ])

    if extra_args:
        cmd.extend(extra_args)

    cmd.append(str(output_path))
    return cmd
