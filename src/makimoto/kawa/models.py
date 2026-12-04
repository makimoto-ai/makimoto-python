from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

#: A job's lifecycle ends here; `Job.is_terminal` checks membership in this set.
TERMINAL_STATUSES = {"succeeded", "failed"}


class AudioBasicAuth(BaseModel):
    """HTTP Basic sign-in for the host of an ``audio_url``. Frozen.

    Pass it as ``audio_auth`` to `KawaClient.create_transcription_from_url()`.
    The API holds it encrypted until the fetch and never stores it with the
    job. ``password`` is left out of ``repr()`` and ``str()``, so logging the
    object doesn't leak it.

    Attributes:
        type (Literal["basic"]): Always ``"basic"``.
        username (str): The user name, with no colon or control characters.
        password (str): The password, with no control characters.
    """

    model_config = ConfigDict(frozen=True)

    type: Literal["basic"] = "basic"
    username: str
    password: str = Field(repr=False)


class AudioBearerAuth(BaseModel):
    """Bearer-token sign-in for the host of an ``audio_url``. Frozen.

    Pass it as ``audio_auth`` to `KawaClient.create_transcription_from_url()`.
    The API holds it encrypted until the fetch and never stores it with the
    job. ``token`` is left out of ``repr()`` and ``str()``, so logging the
    object doesn't leak it.

    Attributes:
        type (Literal["bearer"]): Always ``"bearer"``.
        token (str): The token, in visible ASCII characters.
    """

    model_config = ConfigDict(frozen=True)

    type: Literal["bearer"] = "bearer"
    token: str = Field(repr=False)


#: How to sign in to the host of an ``audio_url``.
AudioAuth = AudioBasicAuth | AudioBearerAuth


class Segment(BaseModel):
    """One speaker-attributed slice of the transcript. Frozen.

    If the API omits ``speaker_alias``, a ``speaker_id``-based default is
    filled in before validation (``"Speaker 0"``, etc.)

    Attributes:
        text (str): The segment's transcribed text.
        time_start (float): Start time of the segment, in seconds.
        time_end (float): End time of the segment, in seconds.
        speaker_id (int): Numeric identifier of the speaker.
        speaker_alias (str): Human-readable speaker label, e.g. ``"Speaker 0"``.
    """

    model_config = ConfigDict(frozen=True)

    text: str = ""
    time_start: float = 0.0
    time_end: float = 0.0
    speaker_id: int = 0
    speaker_alias: str = ""

    @model_validator(mode="before")
    @classmethod
    def _default_speaker_alias(cls, data: Any) -> Any:
        """Fill in a ``speaker_id``-based ``speaker_alias`` if one is missing.

        Args:
            data (Any): The raw input being validated into this model.

        Returns:
            Any: ``data``, with ``speaker_alias`` defaulted if it was
                missing and ``data`` is a dict; otherwise unchanged.
        """
        if isinstance(data, dict) and not data.get("speaker_alias"):
            data = {**data, "speaker_alias": f"Speaker {data.get('speaker_id', 0)}"}
        return data


class TranscriptResult(BaseModel):
    """The ``result`` payload returned once a job succeeds. Frozen.

    ``segments`` reads from the API's ``transcript`` key, the Python-facing
    name stays ``segments`` for readability; the wire format doesn't have to
    match the attribute name.

    Attributes:
        language (str | None): Detected or requested language code.
        duration_seconds (float | None): Duration of the recording, in seconds.
        words_count (int | None): Total number of transcribed words.
        segments (list[Segment]): Speaker-attributed slices of the transcript.
    """

    model_config = ConfigDict(frozen=True)

    language: str | None = None
    duration_seconds: float | None = None
    words_count: int | None = None
    segments: list[Segment] = Field(default_factory=list, validation_alias="transcript")

    @property
    def full_text(self) -> str:
        """Every segment's text, joined with a space.

        Returns:
            str: The full transcript text.
        """
        return " ".join(s.text for s in self.segments).strip()


class SummaryResult(BaseModel):
    """The ``result`` payload for a ``summary`` job. Frozen.

    Attributes:
        topic (str | None): Short label for what the call was about, `None`
            if the model produced none.
        summary (str): Prose summary of the conversation.
        meta_data (dict[str, Any] | None): Generation metadata reported by
            the provider (model, batch size, timing), passed through unread.
    """

    model_config = ConfigDict(frozen=True)

    topic: str | None = None
    summary: str = ""
    meta_data: dict[str, Any] | None = None


class TagsResult(BaseModel):
    """The ``result`` payload for a ``tags`` job. Frozen.

    The tag taxonomy is fixed by the service and isn't configurable per
    account.

    Attributes:
        tags (dict[str, list[str]]): Tag category to selected values, e.g.
            ``{"call_reason": ["billing_issue"]}``.
        meta_data (dict[str, Any] | None): Generation metadata reported by
            the provider, passed through unread.
    """

    model_config = ConfigDict(frozen=True)

    tags: dict[str, list[str]] = Field(default_factory=dict)
    meta_data: dict[str, Any] | None = None


class JobError(BaseModel):
    """The ``error`` payload returned once a job fails.

    Attributes:
        code (str): Machine-readable error code.
        message (str): Human-readable error message.
        provider_error (dict[str, Any] | None): Raw error detail from the
            underlying transcription provider, if any.
    """

    code: str
    message: str
    provider_error: dict[str, Any] | None = None


#: Maps a job's `type` to the model its `result` payload validates against;
#: `transcription` is also the fallback for a job with no `type` at all, to
#: keep parsing a plain (pre-`type`) transcription job unchanged.
_RESULT_MODEL_BY_TYPE: dict[str, type[BaseModel]] = {
    "transcription": TranscriptResult,
    "summary": SummaryResult,
    "tags": TagsResult,
}


class Job(BaseModel):
    """A job, in whatever state the API last reported.

    Covers all three job types the API produces: a transcription itself,
    plus a summary or tags job created from one via `KawaClient.create_summary()`
    / `KawaClient.create_tags()`. ``type`` says which, and therefore which
    shape ``result`` takes; ``result`` is only present once ``succeeded``,
    ``error`` only once ``failed``.

    The fields below aren't all present on every response;
    each is only sent by specific endpoints:
    - ``received_at`` only on the response to ``create_transcription()``
        and ``create_transcription_from_url()``;
    - ``content_expired``, ``edited_at``, ``can_revert`` and ``input_text``
        only on ``get_job()``;
    - ``original_filename``, ``language``, ``audio_seconds``, ``created_at``,
        ``flow_run_id`` and ``trace_id`` only on ``list_jobs()``/
        ``iter_jobs()`` entries;
    - ``updated_at`` on both ``get_job()`` and ``list_jobs()``/
        ``iter_jobs()`` entries.

    A job's content is deleted 90 days after upload. ``get_job()`` then
    returns it with ``content_expired`` set to `True` and no ``result`` or
    ``input_text``, even if it ``succeeded``; check ``content_expired``
    before reading ``result``. A list entry doesn't carry the flag, so
    there it stays `False` even for an expired job.

    ``type`` is present on both ``get_job()`` and ``list_jobs()``/
    ``iter_jobs()`` entries, always ``"transcription"``, ``"summary"`` or
    ``"tags"``.

    ``language`` here is the list view's own top-level field (whatever was
    requested at submission), distinct from the detected language on
    ``result.language``, which only exists once a job succeeds.

    Attributes:
        job_id (str): The job's identifier. Poll a summary or tags job by
            its own ``job_id``, not the source transcription's.
        type (str | None): ``"transcription"``, ``"summary"``, or
            ``"tags"``. `None` on a response that predates this field, treated
            the same as ``"transcription"`` for parsing `result`.
        status (str): Current lifecycle status, e.g. ``"queued"``,
            ``"processing"``, ``"succeeded"``, or ``"failed"``.
        source_job_id (str | None): The transcription this job was derived
            from, for a ``summary`` or ``tags`` job. `None` for a
            transcription itself, which has no source.
        result (TranscriptResult | SummaryResult | TagsResult | None): The
            job's result, once ``succeeded``; its shape follows ``type``.
        error (JobError | None): The failure detail, once ``failed``.
        received_at (str | None): Submission timestamp, only on
            `KawaClient.create_transcription()`'s and
            `KawaClient.create_transcription_from_url()`'s response.
        original_filename (str | None): Only on `list_jobs()`/
            `iter_jobs()` entries.
        language (str | None): Requested/submission-time language code, only
            on `list_jobs()`/`iter_jobs()` entries;
            distinct from the detected `result.language`.
        audio_seconds (float | None): Only on `list_jobs()`/
            `iter_jobs()` entries.
        created_at (str | None): Only on `list_jobs()`/
            `iter_jobs()` entries.
        updated_at (str | None): When the job last changed, on `get_job()`
            and on `list_jobs()`/`iter_jobs()` entries.
        content_expired (bool): `True` once the job's content was deleted
            at the end of the 90-day retention period, only on `get_job()`.
            For a summary or tags job the 90 days count from the upload of
            the transcription it was made from. `result` and `input_text`
            are then `None`, even on a ``succeeded`` job; `status`, `type`
            and usage are kept. `False` otherwise, and always `False` on a
            `list_jobs()`/`iter_jobs()` entry.
        edited_at (str | None): When the result was last edited in the
            Makimoto dashboard, only on `get_job()`; `None` if it never was.
        can_revert (bool): `True` when an edited result can be reverted in
            the Makimoto dashboard to the one the job first produced, only
            on `get_job()`.
        input_text (str | None): The exact text a summary or tags job sent
            for processing, only on `get_job()`. `None` for a transcription,
            an older summary or tags job, or once `content_expired`.
        flow_run_id (str | None): The Flow run this job was one step of,
            only on `list_jobs()`/`iter_jobs()` entries; `None` for a
            Playground run or a direct API call.
        trace_id (str | None): W3C trace id of the request that created the
            job, only on `list_jobs()`/`iter_jobs()` entries. Quote it with
            the `job_id` when reporting a problem. `None` for a job created
            before tracing was enabled.
    """

    job_id: str
    type: str | None = None
    status: str = "unknown"
    source_job_id: str | None = None
    result: TranscriptResult | SummaryResult | TagsResult | None = None
    error: JobError | None = None
    received_at: str | None = None
    original_filename: str | None = None
    language: str | None = None
    audio_seconds: float | None = None
    created_at: str | None = None
    updated_at: str | None = None
    content_expired: bool = False
    edited_at: str | None = None
    can_revert: bool = False
    input_text: str | None = None
    flow_run_id: str | None = None
    trace_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _job_id_fallback(cls, data: Any) -> Any:
        """Fall back to an `id` key if `job_id` itself is missing.

        If neither key is present, validation fails, a response with no
        identifiable job id at all is genuinely malformed, not just unusual.

        Args:
            data (Any): The raw input being validated into this model.

        Returns:
            Any: ``data``, with ``job_id`` defaulted from ``id`` if it was
                missing and ``data`` is a dict; otherwise unchanged.
        """
        if isinstance(data, dict) and not data.get("job_id") and data.get("id"):
            data = {**data, "job_id": data["id"]}
        return data

    @model_validator(mode="before")
    @classmethod
    def _parse_result_by_type(cls, data: Any) -> Any:
        """Validate a dict `result` against the model matching `type`.

        Left to pydantic's own union handling, a `SummaryResult` or
        `TagsResult` payload would still validate as a `TranscriptResult`
        (every one of its fields has a default, and extra keys are ignored
        by default), silently producing an empty transcript instead of the
        actual summary or tags. Picking the model from `type` up front
        avoids that.

        Args:
            data (Any): The raw input being validated into this model.

        Returns:
            Any: ``data``, with a dict ``result`` replaced by the parsed
                model instance for ``type``; otherwise unchanged.
        """
        if isinstance(data, dict) and isinstance(data.get("result"), dict):
            model = _RESULT_MODEL_BY_TYPE.get(
                data.get("type") or "transcription", TranscriptResult
            )
            data = {**data, "result": model.model_validate(data["result"])}
        return data

    @property
    def is_terminal(self) -> bool:
        """True once `status` is `"succeeded"` or `"failed"`.

        Returns:
            bool: Whether the job has reached a terminal status.
        """
        return self.status in TERMINAL_STATUSES


class TranscriptionPage(BaseModel):
    """One page of `KawaClient.list_jobs()`. Frozen.

    ``next_cursor`` is ``None`` once there's nothing left; pass it back as
    ``list_jobs(cursor=page.next_cursor)`` to fetch the next page.
    """

    model_config = ConfigDict(frozen=True)

    transcriptions: list[Job] = Field(default_factory=list)
    next_cursor: str | None = None


class RedactedEntity(BaseModel):
    """One item of personal data that `KawaClient.redact()` replaced. Frozen.

    ``start`` and ``end`` count UTF-16 code units, as JavaScript string
    indices do, not Python ``str`` indices. The two agree up to the first
    character outside the Basic Multilingual Plane, such as an emoji, which
    is one Python character but two UTF-16 units. To read the item from the
    text you sent as ``transcript_text``::

        units = text.encode("utf-16-le")
        value = units[2 * entity.start : 2 * entity.end].decode("utf-16-le")

    For a ``transcription_job_id``, the positions index the text the API
    builds from the transcription's segments, which `redact()` doesn't
    return.

    Attributes:
        type (str): What was found: ``"PERSON"``, ``"PHONE"``, ``"NRIC"`` (a
            Singapore NRIC or FIN), ``"EMAIL"``, ``"CARD"`` or
            ``"LOCATION"``. More types may be added.
        start (int): Where the item starts in the original transcript, in
            UTF-16 code units.
        end (int): Where the item ends, exclusive, in UTF-16 code units.
        score (float): Detection confidence, from 0 to 1.
    """

    model_config = ConfigDict(frozen=True)

    type: str
    start: int
    end: int
    score: float


class RedactionResult(BaseModel):
    """What `KawaClient.redact()` returns. Frozen.

    The original values never come back, only their positions in
    ``entities``. ``redacted_text`` may still hold personal data the
    detector missed.

    Attributes:
        redaction_id (str): Identifies the API's record of this call, for
            `KawaClient.get_redaction()`. Not a job, so
            `KawaClient.get_job()` doesn't know it.
        trace_id (str | None): W3C trace id of the request, for support;
            `None` when tracing is off.
        redacted_text (str): The transcript with each item replaced by its
            type in brackets, such as ``[PERSON]``. Overlapping items share
            one placeholder, so no part of either shows.
        entities (list[RedactedEntity]): What was replaced, in order, with
            its position in the original transcript. See `RedactedEntity`
            for the units.
        segments (list[Segment]): Only for a ``transcription_job_id``: the
            transcription's segments, redacted, in time order, each with the
            time it was spoken. A segment with no speaker alias gets
            ``"Speaker <speaker_id>"``, the label ``redacted_text`` gives its
            line. Empty for ``transcript_text``.
    """

    model_config = ConfigDict(frozen=True)

    redaction_id: str
    trace_id: str | None = None
    redacted_text: str
    entities: list[RedactedEntity]
    segments: list[Segment] = Field(default_factory=list)


class RedactionRecord(BaseModel):
    """The API's record of one `KawaClient.redact()` call, as
    `KawaClient.list_redactions()` lists it. Frozen.

    The API records each call, failed ones included, except a 500 and a 413
    refused before it reached the API. The original text is never stored.
    The redacted output is kept, and `KawaClient.get_redaction()` returns
    it, until 90 days after the call (for a transcription, 90 days after
    its upload) or until the transcription it came from is deleted. The
    record itself stays.

    Attributes:
        redaction_id (str): The call's identifier, from
            `RedactionResult.redaction_id` or, for a failed call, from
            ``details.redaction_id`` in its error body.
        source (str | None): ``"text"`` for ``transcript_text``,
            ``"transcription"`` for a ``transcription_job_id``. `None` when
            the request was rejected before its source was known.
        transcription_job_id (str | None): The transcription redacted, when
            ``source`` is ``"transcription"``.
        status (str): ``"succeeded"`` or ``"failed"``.
        chars (int | None): Length of the text scanned, in UTF-16 code
            units. `None` when the call failed before there was text.
        entity_counts (dict[str, int] | None): How many items of each type
            were found, such as ``{"PERSON": 3, "NRIC": 1}``. `None` for a
            failed call.
        content_expired (bool): `True` once the redacted output has been
            deleted, at the end of retention or with the transcription it
            came from. `RedactionDetail`'s ``redacted_text`` and
            ``redacted_segments`` are then `None`.
        error (JobError | None): The error the call was answered with, when
            ``status`` is ``"failed"``. Its ``provider_error`` is always
            `None`.
        duration_ms (int | None): How long the call took, in milliseconds.
        request_id (str | None): The call's ``requestId``, as in its
            response.
        trace_id (str | None): W3C trace id of the call's request; `None`
            when tracing was off.
        created_at (str | None): When the call was made, as an ISO 8601
            timestamp.
    """

    model_config = ConfigDict(frozen=True)

    redaction_id: str
    source: str | None = None
    transcription_job_id: str | None = None
    status: str
    chars: int | None = None
    entity_counts: dict[str, int] | None = None
    content_expired: bool = False
    error: JobError | None = None
    duration_ms: int | None = None
    request_id: str | None = None
    trace_id: str | None = None
    created_at: str | None = None


class RedactionDetail(RedactionRecord):
    """One redaction record with its redacted output, from
    `KawaClient.get_redaction()`. Frozen.

    Attributes:
        redacted_text (str | None): The redacted output, as `redact()`
            returned it. It may still hold personal data the detector
            missed. `None` for a failed call and once ``content_expired``.
        redacted_segments (list[Segment] | None): The redacted segments, for
            a call on a transcription. `None` for a ``transcript_text`` call,
            a failed call, and once ``content_expired``.
    """

    redacted_text: str | None = None
    redacted_segments: list[Segment] | None = None


class RedactionPage(BaseModel):
    """One page of `KawaClient.list_redactions()`. Frozen.

    ``next_cursor`` is ``None`` once there's nothing left; pass it back as
    ``list_redactions(cursor=page.next_cursor)`` to fetch the next page.

    Attributes:
        redactions (list[RedactionRecord]): This page's records, most recent
            first. They leave out the redacted output, which
            `KawaClient.get_redaction()` returns.
        next_cursor (str | None): The cursor for the next page.
        total (int | None): How many records match the filters, across
            every page.
    """

    model_config = ConfigDict(frozen=True)

    redactions: list[RedactionRecord] = Field(default_factory=list)
    next_cursor: str | None = None
    total: int | None = None
