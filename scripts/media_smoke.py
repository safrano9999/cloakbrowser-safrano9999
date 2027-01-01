#!/usr/bin/env python3
"""Real merged MCP/worker/restart acceptance; GitHub-hosted runners only."""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request

from mcp_smoke import rpc

ENDPOINT = os.getenv("MCP_ENDPOINT", "http://127.0.0.1:13002/mcp")
CONTAINER = "cloakbrowser-media"
PREFIX = "mediatranscript_"


def initialize():
    headers = {}
    result = rpc(ENDPOINT, headers, 1, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "media-acceptance", "version": "1"}})
    assert "error" not in result, result
    headers["MCP-Protocol-Version"] = result["result"]["protocolVersion"]
    rpc(ENDPOINT, headers, None, "notifications/initialized", {})
    return headers


def disconnect(headers):
    with urllib.request.urlopen(urllib.request.Request(ENDPOINT, headers=headers, method="DELETE"), timeout=10):
        pass


def call(headers, name, **arguments):
    response = rpc(ENDPOINT, headers, 2, "tools/call", {"name": PREFIX + name, "arguments": arguments}, timeout=50)
    assert "error" not in response and not response["result"].get("isError"), response
    result = response["result"]
    return result.get("structuredContent") or json.loads(next(c["text"] for c in result["content"] if c["type"] == "text"))


def wait_job(headers, identifier, terminal="done", timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = call(headers, "get_status", job_id=identifier)
        if job["state"] in {"done", "cancelled", "failed"}:
            assert job["state"] == terminal, job
            return job
        time.sleep(1)
    raise AssertionError("Media job did not finish within its acceptance timeout")


def health():
    with urllib.request.urlopen(ENDPOINT.removesuffix("/mcp") + "/healthz", timeout=5) as response:
        return json.load(response)


def wait_health():
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            value = health()
            if value["ready"] and value["mediatranscript"]["healthy"]:
                return
        except OSError:
            pass
        time.sleep(1)
    raise AssertionError("Media service did not become healthy")


def child_pid(kind, kill=False):
    # Targets only this runner container's owned media child, never a host PID.
    script = '''
import json,os,signal,sys
from pathlib import Path
kind,kill=sys.argv[1:]
matches=[]
for p in Path('/proc').glob('[0-9]*/cmdline'):
 try:
  args=p.read_bytes().split(b'\\0')
  if (kind=='worker' and len(args)>1 and args[1].endswith(b'/media_worker.py')) or (kind=='stdio' and args[1:4]==[b'-m',b'mediatranscript',b'stdio']):
   matches.append(int(p.parent.name))
 except (FileNotFoundError,PermissionError): pass
assert len(matches)==1,matches
if kill=='yes': os.kill(matches[0],signal.SIGKILL)
print(matches[0])
'''
    return int(subprocess.check_output(["docker", "exec", CONTAINER, "python3", "-c", script, kind, "yes" if kill else "no"], text=True))


def main():
    assert os.environ.get("GITHUB_ACTIONS") == "true", "Run this acceptance on a GitHub-hosted runner only"
    wait_health()
    headers = initialize()
    try:
        listed = rpc(ENDPOINT, headers, 3, "tools/list", {})["result"]["tools"]
        names = [t["name"] for t in listed]
        assert len(names) == len(set(names))
        media_names = [name for name in names if name.startswith(PREFIX)]
        assert len(media_names) == 9
        guide = rpc(ENDPOINT, headers, 30, "tools/call", {"name": PREFIX + "guide", "arguments": {}})["result"]
        assert all(name in guide["content"][0]["text"] for name in media_names)
        blocked = rpc(ENDPOINT, headers, 4, "tools/call", {"name": PREFIX + "start_transcription", "arguments": {"url": "http://127.0.0.1/private"}})
        assert "error" in blocked or blocked["result"].get("isError"), blocked
        started = time.monotonic()
        identifier = call(headers, "start_transcription", url="https://fixture.example.invalid/subtitle", language="en")["job_id"]
        assert time.monotonic() - started < 5
        disconnect(headers)
        headers = initialize()
        job = wait_job(headers, identifier)
        assert job["source"] == "manual_subtitles"
        first = call(headers, "get_transcript", job_id=identifier, offset=0, limit=1)
        second = call(headers, "get_transcript", job_id=identifier, offset=first["next_offset"], limit=1)
        assert first["content"] == "Persistent media transcript." and second["content"] == "Second segment."
        for format in ("srt", "vtt", "json"):
            assert call(headers, "get_transcript", job_id=identifier, format=format)["content"]
        assert call(headers, "get_metadata", job_id=identifier)["title"] == "Media acceptance"
        assert call(headers, "get_summary", job_id=identifier)["segment_count"] == 2
        assert any(j["id"] == identifier for j in call(headers, "list_jobs")["jobs"])
        print("Media subtitles: nine merged tools, paging and client disconnect persistence verified", flush=True)

        worker = child_pid("worker")
        child_pid("stdio", kill=True)
        # Reconnecting the internal MCP endpoint must not replace the worker.
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            try:
                assert call(headers, "get_status", job_id=identifier)["state"] == "done"
                break
            except AssertionError:
                time.sleep(1)
        else:
            raise AssertionError("Internal stdio endpoint did not recover")
        assert child_pid("worker") == worker

        interrupted = call(headers, "start_transcription", url="https://fixture.example.invalid/restart")["job_id"]
        # Wait until the worker has claimed the job before interrupting it.
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and call(headers, "get_status", job_id=interrupted)["state"] == "queued":
            time.sleep(0.1)
        child_pid("worker", kill=True)
        assert wait_job(headers, interrupted)["source"] == "manual_subtitles"
        assert child_pid("worker") != worker

        cancelled = call(headers, "start_transcription", url="https://fixture.example.invalid/cancel")["job_id"]
        call(headers, "cancel_job", job_id=cancelled)
        wait_job(headers, cancelled, terminal="cancelled")
        call(headers, "delete_job", job_id=cancelled)
        print("Media recovery: internal endpoint, worker restart and cancellation verified", flush=True)

        # Real CPU inference with a tiny model and runner-generated speech.
        whisper = call(headers, "start_transcription", url="https://fixture.example.invalid/speech", model="tiny", language="en", force_whisper=True)["job_id"]
        assert wait_job(headers, whisper, timeout=360)["source"] == "whisper"
        assert call(headers, "get_transcript", job_id=whisper)["content"].strip()
        print("Media Whisper: actual CPU model inference verified", flush=True)

        status = rpc(ENDPOINT, headers, 5, "tools/call", {"name": "cloakbrowser_sessions", "arguments": {}})["result"]
        data = status.get("structuredContent") or json.loads(status["content"][0]["text"])
        assert data["sessions"] == [], data
        disconnect(headers)
        headers = None
        subprocess.run(["docker", "restart", CONTAINER], check=True, stdout=subprocess.DEVNULL)
        wait_health()
        headers = initialize()
        assert call(headers, "get_transcript", job_id=identifier)["total"] == 2
        assert call(headers, "get_status", job_id=whisper)["source"] == "whisper"
        for job_id in (identifier, interrupted, whisper):
            call(headers, "delete_job", job_id=job_id)
        assert call(headers, "list_jobs")["jobs"] == []
        print("Media container restart: persisted jobs/results retained; no browser sessions created", flush=True)
    finally:
        if headers:
            disconnect(headers)


if __name__ == "__main__":
    main()
