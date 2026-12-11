# Usage

*Last updated: 2026-09-21*

This page shows a quick demonstration of how to make use of the SDK. 

```python
from makimoto import kawa

client = kawa.KawaClient(api_key="<your api key>")  # or set MAKIMOTO_API_KEY instead

job = client.transcribe("call.mp3", language="en")

if job.status == "succeeded":
    print(job.result.full_text)
else:
    print(job.error)
```

See the [quickstart examples](https://github.com/makimoto-ai/makimoto-python/blob/main/examples/quickstart.py) for a complete, runnable script; it ships with a small sample audio file, so `python examples/quickstart.py` works out of the box once `MAKIMOTO_API_KEY` is set.

`transcribe()` submits the recording and polls until it's done in one call. After an hour with no traffic the models shut down, and the next job waits several minutes for them to start again, so it keeps polling for up to 20 minutes (`timeout=`), checking less often as the wait goes on and retrying after a 429, a 500, 502, 503 or 504, or a network error. The submission is retried the same way, except after a 429 for an exceeded quota, and every attempt sends the same `idempotency_key` (a new UUID unless you pass one), so a retry can't create a second job. If the submission still fails at the time limit, `transcribe()` raises that error, since there is no job to pick up. If the job still isn't done it raises `KawaTimeoutError` with the `job_id`; the job carries on server-side, so pick it up with `poll(exc.job_id)`. For manual control (e.g. streaming live status updates to a UI), the lower-level primitives are still there:

```python
job = client.create_transcription("call.mp3", language="en")

for update in client.poll(job.job_id):
    print(update.status)
```

Or have the API fetch the audio from an HTTPS link, such as a presigned link to your own storage, with `audio_auth` if its host needs credentials (`kawa.AudioBearerAuth` or `kawa.AudioBasicAuth`). The call returns at once with a `queued` job. If the file can't be fetched or used, the job ends `failed`, with an `error.code` such as `audio_fetch_failed`:

```python
job = client.create_transcription_from_url(
    "https://files.example.com/calls/call-42.mp3",
    audio_auth=kawa.AudioBearerAuth(token="<your storage token>"),
    language="en",
)

for update in client.poll(job.job_id):
    print(update.status)
```

Both calls take an `idempotency_key=`, such as `str(uuid.uuid4())`, that makes the request safe to repeat, for example after a timeout. A repeat with the same key creates nothing: it returns the job the first request created, and `client.last_status` is 200 rather than 202. A key stays with its job even if the job fails, so try a failed job again with a new key.

Once a transcription has succeeded, summarise or tag it by its `job_id`. Both return a new job, fetched or polled the same way as a transcription, through its own `job_id`, not the source transcription's:

```python
summary_job = client.create_summary(job.job_id)
for update in client.poll(summary_job.job_id):
    print(update.status)
print(update.result.topic, update.result.summary)

tags_job = client.create_tags(job.job_id)
for update in client.poll(tags_job.job_id):
    print(update.status)
print(update.result.tags)
```

Or skip the transcription entirely and summarise/tag a transcript you already have, with `transcript_text` instead of a job id (exactly one of the two must be given):

```python
summary_job = client.create_summary(
    transcript_text="the customer called about a billing issue..."
)
```

After 90 days, summarising or tagging a transcription by its `job_id` raises `kawa.TranscriptionExpiredError`: transcribe the audio again, or pass the text as `transcript_text`.

Also fetch or delete any job (transcription, summary, or tags) directly by its `job_id`:

```python
job = client.get_job(job.job_id)
client.delete_job(job.job_id)
```

A job's content is deleted 90 days after upload. After that, `get_job()` still returns the job and its `status`, but with `content_expired` set to `True` and no `result`, so check `content_expired` before reading `result`.

List past jobs, one page at a time, with optional filters (`status`, `job_type`, `language`, `created_after`, `job_id`). With no `job_type`, every job type (transcription, summary, and tags) is returned:

```python
page = client.list_jobs(job_type="summary", status="succeeded", limit=25)
for job in page.transcriptions:
    print(job.job_id, job.status)

if page.next_cursor:
    next_page = client.list_jobs(cursor=page.next_cursor)
```

Or walk every matching job across all pages automatically:

```python
for job in client.iter_jobs(job_type="tags", status="succeeded"):
    print(job.job_id)
```

Release the client's connections when you're done with it, or use it as a context manager:

```python
with kawa.KawaClient(api_key="<your api key>") as client:
    ...
```

## Redaction

`redact()` replaces the personal data in a transcript with placeholders such as `[PERSON]` and `[NRIC]`. The result comes back in the response, so there is no job to poll.

```python
result = client.redact(transcript_text="Customer: Tay Wei Ming, NRIC S9475264G.")
print(result.redacted_text)  # Customer: [PERSON], NRIC [NRIC].
for entity in result.entities:
    print(entity.type, entity.start, entity.end, entity.score)
```

Pass a succeeded transcription's `job_id` instead, as `client.redact(job.job_id)`, to get its redacted segments in `result.segments` too. Entity positions count UTF-16 code units, so they differ from Python string indices after an emoji. The [`RedactedEntity` reference](api-reference.md) shows how to convert them. While detection is at capacity, the API answers 503 `REDACTION_BUSY` and `redact()` retries for up to a minute. It retries no other error.

The API keeps a record of each call, failed ones included. List the records, read one with its redacted output, or delete one:

```python
page = client.list_redactions(status="failed")
detail = client.get_redaction(result.redaction_id)
client.delete_redaction(result.redaction_id)
```

## Async

`AsyncKawaClient` mirrors `KawaClient` method-for-method (`async def` instead, backed by `httpx2.AsyncClient`). Use it inside an existing event loop, an async web app, an async worker, instead of blocking it with sync I/O:

```python
import asyncio
from makimoto import kawa


async def main():
    async with kawa.AsyncKawaClient(api_key="<your api key>") as client:
        job = await client.transcribe("call.mp3", language="en")
        if job.status == "succeeded":
            print(job.result.full_text)


asyncio.run(main())
```

`poll()`, `iter_jobs()` and `iter_redactions()` are async generators, iterate with `async for`:

```python
async for update in client.poll(job.job_id):
    print(update.status)

async for job in client.iter_jobs(status="succeeded"):
    print(job.job_id)
```

See the [async quickstart example](https://github.com/makimoto-ai/makimoto-python/blob/main/examples/quickstart_async.py) for a complete, runnable script.

## Errors

Every call raises `kawa.KawaError` on an API-level failure (bad status code, or a response that doesn't match the expected shape), and `kawa.KawaTimeoutError` (a `TimeoutError` carrying the `job_id`) from `transcribe()` if a job isn't done within its time limit. A failed transcription job (`status == "failed"`) is not an exception, it's a normal result: check `.status`/`.error` as shown above.

```python
try:
    job = client.transcribe("call.mp3")
except kawa.KawaError as exc:
    print(exc.status_code, exc.body)
```

## Logging

Quiet by default. To see what the SDK is doing (credential source, a poll that gave up), or the raw HTTP traffic underneath it:

```python
import logging

logging.basicConfig()  # attaches a handler so the lines below actually print somewhere
logging.getLogger("makimoto.kawa.client").setLevel(
    logging.DEBUG
)  # this SDK's own events (KawaClient)
logging.getLogger("makimoto.kawa.async_client").setLevel(
    logging.DEBUG
)  # same, for AsyncKawaClient
logging.getLogger("httpx2").setLevel(logging.DEBUG)  # every request/response
```

See the [SDK API Reference](api-reference.md) for the full set of methods and models.
