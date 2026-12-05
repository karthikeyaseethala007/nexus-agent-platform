"""
Provider-Neutral AI Media Generation, Transcription, FFmpeg Processing,
and HyperFrames Composition Adapters (Stage 3G.1).

Patterns selectively adapted from:
- harry0703/MoneyPrinterTurbo (MIT): script-to-video orchestration
- thehiggsfieldai/OpenHiggsfield (MIT): provider capability declarations
- heygen-com/hyperframes (Apache-2.0): declarative scene composition
- openai/whisper (MIT): timestamped segment & SRT subtitle output

All heavy processing is isolated to worker-side adapters/subprocesses,
never executed inside the FastAPI control-plane request thread.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple

from .agent_workspace import AgentWorkspace


class UnsupportedMediaCapabilityError(ValueError):
    """Raised when a provider does not support a requested media capability."""


class FFmpegValidationError(ValueError):
    """Raised when FFmpeg arguments, paths, or output validation fail."""


# ---------------------------------------------------------------------------
# 1. Video Generation Adapter (Text-to-Video, Image-to-Video, Script-to-Video)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VideoProviderCapabilities:
    provider_id: str
    supports_text_to_video: bool = True
    supports_image_to_video: bool = False
    supports_script_to_video: bool = False
    max_duration_sec: float = 30.0
    supported_aspect_ratios: Tuple[str, ...] = ("16:9", "9:16", "1:1")


@dataclass(frozen=True)
class VideoGenerationRequest:
    mode: str  # text_to_video | image_to_video | script_to_video
    prompt_or_script: str
    aspect_ratio: str = "16:9"
    duration_sec: float = 5.0
    image_ref: Optional[str] = None
    scenes: Tuple[str, ...] = ()


@dataclass(frozen=True)
class VideoGenerationResult:
    provider_job_id: str
    status: str  # COMPLETED | RUNNING | FAILED | UNKNOWN
    output_path: Optional[str] = None
    mime_type: str = "video/mp4"
    duration_sec: float = 0.0
    cost_usd: float = 0.0
    error: Optional[str] = None


class VideoProviderAdapter(Protocol):
    capabilities: VideoProviderCapabilities

    async def submit_video_job(self, req: VideoGenerationRequest) -> VideoGenerationResult:
        ...

    async def poll_video_job(self, provider_job_id: str) -> VideoGenerationResult:
        ...


def validate_video_request(
    caps: VideoProviderCapabilities,
    req: VideoGenerationRequest,
) -> None:
    mode = (req.mode or "").strip().lower()
    if mode == "text_to_video" and not caps.supports_text_to_video:
        raise UnsupportedMediaCapabilityError(f"Provider '{caps.provider_id}' does not support text_to_video.")
    if mode == "image_to_video":
        if not caps.supports_image_to_video:
            raise UnsupportedMediaCapabilityError(f"Provider '{caps.provider_id}' does not support image_to_video.")
        if not (req.image_ref or "").strip():
            raise UnsupportedMediaCapabilityError("image_to_video requires image_ref.")
    if mode == "script_to_video" and not caps.supports_script_to_video:
        raise UnsupportedMediaCapabilityError(f"Provider '{caps.provider_id}' does not support script_to_video.")
    if mode not in ("text_to_video", "image_to_video", "script_to_video"):
        raise UnsupportedMediaCapabilityError(f"Unsupported video mode '{req.mode}'.")
    if req.duration_sec <= 0 or req.duration_sec > caps.max_duration_sec:
        raise UnsupportedMediaCapabilityError(
            f"Requested duration {req.duration_sec}s exceeds provider max {caps.max_duration_sec}s."
        )
    if req.aspect_ratio not in caps.supported_aspect_ratios:
        raise UnsupportedMediaCapabilityError(
            f"Aspect ratio '{req.aspect_ratio}' not supported by '{caps.provider_id}'."
        )


# ---------------------------------------------------------------------------
# 2. AI Audio & Voiceover Adapter (reuses Nexus voice concepts, no 2nd RTC)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AudioProviderCapabilities:
    provider_id: str
    supports_tts: bool = True
    supports_voiceover: bool = True
    supported_languages: Tuple[str, ...] = ("en",)
    supported_voices: Tuple[str, ...] = ("neutral",)


@dataclass(frozen=True)
class AudioGenerationRequest:
    text: str
    voice: str = "neutral"
    language: str = "en"
    output_format: str = "mp3"


@dataclass(frozen=True)
class AudioGenerationResult:
    status: str  # COMPLETED | FAILED | UNKNOWN
    output_path: Optional[str] = None
    mime_type: str = "audio/mpeg"
    duration_sec: float = 0.0
    characters_billed: int = 0
    cost_usd: float = 0.0
    error: Optional[str] = None


class AudioProviderAdapter(Protocol):
    capabilities: AudioProviderCapabilities

    async def synthesize(self, req: AudioGenerationRequest) -> AudioGenerationResult:
        ...


# ---------------------------------------------------------------------------
# 3. Whisper Transcription Adapter (Timestamped Segments & Subtitles)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TranscriptionSegment:
    index: int
    start_sec: float
    end_sec: float
    text: str


@dataclass(frozen=True)
class TranscriptionRequest:
    audio_path: str
    language: Optional[str] = None
    model_size: str = "base"


@dataclass(frozen=True)
class TranscriptionResult:
    status: str  # COMPLETED | FAILED | UNKNOWN
    language: str = "en"
    text: str = ""
    segments: Tuple[TranscriptionSegment, ...] = ()
    cost_usd: float = 0.0
    error: Optional[str] = None

    def to_srt(self) -> str:
        """Formats timestamped segments into standard SRT subtitle text."""
        lines: List[str] = []
        for seg in self.segments:
            lines.append(str(seg.index))
            lines.append(f"{_fmt_srt_ts(seg.start_sec)} --> {_fmt_srt_ts(seg.end_sec)}")
            lines.append(seg.text.strip())
            lines.append("")
        return "\n".join(lines).strip()


def _fmt_srt_ts(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hrs = ms_total // 3_600_000
    mins = (ms_total % 3_600_000) // 60_000
    secs = (ms_total % 60_000) // 1000
    ms = ms_total % 1000
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


class WhisperTranscriptionAdapter(Protocol):
    async def transcribe(self, req: TranscriptionRequest) -> TranscriptionResult:
        ...


# ---------------------------------------------------------------------------
# 4. Bounded FFmpeg Media Processing Service (Argument Arrays, No Shell)
# ---------------------------------------------------------------------------

_SAFE_TIME_RE = re.compile(r"^\d+(\.\d+)?$|^\d{2}:\d{2}:\d{2}(\.\d+)?$")
_SAFE_DB_RE = re.compile(r"^-?\d+(\.\d+)?dB$")


class FFmpegRunner(Protocol):
    async def run_args(self, args: Sequence[str], *, timeout_seconds: float) -> Tuple[int, str, str]:
        ...


class SubprocessFFmpegRunner:
    """
    Executes FFmpeg using asyncio.create_subprocess_exec with argument arrays only.
    Never invokes a shell and kills the child process on timeout or cancellation.
    """

    def __init__(self, *, ffmpeg_bin: Optional[str] = None) -> None:
        self.ffmpeg_bin = ffmpeg_bin or shutil.which("ffmpeg") or "ffmpeg"

    async def run_args(self, args: Sequence[str], *, timeout_seconds: float) -> Tuple[int, str, str]:
        if not args:
            raise FFmpegValidationError("Empty FFmpeg argument array.")
        cmd = [self.ffmpeg_bin, *args[1:]] if args[0] == "ffmpeg" else list(args)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
            return (
                int(proc.returncode or 0),
                stdout_b.decode("utf-8", errors="replace"),
                stderr_b.decode("utf-8", errors="replace"),
            )
        except (asyncio.TimeoutError, asyncio.CancelledError):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:
                pass
            raise


async def probe_media_metadata(path: Path, *, timeout_seconds: float = 10.0) -> Dict[str, Any]:
    """Probes output media metadata via ffprobe argument array when available."""
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return {"probed": False, "size_bytes": path.stat().st_size}
    proc = await asyncio.create_subprocess_exec(
        ffprobe_bin,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return {"probed": False, "size_bytes": path.stat().st_size}
    if proc.returncode != 0:
        return {"probed": False, "size_bytes": path.stat().st_size}
    data = json.loads(stdout_b.decode("utf-8", errors="replace") or "{}")
    fmt = data.get("format") or {}
    return {
        "probed": True,
        "format_name": fmt.get("format_name"),
        "duration_sec": float(fmt.get("duration") or 0.0),
        "size_bytes": int(fmt.get("size") or path.stat().st_size),
        "stream_count": len(data.get("streams") or []),
    }


class FFmpegProcessor:
    """
    Bounded, injection-safe FFmpeg command builder and isolated executor.
    - Never invokes a shell; constructs argument arrays only.
    - Enforces AgentWorkspace path containment for all inputs and outputs.
    - Validates input existence/size and output non-empty creation.
    """

    SUPPORTED_OPS = frozenset({
        "extract_audio",
        "convert",
        "trim",
        "concat",
        "mix_audio",
        "normalize_volume",
        "burn_subtitles",
        "mux_video_audio",
        "image_to_clip",
        "thumbnail",
    })

    def __init__(
        self,
        *,
        workspace: AgentWorkspace,
        runner: Optional[FFmpegRunner] = None,
        timeout_seconds: float = 60.0,
        max_input_bytes: int = 250 * 1024 * 1024,
        max_output_bytes: int = 250 * 1024 * 1024,
        max_duration_sec: float = 600.0,
    ) -> None:
        self.workspace = workspace
        self.runner = runner
        self.timeout_seconds = max(1.0, min(float(timeout_seconds), 300.0))
        self.max_input_bytes = int(max_input_bytes)
        self.max_output_bytes = int(max_output_bytes)
        self.max_duration_sec = float(max_duration_sec)

    def build_args(
        self,
        *,
        operation: str,
        input_paths: Sequence[str],
        output_path: str,
        params: Optional[Dict[str, Any]] = None,
        approved: bool = False,
    ) -> List[str]:
        op = (operation or "").strip().lower()
        if op not in self.SUPPORTED_OPS:
            raise FFmpegValidationError(f"Unsupported FFmpeg operation '{operation}'.")
        if not input_paths:
            raise FFmpegValidationError("At least one input_path is required.")

        resolved_inputs: List[Path] = []
        for raw_in in input_paths:
            p = self.workspace.resolve_safe_path("read", raw_in, approved=False)
            if not p.exists() or not p.is_file():
                raise FFmpegValidationError(f"Input file does not exist: '{raw_in}'.")
            if p.stat().st_size > self.max_input_bytes:
                raise FFmpegValidationError(f"Input file exceeds max_input_bytes ({self.max_input_bytes}).")
            resolved_inputs.append(p)

        resolved_out = self.workspace.resolve_safe_path("write", output_path, approved=approved)
        cfg = dict(params or {})

        args: List[str] = ["ffmpeg", "-y", "-nostdin"]
        if op == "extract_audio":
            args.extend(["-i", str(resolved_inputs[0]), "-vn", "-acodec", "libmp3lame", str(resolved_out)])
        elif op == "convert":
            args.extend(["-i", str(resolved_inputs[0]), str(resolved_out)])
        elif op == "trim":
            start = str(cfg.get("start", "0"))
            duration = str(cfg.get("duration", "5"))
            if not _SAFE_TIME_RE.match(start) or not _SAFE_TIME_RE.match(duration):
                raise FFmpegValidationError("Invalid trim start/duration timestamp format.")
            if cfg.get("width") and cfg.get("height"):
                w = max(64, min(int(cfg["width"]), 1920))
                h = max(64, min(int(cfg["height"]), 1080))
                args.extend([
                    "-ss", start, "-t", duration, "-i", str(resolved_inputs[0]),
                    "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "24", "-an",
                    str(resolved_out),
                ])
            else:
                args.extend(["-ss", start, "-t", duration, "-i", str(resolved_inputs[0]), "-c", "copy", str(resolved_out)])
        elif op == "concat":
            if len(resolved_inputs) < 2:
                raise FFmpegValidationError("concat requires at least 2 input files.")
            video_only = bool(cfg.get("video_only", False))
            for p in resolved_inputs:
                args.extend(["-i", str(p)])
            if video_only:
                args.extend(["-filter_complex", f"concat=n={len(resolved_inputs)}:v=1:a=0", str(resolved_out)])
            else:
                args.extend(["-filter_complex", f"concat=n={len(resolved_inputs)}:v=1:a=1", str(resolved_out)])
        elif op == "mix_audio":
            if len(resolved_inputs) < 2:
                raise FFmpegValidationError("mix_audio requires 2 audio inputs.")
            duration_mode = "shortest" if cfg.get("duration") == "shortest" else "longest"
            args.extend([
                "-i", str(resolved_inputs[0]),
                "-i", str(resolved_inputs[1]),
                "-filter_complex", f"amix=inputs=2:duration={duration_mode}:normalize=0",
                str(resolved_out),
            ])
        elif op == "normalize_volume":
            args.extend(["-i", str(resolved_inputs[0]), "-af", "loudnorm", str(resolved_out)])
        elif op == "burn_subtitles":
            if len(resolved_inputs) < 2:
                raise FFmpegValidationError("burn_subtitles requires video and subtitle file inputs.")
            sub_codec = "srt" if resolved_out.suffix.lower() == ".mkv" else "mov_text"
            args.extend([
                "-i", str(resolved_inputs[0]),
                "-i", str(resolved_inputs[1]),
                "-c:v", "copy", "-c:a", "copy", "-c:s", sub_codec,
                str(resolved_out),
            ])
        elif op == "mux_video_audio":
            if len(resolved_inputs) < 2:
                raise FFmpegValidationError("mux_video_audio requires video and audio inputs.")
            args.extend([
                "-i", str(resolved_inputs[0]),
                "-i", str(resolved_inputs[1]),
                "-map", "0:v:0", "-map", "1:a:0",
                "-c:v", "copy", "-c:a", "aac", "-shortest",
                str(resolved_out),
            ])
        elif op == "image_to_clip":
            dur = str(cfg.get("duration", "2"))
            if not _SAFE_TIME_RE.match(dur):
                raise FFmpegValidationError("Invalid image_to_clip duration.")
            w = max(64, min(int(cfg.get("width", 640)), 1920))
            h = max(64, min(int(cfg.get("height", 360)), 1080))
            args.extend([
                "-loop", "1", "-t", dur, "-i", str(resolved_inputs[0]),
                "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "24",
                str(resolved_out),
            ])
        elif op == "thumbnail":
            ts = str(cfg.get("timestamp", "00:00:01"))
            if not _SAFE_TIME_RE.match(ts):
                raise FFmpegValidationError("Invalid thumbnail timestamp format.")
            args.extend(["-ss", ts, "-i", str(resolved_inputs[0]), "-vframes", "1", str(resolved_out)])

        return args

    async def execute(
        self,
        *,
        operation: str,
        input_paths: Sequence[str],
        output_path: str,
        params: Optional[Dict[str, Any]] = None,
        approved: bool = False,
    ) -> Path:
        if self.runner is None:
            raise RuntimeError("No isolated FFmpegRunner configured.")
        args = self.build_args(
            operation=operation,
            input_paths=input_paths,
            output_path=output_path,
            params=params,
            approved=approved,
        )
        rc, _stdout, stderr = await asyncio.wait_for(
            self.runner.run_args(args, timeout_seconds=self.timeout_seconds),
            timeout=self.timeout_seconds,
        )
        if rc != 0:
            raise RuntimeError(f"FFmpeg exited with code {rc}: {stderr[:300]}")
        out_path = Path(args[-1])
        if not out_path.exists() or out_path.stat().st_size == 0:
            raise FFmpegValidationError("FFmpeg produced missing or empty output file.")
        if out_path.stat().st_size > self.max_output_bytes:
            raise FFmpegValidationError("FFmpeg output exceeds max_output_bytes.")
        return out_path


# ---------------------------------------------------------------------------
# 5. HyperFrames Programmatic Composition & Rendering Adapter
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HyperFramesScene:
    scene_id: str
    duration_sec: float
    visual_prompt: str
    caption_text: str = ""
    transition: str = "fade"
    visual_asset_path: Optional[str] = None


@dataclass(frozen=True)
class HyperFramesCompositionSpec:
    workflow_type: str  # marketing | explainer | animated_captions | social_clip | data_driven | script_voiceover_visual
    title: str
    fps: int = 24
    width: int = 640
    height: int = 360
    scenes: Tuple[HyperFramesScene, ...] = ()
    voiceover_asset_id: Optional[str] = None
    voiceover_path: Optional[str] = None
    background_audio_path: Optional[str] = None

    def total_duration_sec(self) -> float:
        return round(sum(float(s.duration_sec) for s in self.scenes), 3)

    def build_caption_segments(self) -> Tuple[TranscriptionSegment, ...]:
        """Generates monotonic scene-synchronized subtitle segments."""
        segs: List[TranscriptionSegment] = []
        cursor = 0.0
        idx = 1
        for s in self.scenes:
            end = round(cursor + float(s.duration_sec), 3)
            if (s.caption_text or "").strip():
                segs.append(TranscriptionSegment(index=idx, start_sec=cursor, end_sec=end, text=s.caption_text.strip()))
                idx += 1
            cursor = end
        return tuple(segs)

    def validate(self) -> None:
        allowed_types = {
            "marketing",
            "explainer",
            "animated_captions",
            "social_clip",
            "data_driven",
            "script_voiceover_visual",
        }
        if self.workflow_type not in allowed_types:
            raise ValueError(f"Unsupported HyperFrames workflow_type '{self.workflow_type}'.")
        if not self.scenes:
            raise ValueError("HyperFramesCompositionSpec requires at least one scene.")
        if any(s.duration_sec <= 0 for s in self.scenes):
            raise ValueError("All scenes must have positive duration_sec.")
        if self.fps <= 0 or self.fps > 120:
            raise ValueError("fps must be between 1 and 120.")


def validate_audio_subtitle_sync(
    *,
    target_duration_sec: float,
    audio_duration_sec: Optional[float] = None,
    segments: Sequence[TranscriptionSegment] = (),
    tolerance_sec: float = 0.75,
) -> None:
    """
    Validates audio & subtitle timing against scene duration without silently
    stretching, truncating, or discarding audio.
    """
    if audio_duration_sec is not None:
        diff = abs(float(audio_duration_sec) - float(target_duration_sec))
        if diff > tolerance_sec:
            raise FFmpegValidationError(
                f"Audio duration {audio_duration_sec:.2f}s mismatches composition duration "
                f"{target_duration_sec:.2f}s (tolerance {tolerance_sec:.2f}s)."
            )
    prev_end = 0.0
    for seg in segments:
        if seg.start_sec < 0 or seg.end_sec <= seg.start_sec:
            raise FFmpegValidationError(f"Invalid subtitle segment timing: {seg.start_sec}->{seg.end_sec}.")
        if seg.start_sec + 1e-6 < prev_end:
            raise FFmpegValidationError("Overlapping subtitle segments detected.")
        if seg.end_sec > target_duration_sec + tolerance_sec:
            raise FFmpegValidationError(
                f"Subtitle segment end {seg.end_sec:.2f}s exceeds composition duration {target_duration_sec:.2f}s."
            )
        prev_end = seg.end_sec


class HyperFramesRenderer(Protocol):
    async def render(self, spec: HyperFramesCompositionSpec, *, output_path: str) -> VideoGenerationResult:
        ...


class HyperFramesFFmpegRenderer:
    """
    Local HyperFrames composition renderer backed by FFmpegProcessor + SubprocessFFmpegRunner.
    Assembles multi-scene visual clips, optional mixed voiceover/background audio,
    and synchronized SRT subtitle tracks inside AgentWorkspace, cleaning up temp files.
    """

    def __init__(self, *, processor: FFmpegProcessor, approved: bool = True) -> None:
        self.processor = processor
        self.approved = approved

    async def render(self, spec: HyperFramesCompositionSpec, *, output_path: str) -> VideoGenerationResult:
        spec.validate()
        ws = self.processor.workspace
        temp_files: List[Path] = []
        try:
            scene_clips: List[str] = []
            for idx, scene in enumerate(spec.scenes):
                if not (scene.visual_asset_path or "").strip():
                    raise FFmpegValidationError(f"Scene '{scene.scene_id}' missing visual_asset_path.")
                src_path = ws.resolve_safe_path("read", scene.visual_asset_path, approved=False)
                clip_name = f"_hf_scene_{idx}_{scene.scene_id}.mp4"
                clip_path = ws.workspace_root / clip_name
                temp_files.append(clip_path)

                if src_path.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                    await self.processor.execute(
                        operation="image_to_clip",
                        input_paths=[scene.visual_asset_path],
                        output_path=clip_name,
                        params={"duration": str(scene.duration_sec), "width": spec.width, "height": spec.height},
                        approved=self.approved,
                    )
                else:
                    await self.processor.execute(
                        operation="trim",
                        input_paths=[scene.visual_asset_path],
                        output_path=clip_name,
                        params={"start": "0", "duration": str(scene.duration_sec), "width": spec.width, "height": spec.height},
                        approved=self.approved,
                    )
                scene_clips.append(clip_name)

            # 1. Concatenate scenes (or use single scene directly)
            if len(scene_clips) == 1:
                visual_track = scene_clips[0]
            else:
                visual_track = "_hf_visual_concat.mp4"
                temp_files.append(ws.workspace_root / visual_track)
                await self.processor.execute(
                    operation="concat",
                    input_paths=scene_clips,
                    output_path=visual_track,
                    params={"video_only": True},
                    approved=self.approved,
                )

            # 2. Optional audio synchronization & mixing
            current_video = visual_track
            audio_track: Optional[str] = None
            if spec.voiceover_path and spec.background_audio_path:
                audio_track = "_hf_mixed_audio.mp3"
                temp_files.append(ws.workspace_root / audio_track)
                await self.processor.execute(
                    operation="mix_audio",
                    input_paths=[spec.voiceover_path, spec.background_audio_path],
                    output_path=audio_track,
                    params={"duration": "shortest"},
                    approved=self.approved,
                )
            elif spec.voiceover_path:
                audio_track = spec.voiceover_path
            elif spec.background_audio_path:
                audio_track = spec.background_audio_path

            if audio_track:
                audio_path = ws.resolve_safe_path("read", audio_track, approved=False)
                audio_meta = await probe_media_metadata(audio_path)
                if audio_meta.get("probed"):
                    validate_audio_subtitle_sync(
                        target_duration_sec=spec.total_duration_sec(),
                        audio_duration_sec=audio_meta.get("duration_sec"),
                        segments=spec.build_caption_segments(),
                    )
                muxed_name = "_hf_muxed_av.mp4"
                temp_files.append(ws.workspace_root / muxed_name)
                await self.processor.execute(
                    operation="mux_video_audio",
                    input_paths=[current_video, audio_track],
                    output_path=muxed_name,
                    approved=self.approved,
                )
                current_video = muxed_name

            # 3. Synchronized subtitle track integration
            segments = spec.build_caption_segments()
            if segments:
                validate_audio_subtitle_sync(
                    target_duration_sec=spec.total_duration_sec(),
                    segments=segments,
                )
                srt_text = TranscriptionResult(status="COMPLETED", segments=segments).to_srt()
                srt_name = "_hf_captions.srt"
                srt_path = ws.resolve_safe_path("write", srt_name, approved=self.approved)
                srt_path.write_text(srt_text, encoding="utf-8")
                temp_files.append(srt_path)
                await self.processor.execute(
                    operation="burn_subtitles",
                    input_paths=[current_video, srt_name],
                    output_path=output_path,
                    approved=self.approved,
                )
            else:
                await self.processor.execute(
                    operation="convert",
                    input_paths=[current_video],
                    output_path=output_path,
                    approved=self.approved,
                )

            final_path = ws.resolve_safe_path("read", output_path, approved=False)
            meta = await probe_media_metadata(final_path)
            return VideoGenerationResult(
                provider_job_id="local-hyperframes",
                status="COMPLETED",
                output_path=str(final_path),
                duration_sec=float(meta.get("duration_sec") or spec.total_duration_sec()),
            )
        finally:
            for tf in temp_files:
                try:
                    if tf.exists():
                        tf.unlink()
                except OSError:
                    pass
