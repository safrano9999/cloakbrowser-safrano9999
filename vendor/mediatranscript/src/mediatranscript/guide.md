# MediaTranscript guide

Use MediaTranscript to turn a supported media URL, including a YouTube video, into readable text or timestamped subtitles. A saved job ID works across client reconnects. If you already have the ID of a completed job, go straight to step 3.

## From a video to its transcript

1. Call `mediatranscript_start_transcription` with `{"url":"https://www.youtube.com/watch?v=VIDEO_ID"}`. Keep the returned `job_id`. With the default settings the worker tries captions first, then the configured speech backends. Pass `language` to request a specific language. To select speech recognition directly, use `backend="whisper"` for local processing or `backend="azure"` for a configured Azure Speech service.
2. Call `mediatranscript_get_status` with `{"job_id":"JOB_ID"}`. While the job is running, its state and progress tell you how far it has reached. When the state is `done`, the transcript is ready. For `failed`, read the reported error. A disconnected client can return later with the same ID.
3. Call `mediatranscript_get_transcript` with `{"job_id":"JOB_ID"}`. Read the full transcript from `content`. The explicit form is `{"job_id":"JOB_ID","full":true}`. Both return all segments in one response, including transcripts longer than 500 segments.

## Choose the output

| What you need | Arguments in addition to `job_id` | What you get |
| --- | --- | --- |
| Read or summarize the whole transcript | None | Plain text with one line per segment |
| Work with timestamps | `{"format":"json"}` | An array of segments with `start` and `end` in seconds and `text` |
| Export subtitles | `{"format":"srt"}` or `{"format":"vtt"}` | A complete SRT or WebVTT document |
| Fit a smaller client response | `{"limit":100}` | Up to 100 segments and a `next_offset` |
| Resume a page | `{"offset":100,"limit":100}` | Segments starting at zero-based index 100 |

An explicit `offset` or `limit` always selects a page, even with `full=true`. With `full=false` alone, the first page contains up to 100 segments. Each page accepts a limit from 1 to 500. Use the returned `next_offset` for the following page. It is `null` at the end. `total` is the segment count for the entire transcript.

## Tool reference

These are the names on the CloakBrowser endpoint. On the standalone MediaTranscript server, omit the `mediatranscript_` prefix.

| Tool | When to use it |
| --- | --- |
| `mediatranscript_guide` | Open this guide. Takes no arguments. |
| `mediatranscript_start_transcription` | Submit a URL once. Returns the job ID immediately while the worker fetches and processes the media. |
| `mediatranscript_get_status` | Check one job's state, progress and errors by ID. |
| `mediatranscript_get_metadata` | Look up the source URL, title, duration and detected language after extraction. |
| `mediatranscript_get_transcript` | Read a completed job in full or request a page in the format you need. |
| `mediatranscript_get_summary` | Preview a job. Completed jobs include the segment count and the text of the first 20 segments. |
| `mediatranscript_list_jobs` | Recover a missing job ID or check a submission after reconnecting. Lists recently updated jobs first. The default limit is 50. |
| `mediatranscript_cancel_job` | Request cancellation of a queued or running job by ID. Use `get_status` to see when the worker finishes. |
| `mediatranscript_delete_job` | Permanently remove a finished job and its stored transcript by ID. For an active job, cancel it and wait until it finishes first. |
