# makimoto-kawa

<!-- Previous Version
[![CI](https://github.com/makimoto-ai/makimoto-python/actions/workflows/ci.yml/badge.svg)](https://github.com/makimoto-ai/makimoto-python/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/makimoto-kawa?cachebust=1)](https://pypi.org/project/makimoto-kawa/)
[![Python versions](https://img.shields.io/pypi/pyversions/makimoto-kawa?cachebust=1)](https://pypi.org/project/makimoto-kawa/)
[![License](https://img.shields.io/github/license/makimoto-ai/makimoto-python?cachebust=1)](https://github.com/makimoto-ai/makimoto-python/blob/main/LICENSE)
[![Discord Online](https://img.shields.io/discord/1352140878650540062?logo=discord&style=for-the-badge)]
-->

<p align="center">
    <a href="https://github.com/makimoto-ai/makimoto-python/actions/workflows/ci.yml"><img src="https://github.com/makimoto-ai/makimoto-python/actions/workflows/ci.yml/badge.svg" alt="GIT CI" /></a>
    <a href="https://pypi.org/project/makimoto-kawa/"><img src="https://img.shields.io/pypi/v/makimoto-kawa?cachebust=1" alt="PyPI Version"/></a>
    <a href="https://pypi.org/project/makimoto-kawa/"><img src="https://img.shields.io/pypi/pyversions/makimoto-kawa?cachebust=1" alt="Python Versions"/></a>
    <a href="https://www.makimoto.ai/?utm_source=github&utm_medium=sdk&utm_id=g001"><img src="https://img.shields.io/badge/Website-Makimoto-blue?logo=googlechrome&logoColor=white" alt="Website" /></a>
    <a href="https://discord.gg/rdFVTa8SmX"><img src="https://img.shields.io/discord/1352140878650540062?logo=discord&logoColor=white&label=Discord&color=5865F2" alt="Discord" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-red.svg" alt="MIT license" /></a>
</p>
    <!-- 
    Future Additions: 
    - # of Contributors
    - other repo reference websites
    GitHub APP
    <a href="https://github.com/apps/ecc-tools"><img src="https://img.shields.io/badge/GitHub%20App-ECC%20Tools-181717?logo=github&logoColor=white" alt="GitHub App" /></a> -->
    

Official Python SDK for [Kawa](https://github.com/makimoto-ai/kawa)'s transcription API. `makimoto` is the shared namespace this SDK lives under, `kawa` is the specific product it talks to, more Makimoto products may get their own subpackage here later.

This is the maintained, typed client, with `pydantic` response models, structured exceptions, and a tested, versioned release process, built on top of the same API as the reference client in the main `kawa` repo. For the interactive [playground](https://github.com/makimoto-ai/kawa/tree/main/demo), full [API docs](https://makimoto-ai.github.io/kawa/service/), and the [OpenAPI spec](https://github.com/makimoto-ai/kawa/blob/main/docs/openapi.json), see the main `kawa` repo. Prefer a zero-dependency, copy-paste client instead of a pip package? See [`kawa_client.py`](https://github.com/makimoto-ai/kawa/blob/main/demo/kawa_client.py) there.

## Install

Requires Python 3.10+.

```bash
pip install makimoto-kawa
```

## Authentication

Create an API key from the Makimoto dashboard: <https://www.makimoto.ai/login>. This is a static key, not the short-lived JWT your browser session uses, it doesn't expire on its own, and it's the only credential this SDK accepts, the transcription endpoints reject a dashboard login JWT outright.

```python
client = kawa.KawaClient(api_key="<your api key>")
```

or set it once as an environment variable and omit the argument entirely:

```bash
export MAKIMOTO_API_KEY="<your api key>"
```

An explicit `api_key` argument always wins over the environment variable if both are set.

## Usage

```python
from makimoto import kawa

client = kawa.KawaClient(api_key="<your api key>")  # or set MAKIMOTO_API_KEY instead

job = client.transcribe("call.mp3", language="en")

if job.status == "succeeded":
    print(job.result.full_text)
else:
    print(job.error)
```

See [`examples/quickstart.py`](https://github.com/makimoto-ai/makimoto-python/blob/main/examples/quickstart.py) for a complete, runnable script, it ships with a small sample audio file, so `python examples/quickstart.py` works out of the box once `MAKIMOTO_API_KEY` is set.

`transcribe()` submits the recording and polls until it's done in one call. After an hour with no traffic the models shut down, and the next job waits several minutes for them to start again, so it keeps polling for up to 20 minutes (`timeout=`), checking less often as the wait goes on and retrying after a 429, a 500, 502, 503 or 504, or a network error. The submission is retried the same way, except after a 429 for an exceeded quota, and every attempt sends the same `idempotency_key` (a new UUID unless you pass one), so a retry can't create a second job. If the submission still fails at the time limit, `transcribe()` raises that error, since there is no job to pick up. If the job still isn't done it raises `KawaTimeoutError` with the `job_id`; the job carries on server-side, so pick it up with `poll(exc.job_id)`. MP3, WAV, M4A and FLAC files up to 15 MB are accepted; anything over 4 MB is uploaded straight to storage first, automatically. For manual control, e.g. streaming live status updates to a UI, the lower-level primitives are still there:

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

Fetch or delete any job (transcription, summary, or tags) by its `job_id`:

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
for job in client.iter_jobs(status="succeeded"):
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

Pass a succeeded transcription's `job_id` instead, as `client.redact(job.job_id)`, to get its redacted segments in `result.segments` too. Entity positions count UTF-16 code units, so they differ from Python string indices after an emoji. The `kawa.RedactedEntity` docstring shows how to convert them. While detection is at capacity, the API answers 503 `REDACTION_BUSY` and `redact()` retries for up to a minute. It retries no other error.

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

See [`examples/quickstart_async.py`](https://github.com/makimoto-ai/makimoto-python/blob/main/examples/quickstart_async.py) for a complete, runnable script.

## Errors

Every call raises `kawa.KawaError` on an API-level failure (bad status code, or a response that doesn't match the expected shape), and `kawa.KawaTimeoutError` (a `TimeoutError` carrying the `job_id`) from `transcribe()` if a job isn't done within its time limit. A failed transcription job (`status == "failed"`) is not an exception, it's a normal result, check `.status`/`.error` as shown above.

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

## Development

See [`CONTRIBUTING.md`](https://github.com/makimoto-ai/makimoto-python/blob/main/CONTRIBUTING.md).

## Licence

[MIT](https://github.com/makimoto-ai/makimoto-python/blob/main/LICENSE)
