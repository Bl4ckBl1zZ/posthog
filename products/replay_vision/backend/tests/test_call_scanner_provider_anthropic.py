from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from unittest.mock import AsyncMock, patch

from pydantic import BaseModel

from products.replay_vision.backend.core.scanners.base import MissionStep
from products.replay_vision.backend.temporal.activities.call_scanner_provider_anthropic import (
    VideoFrame,
    _AnthropicSession,
    _extract_video_frames,
    _frame_content,
    _load_video_asset,
)
from products.replay_vision.backend.temporal.errors import FailureKind, ScannerFailureError
from products.replay_vision.backend.temporal.lookups import Lookup, LookupPlan

_MODULE = "products.replay_vision.backend.temporal.activities.call_scanner_provider_anthropic"


class _Core(BaseModel):
    verdict: str


class _Side(BaseModel):
    note: str


class _ToolUse:
    type = "tool_use"

    def __init__(self, name: str, tool_input: dict[str, Any]) -> None:
        self.name = name
        self.input = tool_input


class _Response:
    def __init__(self, *content: _ToolUse, stop_reason: str = "tool_use") -> None:
        self.content = list(content)
        self.stop_reason = stop_reason


class _Messages:
    def __init__(self, responses: list[_Response]) -> None:
        self.responses = iter(responses)
        self.calls: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> _Response:
        # Snapshot the conversation: the session keeps appending to the same list.
        self.calls.append({**kwargs, "messages": list(kwargs["messages"])})
        return next(self.responses)


class _Client:
    def __init__(self, responses: list[_Response]) -> None:
        self.messages = _Messages(responses)


def _session(client: _Client) -> _AnthropicSession:
    return _AnthropicSession(
        client=cast(Any, client),
        model="claude-test",
        system="system",
        team_id=1,
        metric_labels={"provider": "anthropic", "model": "claude-test", "scanner_type": "monitor"},
    )


def _answer(step: str, value: dict[str, Any]) -> _Response:
    return _Response(_ToolUse(f"submit_replay_vision_{step}", value))


_FRAMES = [VideoFrame(timestamp_seconds=0, content=b"jpeg")]


@pytest.mark.asyncio
async def test_lookup_round_answers_the_plan_before_the_step() -> None:
    plan = LookupPlan(lookups=[Lookup(source="events", vid_t=12)])
    client = _Client([_answer("lookups", plan.model_dump()), _answer("core", {"verdict": "yes"})])
    seen_plans: list[LookupPlan | None] = []

    def look_up(value: LookupPlan | None) -> list[dict[str, Any]]:
        seen_plans.append(value)
        return [{"source": "events", "vid_t": 12, "rows": []}]

    step = MissionStep(name="core", instruction="classify", response_model=_Core, plan_instruction="plan lookups")
    outputs = await _session(client).run_steps(steps=[step], frames=_FRAMES, look_up=look_up)

    assert outputs == {"core": _Core(verdict="yes")}
    assert seen_plans == [plan]
    answer_turn = client.messages.calls[1]["messages"]
    assert [message["role"] for message in answer_turn] == ["user", "assistant", "user"]
    assert answer_turn[0]["content"][-1]["text"] == "plan lookups"
    assert client.messages.calls[1]["tool_choice"] == {"type": "tool", "name": "submit_replay_vision_core"}


@pytest.mark.asyncio
async def test_invalid_answer_is_re_prompted_once_then_fails_a_required_step() -> None:
    client = _Client([_answer("core", {}), _answer("core", {"wrong": "shape"})])
    step = MissionStep(name="core", instruction="classify", response_model=_Core)

    with pytest.raises(ScannerFailureError) as exc_info:
        await _session(client).run_steps(steps=[step], frames=_FRAMES, look_up=lambda plan: [])

    assert exc_info.value.kind is FailureKind.VALIDATION_FAILED
    retry_turn = client.messages.calls[1]["messages"]
    assert "Your previous attempt failed" in retry_turn[-1]["content"][-1]["text"]


@pytest.mark.asyncio
async def test_failed_optional_step_is_rolled_back_so_the_next_step_stays_clean() -> None:
    client = _Client(
        [
            _answer("core", {"verdict": "yes"}),
            _answer("side", {}),
            _answer("side", {}),
            _answer("last", {"note": "done"}),
        ]
    )
    steps = [
        MissionStep(name="core", instruction="classify", response_model=_Core),
        MissionStep(name="side", instruction="optional", response_model=_Side, required=False),
        MissionStep(name="last", instruction="finish", response_model=_Side),
    ]

    outputs = await _session(client).run_steps(steps=steps, frames=_FRAMES, look_up=lambda plan: [])

    assert outputs == {"core": _Core(verdict="yes"), "last": _Side(note="done")}
    last_turn = client.messages.calls[-1]["messages"]
    assert [message["role"] for message in last_turn] == ["user", "assistant", "user"]
    assert last_turn[-1]["content"] == [{"type": "text", "text": "finish"}]


def test_frame_content_labels_frames_in_video_seconds() -> None:
    content = _frame_content([VideoFrame(timestamp_seconds=7, content=b"jpeg")])

    assert content[1]["text"] == "Frame at approximately t 7 (video seconds):"
    assert content[2]["source"] == {
        "type": "base64",
        "media_type": "image/jpeg",
        "data": "anBlZw==",
    }


@pytest.mark.asyncio
async def test_load_video_asset_retries_a_temporarily_empty_object() -> None:
    asset = SimpleNamespace(content=b"", content_location="exports/video.mp4", export_format="video/mp4")
    queryset = SimpleNamespace(afirst=AsyncMock(return_value=asset))

    with (
        patch(f"{_MODULE}.ExportedAsset.objects.filter", return_value=queryset) as filter_assets,
        patch(f"{_MODULE}.object_storage.read_bytes", side_effect=[b"", b"video"]) as read_bytes,
        patch(f"{_MODULE}.asyncio.sleep", new=AsyncMock()) as sleep,
    ):
        content, mime_type = await _load_video_asset(1, 2)

    filter_assets.assert_called_once_with(team_id=1, pk=2)
    assert content == b"video"
    assert mime_type == "video/mp4"
    assert read_bytes.call_count == 2
    sleep.assert_awaited_once_with(1)


def test_extract_video_frames_runs_one_ffmpeg_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: Any) -> None:
        commands.append(command)
        output_pattern = Path(command[-1])
        for index in range(1, 4):
            output_pattern.with_name(f"frame-{index:03d}.jpg").write_bytes(f"frame-{index}".encode())

    monkeypatch.setattr("subprocess.run", fake_run)

    frames = _extract_video_frames(b"video", "video/mp4", 5.2, max_frames=3, frame_width=1024)

    assert [frame.timestamp_seconds for frame in frames] == [0, 2, 3]
    assert [frame.content for frame in frames] == [b"frame-1", b"frame-2", b"frame-3"]
    assert len(commands) == 1
    assert commands[0][commands[0].index("-frames:v") + 1] == "3"
