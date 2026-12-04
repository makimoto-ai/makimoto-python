from __future__ import annotations

import logging
import os
import uuid
from asyncio import sleep
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar, cast

import httpx2

from . import _base
from ._base import (
    DEFAULT_API_URL,
    MULTIPART_MAX_BYTES,
    POLL_TIMEOUT_SECONDS,
    _BaseKawaClient,
    _is_redaction_busy,
    _is_transient,
    _PollSchedule,
    _redaction_busy_schedule,
    _Upload,
)
from .exceptions import KawaError, KawaTimeoutError, error_from_response
from .models import (
    AudioAuth,
    Job,
    RedactionDetail,
    RedactionPage,
    RedactionRecord,
    RedactionResult,
    TranscriptionPage,
)

# See client.py's own logger comment: same rationale, own logger (own
# NullHandler) since this is a sibling module, not a parent/child of
# "makimoto.kawa.client", so its NullHandler wouldn't be found via
# propagation.
logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

_T = TypeVar("_T")


class AsyncKawaClient(_BaseKawaClient):
    """Async counterpart of `KawaClient`, same API, `httpx2.AsyncClient` transport.

    Every endpoint method here is `async def` and awaits its request; use
    this instead of `KawaClient` inside an existing event loop (an async
    web app, an async worker) rather than blocking it with sync I/O.

    Credentials: pass ``api_key`` explicitly, or omit it and set the
    ``MAKIMOTO_API_KEY`` environment variable instead, the explicit
    argument always wins if both are present. Neither being set doesn't
    raise here, only lazily, the first time a method actually sends a
    request. This is a static API key (create one from the dashboard),
    not the short-lived dashboard login JWT, the transcription endpoints
    this client calls no longer accept that.

    Transport: uses ``httpx2.AsyncClient`` internally, one instance per
    ``AsyncKawaClient``, reused across calls, with ``follow_redirects=True``
    set explicitly (not the library default, kept to match `KawaClient`'s
    behaviour).

    Attributes:
        api_key (str): API key, stripped of surrounding whitespace.
        api_url (str): Base URL for the API, trailing slash removed.
        timeout (float): Default per-request timeout, in seconds.
        last_status (int | None): HTTP status code of the most recent
            response, or ``None`` before any request has been made.
        last_headers (dict[str, str]): Headers of the most recent response.
        last_url (str | None): URL of the most recent response, or ``None``
            before any request has been made.

    Examples:
        >>> async with AsyncKawaClient(api_key="<your api key>") as client:
        ...     job = await client.transcribe("call.mp3", language="en")
        ...     print(job.result.full_text)
    """

    def __init__(
        self,
        api_key: str | None = None,
        api_url: str = DEFAULT_API_URL,
        *,
        timeout: float = 30.0,
        session: httpx2.AsyncClient | None = None,
    ):
        """Initialise the client.

        Args:
            api_key (str | None): API key. If omitted, falls back to
                the environment variable.
            api_url (str): Base URL for the API.
            timeout (float): Default per-request timeout, in seconds.
            session (httpx2.AsyncClient | None): Existing HTTP client to
                reuse. If omitted, a new one is created with
                ``follow_redirects=True``.
        """
        if api_key is None:
            api_key = os.environ.get("MAKIMOTO_API_KEY", "")
            logger.debug(
                "no api_key argument given, using MAKIMOTO_API_KEY (%s)",
                "found" if api_key else "not set",
            )
        super().__init__(api_key, api_url, timeout)
        self._session = session or httpx2.AsyncClient(follow_redirects=True)

    async def aclose(self) -> None:
        """Close the underlying HTTP session, releasing pooled connections.

        `AsyncKawaClient` holds one persistent `httpx2.AsyncClient` for its
        whole lifetime. Closing it doesn't matter for a short script, the
        process exit cleans it up either way, but does matter for a
        long-running app that keeps a client around, a server, a worker,
        and so on.
        """
        await self._session.aclose()

    async def __aenter__(self) -> AsyncKawaClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    # -- internals ---------------------------------------------------------- #

    async def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> Any:
        """The one place every HTTP call goes through.

        Records `last_status`/`last_headers` for debugging, parses the JSON
        body (falls back to `{"raw": response.text}` if it isn't valid
        JSON), and raises `KawaError` (or the subclass its ``error.code``
        names) on any status >= 400.

        Args:
            method (str): HTTP method, e.g. ``"GET"`` or ``"POST"``.
            path (str): Request path, appended to ``api_url``.
            headers (dict[str, str] | None): Headers to send as well as
                the Authorization header, overriding it on a clash.
            **kwargs (Any): Forwarded to ``httpx2.AsyncClient.request``; a
                ``timeout`` key overrides ``self.timeout`` for this call.

        Returns:
            Any: The parsed JSON response body.

        Raises:
            KawaError: If the response status is 400 or above.
        """
        # Upload streams the file, so allow a longer timeout for POST.
        timeout = kwargs.pop("timeout", self.timeout)
        response = await self._session.request(
            method,
            self._url(path),
            headers={**self._headers(), **(headers or {})},
            timeout=timeout,
            **kwargs,
        )
        self.last_status = response.status_code
        self.last_headers = dict(response.headers)
        self.last_url = str(response.url)
        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = {"raw": response.text}
        if response.status_code >= 400:
            raise error_from_response(
                response.status_code, body, self.last_url, dict(response.headers)
            )
        return body

    async def _retrying(
        self,
        call: Callable[[], Awaitable[_T]],
        schedule: _PollSchedule,
        label: str,
        retryable: Callable[[Exception], bool] = _is_transient,
    ) -> _T:
        """Await `call`, retrying a failure `retryable` accepts (by default a
        temporary one) until `schedule` says stop.

        Logs each retry at INFO as ``"<label> in <wait> s after: <error>"``.
        """
        while True:
            try:
                return await call()
            except (KawaError, httpx2.TransportError) as exc:
                wait = schedule.after_error(exc, retryable)
                if wait is None:
                    raise
                logger.info("%s in %.0f s after: %r", label, wait, exc)
                await sleep(wait)

    # -- endpoints ---------------------------------------------------------- #

    async def list_jobs(
        self,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        status: str | None = None,
        job_type: str | None = None,
        language: str | None = None,
        created_after: str | None = None,
        job_id: str | None = None,
        flow_run_id: str | None = None,
    ) -> TranscriptionPage:
        """GET /v1/transcriptions - one page of jobs for the authenticated account.

        Keyset-paginated: ``limit`` defaults to 10 server-side and is capped
        at 100; pass ``cursor=page.next_cursor`` to fetch the next page,
        ``next_cursor`` is ``None`` once there's nothing left. ``status``,
        ``job_type`` (``"transcription"``, ``"summary"``, or ``"tags"``),
        ``language``, ``created_after`` (an ISO 8601 timestamp), ``job_id``
        (a UUID), and ``flow_run_id`` (the UUID of the Flow run the jobs
        were steps of) are optional filters, composed with AND where more
        than one is given. With no ``job_type``, every job type is
        returned, the API applies no implicit filter of its own.

        Every argument is passed straight through as a query parameter (
        ``job_type`` as ``type``), an invalid value (e.g. an unrecognised
        ``status``) raises `KawaError` from the backend rather than being
        validated here, that keeps this client from carrying its own copy
        of rules the API already owns.
        """
        params = {
            "limit": limit,
            "cursor": cursor,
            "status": status,
            "type": job_type,
            "language": language,
            "created_after": created_after,
            "job_id": job_id,
            "flow_run_id": flow_run_id,
        }
        query = {k: v for k, v in params.items() if v is not None}
        body = await self._request("GET", "/v1/transcriptions", params=query)
        return self._parse(TranscriptionPage, body)

    async def iter_jobs(
        self,
        *,
        page_size: int | None = None,
        status: str | None = None,
        job_type: str | None = None,
        language: str | None = None,
        created_after: str | None = None,
        job_id: str | None = None,
        flow_run_id: str | None = None,
    ) -> AsyncIterator[Job]:
        """Yield every matching job, fetching further pages automatically.

        A thin wrapper around `list_jobs()` for the common case of wanting
        all matching jobs rather than one page at a time. `page_size`
        controls the underlying per-request `limit` (server default 10, capped
        at 100), not how many jobs this yields overall, use `list_jobs`
        directly if you need explicit control over paging instead. The
        filters, ``flow_run_id`` included, are the same as `list_jobs()`'s
        and are sent with every page's request.
        """
        cursor: str | None = None
        while True:
            page = await self.list_jobs(
                limit=page_size,
                cursor=cursor,
                status=status,
                job_type=job_type,
                language=language,
                created_after=created_after,
                job_id=job_id,
                flow_run_id=flow_run_id,
            )
            for job in page.transcriptions:
                yield job
            if page.next_cursor is None:
                return
            cursor = page.next_cursor

    async def create_transcription(
        self,
        file_path: str | Path,
        *,
        language: str | None = None,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> Job:
        """POST /v1/transcriptions - submit a recording for transcription.

        Files up to 4 MB are sent in the request itself. Larger ones, up to the
        API's 15 MB limit, are uploaded straight to storage first
        (``POST /v1/uploads``) and the job is created from that upload.

        Reads `file_path` with a plain, blocking `open()`, there's no async
        file I/O here, so a large file on a slow disk will still occupy the
        event loop for that read. Fine for the typical case (an audio file
        read from local/network storage); if that's a problem for your
        workload, read the file yourself off-thread and adapt this method.

        Pass ``idempotency_key`` to make the request safe to repeat, for
        example after a timeout. A later request from the same account with
        the same key creates nothing: it returns the job the first request
        created, in its current status, and ignores its own other arguments.
        The API answers such a repeat with 200 rather than 202, so
        ``client.last_status`` tells the two apart. The key stays with its
        job, a failed one included, until the job is deleted, so trying a
        failed job again needs a new key.

        Args:
            file_path (str | Path): Path to the MP3, WAV, M4A or FLAC file to upload.
            language (str | None): Optional language hint for transcription.
            metadata (dict[str, Any] | None): Optional metadata to attach to
                the job.
            idempotency_key (str | None): Sent as the ``Idempotency-Key``
                header: 1 to 255 printable ASCII characters, such as a new
                UUID for each job you mean to create.

        Returns:
            Job: The newly created job (typically ``queued`` or ``processing``),
                or the job an earlier request with the same
                ``idempotency_key`` created.

        Raises:
            KawaError: If the API, or storage for a large file, returns a
                non-2xx response, such as a 400 with code
                ``INVALID_IDEMPOTENCY_KEY`` for a malformed key.
            KawaValidationError: If the response doesn't match `Job`'s shape.
        """
        path = Path(file_path)
        upload_id = await self._upload_if_large(path)
        return await self._submit(path, upload_id, language, metadata, idempotency_key)

    async def _submit(
        self,
        path: Path,
        upload_id: str | None,
        language: str | None,
        metadata: dict[str, Any] | None,
        idempotency_key: str | None,
    ) -> Job:
        """POST /v1/transcriptions with the file itself, or with its upload_id."""
        headers = self._idempotency_header(idempotency_key)
        if upload_id is None:
            with path.open("rb") as handle:
                body = await self._request(
                    "POST",
                    "/v1/transcriptions",
                    headers=headers,
                    files={"file": (path.name, handle, self._content_type(path))},
                    data=self._multipart_fields(language, metadata),
                    timeout=120.0,
                )
        else:
            body = await self._request(
                "POST",
                "/v1/transcriptions",
                headers=headers,
                json=self._json_job_body(
                    upload_id=upload_id, language=language, metadata=metadata
                ),
            )
        return self._parse(Job, body)

    async def _upload_if_large(self, path: Path) -> str | None:
        """Send a file over 4 MB to storage with a presigned form; return its
        upload_id, or ``None`` for a smaller file, which goes in the request.

        Storage gets its own bare client, not `self._session`: the signed form is
        its only credential, and a session's default headers (an API key, say)
        must not reach it.
        """
        if path.stat().st_size <= MULTIPART_MAX_BYTES:
            return None
        mime = self._content_type(path)
        upload = self._parse(
            _Upload,
            await self._request(
                "POST",
                "/v1/uploads",
                json={"filename": path.name, "content_type": mime},
            ),
        )
        self._check_upload_size(path, upload)
        async with httpx2.AsyncClient() as storage:
            with path.open("rb") as handle:
                response = await storage.post(
                    upload.upload.url,
                    data=upload.upload.fields,
                    files={"file": (path.name, handle, mime)},
                    timeout=120.0,
                )
        self._check_storage_response(response)
        return upload.upload_id

    async def create_transcription_from_url(
        self,
        audio_url: str,
        *,
        audio_auth: AudioAuth | None = None,
        language: str | None = None,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> Job:
        """POST /v1/transcriptions - transcribe audio the API fetches from a link.

        Returns at once with a ``queued`` job; the API fetches the file
        afterwards. The link must be HTTPS, on a public host and the default
        port, with no credentials in it (pass those as ``audio_auth``), and
        lead to an MP3, WAV, M4A or FLAC file of up to 15 MB and 60 minutes.
        A file that can't be fetched or used doesn't raise here: the job
        ends ``failed``, with an ``error.code`` such as
        ``audio_fetch_failed``, ``audio_too_large`` or ``fetch_timeout``.
        Follow the job with ``poll()``.

        ``idempotency_key`` makes the request safe to repeat, as for
        `create_transcription()`: a repeat returns the first request's job
        with 200 rather than 202 (see ``client.last_status``), and a failed
        job keeps its key until it is deleted. A 503 with code
        ``AUDIO_FETCH_UNAVAILABLE`` frees the key, so the same request, key
        included, can be sent again shortly.

        Args:
            audio_url (str): HTTPS link to the audio, such as a presigned
                link to your own storage.
            audio_auth (AudioAuth | None): How to sign in to the link's host,
                an `AudioBasicAuth` or `AudioBearerAuth`, if it needs one.
            language (str | None): Optional language hint for transcription.
            metadata (dict[str, Any] | None): Optional metadata to attach to
                the job.
            idempotency_key (str | None): Sent as the ``Idempotency-Key``
                header: 1 to 255 printable ASCII characters, such as a new
                UUID for each job you mean to create.

        Returns:
            Job: The newly created job, ``queued``, or the job an earlier
                request with the same ``idempotency_key`` created.

        Raises:
            KawaError: If the API returns a non-2xx response, such as a 400
                with code ``INVALID_AUDIO_URL`` for a link that breaks one of
                the rules above.
            KawaValidationError: If the response doesn't match `Job`'s shape.
        """
        body = await self._request(
            "POST",
            "/v1/transcriptions",
            headers=self._idempotency_header(idempotency_key),
            json=self._json_job_body(
                audio_url=audio_url,
                audio_auth=audio_auth,
                language=language,
                metadata=metadata,
            ),
        )
        return self._parse(Job, body)

    async def get_job(self, job_id: str) -> Job:
        """GET /v1/transcriptions/{job_id} - status, and result once done.

        Args:
            job_id (str): The job's identifier.

        Returns:
            Job: The job's current state.

        Raises:
            KawaError: If the API returns a non-2xx response.
            KawaValidationError: If the response doesn't match `Job`'s shape.
        """
        body = await self._request("GET", f"/v1/transcriptions/{job_id}")
        return self._parse(Job, body)

    async def delete_job(self, job_id: str) -> dict[str, Any]:
        """DELETE /v1/transcriptions/{job_id} - remove a job, where supported.

        Works for any job type (transcription, summary, or tags).

        Deleting a transcription does not delete summaries or tags derived from it;
        delete those separately by their own ``job_id``.

        Args:
            job_id (str): The job's identifier.

        Returns:
            dict[str, Any]: The API's response body.

        Raises:
            KawaError: If the API returns a non-2xx response.
        """
        # _request() is genuinely Any (a response body could be any JSON
        # shape); DELETE's contract is known to be a dict, so cast rather
        # than widen this method's own, more useful, return type.
        body = await self._request("DELETE", f"/v1/transcriptions/{job_id}")
        return cast(dict[str, Any], body)

    async def create_summary(
        self,
        transcription_job_id: str | None = None,
        *,
        transcript_text: str | None = None,
    ) -> Job:
        """POST /v1/summarize - create a summary job from a transcript.

        Exactly one of ``transcription_job_id`` or ``transcript_text`` must
        be given, the API rejects zero or both with a 400.

        Args:
            transcription_job_id (str | None): One of the caller's own
                transcription jobs, in status ``succeeded``. Mutually
                exclusive with ``transcript_text``.
            transcript_text (str | None): A transcript supplied directly,
                with no transcription job behind it. Mutually exclusive
                with ``transcription_job_id``.

        Returns:
            Job: The newly created job (``type="summary"``, typically
                ``processing``).

        Raises:
            TranscriptionExpiredError: If ``transcription_job_id`` names a
                transcription past its 90-day retention (a 410).
            KawaError: If the API returns a non-2xx response, including a
                400 when neither or both of the two arguments are given.
            KawaValidationError: If the response doesn't match `Job`'s shape.
        """
        body: dict[str, str] = {}
        if transcription_job_id is not None:
            body["transcription_job_id"] = transcription_job_id
        if transcript_text is not None:
            body["transcript_text"] = transcript_text
        return self._parse(Job, await self._request("POST", "/v1/summarize", json=body))

    async def create_tags(
        self,
        transcription_job_id: str | None = None,
        *,
        transcript_text: str | None = None,
    ) -> Job:
        """POST /v1/tag - create a tags job from a transcript.

        Exactly one of ``transcription_job_id`` or ``transcript_text`` must be given,
        the API rejects zero or both with a 400.

        Note that the tag taxonomy is fixed by the service and isn't configurable
        per account.

        Args:
            transcription_job_id (str | None): One of the caller's own
                transcription jobs, in status ``succeeded``. Mutually
                exclusive with ``transcript_text``.
            transcript_text (str | None): A transcript supplied directly,
                with no transcription job behind it. Mutually exclusive
                with ``transcription_job_id``.

        Returns:
            Job: The newly created job (``type="tags"``, typically
                ``processing``).

        Raises:
            TranscriptionExpiredError: If ``transcription_job_id`` names a
                transcription past its 90-day retention (a 410).
            KawaError: If the API returns a non-2xx response, including a
                400 when neither or both of the two arguments are given.
            KawaValidationError: If the response doesn't match `Job`'s shape.
        """
        body: dict[str, str] = {}
        if transcription_job_id is not None:
            body["transcription_job_id"] = transcription_job_id
        if transcript_text is not None:
            body["transcript_text"] = transcript_text
        return self._parse(Job, await self._request("POST", "/v1/tag", json=body))

    async def redact(
        self,
        transcription_job_id: str | None = None,
        *,
        transcript_text: str | None = None,
    ) -> RedactionResult:
        """POST /v1/redact - replace the personal data in a transcript.

        Synchronous. The redacted text comes back in the response, and
        there is no job to poll. Each item found is replaced by its type in
        brackets, such as ``[PERSON]`` or ``[NRIC]``, and listed in
        ``entities`` with its position in the original transcript.
        Positions count UTF-16 code units, not Python characters.
        `RedactedEntity` shows how to convert them.

        Exactly one of ``transcription_job_id`` or ``transcript_text`` must
        be given, the API rejects zero or both with a 400.
        ``transcript_text`` is sent as given, untrimmed, so the positions
        index it exactly. In production a request body over 16 KB is
        refused with a 413 before it reaches the API, so send a longer
        transcript by its ``transcription_job_id``.

        A 503 with code ``REDACTION_BUSY`` means detection is at capacity.
        `redact()` retries it for up to a minute, waiting 1 s at first and
        up to 15 s between tries. No other error is retried. A network
        error can come after the API has already redacted and recorded the
        call, so repeating the call is your choice.

        The API records each call, failed ones included, except a 500 and
        the 413 above. Each busy answer is recorded as a failed call. A
        call's ``redaction_id`` is in its result, or in
        ``details.redaction_id`` of a failed call's error body. Read the
        records with `list_redactions()` and `get_redaction()`.

        Args:
            transcription_job_id (str | None): One of the caller's own
                transcription jobs, in status ``succeeded``. Mutually
                exclusive with ``transcript_text``.
            transcript_text (str | None): A transcript to redact directly, of
                up to 100,000 characters. Mutually exclusive with
                ``transcription_job_id``.

        Returns:
            RedactionResult: The redacted text, what was replaced and, for a
                ``transcription_job_id``, the redacted segments.

        Raises:
            TranscriptionExpiredError: If ``transcription_job_id`` names a
                transcription past its 90-day retention (a 410). Retrying
                won't help. Send the text you kept as ``transcript_text``.
            KawaError: If the API returns a non-2xx response, such as a 409
                with code ``TRANSCRIPTION_NOT_READY`` (the transcription
                hasn't succeeded yet, so send the same request later), a 422
                with code ``TRANSCRIPT_EMPTY``, a 502 with code
                ``REDACTION_FAILED``, or a ``REDACTION_BUSY`` 503 that lasts
                over a minute.
            KawaValidationError: If the response doesn't match
                `RedactionResult`'s shape.
            httpx2.TransportError: On a network error.
        """
        body: dict[str, str] = {}
        if transcription_job_id is not None:
            body["transcription_job_id"] = transcription_job_id
        if transcript_text is not None:
            body["transcript_text"] = transcript_text
        response = await self._retrying(
            lambda: self._request("POST", "/v1/redact", json=body),
            _redaction_busy_schedule(),
            "redact() retrying",
            retryable=_is_redaction_busy,
        )
        return self._parse(RedactionResult, response)

    async def list_redactions(
        self,
        *,
        limit: int | None = None,
        cursor: str | None = None,
        status: str | None = None,
        source: str | None = None,
        created_after: str | None = None,
        redaction_id: str | None = None,
    ) -> RedactionPage:
        """GET /v1/redactions - one page of the account's redaction records.

        Each `redact()` call leaves a record, and so does each redaction in
        the dashboard. Records come most recent first, without the redacted
        output, which `get_redaction()` returns. Keyset-paginated like
        `list_jobs()`: ``limit`` defaults to 10 server-side and is capped
        at 100, and ``cursor=page.next_cursor`` fetches the next page.
        ``status`` (``"succeeded"`` or ``"failed"``), ``source`` (``"text"``
        or ``"transcription"``), ``created_after`` (an ISO 8601 timestamp)
        and ``redaction_id`` (a UUID) are optional filters, composed with
        AND. Each argument is passed straight through as a query parameter,
        so an invalid value raises `KawaError` from the API.
        """
        params = {
            "limit": limit,
            "cursor": cursor,
            "status": status,
            "source": source,
            "created_after": created_after,
            "redaction_id": redaction_id,
        }
        query = {k: v for k, v in params.items() if v is not None}
        body = await self._request("GET", "/v1/redactions", params=query)
        return self._parse(RedactionPage, body)

    async def iter_redactions(
        self,
        *,
        page_size: int | None = None,
        status: str | None = None,
        source: str | None = None,
        created_after: str | None = None,
        redaction_id: str | None = None,
    ) -> AsyncIterator[RedactionRecord]:
        """Yield every matching redaction record, fetching further pages.

        A wrapper around `list_redactions()`. ``page_size`` sets each
        request's ``limit``, not how many records this yields. The filters
        are `list_redactions()`'s, sent with every page's request.
        """
        cursor: str | None = None
        while True:
            page = await self.list_redactions(
                limit=page_size,
                cursor=cursor,
                status=status,
                source=source,
                created_after=created_after,
                redaction_id=redaction_id,
            )
            for record in page.redactions:
                yield record
            if page.next_cursor is None:
                return
            cursor = page.next_cursor

    async def get_redaction(self, redaction_id: str) -> RedactionDetail:
        """GET /v1/redactions/{redaction_id} - one record, with its redacted output.

        ``redacted_text`` and ``redacted_segments`` are `None` for a failed
        call, and once the output has been deleted at the end of retention,
        when ``content_expired`` is `True`.

        Args:
            redaction_id (str): The record's identifier.

        Returns:
            RedactionDetail: The record and its redacted output.

        Raises:
            KawaError: If the API returns a non-2xx response, such as a 404
                with code ``REDACTION_NOT_FOUND`` for a deleted record.
            KawaValidationError: If the response doesn't match
                `RedactionDetail`'s shape.
        """
        body = await self._request("GET", f"/v1/redactions/{redaction_id}")
        return self._parse(RedactionDetail, body)

    async def delete_redaction(self, redaction_id: str) -> None:
        """DELETE /v1/redactions/{redaction_id} - delete a record and its output.

        The API answers 202. The record then leaves `list_redactions()`, and
        `get_redaction()` or a second delete raises a 404.

        Args:
            redaction_id (str): The record's identifier.

        Raises:
            KawaError: If the API returns a non-2xx response, such as a 404
                with code ``REDACTION_NOT_FOUND``.
        """
        await self._request("DELETE", f"/v1/redactions/{redaction_id}")

    async def poll(
        self,
        job_id: str,
        *,
        interval: float = 2.0,
        max_interval: float | None = None,
        timeout: float | None = POLL_TIMEOUT_SECONDS,
        max_attempts: int | None = None,
    ) -> AsyncIterator[Job]:
        """Yield the job on each poll until it reaches a terminal status.

        Poll ``GET /v1/transcriptions/{job_id}`` while the status is ``queued``
        or ``processing``; stop on ``succeeded`` or ``failed``. Yielding (rather
        than blocking) lets a UI show live updates.

        The wait between checks starts at ``interval`` and grows by half each
        time, up to ``max_interval``, so a long wait (the first job after an
        idle period waits for the models to start) doesn't flood the API. A
        429, a 5xx or a network error is retried after a wait (honouring
        ``Retry-After``) rather than raised, until the time limit.

        Stops without raising after ``timeout`` seconds or ``max_attempts``
        checks, whichever comes first (unless the last check itself fails,
        see Raises); use ``transcribe()`` instead if you want a clear
        exception on timeout.

        Args:
            job_id (str): The job's identifier.
            interval (float): Seconds to wait before the second check.
            max_interval (float | None): Longest wait between checks, in
                seconds. Defaults to 15, or to ``interval`` (a fixed wait)
                when ``max_attempts`` is given.
            timeout (float | None): Seconds to keep polling, or ``None`` for
                no time limit. Defaults to 20 minutes.
            max_attempts (int | None): Maximum number of checks, or ``None``
                for no limit.

        Yields:
            Job: The job's state on each poll.

        Raises:
            KawaError: If the API returns an error that isn't worth retrying,
                or a temporary one is still failing at the time limit.
            KawaValidationError: If a response doesn't match `Job`'s shape.
            httpx2.TransportError: If a network error is still failing at
                the time limit.
        """
        schedule = _PollSchedule(interval, max_interval, timeout, max_attempts)
        async for job in self._poll(job_id, schedule):
            yield job

    async def _poll(self, job_id: str, schedule: _PollSchedule) -> AsyncIterator[Job]:
        """`poll()`'s loop, on a schedule the caller built."""
        if schedule.out_of_attempts():
            return
        last_status = None
        while True:
            job = await self._retrying(
                lambda: self.get_job(job_id), schedule, f"poll() retrying job {job_id}"
            )
            last_status = job.status
            yield job
            if job.is_terminal:
                return
            wait = schedule.after_check()
            if wait is None:
                break
            await sleep(wait)
        logger.warning(
            "poll() gave up on job %s after %.0f s and %d checks, still %s, "
            "no exception was raised, check the last yielded Job's "
            ".is_terminal yourself (or use transcribe() instead, which "
            "raises KawaTimeoutError for this case)",
            job_id,
            schedule.elapsed,
            schedule.attempts,
            last_status,
        )

    async def transcribe(
        self,
        file_path: str | Path,
        *,
        language: str | None = None,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        interval: float = 2.0,
        max_interval: float | None = None,
        timeout: float | None = POLL_TIMEOUT_SECONDS,
        max_attempts: int | None = None,
    ) -> Job:
        """Submit and poll in one call. Raises on timeout, not on a failed job.

        A ``failed`` job is a normal outcome (bad audio, unsupported language),
        not a malfunction, returned like ``get_job()`` would, check
        ``.status``/``.error``. Only running out of time (or ``max_attempts``)
        without reaching a terminal status raises, since that's genuinely
        exceptional.

        The first job after an idle period waits for the models to start, so
        the default time limit is 20 minutes. See `poll()` for how the wait
        between checks grows and which errors are retried.

        The submission is retried after the same errors as a check, except a
        429 with code ``QUOTA_EXCEEDED``. Every attempt sends the same
        ``idempotency_key`` and, for a file over 4 MB, the same upload, so a
        retry after a lost response can't create a second job. Submission
        retries and checks share one ``timeout`` and one ``max_attempts``.

        Args:
            file_path (str | Path): Path to the MP3, WAV, M4A or FLAC file to upload.
            language (str | None): Optional language hint for transcription.
            metadata (dict[str, Any] | None): Optional metadata to attach to
                the job.
            idempotency_key (str | None): Sent with every submission attempt,
                as for `create_transcription()`. Defaults to a new UUID for
                each call.
            interval (float): Seconds to wait before the second check.
            max_interval (float | None): Longest wait between checks, in
                seconds. Defaults to 15, or to ``interval`` (a fixed wait)
                when ``max_attempts`` is given.
            timeout (float | None): Seconds to keep submitting and polling, or
                ``None`` for no time limit. Defaults to 20 minutes.
            max_attempts (int | None): Maximum number of checks, failed
                submissions included, or ``None`` for no limit.

        Returns:
            Job: The job in its terminal state (``succeeded`` or ``failed``).

        Raises:
            KawaTimeoutError: If the job isn't done in time, including when a
                temporary error (429, 5xx, network) is still failing at the
                time limit. It carries the ``job_id``, so the job can be
                picked up again with ``poll()``.
            KawaError: If the API returns an error that isn't worth retrying,
                such as a 400, 401, 404 or ``QUOTA_EXCEEDED`` 429, or if the
                submission still fails with a temporary error at the time
                limit, when there is no job to pick up.
            KawaValidationError: If a response doesn't match `Job`'s shape.
            httpx2.TransportError: If the submission still fails with a
                network error at the time limit.
        """
        key = str(uuid.uuid4()) if idempotency_key is None else idempotency_key
        schedule = _PollSchedule(interval, max_interval, timeout, max_attempts)
        path = Path(file_path)
        # A retry reuses the upload: each new one stays open for a day, and
        # the API refuses more than 20 open at once.
        upload_id = await self._retrying(
            lambda: self._upload_if_large(path),
            schedule,
            "transcribe() retrying its upload",
        )
        job = await self._retrying(
            lambda: self._submit(path, upload_id, language, metadata, key),
            schedule,
            "transcribe() retrying its submission",
        )
        started = _base._now()
        final = job
        try:
            async for update in self._poll(job.job_id, schedule):
                final = update
        except (KawaError, httpx2.TransportError) as exc:
            if not _is_transient(exc):
                raise
            raise KawaTimeoutError(job.job_id, final, _base._now() - started) from exc
        if not final.is_terminal:
            raise KawaTimeoutError(job.job_id, final, _base._now() - started)
        return final
