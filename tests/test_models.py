from __future__ import annotations

import pytest

from makimoto.kawa import Job, TranscriptResult


@pytest.mark.parametrize("as_json", [False, True])
def test_transcription_job_round_trips_segments(as_json: bool) -> None:
    job = Job.model_validate(
        {
            "job_id": "example",
            "type": "transcription",
            "status": "succeeded",
            "result": {
                "language": "en",
                "transcript": [
                    {
                        "text": "hello world",
                        "time_start": 1.25,
                        "time_end": 2.5,
                        "speaker_id": 2,
                    }
                ],
            },
        }
    )
    assert isinstance(job.result, TranscriptResult)
    assert job.result.full_text == "hello world"

    if as_json:
        restored = Job.model_validate_json(job.model_dump_json())
    else:
        restored = Job.model_validate(job.model_dump())

    assert isinstance(restored.result, TranscriptResult)
    assert restored.result.full_text == "hello world"
    assert restored.result.segments == job.result.segments


def test_transcript_wire_key_takes_precedence() -> None:
    result = TranscriptResult.model_validate(
        {
            "transcript": [{"text": "from wire"}],
            "segments": [{"text": "from model dump"}],
        }
    )
    assert result.full_text == "from wire"
