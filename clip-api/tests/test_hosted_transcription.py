"""Hosted transcription (TRANSCRIPTION_PROVIDER=whisper_api): the same chunks as the local provider, sent to an
OpenAI-compatible transcription endpoint. No test here uses the network: every request goes to a mock transport."""
import json
import logging
import time

import httpx
import pytest

from app import worker
from app.config import Settings, get_settings
from app.pipeline import PipelineError, PipelineTimeout
from app.pipeline import stt
from app.pipeline.ff import Deadline
from app.pipeline.heard import Heard, has_words
from app.pipeline.stt import HOSTED, HostedApi, HostedWhisperProvider, complete, parse_hosted, provider_for, wav_duration
from app.pipeline.transcribe import Transcript
from tests.test_api import upload
from tests.test_launch import FakeAI
from tests.test_stt import Counting, tone

KEY = "hosted-test-key-0123456789abcdef"
API = HostedApi("https://stt.test/openai/v1", KEY, "whisper-large-v3-turbo", parallel=3)


def reply(words, segments=None, text=None):
    """A verbose_json reply: words as (start, end, word), segments as (start, end, text) or dicts."""
    segs = [s if isinstance(s, dict) else {"start": s[0], "end": s[1], "text": s[2]} for s in (segments or [])]
    return {"text": text if text is not None else " ".join(w[2] for w in words),
            "words": [{"start": a, "end": b, "word": w} for a, b, w in words], "segments": segs}


class Host:
    """A mock transcription host: answers each request from `answers` (a list, or a function of the request)."""
    def __init__(self, answers):
        self.answers, self.requests = answers, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        got = self.answers(request) if callable(self.answers) else self.answers[min(len(self.requests), len(self.answers)) - 1]
        return got if isinstance(got, httpx.Response) else httpx.Response(200, json=got)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


def test_a_reply_becomes_a_transcript_with_times_inside_the_piece():
    t = parse_hosted(reply([(0.5, 0.9, " oh"), (0.9, 1.4, "no "), (58.0, 61.5, "late")],
                           [(0.5, 1.4, " oh no "), (58.0, 61.5, "late")]), length=60.0)
    assert t.words == [(0.5, 0.9, "oh"), (0.9, 1.4, "no"), (58.0, 60.0, "late")]          # trimmed, clamped to the piece
    assert t.segments == [(0.5, 1.4, "oh no"), (58.0, 60.0, "late")] and t.turns is None
    assert parse_hosted({"text": "", "words": [], "segments": []}, 10.0) == Transcript()  # silence: nothing, no error
    only_words = parse_hosted({"text": "a b", "words": [{"start": 1, "end": 2, "word": "a"}, {"start": 2, "end": 3, "word": "b"}]}, 10.0)
    assert only_words.segments == [(1.0, 3.0, "a b")]                                     # a host without segments


def test_text_made_up_over_noise_is_dropped_by_whispers_own_rule():
    noise = {"start": 10.0, "end": 14.0, "text": "Thanks for watching!", "no_speech_prob": 0.9, "avg_logprob": -1.4}
    sure = {"start": 20.0, "end": 22.0, "text": "he got me", "no_speech_prob": 0.9, "avg_logprob": -0.2}   # confident: kept
    t = parse_hosted(reply([(10.2, 11.0, "Thanks"), (11.0, 13.5, "watching!"), (20.0, 21.0, "he"), (21.0, 22.0, "got")],
                           [noise, sure]), 60.0)
    assert [w for _, _, w in t.words] == ["he", "got"] and t.segments == [(20.0, 22.0, "he got me")]
    assert parse_hosted(reply([(10.2, 11.0, "Thanks")], [noise]), 60.0) == Transcript()   # only noise: silence


def test_text_without_word_timings_is_refused_not_guessed(caplog):
    with caplog.at_level(logging.ERROR, logger="clipapi.stt"), pytest.raises(PipelineError) as e:
        parse_hosted({"text": "oh no", "segments": [{"start": 0, "end": 2, "text": "oh no"}]}, 10.0)
    assert e.value.code == "transcription_failed" and e.value.message == stt.UNAVAILABLE
    assert "without word timings" in caplog.text
    with pytest.raises(PipelineError):
        parse_hosted({"text": "oh no"}, 10.0)


def test_the_provider_sends_every_chunk_once_and_returns_absolute_times_in_order(tmp_path):
    wav, progress = tone(tmp_path / "long.wav", 700, quiet=(292, 588)), []
    host = Host(lambda request: reply([(1.0, 1.4, "word")], [(1.0, 1.4, "word")]))
    out = HostedWhisperProvider(API, "en", chunk_sec=300, client=host.client()).transcribe_file(
        wav, tmp_path, on_progress=lambda k, n: progress.append((k, n)))
    assert [w[0] for w in out.words] == [1.0, 293.5, 589.5]                               # each chunk's start + 1 s, in order
    assert sorted(progress) == [(1, 3), (2, 3), (3, 3)] and len(host.requests) == 3
    assert not list(tmp_path.glob("stt-api*.wav"))                                        # the pieces are cleaned up
    request = host.requests[0]
    assert str(request.url) == "https://stt.test/openai/v1/audio/transcriptions" and request.method == "POST"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    body = request.read()
    for field, value in (("model", "whisper-large-v3-turbo"), ("response_format", "verbose_json"), ("language", "en"),
                         ("temperature", "0")):
        assert f'name="{field}"\r\n\r\n{value}\r\n'.encode() in body
    assert body.count(b'name="timestamp_granularities[]"') == 2                           # word and segment
    assert b'filename="stt-api' in body and b"Content-Type: audio/wav" in body and b"RIFF" in body


def test_no_language_is_sent_when_none_is_known_and_long_chunks_are_capped(tmp_path):
    host = Host(lambda request: reply([]))
    provider = HostedWhisperProvider(API, None, chunk_sec=1800, client=host.client())
    assert provider.chunk_sec == 600                       # 19.2 MB of 16 kHz mono WAV: under the hosts' 25 MB limit
    provider.transcribe_file(tone(tmp_path / "s.wav", 30), tmp_path)
    assert b'name="language"' not in host.requests[0].read()
    assert provider.model == "api:whisper-large-v3-turbo" and has_words(provider.model)


def test_a_busy_or_failing_host_is_tried_again_and_a_refusal_is_not(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(stt, "_sleep", lambda s: None)
    wav = tone(tmp_path / "s.wav", 30)
    host = Host([httpx.Response(429), httpx.Response(503), reply([(1.0, 1.4, "word")])])
    out = HostedWhisperProvider(API, "en", client=host.client()).transcribe_file(wav, tmp_path)
    assert out.words == [(1.0, 1.4, "word")] and len(host.requests) == 3
    for status in (401, 400):
        refused = Host([httpx.Response(status, json={"error": {"message": f"bad key {KEY}"}})])
        with caplog.at_level(logging.INFO), pytest.raises(PipelineError) as e:
            HostedWhisperProvider(API, "en", client=refused.client()).transcribe_file(wav, tmp_path)
        assert len(refused.requests) == 1 and e.value.code == "transcription_failed"
        assert e.value.message == stt.UNAVAILABLE                                         # what a user sees: no setting names
    down = Host([httpx.Response(500)])
    with pytest.raises(PipelineError) as e:
        HostedWhisperProvider(API, "en", client=down.client()).transcribe_file(wav, tmp_path)
    assert len(down.requests) == stt.HOSTED_TRIES and e.value.code == "transcription_failed"
    assert KEY not in caplog.text and "HTTP 401" in caplog.text                           # the status is logged, never the key


def test_a_network_error_is_tried_again_and_the_deadline_stops_it(tmp_path, monkeypatch):
    monkeypatch.setattr(stt, "_sleep", lambda s: None)
    wav, calls = tone(tmp_path / "s.wav", 30), []

    def flaky(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("no route")
        return reply([(1.0, 1.4, "word")])
    assert HostedWhisperProvider(API, "en", client=Host(flaky).client()).transcribe_file(wav, tmp_path).words
    gone = Deadline(0.001)
    time.sleep(0.01)
    with pytest.raises(PipelineTimeout):
        HostedWhisperProvider(API, "en", client=Host(flaky).client()).transcribe_file(wav, tmp_path, deadline=gone)


def test_the_provider_is_chosen_by_name_and_refused_when_it_is_not_configured():
    local = Counting()
    local.language = "es"
    got = provider_for(HOSTED, local, 120, 2, api=API)
    assert isinstance(got, HostedWhisperProvider) and got.language == "es" and got.chunk_sec == 120
    assert provider_for(HOSTED, None, api=API) is None                 # a server that transcribes nothing: as with local
    with pytest.raises(PipelineError, match="not configured"):
        provider_for(HOSTED, local)
    with pytest.raises(PipelineError, match="TRANSCRIPTION_API_KEY is not set") as e:
        provider_for(HOSTED, local, api=HostedApi("https://stt.test/v1", "", "m"))
    assert e.value.code == "transcription_unavailable"
    assert HostedApi("http://stt.test/v1", KEY, "m").problems() == [
        "TRANSCRIPTION_API_URL must be an https URL (the API base, e.g. https://host/openai/v1)"]
    assert KEY not in " ".join(HostedApi("http://stt.test", KEY, "").problems())


def test_settings_local_by_default_and_production_refuses_a_half_configured_host():
    assert Settings.model_fields["transcription_provider"].default == "local" and Settings().transcription_api is None
    s = Settings(transcription_provider="whisper_api", transcription_api_url=" https://stt.test/v1 ",
                 transcription_api_key=KEY, transcription_api_model="whisper-large-v3-turbo")
    assert s.transcription_api == HostedApi("https://stt.test/v1", KEY, "whisper-large-v3-turbo", 4)
    prod = dict(env="prod", secret_key="x" * 40, database_url="postgresql+psycopg://u:p@db/clip", auto_verify_email=False,
                email_provider="resend", resend_api_key="re_test",
                # what production also requires since the security remediation (#274): admin MFA, object storage,
                # and a Stripe pair that is both set or both empty
                admin_mfa_required=True, storage_backend="s3", s3_bucket="clips", s3_access_key_id="id",
                s3_secret_access_key="secret", s3_endpoint_url="https://example.r2.cloudflarestorage.com",
                stripe_secret_key="", stripe_webhook_secret="")
    Settings(**prod).check_production()                                                   # local: nothing more to set
    with pytest.raises(RuntimeError, match="TRANSCRIPTION_API_KEY is not set") as e:
        Settings(**prod, transcription_provider="whisper_api", transcription_api_url="https://stt.test/v1",
                 transcription_api_model="m").check_production()
    assert "TRANSCRIPTION_API_URL" not in str(e.value)
    for bad in (0, 17):
        with pytest.raises(Exception):
            Settings(transcription_api_parallel=bad)


def test_a_whole_transcript_from_the_host_is_kept_with_word_timings(tmp_path):
    wav = tone(tmp_path / "talk.wav", 40)
    host = Host(lambda request: reply([(float(k), k + 0.4, "full") for k in range(0, 40, 2)],
                                      [(float(k), k + 0.4, "full") for k in range(0, 40, 2)]))
    heard = Heard()
    doc = complete(heard, wav, wav_duration(wav), HostedWhisperProvider(API, "en", client=host.client()), tmp_path)
    assert doc["model"] == "api:whisper-large-v3-turbo" and len(doc["segments"]) == 20
    assert heard.covers(0.0, 40.0) and heard.window(4.0, 9.0, None)[0].words               # the judge and the AI pass read it


@pytest.fixture
def hosted(monkeypatch):
    """The worker configured for the hosted provider, with whole transcription on; yields the mock host's setter."""
    s = get_settings()
    monkeypatch.setattr(s, "transcription_provider", "whisper_api")
    monkeypatch.setattr(s, "transcription_api_url", "https://stt.test/openai/v1")
    monkeypatch.setattr(s, "transcription_api_key", KEY)
    monkeypatch.setattr(s, "transcription_api_model", "whisper-large-v3-turbo")
    monkeypatch.setattr(s, "transcribe_whole", True)
    monkeypatch.setattr(stt, "_sleep", lambda sec: None)

    def use(host: Host) -> Host:
        monkeypatch.setattr(stt, "_http", host.client)
        return host
    return use


def _clip_job(client, headers, video):
    up = upload(client, headers, video)
    job_id = client.post("/v1/clips", json={"upload_id": up["upload_id"], "options": {"max_clips": 1, "clip_length": 10}},
                         headers=headers).json()["job_id"]
    return up, job_id


def test_a_clip_job_transcribes_the_whole_video_at_the_host_and_stores_it(client, user, video, transcriber, hosted):
    headers, _ = user
    host = hosted(Host(lambda request: reply([(float(k), k + 0.4, "full") for k in range(0, 40, 2)],
                                             [(float(k), k + 0.4, "full") for k in range(0, 40, 2)])))
    up, job_id = _clip_job(client, headers, video)
    assert worker.run_once(transcriber, indexer=Counting(), ai=FakeAI()) == "SUCCEEDED"
    result = client.get(f"/v1/jobs/{job_id}", headers=headers).json()["result"]
    assert len(host.requests) == 1 and result["counts"]["transcribed_whole_sec"] == pytest.approx(40, abs=1)
    assert "transcribe_whole_failed" not in result["counts"]
    stored = client.get(f"/v1/transcripts/{up['upload_id']}", headers=headers)
    assert stored.status_code == 200 and json.dumps(stored.json()).count("full") >= 20


def test_a_clip_job_still_makes_clips_when_the_host_is_down(client, user, video, transcriber, hosted, caplog):
    headers, _ = user
    host = hosted(Host([httpx.Response(503)]))
    before = client.get("/v1/credits", headers=headers).json()
    _, job_id = _clip_job(client, headers, video)
    with caplog.at_level(logging.WARNING):
        assert worker.run_once(transcriber, indexer=Counting(), ai=FakeAI()) == "SUCCEEDED"
    job = client.get(f"/v1/jobs/{job_id}", headers=headers).json()
    assert len(host.requests) == stt.HOSTED_TRIES and job["result"]["counts"]["transcribe_whole_failed"] == 1
    assert len(job["clips"]) == 1 and "transcribed_whole_sec" not in job["result"]["counts"]
    assert "whole transcription failed" in caplog.text and KEY not in caplog.text
    after = client.get("/v1/credits", headers=headers).json()
    assert after != before                                  # the job was charged as any finished clip job is


def test_the_worker_refuses_to_start_with_a_half_configured_host(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "transcription_provider", "whisper_api")
    with pytest.raises(PipelineError, match="not configured"):
        worker.stt_provider(None)
    monkeypatch.setattr(s, "transcription_provider", "local")
    assert worker.stt_provider(None) is None
