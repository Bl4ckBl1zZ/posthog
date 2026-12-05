"""Run Replay Vision scanners against timestamped recording frames using Anthropic Messages.

Self-hosted installs have no AI gateway, so they cannot reach Gemini. This provider samples frames from the
rendered video and runs the same mission steps and lookup round as the Gemini path. Each step answers through a
forced tool call whose input schema is the step's response model.
"""

from __future__ import annotations

import json
import math
import time
import base64
import asyncio
import tempfile
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from django.conf import settings

import anthropic
import structlog
from anthropic.types import MessageParam, ToolParam
from anthropic.types.tool_choice_param import ToolChoiceParam
from asgiref.sync import sync_to_async
from pydantic import BaseModel, ValidationError

from posthog.cloud_utils import is_replay_vision_self_hosted
from posthog.storage import object_storage

from products.exports.backend.models.exported_asset import ExportedAsset
from products.replay_vision.backend.core.scanners.base import STEP_LOOKUPS, MissionStep
from products.replay_vision.backend.distinct_ids import replay_vision_distinct_id
from products.replay_vision.backend.temporal.errors import FailureKind, ScannerFailureError
from products.replay_vision.backend.temporal.lookups import (
    LookupPlan,
    render_lookup_results,
    render_lookups_unavailable,
)
from products.replay_vision.backend.temporal.metrics import record_provider_call

logger = structlog.get_logger(__name__)

PROVIDER = "anthropic"
DEFAULT_MODEL = "claude-3-5-sonnet-20241022"

# Well under the output cap of every Claude model the setting may name.
_MAX_OUTPUT_TOKENS = 4096
_MAX_LLM_ATTEMPTS = 2
_MAX_MISSION_ATTEMPTS = 2
_MAX_RAW_FRAME_BYTES = 16 * 1024 * 1024
_RESULT_TOOL_PREFIX = "submit_replay_vision_"
_ASSET_READ_ATTEMPTS = 5

LookUp = Callable[[LookupPlan | None], list[dict[str, Any]]]


def is_anthropic_provider() -> bool:
    return is_replay_vision_self_hosted()


def anthropic_model() -> str:
    return str(getattr(settings, "REPLAY_VISION_ANTHROPIC_MODEL", DEFAULT_MODEL))


@dataclass(frozen=True)
class VideoFrame:
    timestamp_seconds: int
    content: bytes


async def run_anthropic_steps(
    *,
    steps: list[MissionStep],
    preamble_text: str,
    team_id: int,
    exported_asset_id: int,
    video_duration_s: float,
    scanner_type: str,
    look_up: LookUp,
) -> dict[str, BaseModel]:
    """Run the mission steps over sampled frames; return the validated output keyed by step name."""
    api_key = str(getattr(settings, "ANTHROPIC_API_KEY", ""))
    if not api_key:
        raise ScannerFailureError(
            "ANTHROPIC_API_KEY is required for Replay Vision's Anthropic provider",
            kind=FailureKind.INTERNAL_ERROR,
        )

    video_bytes, mime_type = await _load_video_asset(team_id, exported_asset_id)
    frames = await asyncio.to_thread(
        _extract_video_frames,
        video_bytes,
        mime_type,
        video_duration_s,
        max(1, min(int(getattr(settings, "REPLAY_VISION_ANTHROPIC_MAX_FRAMES", 20)), 40)),
        max(320, min(int(getattr(settings, "REPLAY_VISION_ANTHROPIC_FRAME_WIDTH", 1024)), 1920)),
    )
    model = anthropic_model()
    session = _AnthropicSession(
        client=anthropic.AsyncAnthropic(api_key=api_key, timeout=120.0),
        model=model,
        system=preamble_text,
        team_id=team_id,
        metric_labels={"provider": PROVIDER, "model": model, "scanner_type": scanner_type},
    )
    try:
        for attempt in range(1, _MAX_MISSION_ATTEMPTS + 1):
            try:
                return await session.run_steps(steps=steps, frames=frames, look_up=look_up)
            except ScannerFailureError as exc:
                # A fresh conversation is an independent draw; the in-conversation re-prompt stays anchored.
                if exc.kind is not FailureKind.VALIDATION_FAILED or attempt == _MAX_MISSION_ATTEMPTS:
                    raise
                logger.warning(
                    "replay_vision.call_scanner_provider_anthropic.mission_retry_after_validation_failure",
                    model=model,
                    attempt=attempt,
                    error=str(exc),
                )
        raise AssertionError("unreachable")
    finally:
        await session.client.close()


@dataclass(frozen=True)
class _AnthropicSession:
    client: anthropic.AsyncAnthropic
    model: str
    system: str
    team_id: int
    metric_labels: dict[str, str]

    async def run_steps(
        self, *, steps: list[MissionStep], frames: list[VideoFrame], look_up: LookUp
    ) -> dict[str, BaseModel]:
        messages: list[dict[str, Any]] = [{"role": "user", "content": _frame_content(frames)}]
        step_outputs: dict[str, BaseModel] = {}
        for step in steps:
            checkpoint = list(messages)
            try:
                instruction = step.instruction
                if step.plan_instruction:
                    instruction = await self._run_lookup_round(step, step.plan_instruction, messages, look_up)
                _append_user_text(messages, instruction)
                output = await self._run_step(step, messages)
            except Exception as exc:
                if step.required:
                    raise
                # A provider error on a best-effort step must not sink the scan.
                logger.warning(
                    "replay_vision.call_scanner_provider_anthropic.optional_step_failed",
                    step=step.name,
                    error=str(exc),
                )
                messages[:] = checkpoint
                continue
            if output is None:
                messages[:] = checkpoint
                if step.required:
                    raise ScannerFailureError(
                        f"Required step '{step.name}' rejected after {_MAX_LLM_ATTEMPTS} attempts",
                        kind=FailureKind.VALIDATION_FAILED,
                    )
                continue
            step_outputs[step.name] = output
        return step_outputs

    async def _run_lookup_round(
        self, step: MissionStep, plan_instruction: str, messages: list[dict[str, Any]], look_up: LookUp
    ) -> str:
        plan_step = MissionStep(name=STEP_LOOKUPS, instruction=plan_instruction, response_model=LookupPlan)
        checkpoint = list(messages)
        _append_user_text(messages, plan_step.instruction)
        plan = await self._run_step(plan_step, messages)
        if not isinstance(plan, LookupPlan):
            logger.warning("replay_vision.call_scanner_provider_anthropic.lookup_plan_failed", step=step.name)
            look_up(None)
            messages[:] = checkpoint
            return step.instruction
        try:
            results = look_up(plan)
        except Exception:
            logger.exception("replay_vision.call_scanner_provider_anthropic.lookups_failed", step=step.name)
            return render_lookups_unavailable()
        return render_lookup_results(results)

    async def _run_step(self, step: MissionStep, messages: list[dict[str, Any]]) -> BaseModel | None:
        """One step's turn with one re-prompt on failure. On success the answer joins the conversation."""
        tool_name = _result_tool_name(step)
        last_error: str | None = None
        for attempt in range(_MAX_LLM_ATTEMPTS):
            started = time.monotonic()
            try:
                response = await self.client.messages.create(
                    model=self.model,
                    max_tokens=_MAX_OUTPUT_TOKENS,
                    system=self.system,
                    messages=cast(list[MessageParam], messages),
                    tools=cast(list[ToolParam], [_result_tool(step)]),
                    tool_choice=cast(ToolChoiceParam, {"type": "tool", "name": tool_name}),
                    metadata={"user_id": replay_vision_distinct_id(self.team_id)},
                )
            except anthropic.APIConnectionError as exc:
                self._record("provider_error", started)
                raise ScannerFailureError(str(exc), kind=FailureKind.PROVIDER_TRANSIENT) from exc
            except anthropic.APIStatusError as exc:
                self._record("provider_error", started)
                status_code = exc.status_code
                transient = status_code in {408, 409, 429} or status_code >= 500
                kind = FailureKind.PROVIDER_TRANSIENT if transient else FailureKind.PROVIDER_REJECTED
                raise ScannerFailureError(str(exc), kind=kind) from exc

            answer = next(
                (
                    dict(block.input)
                    for block in response.content
                    if block.type == "tool_use" and block.name == tool_name
                ),
                None,
            )
            if answer is None:
                parsed, error = None, "No structured answer was submitted"
            else:
                parsed, error = _parse_and_validate(step, answer)
            capped = error is not None and response.stop_reason == "max_tokens"
            if capped:
                error = "the response ran out of output tokens before the answer was complete; reason more briefly"
            self._record("ok" if error is None else "output_cap_hit" if capped else "validation_failed", started)

            # The conversation keeps answers as plain JSON text, so no turn needs a matching tool result.
            answer_text = json.dumps(answer if answer is not None else {}, ensure_ascii=False, default=str)
            if error is None:
                messages.append({"role": "assistant", "content": [{"type": "text", "text": answer_text}]})
                return parsed

            last_error = error
            logger.warning(
                "replay_vision.call_scanner_provider_anthropic.invalid_response",
                step=step.name,
                attempt=attempt + 1,
                error=error,
            )
            if attempt < _MAX_LLM_ATTEMPTS - 1:
                messages.append({"role": "assistant", "content": [{"type": "text", "text": answer_text}]})
                _append_user_text(
                    messages,
                    f"Your previous attempt failed: {error}\nCall `{tool_name}` again with a corrected answer.",
                )

        logger.warning(
            "replay_vision.call_scanner_provider_anthropic.step_exhausted",
            step=step.name,
            required=step.required,
            error=last_error,
        )
        return None

    def _record(self, outcome: str, started: float) -> None:
        record_provider_call(**self.metric_labels, outcome=outcome, seconds=time.monotonic() - started)


def _append_user_text(messages: list[dict[str, Any]], text: str) -> None:
    """Add a user text block, joining it to a trailing user turn so roles keep alternating.

    The trailing turn is replaced rather than mutated, so a shallow copy of `messages` is a valid checkpoint.
    """
    block = {"type": "text", "text": text}
    if messages and messages[-1]["role"] == "user":
        messages[-1] = {"role": "user", "content": [*messages[-1]["content"], block]}
        return
    messages.append({"role": "user", "content": [block]})


async def _load_video_asset(team_id: int, asset_id: int) -> tuple[bytes, str]:
    asset = await ExportedAsset.objects.filter(team_id=team_id, pk=asset_id).afirst()
    if asset is None:
        raise ScannerFailureError(f"ExportedAsset {asset_id} not found", kind=FailureKind.INTERNAL_ERROR)
    if asset.content:
        content = bytes(asset.content)
    elif asset.content_location:
        content = b""
        for attempt in range(_ASSET_READ_ATTEMPTS):
            content = (
                await sync_to_async(object_storage.read_bytes, thread_sensitive=False)(
                    asset.content_location, missing_ok=True
                )
                or b""
            )
            if content:
                break
            if attempt < _ASSET_READ_ATTEMPTS - 1:
                delay_seconds = 2**attempt
                logger.warning(
                    "replay_vision.asset_not_visible_yet",
                    asset_id=asset_id,
                    content_location=asset.content_location,
                    attempt=attempt + 1,
                    retry_in_seconds=delay_seconds,
                )
                await asyncio.sleep(delay_seconds)
    else:
        raise ScannerFailureError(
            f"ExportedAsset {asset_id} has neither content nor content_location",
            kind=FailureKind.INTERNAL_ERROR,
        )
    if not content:
        raise ScannerFailureError(f"ExportedAsset {asset_id} is empty", kind=FailureKind.INTERNAL_ERROR)
    return content, asset.export_format


def _extract_video_frames(
    video_bytes: bytes,
    mime_type: str,
    duration_seconds: float,
    max_frames: int,
    frame_width: int,
) -> list[VideoFrame]:
    duration = max(float(duration_seconds), 0.1)
    sample_count = max(1, min(max_frames, math.ceil(duration)))
    interval = duration / sample_count
    frame_rate = 1 / interval
    suffix = ".webm" if mime_type == "video/webm" else ".mp4"

    with tempfile.TemporaryDirectory(prefix="replay-vision-") as directory:
        input_path = Path(directory) / f"recording{suffix}"
        output_pattern = Path(directory) / "frame-%03d.jpg"
        input_path.write_bytes(video_bytes)
        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(input_path),
            "-vf",
            f"fps={frame_rate:.8f},scale='min({frame_width},iw)':-2",
            "-frames:v",
            str(sample_count),
            "-q:v",
            "5",
            str(output_pattern),
        ]
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=300)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            stderr = getattr(exc, "stderr", b"") or b""
            detail = stderr.decode("utf-8", errors="replace")[-500:]
            raise ScannerFailureError(
                f"Could not extract Replay Vision frames with ffmpeg: {detail or type(exc).__name__}",
                kind=FailureKind.INTERNAL_ERROR,
            ) from exc

        paths = sorted(Path(directory).glob("frame-*.jpg"))
        if not paths:
            raise ScannerFailureError(
                "ffmpeg produced no Replay Vision frames",
                kind=FailureKind.INTERNAL_ERROR,
            )
        frames = [
            VideoFrame(timestamp_seconds=round(index * interval), content=path.read_bytes())
            for index, path in enumerate(paths)
        ]
    return _fit_frame_budget(frames)


def _fit_frame_budget(frames: list[VideoFrame]) -> list[VideoFrame]:
    while len(frames) > 2 and sum(len(frame.content) for frame in frames) > _MAX_RAW_FRAME_BYTES:
        frames = frames[::2] + ([frames[-1]] if frames[-1] not in frames[::2] else [])
    return frames


def _frame_content(frames: list[VideoFrame]) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                "These are ordered frames sampled across the complete video. Each frame is labeled with its "
                "approximate position in whole seconds of video time, the scale you cite moments in."
            ),
        }
    ]
    for frame in frames:
        content.extend(
            [
                {"type": "text", "text": f"Frame at approximately t {frame.timestamp_seconds} (video seconds):"},
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": "image/jpeg",
                        "data": base64.b64encode(frame.content).decode("ascii"),
                    },
                },
            ]
        )
    return content


def _result_tool(step: MissionStep) -> dict[str, Any]:
    return {
        "name": _result_tool_name(step),
        "description": "Submit the complete structured result for this Replay Vision analysis step.",
        "input_schema": step.response_model.model_json_schema(),
    }


def _result_tool_name(step: MissionStep) -> str:
    safe_name = "".join(character if character.isalnum() or character == "_" else "_" for character in step.name)
    return f"{_RESULT_TOOL_PREFIX}{safe_name}"[:64]


def _parse_and_validate(step: MissionStep, value: dict[str, Any]) -> tuple[BaseModel | None, str | None]:
    try:
        parsed = step.response_model.model_validate(value)
    except ValidationError as exc:
        return None, f"Schema validation failed: {exc}"
    if step.validate is not None:
        semantic_error = step.validate(parsed)
        if semantic_error is not None:
            return None, f"Semantic validation failed: {semantic_error}"
    return parsed, None


__all__ = ["anthropic_model", "is_anthropic_provider", "run_anthropic_steps"]
