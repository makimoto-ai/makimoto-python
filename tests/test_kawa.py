from __future__ import annotations

import json
import logging
import pickle

import httpx
import httpx2
import pytest

from makimoto.kawa import (
    AudioBasicAuth,
    AudioBearerAuth,
    JobError,
    KawaClient,
    KawaError,
    KawaTimeoutError,
    KawaValidationError,
    RedactedEntity,
    Segment,
    SummaryResult,
    TagsResult,
    TranscriptionExpiredError,
    TranscriptResult,
)
from makimoto.kawa._base import MULTIPART_MAX_BYTES

BASE_URL = "https://api.makimoto.ai"


def make_client(**kwargs) -> KawaClient:
    kwargs.setdefault("api_key", "test-key")
    kwargs.setdefault("api_url", BASE_URL)
    return KawaClient(**kwargs)


# -- logging: quiet by default, an app that never configures logging shouldn't
#    see this library's records printed to stderr on its own -------------------- #


def test_logger_has_a_null_handler():
    logger = logging.getLogger("makimoto.kawa.client")
    assert any(isinstance(h, logging.NullHandler) for h in logger.handlers)


# -- lifecycle: close() / context manager -------------------------------------------- #


def test_close_closes_the_session():
    client = make_client()
    assert client._session.is_closed is False
    client.close()
    assert client._session.is_closed is True


def test_context_manager_closes_on_exit():
    with make_client() as client:
        assert client._session.is_closed is False
    assert client._session.is_closed is True


# -- list_jobs ------------------------------------------------------------- #


def test_list_jobs_success(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(
            200, json={"transcriptions": [{"job_id": "abc", "status": "succeeded"}]}
        )
    )
    page = make_client().list_jobs()
    assert len(page.transcriptions) == 1
    assert page.transcriptions[0].job_id == "abc"
    assert page.transcriptions[0].status == "succeeded"
    assert page.next_cursor is None


def test_list_jobs_captures_all_list_only_fields(httpx2_mock):
    # These fields (confirmed present in real API responses) were previously
    # silently dropped by pydantic since Job didn't declare them at all.
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(
            200,
            json={
                "transcriptions": [
                    {
                        "job_id": "abc",
                        "status": "succeeded",
                        "original_filename": "jackhammer.wav",
                        "language": "es",
                        "audio_seconds": 12.5,
                        "created_at": "2026-08-26T02:17:38.908Z",
                        "updated_at": "2026-08-26T02:17:40.398Z",
                    }
                ]
            },
        )
    )
    job = make_client().list_jobs().transcriptions[0]
    assert job.original_filename == "jackhammer.wav"
    assert job.language == "es"
    assert job.audio_seconds == 12.5
    assert job.created_at == "2026-08-26T02:17:38.908Z"
    assert job.updated_at == "2026-08-26T02:17:40.398Z"


def test_list_jobs_captures_flow_run_and_trace_ids(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(
            200,
            json={
                "transcriptions": [
                    {
                        "job_id": "a",
                        "type": "transcription",
                        "status": "succeeded",
                        "flow_run_id": "22222222-2222-2222-2222-222222222222",
                        "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
                    },
                    {
                        "job_id": "b",
                        "type": "transcription",
                        "status": "succeeded",
                        "flow_run_id": None,
                        "trace_id": None,
                    },
                ]
            },
        )
    )
    from_flow, direct = make_client().list_jobs().transcriptions
    assert from_flow.flow_run_id == "22222222-2222-2222-2222-222222222222"
    assert from_flow.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert direct.flow_run_id is None
    assert direct.trace_id is None


def test_list_jobs_exposes_next_cursor(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(
            200,
            json={
                "transcriptions": [{"job_id": "abc", "status": "succeeded"}],
                "next_cursor": "opaque-cursor-value",
            },
        )
    )
    page = make_client().list_jobs()
    assert page.next_cursor == "opaque-cursor-value"


def test_list_jobs_sends_pagination_and_filters(httpx2_mock):
    route = httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(200, json={"transcriptions": []})
    )
    make_client().list_jobs(
        limit=5,
        cursor="prev-cursor",
        status="succeeded",
        job_type="summary",
        language="en",
        created_after="2026-01-01T00:00:00Z",
        job_id="11111111-1111-1111-1111-111111111111",
        flow_run_id="22222222-2222-2222-2222-222222222222",
    )
    sent = route.calls.last.request.url.params
    assert sent["limit"] == "5"
    assert sent["cursor"] == "prev-cursor"
    assert sent["status"] == "succeeded"
    assert sent["type"] == "summary"
    assert sent["language"] == "en"
    assert sent["created_after"] == "2026-01-01T00:00:00Z"
    assert sent["job_id"] == "11111111-1111-1111-1111-111111111111"
    assert sent["flow_run_id"] == "22222222-2222-2222-2222-222222222222"


def test_list_jobs_filters_by_job_type(httpx2_mock):
    # job_type is sent to the API as `type`, its own query param name.
    route = httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(
            200, json={"transcriptions": [{"job_id": "s1", "type": "summary"}]}
        )
    )
    page = make_client().list_jobs(job_type="summary")
    assert route.calls.last.request.url.params["type"] == "summary"
    assert page.transcriptions[0].type == "summary"


def test_list_jobs_omits_unset_params(httpx2_mock):
    # None-valued args must not become literal "None" query params.
    route = httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(200, json={"transcriptions": []})
    )
    make_client().list_jobs()
    assert dict(route.calls.last.request.url.params) == {}


# -- iter_jobs ------------------------------------------------------------- #


def test_iter_jobs_walks_every_page(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "transcriptions": [{"job_id": "a", "status": "succeeded"}],
                    "next_cursor": "page-2",
                },
            ),
            httpx.Response(
                200,
                json={
                    "transcriptions": [{"job_id": "b", "status": "succeeded"}],
                    "next_cursor": None,
                },
            ),
        ]
    )
    job_ids = [job.job_id for job in make_client().iter_jobs()]
    assert job_ids == ["a", "b"]


def test_iter_jobs_stops_when_first_page_has_no_cursor(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(
            200,
            json={"transcriptions": [{"job_id": "solo", "status": "succeeded"}]},
        )
    )
    job_ids = [job.job_id for job in make_client().iter_jobs()]
    assert job_ids == ["solo"]


def test_iter_jobs_reuses_filters_and_page_size_on_every_page(httpx2_mock):
    route = httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        side_effect=[
            httpx.Response(
                200,
                json={"transcriptions": [{"job_id": "a"}], "next_cursor": "page-2"},
            ),
            httpx.Response(200, json={"transcriptions": [{"job_id": "b"}]}),
        ]
    )
    list(make_client().iter_jobs(page_size=1, status="succeeded"))
    assert len(route.calls) == 2
    first, second = (dict(call.request.url.params) for call in route.calls)
    assert first == {"limit": "1", "status": "succeeded"}
    assert second == {"limit": "1", "status": "succeeded", "cursor": "page-2"}


def test_iter_jobs_passes_job_type_filter_on_every_page(httpx2_mock):
    route = httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(200, json={"transcriptions": [{"job_id": "a"}]})
    )
    list(make_client().iter_jobs(job_type="tags"))
    assert route.calls.last.request.url.params["type"] == "tags"


def test_iter_jobs_passes_flow_run_id_on_every_page(httpx2_mock):
    route = httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        side_effect=[
            httpx.Response(
                200,
                json={"transcriptions": [{"job_id": "a"}], "next_cursor": "page-2"},
            ),
            httpx.Response(200, json={"transcriptions": [{"job_id": "b"}]}),
        ]
    )
    job_ids = [
        job.job_id
        for job in make_client().iter_jobs(
            flow_run_id="22222222-2222-2222-2222-222222222222"
        )
    ]
    assert job_ids == ["a", "b"]
    first, second = (dict(call.request.url.params) for call in route.calls)
    assert first == {"flow_run_id": "22222222-2222-2222-2222-222222222222"}
    assert second == {
        "flow_run_id": "22222222-2222-2222-2222-222222222222",
        "cursor": "page-2",
    }


# -- get_job --------------------------------------------------------------- #


def test_get_job_success(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(
            200,
            json={
                "job_id": "abc",
                "status": "succeeded",
                "type": "transcription",
                "result": {
                    "language": "en",
                    "duration_seconds": 12.0,
                    "words_count": 2,
                    "transcript": [
                        {
                            "text": "hello world",
                            "time_start": 0,
                            "time_end": 1,
                            "speaker_id": 0,
                            "speaker_alias": "A",
                        }
                    ],
                },
            },
        )
    )
    job = make_client().get_job("abc")
    assert job.is_terminal
    assert job.type == "transcription"
    assert isinstance(job.result, TranscriptResult)
    assert job.result.full_text == "hello world"


def test_get_job_captures_edit_and_input_fields(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/s1").mock(
        return_value=httpx.Response(
            200,
            json={
                "job_id": "s1",
                "type": "summary",
                "status": "succeeded",
                "updated_at": "2026-11-02T09:15:00.000Z",
                "edited_at": "2026-11-03T10:00:00.000Z",
                "can_revert": True,
                "source_job_id": "abc",
                "input_text": "Speaker 0: my bill is wrong\nSpeaker 1: let me check",
                "result": {"topic": "Billing", "summary": "A billing dispute."},
            },
        )
    )
    job = make_client().get_job("s1")
    assert job.updated_at == "2026-11-02T09:15:00.000Z"
    assert job.edited_at == "2026-11-03T10:00:00.000Z"
    assert job.can_revert is True
    assert job.input_text == "Speaker 0: my bill is wrong\nSpeaker 1: let me check"
    assert job.content_expired is False
    assert isinstance(job.result, SummaryResult)


def test_get_job_defaults_when_new_fields_are_absent(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(
            200, json={"job_id": "abc", "type": "transcription", "status": "queued"}
        )
    )
    job = make_client().get_job("abc")
    assert job.content_expired is False
    assert job.edited_at is None
    assert job.can_revert is False
    assert job.input_text is None
    assert job.flow_run_id is None
    assert job.trace_id is None


def test_get_job_content_expired_has_no_result(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(
            200,
            json={
                "job_id": "abc",
                "type": "transcription",
                "status": "succeeded",
                "updated_at": "2026-08-26T02:17:40.398Z",
                "edited_at": None,
                "content_expired": True,
            },
        )
    )
    job = make_client().get_job("abc")
    assert job.content_expired is True
    assert job.status == "succeeded"
    assert job.is_terminal
    assert job.result is None
    assert job.input_text is None


def test_kawa_validation_error_is_a_kawa_error():
    # Direct, no-HTTP-needed check of the class relationship itself, so this
    # guarantee doesn't rest on inference from a single mocked scenario.
    assert issubclass(KawaValidationError, KawaError)


def test_get_job_raises_on_malformed_response(httpx2_mock):
    # No job_id at all: a clear validation error, not a silently broken Job.
    # KawaValidationError is a KawaError, so `except KawaError` catches this too.
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(200, json={"status": "succeeded"})
    )
    with pytest.raises(KawaValidationError):
        make_client().get_job("abc")
    with pytest.raises(KawaError):
        make_client().get_job("abc")


def test_get_job_ignores_unknown_response_fields(httpx2_mock):
    # A future backend field shouldn't break an older SDK version.
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(
            200,
            json={"job_id": "abc", "status": "queued", "some_future_field": "ignored"},
        )
    )
    job = make_client().get_job("abc")
    assert job.job_id == "abc"


def test_get_summary_job_parses_summary_result(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/summary-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "job_id": "summary-1",
                "type": "summary",
                "status": "succeeded",
                "source_job_id": "transcription-1",
                "result": {
                    "topic": "Billing",
                    "summary": "Customer was billed twice.",
                    "meta_data": {"model": "summarize-v1"},
                },
            },
        )
    )
    job = make_client().get_job("summary-1")
    assert job.type == "summary"
    assert job.source_job_id == "transcription-1"
    assert isinstance(job.result, SummaryResult)
    assert job.result.topic == "Billing"
    assert job.result.summary == "Customer was billed twice."


def test_get_tags_job_parses_tags_result(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/tags-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "job_id": "tags-1",
                "type": "tags",
                "status": "succeeded",
                "result": {
                    "tags": {"call_reason": ["billing_issue"]},
                    "meta_data": None,
                },
            },
        )
    )
    job = make_client().get_job("tags-1")
    assert job.type == "tags"
    assert isinstance(job.result, TagsResult)
    assert job.result.tags == {"call_reason": ["billing_issue"]}


def test_transcription_result_still_parses_without_a_type_field(httpx2_mock):
    # Backwards compatibility: a response predating the `type` field must
    # still be treated as a transcription, not misrouted to another shape.
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(
            200,
            json={
                "job_id": "abc",
                "status": "succeeded",
                "result": {
                    "language": "en",
                    "duration_seconds": 1.0,
                    "words_count": 2,
                    "transcript": [
                        {
                            "text": "hi there",
                            "time_start": 0,
                            "time_end": 1,
                            "speaker_id": 0,
                            "speaker_alias": "A",
                        }
                    ],
                },
            },
        )
    )
    job = make_client().get_job("abc")
    assert job.type is None
    assert isinstance(job.result, TranscriptResult)
    assert job.result.full_text == "hi there"


# -- create_transcription ------------------------------------------------------------ #


def test_create_transcription_success(httpx2_mock, tmp_path):
    audio_file = tmp_path / "call.mp3"
    audio_file.write_bytes(b"fake audio bytes")

    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(
            202, json={"job_id": "new-job", "status": "processing"}
        )
    )
    job = make_client().create_transcription(audio_file, language="en")
    assert job.job_id == "new-job"
    assert job.status == "processing"


def test_create_transcription_captures_received_at(httpx2_mock, tmp_path):
    audio_file = tmp_path / "call.mp3"
    audio_file.write_bytes(b"fake audio bytes")

    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(
            202,
            json={
                "job_id": "new-job",
                "status": "processing",
                "received_at": "2026-06-11T19:13:22.366Z",
            },
        )
    )
    job = make_client().create_transcription(audio_file, language="en")
    assert job.received_at == "2026-06-11T19:13:22.366Z"


def test_create_transcription_actually_sends_language_and_metadata(
    httpx2_mock, tmp_path
):
    # The test above only checks the response is parsed correctly, it never
    # confirms language/metadata were in the outgoing request at all, this does.
    audio_file = tmp_path / "call.mp3"
    audio_file.write_bytes(b"fake audio bytes")

    route = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(
            202, json={"job_id": "new-job", "status": "processing"}
        )
    )
    make_client().create_transcription(
        audio_file, language="en", metadata={"source": "test"}
    )

    sent = route.calls.last.request.content.decode()
    assert 'name="language"' in sent
    assert "\r\n\r\nen\r\n" in sent
    assert 'name="metadata"' in sent
    assert '{"source":"test"}' in sent


# -- create_transcription_from_url ------------------------------------------------- #

AUDIO_URL = "https://files.example.com/calls/call-42.mp3"
QUEUED = {
    "job_id": "new-job",
    "status": "queued",
    "received_at": "2026-12-04T09:00:00.000Z",
}
INVALID_AUDIO_URL = {
    "error": {
        "code": "INVALID_AUDIO_URL",
        "message": "audio_url must use https.",
        "details": {"reason": "not_https"},
    },
    "requestId": "req-1",
}
URL_BODIES = pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, {"audio_url": AUDIO_URL}),
        (
            {"audio_auth": AudioBasicAuth(username="ops", password="s3cret")},
            {
                "audio_url": AUDIO_URL,
                "audio_auth": {
                    "type": "basic",
                    "username": "ops",
                    "password": "s3cret",
                },
            },
        ),
        (
            {"audio_auth": AudioBearerAuth(token="tok-123")},
            {
                "audio_url": AUDIO_URL,
                "audio_auth": {"type": "bearer", "token": "tok-123"},
            },
        ),
        (
            {"language": " en ", "metadata": {"call_id": "abc-123"}},
            {
                "audio_url": AUDIO_URL,
                "language": "en",
                "metadata": {"call_id": "abc-123"},
            },
        ),
    ],
    ids=["url-only", "basic-auth", "bearer-auth", "language-and-metadata"],
)


@URL_BODIES
def test_create_transcription_from_url_sends_the_link_as_json(
    httpx2_mock, kwargs, expected
):
    route = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json=QUEUED)
    )
    make_client().create_transcription_from_url(AUDIO_URL, **kwargs)
    request = route.calls.last.request
    assert request.headers["content-type"] == "application/json"
    assert json.loads(request.content) == expected


def test_create_transcription_from_url_returns_the_queued_job(httpx2_mock):
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json=QUEUED)
    )
    job = make_client().create_transcription_from_url(AUDIO_URL)
    assert job.job_id == "new-job"
    assert job.status == "queued"
    assert job.received_at == "2026-12-04T09:00:00.000Z"


def test_create_transcription_from_url_raises_for_a_link_the_api_refuses(
    httpx2_mock,
):
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(400, json=INVALID_AUDIO_URL)
    )
    with pytest.raises(KawaError) as exc_info:
        make_client().create_transcription_from_url("http://files.example.com/a.mp3")
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "INVALID_AUDIO_URL"


def test_audio_auth_keeps_its_secret_out_of_repr_and_str():
    basic = AudioBasicAuth(username="ops", password="s3cret")
    bearer = AudioBearerAuth(token="tok-123")
    for text in (repr(basic), str(basic), repr(bearer), str(bearer)):
        assert "s3cret" not in text
        assert "tok-123" not in text
    assert "ops" in repr(basic)


# -- delete_job ------------------------------------------------------------ #


def test_delete_job_success(httpx2_mock):
    httpx2_mock.delete(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(202, json={})
    )
    result = make_client().delete_job("abc")
    assert result == {}


# -- create_summary / create_tags ------------------------------------------------ #


def test_create_summary_success(httpx2_mock):
    route = httpx2_mock.post(f"{BASE_URL}/v1/summarize").mock(
        return_value=httpx.Response(
            202, json={"job_id": "summary-1", "type": "summary", "status": "processing"}
        )
    )
    job = make_client().create_summary("transcription-1")
    assert job.job_id == "summary-1"
    assert job.type == "summary"
    assert job.status == "processing"
    assert json.loads(route.calls.last.request.content) == {
        "transcription_job_id": "transcription-1"
    }


def test_create_tags_success(httpx2_mock):
    httpx2_mock.post(f"{BASE_URL}/v1/tag").mock(
        return_value=httpx.Response(
            202, json={"job_id": "tags-1", "type": "tags", "status": "processing"}
        )
    )
    job = make_client().create_tags("transcription-1")
    assert job.job_id == "tags-1"
    assert job.type == "tags"
    assert job.status == "processing"


def test_create_summary_from_transcript_text(httpx2_mock):
    route = httpx2_mock.post(f"{BASE_URL}/v1/summarize").mock(
        return_value=httpx.Response(
            202, json={"job_id": "summary-2", "type": "summary", "status": "processing"}
        )
    )
    job = make_client().create_summary(
        transcript_text="the customer called about a billing issue"
    )
    assert job.job_id == "summary-2"
    assert json.loads(route.calls.last.request.content) == {
        "transcript_text": "the customer called about a billing issue"
    }


def test_create_tags_from_transcript_text(httpx2_mock):
    route = httpx2_mock.post(f"{BASE_URL}/v1/tag").mock(
        return_value=httpx.Response(
            202, json={"job_id": "tags-2", "type": "tags", "status": "processing"}
        )
    )
    job = make_client().create_tags(
        transcript_text="the customer called about a billing issue"
    )
    assert job.job_id == "tags-2"
    assert json.loads(route.calls.last.request.content) == {
        "transcript_text": "the customer called about a billing issue"
    }


def test_create_summary_raises_when_no_source_given(httpx2_mock):
    # Neither argument given: the SDK doesn't pre-validate, the API's own 400
    # (MISSING_TRANSCRIPT_SOURCE) surfaces as a KawaError, same as any other
    # business-rule rejection.
    httpx2_mock.post(f"{BASE_URL}/v1/summarize").mock(
        return_value=httpx.Response(
            400,
            json={
                "error": {
                    "code": "MISSING_TRANSCRIPT_SOURCE",
                    "message": "Provide exactly one of transcription_job_id or "
                    "transcript_text.",
                }
            },
        )
    )
    with pytest.raises(KawaError) as exc_info:
        make_client().create_summary()
    assert exc_info.value.status_code == 400


def test_create_summary_raises_when_both_sources_given(httpx2_mock):
    httpx2_mock.post(f"{BASE_URL}/v1/summarize").mock(
        return_value=httpx.Response(
            400,
            json={
                "error": {
                    "code": "MULTIPLE_TRANSCRIPT_SOURCES",
                    "message": "Provide exactly one of transcription_job_id or "
                    "transcript_text.",
                }
            },
        )
    )
    with pytest.raises(KawaError) as exc_info:
        make_client().create_summary("transcription-1", transcript_text="also this")
    assert exc_info.value.status_code == 400


EXPIRED_BODY = {
    "error": {
        "code": "TRANSCRIPTION_EXPIRED",
        "message": "The transcription is older than the retention period, so its "
        "transcript has been deleted.",
    },
    "requestId": "req-1",
}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("create_summary", "/v1/summarize"),
        ("create_tags", "/v1/tag"),
        ("redact", "/v1/redact"),
    ],
)
def test_an_expired_transcription_raises_transcription_expired_error(
    httpx2_mock, method, path
):
    httpx2_mock.post(f"{BASE_URL}{path}").mock(
        return_value=httpx.Response(410, json=EXPIRED_BODY)
    )
    with pytest.raises(TranscriptionExpiredError) as exc_info:
        getattr(make_client(), method)("transcription-1")
    assert isinstance(exc_info.value, KawaError)
    assert exc_info.value.status_code == 410
    assert exc_info.value.code == "TRANSCRIPTION_EXPIRED"


def test_another_error_code_raises_a_plain_kawa_error_with_its_code(httpx2_mock):
    httpx2_mock.post(f"{BASE_URL}/v1/summarize").mock(
        return_value=httpx.Response(
            409,
            json={
                "error": {
                    "code": "TRANSCRIPTION_NOT_READY",
                    "message": "The transcription has not succeeded yet.",
                    "details": {"status": "processing"},
                },
                "requestId": "req-1",
            },
        )
    )
    with pytest.raises(KawaError) as exc_info:
        make_client().create_summary("transcription-1")
    assert type(exc_info.value) is KawaError
    assert exc_info.value.code == "TRANSCRIPTION_NOT_READY"


def test_a_410_without_an_error_code_is_a_plain_kawa_error(httpx2_mock):
    # The subclass follows error.code, not the status.
    httpx2_mock.post(f"{BASE_URL}/v1/tag").mock(
        return_value=httpx.Response(410, json={"message": "Gone"})
    )
    with pytest.raises(KawaError) as exc_info:
        make_client().create_tags("transcription-1")
    assert type(exc_info.value) is KawaError
    assert exc_info.value.code is None


# -- error handling ------------------------------------------------------------------ #


def test_error_response_raises_kawa_error(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/missing").mock(
        return_value=httpx.Response(
            404, json={"error": {"code": "JOB_NOT_FOUND", "message": "Job not found"}}
        )
    )
    with pytest.raises(KawaError) as exc_info:
        make_client().get_job("missing")
    assert exc_info.value.status_code == 404
    assert "Job not found" in str(exc_info.value)


def test_non_json_error_body_does_not_crash(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/broken").mock(
        return_value=httpx.Response(
            500, content=b"<html>not json</html>", headers={"content-type": "text/html"}
        )
    )
    with pytest.raises(KawaError) as exc_info:
        make_client().get_job("broken")
    assert exc_info.value.status_code == 500
    assert exc_info.value.code is None


def test_connection_error_raises_httpx2_connect_error(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        side_effect=httpx2.ConnectError("boom")
    )
    with pytest.raises(httpx2.ConnectError):
        make_client().list_jobs()


# -- transport behaviour (httpx2-specific) ------------------------------------------- #


def test_follows_redirects(httpx2_mock):
    # httpx2.Client defaults to follow_redirects=False; requests.Session followed by
    # default, this must be set explicitly to keep parity.
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(
            302, headers={"location": f"{BASE_URL}/v1/transcriptions/"}
        )
    )
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/").mock(
        return_value=httpx.Response(200, json={"transcriptions": []})
    )
    page = make_client().list_jobs()
    assert page.transcriptions == []


def test_sends_correct_auth_header(httpx2_mock):
    route = httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(200, json={"transcriptions": []})
    )
    make_client(api_key="secret-key").list_jobs()
    assert route.calls.last.request.headers["authorization"] == "Bearer secret-key"


def test_headers_raises_when_api_key_empty(monkeypatch):
    # An explicit empty string must raise, not silently fall back to
    # whatever MAKIMOTO_API_KEY happens to be set to on the host.
    monkeypatch.delenv("MAKIMOTO_API_KEY", raising=False)
    with pytest.raises(ValueError):
        make_client(api_key="").list_jobs()


# -- poll ---------------------------------------------------------------------------- #


def test_poll_stops_on_terminal_status(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        side_effect=[
            httpx.Response(200, json={"job_id": "abc", "status": "processing"}),
            httpx.Response(200, json={"job_id": "abc", "status": "succeeded"}),
        ]
    )
    updates = list(make_client().poll("abc", interval=0, max_attempts=5))
    assert [u.status for u in updates] == ["processing", "succeeded"]
    assert updates[-1].is_terminal


def test_poll_stops_without_raising_when_never_terminal(httpx2_mock):
    # Documents today's known gap on purpose: poll() gives up silently, no exception.
    # transcribe() (below) exists specifically to fix this for the common case.
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(200, json={"job_id": "abc", "status": "processing"})
    )
    updates = list(make_client().poll("abc", interval=0, max_attempts=3))
    assert len(updates) == 3
    assert not updates[-1].is_terminal


def test_poll_logs_warning_when_giving_up(httpx2_mock, caplog):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(200, json={"job_id": "abc", "status": "processing"})
    )
    with caplog.at_level(logging.WARNING, logger="makimoto.kawa.client"):
        list(make_client().poll("abc", interval=0, max_attempts=3))
    assert len(caplog.records) == 1
    assert "gave up" in caplog.records[0].message
    assert "abc" in caplog.records[0].message


def test_poll_logs_nothing_when_it_succeeds(httpx2_mock, caplog):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(200, json={"job_id": "abc", "status": "succeeded"})
    )
    with caplog.at_level(logging.WARNING, logger="makimoto.kawa.client"):
        list(make_client().poll("abc", interval=0, max_attempts=3))
    assert len(caplog.records) == 0


# -- logging: credential source, never the value itself ------------------------------ #


def test_logs_debug_when_falling_back_to_env_var(monkeypatch, caplog):
    monkeypatch.setenv("MAKIMOTO_API_KEY", "super-secret-value")
    with caplog.at_level(logging.DEBUG, logger="makimoto.kawa.client"):
        KawaClient(api_url=BASE_URL)
    assert any("MAKIMOTO_API_KEY" in r.message for r in caplog.records)
    # The actual credential must never appear in a log record, only the fact
    # that the fallback happened.
    assert not any("super-secret-value" in r.message for r in caplog.records)


def test_logs_nothing_credential_related_when_api_key_given_explicitly(caplog):
    with caplog.at_level(logging.DEBUG, logger="makimoto.kawa.client"):
        KawaClient(api_key="explicit-key", api_url=BASE_URL)
    assert not any("MAKIMOTO_API_KEY" in r.message for r in caplog.records)


# -- transcribe ---------------------------------------------------------------------- #


def test_transcribe_returns_result_on_success(httpx2_mock, tmp_path):
    audio_file = tmp_path / "call.mp3"
    audio_file.write_bytes(b"fake audio bytes")
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json={"job_id": "abc", "status": "processing"})
    )
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(
            200,
            json={
                "job_id": "abc",
                "status": "succeeded",
                "result": {
                    "language": "en",
                    "duration_seconds": 1.0,
                    "words_count": 2,
                    "transcript": [
                        {
                            "text": "hi there",
                            "time_start": 0,
                            "time_end": 1,
                            "speaker_id": 0,
                            "speaker_alias": "A",
                        }
                    ],
                },
            },
        )
    )
    result = make_client().transcribe(audio_file, interval=0)
    assert result.status == "succeeded"
    assert isinstance(result.result, TranscriptResult)
    assert result.result.full_text == "hi there"


def test_transcribe_raises_timeout_error_when_exhausted(httpx2_mock, tmp_path):
    audio_file = tmp_path / "call.mp3"
    audio_file.write_bytes(b"fake audio bytes")
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json={"job_id": "abc", "status": "processing"})
    )
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(200, json={"job_id": "abc", "status": "processing"})
    )
    with pytest.raises(TimeoutError):
        make_client().transcribe(audio_file, interval=0, max_attempts=2)


def test_transcribe_returns_failed_job_without_raising(httpx2_mock, tmp_path):
    # A failed job is a normal outcome, not a malfunction, matches get_job().
    audio_file = tmp_path / "call.mp3"
    audio_file.write_bytes(b"fake audio bytes")
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json={"job_id": "abc", "status": "processing"})
    )
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(
            200,
            json={
                "job_id": "abc",
                "status": "failed",
                "error": {"code": "bad_audio", "message": "nope"},
            },
        )
    )
    result = make_client().transcribe(audio_file, interval=0)
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == "bad_audio"


# -- credentials: explicit api_key / env var fallback -------------------------------- #


def test_explicit_api_key_beats_env_var(monkeypatch, httpx2_mock):
    monkeypatch.setenv("MAKIMOTO_API_KEY", "env-key")
    route = httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(200, json={"transcriptions": []})
    )
    KawaClient(api_key="explicit-key", api_url=BASE_URL).list_jobs()
    assert route.calls.last.request.headers["authorization"] == "Bearer explicit-key"


def test_falls_back_to_env_var(monkeypatch, httpx2_mock):
    monkeypatch.setenv("MAKIMOTO_API_KEY", "env-key")
    route = httpx2_mock.get(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(200, json={"transcriptions": []})
    )
    KawaClient(api_url=BASE_URL).list_jobs()
    assert route.calls.last.request.headers["authorization"] == "Bearer env-key"


def test_raises_when_no_credential_available(monkeypatch):
    monkeypatch.delenv("MAKIMOTO_API_KEY", raising=False)
    client = KawaClient(api_url=BASE_URL)
    with pytest.raises(ValueError):
        client.list_jobs()


# -- create_transcription: files over 4 MB go through a presigned upload ------ #

UPLOAD = {
    "upload_id": "up-1",
    "upload": {
        "url": "https://storage.example.com/upload",
        "fields": {
            "key": "up-1.mp3",
            "Content-Type": "audio/mpeg",
            "Policy": "p",
        },
    },
    "expires_at": "2026-10-28T10:15:00.000Z",
    "max_bytes": 15728640,
}
STORAGE_URL = UPLOAD["upload"]["url"]
TOO_BIG = "Your proposed upload exceeds the maximum allowed size"


def audio_of_size(tmp_path, size, name="long.mp3"):
    audio_file = tmp_path / name
    audio_file.write_bytes(b"\0" * size)
    return audio_file


def mock_upload(httpx2_mock, storage_response=None):
    uploads = httpx2_mock.post(f"{BASE_URL}/v1/uploads").mock(
        return_value=httpx.Response(201, json=UPLOAD)
    )
    storage = httpx2_mock.post(STORAGE_URL).mock(
        return_value=storage_response or httpx.Response(204)
    )
    return uploads, storage


def test_create_transcription_uploads_a_large_file_to_storage(httpx2_mock, tmp_path):
    uploads, storage = mock_upload(httpx2_mock)
    create = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json={"job_id": "new-job", "status": "queued"})
    )

    job = make_client().create_transcription(
        audio_of_size(tmp_path, MULTIPART_MAX_BYTES + 1),
        language=" en ",
        metadata={"source": "test"},
    )

    assert job.job_id == "new-job"
    assert json.loads(uploads.calls.last.request.content) == {
        "filename": "long.mp3",
        "content_type": "audio/mpeg",
    }
    assert storage.called
    assert json.loads(create.calls.last.request.content) == {
        "upload_id": "up-1",
        "language": "en",
        "metadata": {"source": "test"},
    }


def test_storage_gets_the_signed_fields_first_and_no_api_key(httpx2_mock, tmp_path):
    _, storage = mock_upload(httpx2_mock)
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json={"job_id": "new-job", "status": "queued"})
    )

    make_client().create_transcription(audio_of_size(tmp_path, MULTIPART_MAX_BYTES + 1))

    request = storage.calls.last.request
    assert "authorization" not in request.headers
    sent = request.content
    positions = [
        sent.index(f'name="{n}"'.encode())
        for n in ("key", "Content-Type", "Policy", "file")
    ]
    assert positions == sorted(positions)


def test_a_file_at_the_threshold_is_still_sent_directly(httpx2_mock, tmp_path):
    create = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json={"job_id": "new-job", "status": "queued"})
    )

    make_client().create_transcription(audio_of_size(tmp_path, MULTIPART_MAX_BYTES))

    assert b'name="file"' in create.calls.last.request.content


def test_storage_refusal_raises_with_its_reason_and_creates_no_job(
    httpx2_mock, tmp_path
):
    refusal = httpx.Response(
        400,
        text=f"<Error><Code>EntityTooLarge</Code><Message>{TOO_BIG}</Message></Error>",
    )
    mock_upload(httpx2_mock, storage_response=refusal)

    with pytest.raises(KawaError) as exc_info:
        make_client().create_transcription(
            audio_of_size(tmp_path, MULTIPART_MAX_BYTES + 1)
        )

    assert exc_info.value.status_code == 400
    assert str(exc_info.value) == f"Upload to storage failed: {TOO_BIG}"
    assert exc_info.value.body["error"]["code"] == "EntityTooLarge"


def test_an_upload_the_api_refuses_never_reaches_storage(httpx2_mock, tmp_path):
    httpx2_mock.post(f"{BASE_URL}/v1/uploads").mock(
        return_value=httpx.Response(
            429,
            json={"error": {"code": "TOO_MANY_OPEN_UPLOADS", "message": "Too many."}},
        )
    )

    with pytest.raises(KawaError) as exc_info:
        make_client().create_transcription(
            audio_of_size(tmp_path, MULTIPART_MAX_BYTES + 1)
        )

    assert exc_info.value.status_code == 429


def test_storage_gets_no_session_default_headers(httpx2_mock, tmp_path):
    _, storage = mock_upload(httpx2_mock)
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json={"job_id": "new-job", "status": "queued"})
    )
    session = httpx2.Client(
        headers={"Authorization": "Bearer session-default", "X-Extra": "1"}
    )

    make_client(session=session).create_transcription(
        audio_of_size(tmp_path, MULTIPART_MAX_BYTES + 1)
    )

    headers = storage.calls.last.request.headers
    assert "authorization" not in headers
    assert "x-extra" not in headers


def test_file_part_has_the_signed_content_type(httpx2_mock, tmp_path):
    _, storage = mock_upload(httpx2_mock)
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json={"job_id": "new-job", "status": "queued"})
    )

    make_client().create_transcription(audio_of_size(tmp_path, MULTIPART_MAX_BYTES + 1))

    sent = storage.calls.last.request.content
    file_part = sent[sent.index(b'name="file"') :]
    assert b"Content-Type: audio/mpeg" in file_part[:200]


def test_a_file_over_the_upload_limit_is_refused_before_storage(httpx2_mock, tmp_path):
    small_limit = {**UPLOAD, "max_bytes": MULTIPART_MAX_BYTES + 1}
    httpx2_mock.post(f"{BASE_URL}/v1/uploads").mock(
        return_value=httpx.Response(201, json=small_limit)
    )

    with pytest.raises(ValueError, match=r"over the .*-byte upload limit"):
        make_client().create_transcription(
            audio_of_size(tmp_path, MULTIPART_MAX_BYTES + 2)
        )


def test_a_malformed_upload_response_raises_validation_error(httpx2_mock, tmp_path):
    httpx2_mock.post(f"{BASE_URL}/v1/uploads").mock(
        return_value=httpx.Response(201, json={"unexpected": True})
    )

    with pytest.raises(KawaValidationError):
        make_client().create_transcription(
            audio_of_size(tmp_path, MULTIPART_MAX_BYTES + 1)
        )


def test_storage_error_message_is_unescaped(httpx2_mock, tmp_path):
    refusal = httpx.Response(
        403, text="<Error><Code>AccessDenied</Code><Message>A &amp; B</Message></Error>"
    )
    mock_upload(httpx2_mock, storage_response=refusal)

    with pytest.raises(KawaError, match="Upload to storage failed: A & B"):
        make_client().create_transcription(
            audio_of_size(tmp_path, MULTIPART_MAX_BYTES + 1)
        )


# -- create_transcription: a fixed content type per audio format --------------------- #

CONTENT_TYPES = [
    ("call.mp3", "audio/mpeg"),
    ("call.wav", "audio/wav"),
    ("call.m4a", "audio/mp4"),
    ("call.flac", "audio/flac"),
    ("call.M4A", "audio/mp4"),
    ("call.ogg", "application/octet-stream"),
]


@pytest.mark.parametrize(("name", "content_type"), CONTENT_TYPES)
def test_a_direct_upload_sends_the_formats_content_type(
    httpx2_mock, tmp_path, name, content_type
):
    create = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json={"job_id": "new-job", "status": "queued"})
    )

    make_client().create_transcription(audio_of_size(tmp_path, 16, name))

    sent = create.calls.last.request.content
    file_headers = sent[sent.index(b'name="file"') :].split(b"\r\n\r\n", 1)[0]
    assert file_headers.endswith(f"\r\nContent-Type: {content_type}".encode())


@pytest.mark.parametrize(("name", "content_type"), CONTENT_TYPES)
def test_a_presigned_upload_asks_for_the_formats_content_type(
    httpx2_mock, tmp_path, name, content_type
):
    uploads, _ = mock_upload(httpx2_mock)
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json={"job_id": "new-job", "status": "queued"})
    )

    make_client().create_transcription(
        audio_of_size(tmp_path, MULTIPART_MAX_BYTES + 1, name)
    )

    assert json.loads(uploads.calls.last.request.content) == {
        "filename": name,
        "content_type": content_type,
    }


# -- idempotency_key: a submission that's safe to repeat ----------------------------- #


def test_a_direct_upload_sends_the_idempotency_key(httpx2_mock, tmp_path):
    create = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json=QUEUED)
    )

    make_client().create_transcription(
        audio_of_size(tmp_path, 16), idempotency_key="key-1"
    )

    assert create.calls.last.request.headers["idempotency-key"] == "key-1"


def test_a_presigned_upload_sends_the_idempotency_key_only_to_create_the_job(
    httpx2_mock, tmp_path
):
    uploads, storage = mock_upload(httpx2_mock)
    create = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json=QUEUED)
    )

    make_client().create_transcription(
        audio_of_size(tmp_path, MULTIPART_MAX_BYTES + 1), idempotency_key="key-1"
    )

    assert create.calls.last.request.headers["idempotency-key"] == "key-1"
    assert "idempotency-key" not in uploads.calls.last.request.headers
    assert "idempotency-key" not in storage.calls.last.request.headers


def test_create_transcription_from_url_sends_the_idempotency_key(httpx2_mock):
    create = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json=QUEUED)
    )

    make_client().create_transcription_from_url(AUDIO_URL, idempotency_key="key-1")

    assert create.calls.last.request.headers["idempotency-key"] == "key-1"


@pytest.mark.parametrize(
    "size", [16, MULTIPART_MAX_BYTES + 1], ids=["direct", "presigned"]
)
def test_create_transcription_sends_no_idempotency_key_unless_given(
    httpx2_mock, tmp_path, size
):
    if size > MULTIPART_MAX_BYTES:
        mock_upload(httpx2_mock)
    create = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json=QUEUED)
    )

    make_client().create_transcription(audio_of_size(tmp_path, size))

    assert "idempotency-key" not in create.calls.last.request.headers


def test_create_transcription_from_url_sends_no_idempotency_key_unless_given(
    httpx2_mock,
):
    create = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json=QUEUED)
    )

    make_client().create_transcription_from_url(AUDIO_URL)

    assert "idempotency-key" not in create.calls.last.request.headers


def test_a_repeated_idempotency_key_returns_the_first_job_with_a_200(
    httpx2_mock, tmp_path
):
    first_job = {**QUEUED, "job_id": "first-job", "status": "failed"}
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(200, json=first_job)
    )
    client = make_client()

    job = client.create_transcription(
        audio_of_size(tmp_path, 16), idempotency_key="key-1"
    )

    assert (job.job_id, job.status) == ("first-job", "failed")
    assert client.last_status == 200


# -- poll: time limit, backoff and temporary errors ---------------------------------- #


@pytest.fixture
def clock(monkeypatch):
    """Fake time: sleeping moves the clock on instead of waiting."""
    state = {"now": 0.0, "sleeps": []}

    def fake_sleep(seconds):
        state["sleeps"].append(seconds)
        state["now"] += seconds

    monkeypatch.setattr("makimoto.kawa._base._now", lambda: state["now"])
    monkeypatch.setattr("makimoto.kawa.client.sleep", fake_sleep)
    return state


def processing():
    return httpx.Response(200, json={"job_id": "abc", "status": "processing"})


def succeeded():
    return httpx.Response(200, json={"job_id": "abc", "status": "succeeded"})


def test_poll_waits_longer_between_checks_up_to_15_seconds(httpx2_mock, clock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(return_value=processing())
    updates = list(make_client().poll("abc", timeout=60))
    assert clock["sleeps"] == [2, 3, 4.5, 6.75, 10.125, 15, 15, 3.625]
    assert clock["now"] == 60
    assert len(updates) == 9


def test_poll_gives_up_at_the_time_limit_with_a_warning(httpx2_mock, clock, caplog):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(return_value=processing())
    with caplog.at_level(logging.WARNING, logger="makimoto.kawa.client"):
        updates = list(make_client().poll("abc", timeout=30))
    assert not updates[-1].is_terminal
    assert clock["now"] == 30
    assert "after 30 s" in caplog.records[0].message


def test_transcribe_waits_20_minutes_by_default_then_raises_with_the_job_id(
    httpx2_mock, clock, tmp_path
):
    audio_file = tmp_path / "call.mp3"
    audio_file.write_bytes(b"fake audio bytes")
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json={"job_id": "abc", "status": "queued"})
    )
    route = httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=processing()
    )
    with pytest.raises(KawaTimeoutError) as raised:
        make_client().transcribe(audio_file)
    assert isinstance(raised.value, TimeoutError)
    assert raised.value.job_id == "abc"
    assert raised.value.last_job.status == "processing"
    assert raised.value.waited == 1200
    assert route.call_count < 100


def test_poll_retries_a_429_after_its_retry_after(httpx2_mock, clock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "7"}, json={}),
            succeeded(),
        ]
    )
    updates = list(make_client().poll("abc"))
    assert clock["sleeps"] == [7]
    assert updates[-1].status == "succeeded"


def test_poll_retries_a_5xx_and_a_network_error(httpx2_mock, clock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        side_effect=[
            httpx2.ConnectError("connection reset"),
            httpx.Response(503, json={}),
            succeeded(),
        ]
    )
    updates = list(make_client().poll("abc"))
    assert clock["sleeps"] == [2, 3]
    assert [u.status for u in updates] == ["succeeded"]


def test_poll_raises_an_error_that_is_not_temporary_at_once(httpx2_mock, clock):
    route = httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(404, json={"error": {"code": "JOB_NOT_FOUND"}})
    )
    with pytest.raises(KawaError) as raised:
        list(make_client().poll("abc"))
    assert raised.value.status_code == 404
    assert route.call_count == 1
    assert clock["sleeps"] == []


def test_poll_raises_a_temporary_error_that_outlasts_the_time_limit(httpx2_mock, clock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(503, json={})
    )
    with pytest.raises(KawaError) as raised:
        list(make_client().poll("abc", timeout=10))
    assert raised.value.status_code == 503
    assert clock["sleeps"] == [2, 3, 4.5, 0.5]
    assert clock["now"] == 10


def test_poll_keeps_a_fixed_wait_when_max_interval_equals_interval(httpx2_mock, clock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(return_value=processing())
    list(make_client().poll("abc", interval=5, max_interval=5))
    assert set(clock["sleeps"]) == {5}


def test_poll_keeps_a_fixed_wait_for_callers_who_pass_max_attempts(httpx2_mock, clock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(return_value=processing())
    updates = list(make_client().poll("abc", max_attempts=4))
    assert clock["sleeps"] == [2, 2, 2]
    assert len(updates) == 4


def test_poll_counts_failed_checks_towards_max_attempts(httpx2_mock, clock):
    route = httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(503, json={})
    )
    with pytest.raises(KawaError):
        list(make_client().poll("abc", max_attempts=3))
    assert route.call_count == 3


def test_poll_makes_no_checks_when_max_attempts_is_zero(httpx2_mock, clock):
    # No route is mocked, so any request would fail the test.
    assert list(make_client().poll("abc", max_attempts=0)) == []


def test_poll_keeps_the_backoff_when_retry_after_is_zero(httpx2_mock, clock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "0"}, json={}),
            succeeded(),
        ]
    )
    list(make_client().poll("abc"))
    assert clock["sleeps"] == [2]


def test_poll_does_not_retry_a_501(httpx2_mock, clock):
    route = httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(501, json={})
    )
    with pytest.raises(KawaError):
        list(make_client().poll("abc"))
    assert route.call_count == 1


def test_transcribe_raises_timeout_when_a_retry_after_runs_past_the_limit(
    httpx2_mock, clock, tmp_path
):
    audio_file = tmp_path / "call.mp3"
    audio_file.write_bytes(b"fake audio bytes")
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json={"job_id": "abc", "status": "queued"})
    )
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=httpx.Response(429, headers={"Retry-After": "60"}, json={})
    )
    with pytest.raises(KawaTimeoutError) as raised:
        make_client().transcribe(audio_file, timeout=50)
    assert clock["sleeps"] == [50]
    assert raised.value.job_id == "abc"
    assert raised.value.last_job.status == "queued"
    assert isinstance(raised.value.__cause__, KawaError)


def test_timeout_error_survives_pickling():
    from makimoto.kawa import Job

    error = KawaTimeoutError("abc", Job(job_id="abc", status="processing"), 1200.0)
    copy = pickle.loads(pickle.dumps(error))
    assert (copy.job_id, copy.last_job.status, copy.waited) == (
        "abc",
        "processing",
        1200.0,
    )


@pytest.mark.parametrize(
    "error",
    [
        TranscriptionExpiredError(410, EXPIRED_BODY, f"{BASE_URL}/v1/tag", {"a": "b"}),
        KawaError(500, {"raw": "<html>"}, f"{BASE_URL}/v1/tag"),
        KawaValidationError(
            200, {}, f"{BASE_URL}/v1/tag", ValueError("bad"), {"a": "b"}
        ),
    ],
    ids=["transcription_expired", "kawa_error", "validation_error"],
)
def test_api_errors_survive_pickling(error):
    copy = pickle.loads(pickle.dumps(error))
    assert type(copy) is type(error)
    assert (copy.status_code, copy.body, copy.url, copy.headers, copy.code) == (
        error.status_code,
        error.body,
        error.url,
        error.headers,
        error.code,
    )
    assert str(copy) == str(error)


def test_poll_uses_the_backoff_when_retry_after_is_a_date(httpx2_mock, clock):
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        side_effect=[
            httpx.Response(
                503, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, json={}
            ),
            succeeded(),
        ]
    )
    list(make_client().poll("abc"))
    assert clock["sleeps"] == [2]


def test_transcribe_raises_kawa_error_for_a_non_temporary_error_mid_poll(
    httpx2_mock, clock, tmp_path
):
    audio_file = tmp_path / "call.mp3"
    audio_file.write_bytes(b"fake audio bytes")
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(202, json={"job_id": "abc", "status": "queued"})
    )
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        side_effect=[processing(), httpx.Response(401, json={})]
    )
    with pytest.raises(KawaError) as raised:
        make_client().transcribe(audio_file)
    assert raised.value.status_code == 401
    assert not isinstance(raised.value, TimeoutError)


# -- transcribe: the submission is retried under one idempotency key ----------------- #

TOO_MANY_JOBS = {"error": {"code": "TOO_MANY_JOBS", "message": "Too many jobs."}}
QUOTA_EXCEEDED = {"error": {"code": "QUOTA_EXCEEDED", "message": "Quota exceeded."}}
INVALID_KEY = {"error": {"code": "INVALID_IDEMPOTENCY_KEY", "message": "Bad key."}}


def accepted():
    return httpx.Response(202, json={"job_id": "abc", "status": "queued"})


def keys_sent(route):
    return [call.request.headers.get("idempotency-key") for call in route.calls]


def test_transcribe_retries_its_submission_under_one_generated_key(
    httpx2_mock, clock, tmp_path
):
    create = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        side_effect=[
            httpx2.ReadTimeout("response lost"),
            httpx.Response(503, json={}),
            accepted(),
        ]
    )
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(return_value=succeeded())

    job = make_client().transcribe(audio_of_size(tmp_path, 16))

    assert job.status == "succeeded"
    first, *retries = keys_sent(create)
    assert first
    assert retries == [first, first]


def test_transcribe_generates_a_new_key_for_each_call(httpx2_mock, clock, tmp_path):
    create = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=accepted()
    )
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(return_value=succeeded())
    client = make_client()

    client.transcribe(audio_of_size(tmp_path, 16))
    client.transcribe(audio_of_size(tmp_path, 16))

    first, second = keys_sent(create)
    assert first != second


def test_transcribe_sends_the_callers_idempotency_key(httpx2_mock, clock, tmp_path):
    create = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        side_effect=[httpx.Response(503, json={}), accepted()]
    )
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(return_value=succeeded())

    make_client().transcribe(audio_of_size(tmp_path, 16), idempotency_key="my-key")

    assert keys_sent(create) == ["my-key", "my-key"]


def test_transcribe_retries_a_too_many_jobs_429_after_its_retry_after(
    httpx2_mock, clock, tmp_path
):
    create = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "30"}, json=TOO_MANY_JOBS),
            accepted(),
        ]
    )
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(return_value=succeeded())

    job = make_client().transcribe(audio_of_size(tmp_path, 16))

    assert job.status == "succeeded"
    assert create.call_count == 2
    assert clock["sleeps"] == [30]


@pytest.mark.parametrize(
    ("status", "body"),
    [(429, QUOTA_EXCEEDED), (400, INVALID_KEY)],
    ids=["quota-exceeded", "bad-request"],
)
def test_transcribe_does_not_retry_a_submission_that_cannot_succeed(
    httpx2_mock, clock, tmp_path, status, body
):
    create = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(status, json=body)
    )

    with pytest.raises(KawaError) as raised:
        make_client().transcribe(audio_of_size(tmp_path, 16))

    assert raised.value.code == body["error"]["code"]
    assert create.call_count == 1
    assert clock["sleeps"] == []


def test_transcribe_spends_one_time_limit_on_submitting_and_polling(
    httpx2_mock, clock, tmp_path
):
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        side_effect=[
            httpx.Response(503, json={}),
            httpx.Response(503, json={}),
            accepted(),
        ]
    )
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(return_value=processing())

    with pytest.raises(KawaTimeoutError) as raised:
        make_client().transcribe(audio_of_size(tmp_path, 16), timeout=10)

    assert raised.value.job_id == "abc"
    assert clock["now"] == 10


def test_transcribe_counts_failed_submissions_towards_max_attempts(
    httpx2_mock, clock, tmp_path
):
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        side_effect=[httpx.Response(503, json={}), accepted()]
    )
    checks = httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(
        return_value=processing()
    )

    with pytest.raises(KawaTimeoutError):
        make_client().transcribe(audio_of_size(tmp_path, 16), max_attempts=3)

    assert checks.call_count == 2


def test_transcribe_raises_a_submission_error_that_outlasts_the_time_limit(
    httpx2_mock, clock, tmp_path
):
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        return_value=httpx.Response(503, json={})
    )

    with pytest.raises(KawaError) as raised:
        make_client().transcribe(audio_of_size(tmp_path, 16), timeout=10)

    assert raised.value.status_code == 503
    assert clock["now"] == 10


def test_transcribe_retries_a_large_files_submission_without_uploading_it_again(
    httpx2_mock, clock, tmp_path
):
    uploads, storage = mock_upload(httpx2_mock)
    create = httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "30"}, json=TOO_MANY_JOBS),
            accepted(),
        ]
    )
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(return_value=succeeded())

    job = make_client().transcribe(audio_of_size(tmp_path, MULTIPART_MAX_BYTES + 1))

    assert job.status == "succeeded"
    assert (uploads.call_count, storage.call_count, create.call_count) == (1, 1, 2)


def test_transcribe_retries_an_upload_that_fails_to_start(httpx2_mock, clock, tmp_path):
    uploads = httpx2_mock.post(f"{BASE_URL}/v1/uploads").mock(
        side_effect=[httpx.Response(503, json={}), httpx.Response(201, json=UPLOAD)]
    )
    httpx2_mock.post(STORAGE_URL).mock(return_value=httpx.Response(204))
    httpx2_mock.post(f"{BASE_URL}/v1/transcriptions").mock(return_value=accepted())
    httpx2_mock.get(f"{BASE_URL}/v1/transcriptions/abc").mock(return_value=succeeded())

    job = make_client().transcribe(audio_of_size(tmp_path, MULTIPART_MAX_BYTES + 1))

    assert job.status == "succeeded"
    assert uploads.call_count == 2


# -- redact: synchronous, retried only while detection is busy ----------------------- #

REDACTED_BY_JOB = {
    "redaction_id": "8f14e45f-ceea-4e67-9a3b-1c2d3e4f5a6b",
    "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
    "redacted_text": "Agent: And your name?\nSpeaker 1: [PERSON], NRIC [NRIC].",
    "entities": [
        {"type": "PERSON", "start": 33, "end": 45, "score": 0.85},
        {"type": "NRIC", "start": 52, "end": 61, "score": 0.5},
    ],
    "segments": [
        {
            "time_start": 0.0,
            "time_end": 1.4,
            "speaker_id": 0,
            "speaker_alias": "Agent",
            "text": "And your name?",
        },
        {
            "time_start": 1.9,
            "time_end": 4.6,
            "speaker_id": 1,
            "speaker_alias": "",
            "text": "[PERSON], NRIC [NRIC].",
        },
    ],
    "requestId": "req-1",
}

REDACTED_TEXT = {
    "redaction_id": "8f14e45f-ceea-4e67-9a3b-1c2d3e4f5a6b",
    "trace_id": None,
    "redacted_text": "  Customer: [PERSON] here.\n",
    "entities": [{"type": "PERSON", "start": 12, "end": 24, "score": 0.9}],
    "requestId": "req-1",
}


def redaction_error(status, code):
    return httpx.Response(
        status,
        json={
            "error": {
                "code": code,
                "message": "Redaction failed.",
                "details": {"redaction_id": "11111111-1111-1111-1111-111111111111"},
            },
            "requestId": "req-1",
        },
    )


def test_redact_by_job_id_returns_the_redacted_segments(httpx2_mock):
    route = httpx2_mock.post(f"{BASE_URL}/v1/redact").mock(
        return_value=httpx.Response(200, json=REDACTED_BY_JOB)
    )

    result = make_client().redact("transcription-1")

    assert json.loads(route.calls.last.request.content) == {
        "transcription_job_id": "transcription-1"
    }
    assert result.redaction_id == "8f14e45f-ceea-4e67-9a3b-1c2d3e4f5a6b"
    assert result.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert result.redacted_text.endswith("[PERSON], NRIC [NRIC].")
    assert result.entities == [
        RedactedEntity(type="PERSON", start=33, end=45, score=0.85),
        RedactedEntity(type="NRIC", start=52, end=61, score=0.5),
    ]
    assert result.segments == [
        Segment(
            time_start=0.0,
            time_end=1.4,
            speaker_id=0,
            speaker_alias="Agent",
            text="And your name?",
        ),
        Segment(
            time_start=1.9,
            time_end=4.6,
            speaker_id=1,
            speaker_alias="Speaker 1",
            text="[PERSON], NRIC [NRIC].",
        ),
    ]


def test_redact_sends_transcript_text_untrimmed(httpx2_mock):
    route = httpx2_mock.post(f"{BASE_URL}/v1/redact").mock(
        return_value=httpx.Response(200, json=REDACTED_TEXT)
    )
    text = "  Customer: Tay Wei Ming here.\n"

    result = make_client().redact(transcript_text=text)

    assert json.loads(route.calls.last.request.content) == {"transcript_text": text}
    assert result.redacted_text == "  Customer: [PERSON] here.\n"
    assert result.trace_id is None
    assert text[12:24] == "Tay Wei Ming"
    assert result.entities[0].start == 12
    assert result.segments == []


def test_redact_retries_while_detection_is_busy(httpx2_mock, clock):
    route = httpx2_mock.post(f"{BASE_URL}/v1/redact").mock(
        side_effect=[
            redaction_error(503, "REDACTION_BUSY"),
            redaction_error(503, "REDACTION_BUSY"),
            httpx.Response(200, json=REDACTED_TEXT),
        ]
    )

    result = make_client().redact(transcript_text="  Customer: Tay Wei Ming here.\n")

    assert result.redacted_text == "  Customer: [PERSON] here.\n"
    assert route.call_count == 3
    assert clock["sleeps"] == [1, 1.5]


def test_redact_raises_when_detection_stays_busy_for_a_minute(httpx2_mock, clock):
    httpx2_mock.post(f"{BASE_URL}/v1/redact").mock(
        return_value=redaction_error(503, "REDACTION_BUSY")
    )

    with pytest.raises(KawaError) as raised:
        make_client().redact(transcript_text="Tay Wei Ming")

    assert raised.value.status_code == 503
    assert raised.value.code == "REDACTION_BUSY"
    assert clock["now"] == 60


@pytest.mark.parametrize(
    "outcome",
    [redaction_error(502, "REDACTION_FAILED"), httpx2.ConnectError("connection reset")],
    ids=["redaction-failed", "network-error"],
)
def test_redact_does_not_retry_another_failure(httpx2_mock, clock, outcome):
    route = httpx2_mock.post(f"{BASE_URL}/v1/redact").mock(side_effect=[outcome])

    with pytest.raises((KawaError, httpx2.TransportError)):
        make_client().redact(transcript_text="Tay Wei Ming")

    assert route.call_count == 1
    assert clock["sleeps"] == []


# -- redaction records: list, get and delete ----------------------------------------- #

SUCCEEDED_RECORD = {
    "redaction_id": "8f14e45f-ceea-4e67-9a3b-1c2d3e4f5a6b",
    "source": "transcription",
    "transcription_job_id": "3c6e0b8a-7d2f-4b1e-9a5c-2f8d1e4b7a90",
    "status": "succeeded",
    "chars": 61,
    "entity_counts": {"PERSON": 1, "NRIC": 1},
    "error": None,
    "duration_ms": 412,
    "request_id": "req-1",
    "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
    "created_at": "2026-11-30T08:15:00.000Z",
}

FAILED_RECORD = {
    "redaction_id": "11111111-1111-1111-1111-111111111111",
    "source": None,
    "transcription_job_id": None,
    "status": "failed",
    "chars": None,
    "entity_counts": None,
    "error": {
        "code": "MISSING_TRANSCRIPT_SOURCE",
        "message": "Provide exactly one of transcription_job_id or transcript_text.",
    },
    "duration_ms": 3,
    "request_id": "req-2",
    "trace_id": None,
    "created_at": "2026-11-30T08:10:00.000Z",
}

REDACTION_FILTERS = {
    "status": "failed",
    "source": "text",
    "created_after": "2026-11-01T00:00:00Z",
    "redaction_id": "11111111-1111-1111-1111-111111111111",
}


def test_list_redactions_sends_pagination_and_filters(httpx2_mock):
    route = httpx2_mock.get(f"{BASE_URL}/v1/redactions").mock(
        return_value=httpx.Response(
            200, json={"redactions": [], "next_cursor": None, "total": 0}
        )
    )

    make_client().list_redactions(limit=5, cursor="prev-cursor", **REDACTION_FILTERS)

    assert dict(route.calls.last.request.url.params) == {
        "limit": "5",
        "cursor": "prev-cursor",
        **REDACTION_FILTERS,
    }


def test_list_redactions_parses_succeeded_failed_and_expired_records(httpx2_mock):
    httpx2_mock.get(f"{BASE_URL}/v1/redactions").mock(
        return_value=httpx.Response(
            200,
            json={
                "redactions": [
                    {**SUCCEEDED_RECORD, "content_expired": True},
                    FAILED_RECORD,
                ],
                "next_cursor": "page-2",
                "total": 7,
                "requestId": "req-3",
            },
        )
    )

    page = make_client().list_redactions()

    assert (page.next_cursor, page.total) == ("page-2", 7)
    succeeded, failed = page.redactions
    assert succeeded.redaction_id == "8f14e45f-ceea-4e67-9a3b-1c2d3e4f5a6b"
    assert succeeded.source == "transcription"
    assert succeeded.transcription_job_id == "3c6e0b8a-7d2f-4b1e-9a5c-2f8d1e4b7a90"
    assert succeeded.status == "succeeded"
    assert succeeded.chars == 61
    assert succeeded.entity_counts == {"PERSON": 1, "NRIC": 1}
    assert succeeded.content_expired is True
    assert succeeded.error is None
    assert succeeded.duration_ms == 412
    assert succeeded.request_id == "req-1"
    assert succeeded.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert succeeded.created_at == "2026-11-30T08:15:00.000Z"
    assert failed.status == "failed"
    assert failed.error == JobError(
        code="MISSING_TRANSCRIPT_SOURCE",
        message="Provide exactly one of transcription_job_id or transcript_text.",
    )
    assert failed.source is None
    assert failed.transcription_job_id is None
    assert failed.chars is None
    assert failed.entity_counts is None
    assert failed.trace_id is None
    assert failed.content_expired is False


def test_iter_redactions_walks_every_page_with_the_same_filters(httpx2_mock):
    route = httpx2_mock.get(f"{BASE_URL}/v1/redactions").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "redactions": [SUCCEEDED_RECORD],
                    "next_cursor": "page-2",
                    "total": 2,
                },
            ),
            httpx.Response(
                200,
                json={"redactions": [FAILED_RECORD], "next_cursor": None, "total": 2},
            ),
        ]
    )

    records = list(make_client().iter_redactions(page_size=1, **REDACTION_FILTERS))

    assert [r.redaction_id for r in records] == [
        "8f14e45f-ceea-4e67-9a3b-1c2d3e4f5a6b",
        "11111111-1111-1111-1111-111111111111",
    ]
    first, second = (dict(call.request.url.params) for call in route.calls)
    assert first == {"limit": "1", **REDACTION_FILTERS}
    assert second == {"limit": "1", "cursor": "page-2", **REDACTION_FILTERS}


def test_get_redaction_returns_the_redacted_output(httpx2_mock):
    httpx2_mock.get(
        f"{BASE_URL}/v1/redactions/8f14e45f-ceea-4e67-9a3b-1c2d3e4f5a6b"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                **SUCCEEDED_RECORD,
                "redacted_text": REDACTED_BY_JOB["redacted_text"],
                "redacted_segments": REDACTED_BY_JOB["segments"],
                "requestId": "req-4",
            },
        )
    )

    detail = make_client().get_redaction("8f14e45f-ceea-4e67-9a3b-1c2d3e4f5a6b")

    assert detail.status == "succeeded"
    assert detail.content_expired is False
    assert detail.entity_counts == {"PERSON": 1, "NRIC": 1}
    assert (
        detail.redacted_text
        == "Agent: And your name?\nSpeaker 1: [PERSON], NRIC [NRIC]."
    )
    assert detail.redacted_segments is not None
    assert detail.redacted_segments[1] == Segment(
        time_start=1.9,
        time_end=4.6,
        speaker_id=1,
        speaker_alias="Speaker 1",
        text="[PERSON], NRIC [NRIC].",
    )


def test_get_redaction_has_no_output_once_expired(httpx2_mock):
    httpx2_mock.get(
        f"{BASE_URL}/v1/redactions/8f14e45f-ceea-4e67-9a3b-1c2d3e4f5a6b"
    ).mock(
        return_value=httpx.Response(
            200,
            json={
                **SUCCEEDED_RECORD,
                "content_expired": True,
                "redacted_text": None,
                "redacted_segments": None,
            },
        )
    )

    detail = make_client().get_redaction("8f14e45f-ceea-4e67-9a3b-1c2d3e4f5a6b")

    assert detail.content_expired is True
    assert detail.redacted_text is None
    assert detail.redacted_segments is None


def test_delete_redaction_sends_a_delete(httpx2_mock):
    route = httpx2_mock.delete(
        f"{BASE_URL}/v1/redactions/8f14e45f-ceea-4e67-9a3b-1c2d3e4f5a6b"
    ).mock(return_value=httpx.Response(202, json={"requestId": "req-5"}))

    result = make_client().delete_redaction("8f14e45f-ceea-4e67-9a3b-1c2d3e4f5a6b")

    assert result is None
    assert route.call_count == 1
