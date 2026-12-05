"""All configuration comes from environment variables (see .env.example)."""
import json
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_PACKS = json.dumps([
    # PLACEHOLDER PRICES. Set real ones after measuring cost per source minute.
    {"id": "pack_300", "name": "300 credits", "credits": 300, "price_cents": 499},
    {"id": "pack_1000", "name": "1,000 credits", "credits": 1000, "price_cents": 1299},
    {"id": "pack_5000", "name": "5,000 credits", "credits": 5000, "price_cents": 4999},
])

# Premium AI thumbnails (#140): the named looks a user picks from. Each prompt describes a look only; the fixed
# rules (keep the face, add nothing, no text, brand-safe) are in app/imagegen/prompts.py and always come first.
# Override with PREMIUM_THUMB_STYLES (the same JSON shape).
DEFAULT_THUMB_STYLES = json.dumps([
    {"id": "cinematic", "name": "Cinematic",
     "prompt": "a cinematic film still: teal and orange color grade, soft volumetric light, gentle haze and depth in "
               "the background, rich contrast, a subtle vignette"},
    {"id": "high_energy", "name": "High-energy gaming",
     "prompt": "a high-energy gaming thumbnail: punchy saturated colors, strong colored rim light on the person, a "
               "soft glow outline around them, vivid contrast and motion energy in the existing background"},
    {"id": "clean", "name": "Clean professional",
     "prompt": "a clean professional look: balanced natural colors, crisp detail, soft even lighting, a slightly "
               "calmer, less cluttered background"},
    {"id": "dramatic", "name": "Dramatic",
     "prompt": "a dramatic look: deep shadows, moody low-key lighting with one strong key light on the person, a "
               "dark vignette and an intense atmosphere"},
])


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "dev"  # "prod" enables startup safety checks
    database_url: str = "sqlite:///./data/dev.db"
    data_dir: str = "./data"
    secret_key: str = "dev-insecure-change-me"
    # During a SECRET_KEY rotation only: the old key, still accepted when reading tokens (never used to sign), so
    # sessions and emailed links made before the rotation keep working until they expire. Remove it afterwards.
    secret_key_previous: str = ""
    public_api_url: str = "http://localhost:8000"
    public_web_url: str = "http://localhost:3000"
    cors_origins: str = "http://localhost:3000"

    # Storage: "local" (dev/tests) or "s3" (Cloudflare R2 or any S3-compatible store)
    storage_backend: str = "local"
    s3_endpoint_url: str = ""
    s3_bucket: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_region: str = "auto"
    signed_url_ttl_sec: int = 1800    # SEC-013: capability URLs are bearer secrets; keep short
    retention_days: int = 7

    # Limits and cost guards
    max_upload_bytes: int = 8 * 1024 ** 3
    max_duration_sec: int = 6 * 3600
    min_duration_sec: int = 20
    max_concurrent_jobs_per_account: int = 2
    rate_limit_per_minute: int = 120
    signup_limit_per_ip_per_hour: int = 5
    login_limit_per_ip_per_minute: int = 10
    accept_jobs: bool = True          # kill switch: false rejects new jobs
    daily_minutes_cap: int = 6000     # global source minutes accepted per UTC day
    job_timeout_factor: float = 3.0   # job timeout = max(900 s, duration * factor)
    max_render_sec: int = 6 * 3600    # reframe/captions: max video rendered per job
    charge_once_per_upload: bool = True   # after a video is analysed once, tools only charge for minutes rendered
    visual_search: bool = True        # Video Finder also searches what is on screen (CLIP)
    # trio, grid4, ots and the auto layout chosen per moment are our own reading of WayinVideo's names, not yet
    # checked on real gaming footage. Off: they are not offered and auto draws one layout per video, as before.
    provisional_layouts: bool = False
    stale_job_minutes: int = 5        # RUNNING job with no heartbeat for this long is failed + refunded

    # Link import (app/ingest, agent E). An import is free; the imported file then follows the upload limits
    # above, so the lower of the two applies. The downloaders' own options are fixed in code, not settings.
    imports_enabled: bool = True              # kill switch: false refuses new imports and stops queued ones
    import_max_bytes: int = 8 * 1024 ** 3     # largest file an import may download
    import_max_duration_sec: int = 6 * 3600   # longest video an import may bring in
    import_timeout_sec: int = 1800            # the whole download; a slower one is stopped

    # Credits
    free_signup_credits: int = 30
    credit_packs: str = DEFAULT_PACKS
    currency: str = "usd"

    # Auth and email
    jwt_ttl_hours: int = 24           # SEC-006: was 168; shorter session reduces XSS/stolen-token blast radius
    # Admin TOTP step-up (SEC-004). Off in dev/tests so existing admin fixtures keep working; required in prod.
    admin_mfa_required: bool = False
    admin_mfa_ttl_sec: int = 900      # how long a verified amfa claim stays valid for admin routes
    auto_verify_email: bool = True    # dev default; set false in prod once email delivery works
    # Email (app/emailer.py): resend | smtp | none. Empty: smtp when SMTP_HOST is set, otherwise none.
    email_provider: str = ""
    resend_api_key: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    email_from: str = "noreply@clutchclips.io"
    # Signup without accept_policies=true is refused (422 terms_required). Off by default so API clients written
    # before consent records keep working; the website always sends it. Owner decision (app/legal.py).
    require_terms_acceptance: bool = False
    # Copyright and likeness reports (app/trust.py). TRUST_ADMIN_EMAIL: where new-report notices go (comma
    # separated); empty = every active admin account. Limits are per sender IP and per claimant email.
    trust_admin_email: str = ""
    trust_reports_per_ip_per_hour: int = 5
    trust_reports_per_ip_per_day: int = 20
    trust_reports_per_email_per_day: int = 3
    # Creators League (app/league.py). Limits: entries and profile edits per account, public reads per address.
    # LEAGUE_CASH_PRIZES_APPROVED: an admin can show cash amounts on a competition only when this is true. Leave
    # it false until the official rules have been reviewed by a lawyer (owner decision).
    league_submits_per_hour: int = 5
    league_profile_edits_per_hour: int = 10
    league_reads_per_minute: int = 120
    league_cash_prizes_approved: bool = False
    # Repeat infringers (owner, 2026-11-18: three strikes). Strikes expire after this many days; 0 = never.
    # Both are owner decisions (app/trust_decisions.py).
    repeat_infringer_strikes: int = 3
    repeat_infringer_strike_days: int = 0

    # Stripe
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    # Stripe Price IDs for the plans in app/plans.py (created by the owner in Stripe, see DEPLOY.md). Prices and
    # credits themselves live in app/plans.py only; a plan whose Price ID is empty cannot be bought.
    stripe_price_starter_month: str = ""
    stripe_price_starter_year: str = ""
    stripe_price_pro_month: str = ""
    stripe_price_pro_year: str = ""
    stripe_price_scale_month: str = ""
    stripe_price_scale_year: str = ""

    # AI titles, hashtags and the AI rating of each clip (optional; off when the key is empty). The rating is the
    # model's opinion of the clip, 0-100, never a probability or prediction of views or virality.
    anthropic_api_key: str = ""
    ai_model: str = "claude-haiku-5-5"
    # (U3) With the AI key and a whole transcript of the upload, an LLM reads the transcript in 5-minute chunks and
    # proposes moments for the judge (app/pipeline/llm_pass.py). Costs tokens per job (measured in the U3 PR);
    # false: candidates are nominated from the signals only, as before.
    llm_pass: bool = True
    # Frames of each candidate the AI judge is shown, spread over it in time order: 1 (the middle frame only, as
    # before), 3 or 5. More frames show what happens on screen (a chase, a kill, a reaction) and cost more input
    # tokens per candidate: each 640-pixel frame is roughly 300 tokens. Costs tokens per job; no credit price changes.
    judge_frames: int = 3
    # (U4) Automatic discovery (a clip-length bucket and no clip count): the AI rating (0-100) a moment needs to become
    # a clip. No quota: a video gets as many clips as it has moments this good, never filler. Tune on tuning videos.
    clip_quality_floor: int = Field(40, ge=0, le=100)
    # Per-game weights of the five sub-scores, for ranking only: JSON {"<game or genre or default>": {"hook": n,
    # "payoff": n, "clarity": n, "emotion": n, "pacing": n}}. Empty: every game ranks by the plain mean. Fill it from
    # scripts/fit_score_weights.py, which fits on the owner's labels (tuning videos only).
    score_weights: str = ""
    # The server's weights for the moment signals, over the pipeline's hand-set defaults (pipeline.WEIGHTS): JSON
    # {"<signal>": weight 0 to 5}, e.g. {"gunshot": 0.5, "laughter": 0.25}. Empty: the defaults. A template's own
    # weights still win for the signals it names. This is how a signal that ships at 0 (sound events, HUD text) is
    # turned on without a code change, after scripts/fit_signal_weights.py measured it on the owner's labels.
    signal_weights: str = ""

    # Premium AI thumbnails (#140, paid; owner OK 2026-11-17). Off until real provider testing and a quality check
    # are done: off, the premium routes answer 404 `premium_thumbnails_off` and /v1/options does not list them. The
    # free frame-based thumbnail is always made and stays free.
    premium_thumbnails: bool = False
    premium_thumb_credits: int = Field(25, ge=1)      # what one premium thumbnail costs: the only price used
    gemini_api_key: str = ""                          # Gemini Nano Banana 2.1 (image edit); a billing-enabled key only
    gemini_image_model: str = "gemini-nano-banana-2.1"
    gemini_image_size: str = "2K"                     # 1K | 2K | 4K (upper-case K)
    premium_thumb_timeout_sec: float = Field(60.0, ge=5, le=300)   # one provider attempt, end to end
    premium_thumb_styles: str = DEFAULT_THUMB_STYLES

    # Pipeline
    whisper_model: str = "small.en"   # captions. "none" disables transcription and captions
    whisper_index_model: str = "base.en"   # full-video search index: smaller and several times faster
    # S5 / #99 GPU plug-in points. Defaults keep the CPU path. Do not flip in production without an
    # owner-OK measured bench (scripts/bench_nvenc.py) and a provisioned GPU worker. Agents never
    # provision paid GPUs. See docs/ops/gpu-bench-recommendations.md.
    video_encoder: str = "libx264"    # libx264 (default) | h264_nvenc (bench / future only)
    whisper_device: str = "cpu"       # cpu (default) | cuda (faster-whisper CUDA stub)
    nvdec: bool = False               # optional -hwaccel cuda; not wired into render_clip yet
    # Whole-recording transcription. "local" runs the Whisper models above. "whisper_api" sends the audio to a hosted
    # Whisper behind the OpenAI-compatible POST <TRANSCRIPTION_API_URL>/audio/transcriptions (app/pipeline/stt.py):
    # it costs money per audio hour at the provider and sends users' audio to that provider (DEPLOY.md, "Hosted
    # transcription"). TRANSCRIBE_PARALLEL chunks run at once for the local model: leave it at 1 on a 4 vCPU server
    # (one model already uses every core) and raise it on a machine with 8 or more (see DEPLOY.md, "Measuring speed").
    transcription_provider: str = "local"
    transcription_api_url: str = ""           # the API base, https only, e.g. https://api.groq.com/openai/v1
    transcription_api_key: str = ""           # set it on the server only, never in chat or git
    transcription_api_model: str = ""         # a model with word timestamps, e.g. whisper-large-v3-turbo
    transcription_api_parallel: int = Field(4, ge=1, le=16)   # chunks uploaded at once (the provider's rate limit)
    transcribe_parallel: int = Field(1, ge=1, le=8)
    transcribe_chunk_sec: int = Field(300, ge=60, le=1800)
    # Clip Maker transcribes the whole recording first (with word timings) and keeps it for every later job on the
    # upload, instead of transcribing candidate windows only. Off by default: on the 4 vCPU droplet the local model
    # makes a 2-hour job slower (see DEPLOY.md, "Transcription settings"); turn it on with a hosted provider or a
    # bigger machine.
    transcribe_whole: bool = False
    # Languages (agent F; app/languages.py). English always uses the two models above, exactly as before. Speech in
    # any other language uses the multilingual model of the same size: empty = worked out from the model above
    # (small.en -> small, base.en -> base). They are public models and are downloaded on first use unless the
    # image already has them (see the PR's "Wiring needed").
    whisper_multilingual_model: str = ""
    whisper_index_multilingual_model: str = ""
    language_detect: bool = True      # no source_lang sent: detect the spoken language. false: assume English, as before
    # Translation (transcripts, subtitle downloads) and video summaries. "none" (default): the feature answers "not
    # configured". "ai": the AI client above (needs ANTHROPIC_API_KEY; costs tokens per use, and nothing is charged
    # for it yet: see the PR's money questions). "standin" marks text instead of translating: tests and demos only.
    translation_provider: str = "none"
    summary_provider: str = "none"
    speaker_provider: str = "none"    # who is speaking, in transcripts. "none": `speaker` is null. No other provider yet
    caption_font: str = "DejaVu Sans"
    worker_poll_sec: float = 2.0
    # Jobs one worker process runs at once. 2 is the most a 4 vCPU / 8 GB server holds (ffmpeg and Whisper
    # both use every core); raise the limit only with a bigger server and a new benchmark.
    worker_concurrency: int = Field(1, ge=1, le=2)
    # Chat-band sample mode for onscreen_chat_motion (signals.CHAT_MOTION_SAMPLES).
    # Default "dense" (fps=2) keeps historical behaviour. For preview latency with chat_region set,
    # prefer "coarse" (fps=0.5 + interpolate, parallel on long VODs) or "sparse" (fps=1); "lite" is
    # sparse-rate at scale=240. Measured on synth-30min: coarse ≈1.8× faster than sparse at equal
    # chat-burst ranking quality; H.264 decode is the floor so density alone cannot reach 2×.
    chat_motion_sample: str = "dense"
    # How many clip encodes one Clip Maker job may run at once (Wave B1). 1 = serial (default, safe on 4 vCPU).
    # Raise on a machine with spare cores after measuring with scripts/job_timings.py; cap 8.
    render_workers: int = Field(1, ge=1, le=8)
    sentry_dsn: str = ""

    # Social publishing (docs/publishing.md). Off by default: routes answer 404 publishing_disabled.
    # Turn on only after platform apps are configured. Tokens encrypted with PUBLISH_TOKEN_KEY (Fernet).
    publishing: bool = False
    publish_token_key: str = ""              # Fernet key: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    publish_token_key_old: str = ""          # previous key during rotation (decrypt only)
    publish_min_ahead_min: int = Field(5, ge=1, le=1440)
    publish_max_ahead_days: int = Field(90, ge=1, le=365)
    publish_per_account_daily_cap: int = Field(50, ge=1, le=500)
    youtube_client_id: str = ""
    youtube_client_secret: str = ""
    tiktok_client_id: str = ""
    tiktok_client_secret: str = ""
    instagram_client_id: str = ""
    instagram_client_secret: str = ""
    facebook_client_id: str = ""
    facebook_client_secret: str = ""

    @field_validator("judge_frames")
    @classmethod
    def _odd_frames(cls, v: int) -> int:
        if v not in (1, 3, 5):      # odd, so the middle frame is always one of them (pipeline.JUDGE_FRAME_CHOICES)
            raise ValueError("JUDGE_FRAMES must be 1, 3 or 5")
        return v

    @property
    def transcription_api(self):
        """Where the hosted transcription provider lives (stt.HostedApi), or None when it is not the provider."""
        if self.transcription_provider != "whisper_api":
            return None
        from .pipeline.stt import HostedApi
        return HostedApi(self.transcription_api_url.strip(), self.transcription_api_key.strip(),
                         self.transcription_api_model.strip(), self.transcription_api_parallel)

    @property
    def packs(self) -> list[dict]:
        return json.loads(self.credit_packs)

    @property
    def thumb_styles(self) -> list[dict]:
        return json.loads(self.premium_thumb_styles)

    @property
    def work_dir(self) -> Path:
        p = Path(self.data_dir) / "work"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def storage_dir(self) -> Path:
        p = Path(self.data_dir) / "storage"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def check_production(self) -> None:
        """Refuse to start in prod with unsafe defaults."""
        if self.env != "prod":
            return
        problems = []
        if self.secret_key == "dev-insecure-change-me" or len(self.secret_key) < 32:
            problems.append("SECRET_KEY must be a random string of 32+ characters")
        if self.secret_key_previous and len(self.secret_key_previous) < 32:
            problems.append("SECRET_KEY_PREVIOUS, when set, must be the old 32+ character SECRET_KEY")
        if self.database_url.startswith("sqlite"):
            problems.append("DATABASE_URL must point at Postgres")
        if self.auto_verify_email:
            problems.append("AUTO_VERIFY_EMAIL must be false (configure email delivery)")
        from .emailer import missing_keys, provider
        if provider(self) not in ("resend", "smtp") or missing_keys(self):
            problems.append("email delivery must be configured: EMAIL_PROVIDER=resend with RESEND_API_KEY, "
                            "or EMAIL_PROVIDER=smtp with SMTP_HOST")
        if self.publishing and not self.publish_token_key:
            problems.append("PUBLISH_TOKEN_KEY must be set when PUBLISHING is true")
        if not self.admin_mfa_required:
            problems.append("ADMIN_MFA_REQUIRED must be true (admin TOTP step-up; SEC-004)")
        # SEC-016: prod must use object storage and a coherent Stripe pair (or neither until billing is live).
        if self.storage_backend != "s3":
            problems.append("STORAGE_BACKEND must be s3 in production (local disk is for dev only)")
        if bool(self.stripe_secret_key) ^ bool(self.stripe_webhook_secret):
            problems.append("STRIPE_SECRET_KEY and STRIPE_WEBHOOK_SECRET must both be set, or both empty")
        api = self.transcription_api
        if api is not None:
            problems += api.problems()        # names the settings; never shows the key
        if problems:
            raise RuntimeError("Unsafe production config: " + "; ".join(problems))


@lru_cache
def get_settings() -> Settings:
    return Settings()
