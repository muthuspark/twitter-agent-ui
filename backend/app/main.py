import os
import hashlib
import ipaddress
import hmac
import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Path as ApiPath, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel

from app.analytics import AnalyticsConfigurationError, AnalyticsDataError, fetch_analytics_summary
from app.articles import ArticleLinkError, ArticleContentError, ArticleImageTimeout, fetch_article, fetch_web_image
from app.config import load_environment
from app.codex_client import (
    CodexConfigurationError,
    CodexError,
    CodexTimeoutError,
    CodexBusyError,
    analyze_with_codex,
    generate_post_ideas_with_codex,
    generate_comment_alternatives_with_codex,
    refine_post_with_codex,
    curate_research_for_essay,
)
from app.editorial import PROFILE_FOCUS, EditorialContextError, load_editorial_context, essay_source
from app.growth import GrowthValidationError, extract_tweet_candidates
from app.storage import GrowthStore
from app.interests import collect_interest_context
from app.feed import fetch_feed_page
from app import twitter_auth
from app.trends import ResearchError, fetch_trending_research
from app import reddit_cli
from app.prospect_search import status as prospect_search_status
from app.prospects import (
    get_run as get_prospect_run, start_run as start_prospect_run, suggest_response,
    compact_run, run_progress, research_details, get_prospect, save_draft, draft_versions, publish_reply,
)
from app.twitter_cli import (
    CliExecutionError,
    CliNotFoundError,
    CliTimeoutError,
    InvalidCliOutputError,
    ValidationError,
    fetch_recent_liked_posts,
    fetch_recent_bookmarked_posts,
    resolve_search_query,
    run_growth_action,
    run_post_action,
    search_tweets,
    get_twitter_account_id,
    get_twitter_account_identity,
)

load_environment()

app = FastAPI(title="Social Media Agent API")

def _normalize_port(value: str) -> str:
    try:
        port = int(value, 10)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("FRONTEND_PORT must be an integer port.") from exc
    if not 1 <= port <= 65535:
        raise RuntimeError("FRONTEND_PORT must be between 1 and 65535.")
    return str(port)


FRONTEND_PORT = _normalize_port(os.environ.get("FRONTEND_PORT", "5177"))
LOCAL_APP_PORTS = {FRONTEND_PORT, _normalize_port(os.environ.get("VITE_PREVIEW_PORT", "4173"))}
def _canonical_origin(value: str) -> str:
    parsed = urlsplit(value.strip().rstrip("/"))
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("Invalid local frontend origin")
    host = parsed.hostname.lower().rstrip(".")
    try: host = ipaddress.ip_address(host).compressed
    except ValueError: pass
    if ":" in host: host = f"[{host}]"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    suffix = "" if (parsed.scheme == "http" and port == 80) or (parsed.scheme == "https" and port == 443) else f":{port}"
    return f"{parsed.scheme.lower()}://{host}{suffix}"


LOCAL_APP_ORIGINS = [
    _canonical_origin(f"{scheme}://{host}:{port}")
    for scheme in ("http", "https")
    for host in ("localhost", "127.0.0.1", "[::1]")
    for port in LOCAL_APP_PORTS
]
LOCAL_APP_ORIGINS.extend(
    _canonical_origin(origin)
    for origin in os.environ.get("TWITTER_AGENT_FRONTEND_ORIGINS", "").split(",")
    if origin.strip()
)
OWNER_SESSION_COOKIE = "twitter_agent_owner"
OWNER_SESSION_SECRET: bytes | None = None
OWNER_SESSION_MAX_AGE = 1800
ARTICLE_FETCH_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="article-fetch")
ARTICLE_FETCH_SLOTS = asyncio.Semaphore(4)
ARTICLE_FETCH_WAITERS = 0
ARTICLE_FETCH_MAX_WAITERS = 8
VERIFIED_ACCOUNT_BINDINGS: dict[str, tuple[str, str | None]] = {}
IMAGE_FETCH_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="article-image")
IMAGE_FETCH_SLOTS = asyncio.Semaphore(4)
IMAGE_FETCH_WAITERS = 0
IMAGE_FETCH_MAX_WAITERS = 8


def _get_owner_session_secret() -> bytes:
    global OWNER_SESSION_SECRET
    if OWNER_SESSION_SECRET is None:
        try:
            OWNER_SESSION_SECRET = twitter_auth.owner_session_secret()
        except OSError as exc:
            raise HTTPException(status_code=503, detail="Local session storage is unavailable.") from exc
    return OWNER_SESSION_SECRET


def _owner_session_signing_key() -> bytes:
    password = os.environ.get("TWITTER_AGENT_OWNER_PASSWORD", "")
    if not password:
        return b""
    return hmac.new(_get_owner_session_secret(), b"owner-session:" + password.encode(), "sha256").digest()


def _owner_session_token() -> str:
    issued_at = str(int(time.time()))
    signature = hmac.new(_owner_session_signing_key(), issued_at.encode(), "sha256").hexdigest()
    return f"{issued_at}.{signature}"


def _valid_owner_session(value: str) -> bool:
    try:
        issued_at_text, signature = value.split(".", 1)
        issued_at = int(issued_at_text)
    except (ValueError, AttributeError):
        return False
    now = int(time.time())
    if issued_at < now - OWNER_SESSION_MAX_AGE or issued_at > now:
        return False
    signing_key = _owner_session_signing_key()
    if not signing_key:
        return False
    expected = hmac.new(signing_key, issued_at_text.encode(), "sha256").hexdigest()
    return (signature.isascii()
            and hmac.compare_digest(signature, expected))

app.add_middleware(
    CORSMiddleware,
    allow_origins=LOCAL_APP_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_growth_store() -> GrowthStore:
    default_path = Path(__file__).resolve().parents[1] / "growth.sqlite3"
    return GrowthStore(os.environ.get("GROWTH_DB_PATH", default_path))


class ArticleRequest(BaseModel):
    url: str


class RefinePostRequest(BaseModel):
    post_text: str


def _local_app_request(request: Request) -> bool:
    forwarded_client = request.headers.get("x-twitter-agent-client-address", "")
    proxy_signature = request.headers.get("x-twitter-agent-proxy-auth", "")
    proxy_secret = os.environ.get("TWITTER_AGENT_PROXY_SECRET", "").encode()
    if not forwarded_client or not proxy_secret or not proxy_signature.isascii():
        return False
    expected_signature = hmac.new(proxy_secret, forwarded_client.encode(), "sha256").hexdigest()
    if not hmac.compare_digest(proxy_signature, expected_signature):
        return False
    try:
        client_address = ipaddress.ip_address(forwarded_client)
        if isinstance(client_address, ipaddress.IPv6Address) and client_address.ipv4_mapped:
            client_address = client_address.ipv4_mapped
        is_local = client_address.is_loopback
    except ValueError:
        return False
    origin = request.headers.get("origin", "").rstrip("/")
    if not origin:
        if request.method != "GET":
            return False
    candidate = origin or request.headers.get("referer", "")
    if not candidate:
        return False
    try:
        parsed = urlsplit(candidate)
        host = parsed.hostname or ""
        try:
            address = ipaddress.ip_address(host) if host != "localhost" else None
        except ValueError:
            address = None
        dns_host = bool(host and address is None and host != "localhost")
        local_host = host == "localhost" or dns_host or (address is not None and (address.is_loopback or address.is_private or address.is_link_local))
        local_host = local_host or parsed.scheme == "https"
        local_frontend = local_host
        if not local_frontend:
            return False
        if address is not None and not address.is_loopback and parsed.scheme != "https":
            return False
        if dns_host and parsed.scheme != "https":
            return False
        candidate_origin = f"{parsed.scheme}://{parsed.netloc}"
        def normalized_origin(value):
            try:
                item = urlsplit(value)
                port = item.port or (443 if item.scheme == "https" else 80)
                host_value = item.hostname or ""
                try: host_value = ipaddress.ip_address(host_value).compressed
                except ValueError: host_value = host_value.lower().rstrip(".")
                return item.scheme.lower(), host_value, port
            except ValueError:
                return None
        if normalized_origin(candidate_origin) not in {normalized_origin(item) for item in LOCAL_APP_ORIGINS}:
            return False
        if origin:
            return normalized_origin(candidate_origin) == normalized_origin(origin)
        if is_local and request.headers.get("sec-fetch-site") == "same-origin":
            return True
        return bool(candidate)
    except ValueError:
        return False



def _browser_facing_https(request: Request) -> bool:
    forwarded_scheme = request.headers.get("x-twitter-agent-browser-scheme", "")
    if forwarded_scheme:
        return forwarded_scheme == "https"
    origin = request.headers.get("origin") or request.headers.get("referer", "")
    return origin.startswith("https://")


def _require_local_owner_session(request: Request):
    if (not _local_app_request(request)
            or not _valid_owner_session(request.cookies.get(OWNER_SESSION_COOKIE, ""))):
        raise HTTPException(status_code=403, detail="This operation requires an active local owner session.")


@app.post("/api/settings/twitter-auth/session")
async def create_twitter_auth_owner_session(request: Request, response: Response):
    configured_password = os.environ.get("TWITTER_AGENT_OWNER_PASSWORD", "")
    if not configured_password:
        raise HTTPException(status_code=503, detail="The local owner password is not configured.")
    if not _local_app_request(request):
        raise HTTPException(status_code=403, detail="Only the local app owner can manage X credentials.")
    payload_bytes = bytearray()
    try:
        async for chunk in request.stream():
            if len(payload_bytes) + len(chunk) > 4096:
                raise HTTPException(status_code=413, detail="Owner login request is too large.")
            payload_bytes.extend(chunk)
        payload = json.loads(payload_bytes)
    except HTTPException:
        raise
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise HTTPException(status_code=422, detail="Enter the local owner password.") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("password"), str):
        raise HTTPException(status_code=422, detail="Enter the local owner password.")
    try:
        password_matches = hmac.compare_digest(payload["password"].encode("utf-8", "strict"), configured_password.encode("utf-8", "strict"))
    except UnicodeEncodeError:
        raise HTTPException(status_code=422, detail="The local owner password contains invalid characters.") from None
    if not password_matches:
        raise HTTPException(status_code=403, detail="The local owner password is incorrect.")
    response.set_cookie(
        OWNER_SESSION_COOKIE, await asyncio.to_thread(_owner_session_token), httponly=True,
        secure=_browser_facing_https(request), samesite="strict", max_age=OWNER_SESSION_MAX_AGE,
        path="/api",
    )
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}


@app.post("/api/settings/owner-session")
def renew_twitter_auth_owner_session(request: Request, response: Response):
    _require_local_owner_session(request)
    response.set_cookie(
        OWNER_SESSION_COOKIE, _owner_session_token(), httponly=True,
        secure=_browser_facing_https(request),
        samesite="strict", max_age=OWNER_SESSION_MAX_AGE, path="/api",
    )
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}


@app.get("/api/settings/twitter-auth")
def twitter_auth_status():
    try:
        return {"ok": True, **twitter_auth.status()}
    except twitter_auth.CredentialsReadError as exc:
        try: saved_in_app = twitter_auth.saved_file_present()
        except OSError: saved_in_app = True
        return {"ok": False, "configured": False, "managed_in_app": False,
                "saved_in_app": saved_in_app, "detail": str(exc)}


@app.get("/api/settings/twitter-account")
def twitter_account_identity(request: Request) -> dict[str, Any]:
    _require_local_owner_session(request)
    try:
        environment = {**os.environ, **twitter_auth.cli_environment()}
        return {"ok": True, "account_id": get_twitter_account_id(environment=environment)}
    except twitter_auth.CredentialsReadError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (OSError, CliNotFoundError, CliTimeoutError, CliExecutionError, InvalidCliOutputError) as exc:
        raise HTTPException(status_code=503, detail="Could not verify the active X account.") from exc


@app.put("/api/settings/twitter-auth")
async def update_twitter_auth(request: Request):
    await asyncio.to_thread(_require_local_owner_session, request)
    payload_bytes = bytearray()
    try:
        async for chunk in request.stream():
            if len(payload_bytes) + len(chunk) > 16_384:
                raise HTTPException(status_code=413, detail="Credential request is too large.")
            payload_bytes.extend(chunk)
        payload = json.loads(payload_bytes)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise HTTPException(status_code=422, detail="Enter both X cookie values.") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("auth_token"), str) or not isinstance(payload.get("ct0"), str):
        raise HTTPException(status_code=422, detail="Enter both X cookie values.")
    auth_token = payload["auth_token"].strip()
    ct0 = payload["ct0"].strip()
    if not auth_token or not ct0:
        raise HTTPException(status_code=422, detail="Enter both X cookie values.")
    if len(auth_token) > 4096 or len(ct0) > 4096:
        raise HTTPException(status_code=422, detail="Cookie values are too long.")
    if "\x00" in auth_token or "\x00" in ct0:
        raise HTTPException(status_code=422, detail="Cookie values cannot contain NUL characters.")
    try:
        auth_token.encode("utf-8", "strict")
        ct0.encode("utf-8", "strict")
    except UnicodeEncodeError:
        raise HTTPException(status_code=422, detail="Cookie values contain invalid Unicode characters.") from None
    try:
        await asyncio.to_thread(twitter_auth.save, auth_token, ct0)
    except OSError as exc:
        raise HTTPException(status_code=503, detail="Credential storage is unavailable.") from exc
    try:
        return {"ok": True, **twitter_auth.status()}
    except twitter_auth.CredentialsReadError as exc:
        raise HTTPException(status_code=503, detail="Credentials were saved, but their status could not be verified. Reload Settings.") from exc


@app.delete("/api/settings/twitter-auth")
def delete_twitter_auth(request: Request):
    _require_local_owner_session(request)
    try:
        twitter_auth.clear()
    except OSError as exc:
        raise HTTPException(status_code=503, detail="Saved X credentials could not be removed.") from exc
    return {"ok": True, **twitter_auth.status()}


@app.post("/api/posts/refine")
def refine_post(request: RefinePostRequest):
    post_text = request.post_text.strip()
    if not post_text:
        raise HTTPException(status_code=422, detail="Write a post before refining it.")
    if len(post_text) > 280:
        raise HTTPException(status_code=422, detail="Post text must be 280 characters or fewer.")
    try:
        return {"ok": True, "post_text": refine_post_with_codex(post_text)}
    except CodexBusyError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CodexTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except CodexConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CodexError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/articles/read")
async def article_read(payload: ArticleRequest, http_request: Request):
    await asyncio.to_thread(_require_local_owner_session, http_request)
    global ARTICLE_FETCH_WAITERS
    if ARTICLE_FETCH_SLOTS.locked():
        if ARTICLE_FETCH_WAITERS >= ARTICLE_FETCH_MAX_WAITERS:
            raise HTTPException(status_code=503, detail="The article queue is full. Please retry.")
        ARTICLE_FETCH_WAITERS += 1
        try:
            await asyncio.wait_for(ARTICLE_FETCH_SLOTS.acquire(), timeout=30)
        except asyncio.TimeoutError as exc:
            raise HTTPException(status_code=504, detail="Article loading is busy. Please retry.") from exc
        finally:
            ARTICLE_FETCH_WAITERS -= 1
    else:
        await ARTICLE_FETCH_SLOTS.acquire()
    future = None
    release_on_completion = False
    try:
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(ARTICLE_FETCH_EXECUTOR, fetch_article, payload.url)
        return await asyncio.wait_for(asyncio.shield(future), timeout=60)
    except ArticleLinkError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ArticleImageTimeout as exc:
        raise HTTPException(status_code=504, detail="Loading this article timed out. Please retry.") from exc
    except ArticleContentError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except CliTimeoutError as exc:
        raise HTTPException(status_code=504, detail="Loading this X article timed out. Please retry.") from exc
    except CliNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except twitter_auth.CredentialsReadError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except asyncio.TimeoutError as exc:
        def release_article_slot(done):
            try:
                done.exception()
            except asyncio.CancelledError:
                pass
            finally:
                ARTICLE_FETCH_SLOTS.release()
        if future is not None and not future.done():
            future.add_done_callback(release_article_slot)
            release_on_completion = True
        raise HTTPException(status_code=504, detail="Loading this article timed out. Please retry.") from exc
    except asyncio.CancelledError:
        def release_article_slot(done):
            try:
                done.exception()
            except asyncio.CancelledError:
                pass
            finally:
                ARTICLE_FETCH_SLOTS.release()
        if future is not None and not future.done():
            future.add_done_callback(release_article_slot)
            release_on_completion = True
        raise
    finally:
        if not release_on_completion:
            ARTICLE_FETCH_SLOTS.release()


@app.get("/api/articles/image")
async def article_image(request: Request, url: str):
    await asyncio.to_thread(_require_local_owner_session, request)
    global IMAGE_FETCH_WAITERS
    deadline = time.monotonic() + 20
    if IMAGE_FETCH_SLOTS.locked():
        if IMAGE_FETCH_WAITERS >= IMAGE_FETCH_MAX_WAITERS:
            raise HTTPException(status_code=503, detail="The article image queue is full. Please retry.")
        IMAGE_FETCH_WAITERS += 1
        try:
            await asyncio.wait_for(IMAGE_FETCH_SLOTS.acquire(), timeout=max(0, deadline - time.monotonic()))
        except asyncio.TimeoutError as exc:
            raise HTTPException(status_code=504, detail="Loading this article image timed out.") from exc
        finally:
            IMAGE_FETCH_WAITERS -= 1
    else:
        await IMAGE_FETCH_SLOTS.acquire()
    future = None
    release_on_completion = False
    try:
        if time.monotonic() >= deadline:
            raise HTTPException(status_code=504, detail="Loading this article image timed out.")
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(IMAGE_FETCH_EXECUTOR, fetch_web_image, url, deadline)
        content, media_type = await asyncio.wait_for(asyncio.shield(future), timeout=max(0.01, deadline - time.monotonic()))
        return Response(
            content=content,
            media_type=media_type,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )
    except asyncio.CancelledError:
        if future is not None:
            def release_after_worker(done):
                try:
                    done.exception()
                except asyncio.CancelledError:
                    pass
                finally:
                    IMAGE_FETCH_SLOTS.release()
            future.add_done_callback(release_after_worker)
            release_on_completion = True
        raise
    except asyncio.TimeoutError as exc:
        if future is not None:
            def release_after_timeout(done):
                try: done.exception()
                except asyncio.CancelledError: pass
                finally: IMAGE_FETCH_SLOTS.release()
            future.add_done_callback(release_after_timeout)
            release_on_completion = True
        raise HTTPException(status_code=504, detail="Loading this article image timed out.") from exc
    except ArticleLinkError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ArticleImageTimeout as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except ArticleContentError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        if not release_on_completion:
            IMAGE_FETCH_SLOTS.release()


@app.get("/api/prospects/sources/research/status")
def public_research_status():
    return prospect_search_status()


@app.get("/api/prospects/sources/reddit/status")
def prospect_reddit_status():
    return reddit_cli.connection_status()


@app.post("/api/prospects/runs")
def prospect_run_start(compact: bool = False):
    run = start_prospect_run()
    return compact_run(run) if compact else run


@app.get("/api/prospects/runs/latest")
def prospect_run_latest(compact: bool = False):
    run = get_prospect_run()
    return {"run": compact_run(run) if compact else run}


@app.get("/api/prospects/runs/{run_id}")
def prospect_run_status(run_id: str, compact: bool = False):
    run = get_prospect_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Research run not found")
    return compact_run(run) if compact else run


@app.get("/api/prospects/runs/{run_id}/progress")
def prospect_progress(run_id: str):
    run = get_prospect_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Research run not found")
    return run_progress(run)


@app.get("/api/prospects/runs/{run_id}/research")
def prospect_research_details(run_id: str):
    run = get_prospect_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Research run not found")
    return research_details(run)


@app.get("/api/prospects/runs/{run_id}/prospect")
def prospect_detail(run_id: str, url: str = Query(...)):
    try:
        return get_prospect(run_id, url)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


class ProspectDraftRequest(BaseModel):
    url: str
    text: str


class ProspectPublishRequest(ProspectDraftRequest):
    username: str


@app.post("/api/prospects/runs/{run_id}/publish")
def prospect_publish_reply(run_id: str, request: ProspectPublishRequest):
    try:
        return publish_reply(run_id, request.url, request.text, request.username)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.put("/api/prospects/runs/{run_id}/draft")
def prospect_draft_save(run_id: str, request: ProspectDraftRequest):
    try:
        return save_draft(run_id, request.url, request.text)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/prospects/runs/{run_id}/versions")
def prospect_draft_versions(run_id: str, url: str = Query(...)):
    try:
        return {"versions": draft_versions(run_id, url)}
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/prospects/runs/{run_id}/response")
def prospect_response(run_id: str, request: dict[str, Any]):
    try:
        return suggest_response(run_id, request.get("url", ""))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CodexBusyError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CodexTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except CodexConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CodexError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def analyze_candidates(
    candidates: list[dict[str, Any]],
    profile_focus: str,
    preference_memory: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    return analyze_with_codex(
        candidates,
        profile_focus,
        preference_memory=preference_memory,
    )


def generate_post_ideas(
    profile_focus: str,
    themes: str,
    preference_memory: dict[str, Any] | None = None,
    count: int = 5,
    recent_liked_posts: list[dict[str, Any]] | None = None,
    recent_bookmarked_posts: list[dict[str, Any]] | None = None,
    research_sources: list[dict[str, Any]] | None = None,
    editorial_context: dict[str, Any] | None = None,
    idea_type: str = 'mix',
) -> list[dict[str, Any]]:
    return generate_post_ideas_with_codex(
        profile_focus,
        themes,
        preference_memory=preference_memory,
        count=count,
        recent_liked_posts=recent_liked_posts,
        recent_bookmarked_posts=recent_bookmarked_posts,
        research_sources=research_sources,
        editorial_context=editorial_context,
        idea_type=idea_type,
    )


@app.get("/api/health")
def health() -> dict[str, bool]:
    return {"ok": True}


@app.get("/api/analytics/summary")
def analytics_summary(start_date: str = "28daysAgo", end_date: str = "yesterday") -> dict[str, Any]:
    try:
        summary = fetch_analytics_summary(start_date=start_date, end_date=end_date)
    except AnalyticsConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except AnalyticsDataError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return {
        "ok": True,
        "property_id": os.environ.get("GA4_PROPERTY_ID", ""),
        "start_date": summary.start_date,
        "end_date": summary.end_date,
        "metrics": summary.metrics,
        "acquisition": summary.acquisition,
        "pages": summary.pages,
        "campaigns": summary.campaigns,
        "landing_pages": summary.landing_pages,
        "funnel_events": summary.funnel_events,
        "recommendations": summary.recommendations,
    }


@app.get("/api/feed")
def home_feed(
    request: Request,
    cursor: str | None = Query(default=None, max_length=4096),
    limit: int = Query(default=20, ge=1, le=40),
) -> dict[str, Any]:
    _require_local_owner_session(request)
    try:
        return {"ok": True, **fetch_feed_page(cursor=cursor, limit=limit)}
    except CliNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except twitter_auth.CredentialsReadError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CliTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except (CliExecutionError, InvalidCliOutputError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/feed/thread/{tweet_id}")
def feed_thread(
    request: Request,
    tweet_id: str = ApiPath(pattern=r"^[0-9]{1,30}$"),
    cursor: str | None = Query(default=None, max_length=4096),
    limit: int = Query(default=20, ge=1, le=40),
) -> dict[str, Any]:
    _require_local_owner_session(request)
    try:
        return {"ok": True, **fetch_feed_page(cursor=cursor, limit=limit, tweet_id=tweet_id)}
    except CliNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except twitter_auth.CredentialsReadError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CliTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except (CliExecutionError, InvalidCliOutputError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/growth/discover")
def growth_discover(payload: dict[str, Any], http_request: Request) -> dict[str, Any]:
    _require_local_owner_session(http_request)
    query = resolve_search_query(payload.get("query"))
    max_results = payload.get("max", 20)
    try:
        result = search_tweets(query, max_results)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except CliNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except twitter_auth.CredentialsReadError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CliTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except (CliExecutionError, InvalidCliOutputError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    hidden_tweet_ids = get_growth_store().approved_commented_tweet_ids()
    candidates = [
        candidate
        for candidate in extract_tweet_candidates(result.data, query)
        if candidate["id"] not in hidden_tweet_ids
    ]

    return {
        "ok": True,
        "command": result.command,
        "candidates": candidates,
    }


@app.get("/api/growth/comment-candidates")
def growth_comment_candidates(request: Request) -> dict[str, Any]:
    _require_local_owner_session(request)
    return {"ok": True, "candidates": get_growth_store().pending_recommendations()}


@app.post("/api/growth/comment-candidates/{recommendation_id}/alternatives")
def growth_comment_alternatives(request: Request, recommendation_id: int = ApiPath(gt=0)) -> dict[str, Any]:
    _require_local_owner_session(request)
    store = get_growth_store()
    candidate = next(
        (item for item in store.pending_recommendations() if item["id"] == recommendation_id),
        None,
    )
    if candidate is None:
        raise HTTPException(status_code=404, detail="Comment candidate not found.")
    try:
        alternatives = generate_comment_alternatives_with_codex(
            candidate["tweet"], candidate["comment"], preference_memory=store.preference_memory(),
            opportunity=candidate.get("opportunity"),
        )
        return {"ok": True, "alternatives": alternatives}
    except CodexBusyError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CodexTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except CodexConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CodexError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/growth/comment-candidates/refresh")
def refresh_comment_candidates(request: dict[str, Any], http_request: Request) -> dict[str, Any]:
    _require_local_owner_session(http_request)
    query = resolve_search_query(request.get("query"))
    try:
        max_results = max(1, min(30, int(request.get("max", 12) or 12)))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="Max candidates must be between 1 and 30.") from exc
    store = get_growth_store()
    existing = store.pending_recommendations()
    seen_ids = {str(item["tweet_id"]) for item in existing}
    seen_ids.update(store.handled_recommendation_tweet_ids())
    search_source = "search"
    try:
        result = search_tweets(query, max_results)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except CliExecutionError as exc:
        if not any(marker in str(exc).lower() for marker in ("not_found", "http 404")):
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        # X sometimes returns 404 for its rotating private search GraphQL route.
        # Keep discovery useful by reviewing the user's recent home timeline instead.
        try:
            result = fetch_feed_page(limit=max_results)
        except CliNotFoundError as feed_exc:
            raise HTTPException(status_code=503, detail=str(feed_exc)) from feed_exc
        except CliTimeoutError as feed_exc:
            raise HTTPException(status_code=504, detail=str(feed_exc)) from feed_exc
        except (CliExecutionError, InvalidCliOutputError) as feed_exc:
            raise HTTPException(status_code=502, detail=str(feed_exc)) from feed_exc
        search_source = "home_timeline"
    except CliNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except twitter_auth.CredentialsReadError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CliTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except (CliExecutionError, InvalidCliOutputError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    if search_source == "home_timeline":
        raw_candidates = [
            {**item, "sourceQuery": query}
            for item in result.get("tweets", [])
            if isinstance(item, dict) and item.get("id") and item.get("text")
        ]
    else:
        raw_candidates = extract_tweet_candidates(result.data, query)
    candidates = [
        item for item in raw_candidates
        if str(item["id"]) not in seen_ids
    ]
    if candidates:
        profile_focus = str(request.get("profile_focus") or PROFILE_FOCUS)
        if search_source == "home_timeline":
            profile_focus += f" Prioritize posts related to the user's topic search: {query}."
        try:
            recommendations = analyze_candidates(candidates, profile_focus, store.preference_memory())
        except CodexTimeoutError as exc:
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        except CodexBusyError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except CodexConfigurationError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except CodexError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        by_id = {str(item["id"]): item for item in candidates}
        comments = []
        for recommendation in recommendations:
            if recommendation.get("action") != "comment":
                continue
            tweet = by_id.get(str(recommendation.get("tweet_id")))
            if tweet:
                comments.append({**recommendation, "tweet": tweet})
        store.save_recommendations(comments)
    return {
        "ok": True,
        "query": query,
        "search_source": search_source,
        "new_candidates": len(candidates),
        "candidates": store.pending_recommendations(),
    }


@app.post("/api/growth/analyze")
def growth_analyze(request: dict[str, Any], http_request: Request) -> dict[str, Any]:
    _require_local_owner_session(http_request)
    candidates = request.get("candidates", [])
    if not isinstance(candidates, list) or not candidates:
        raise HTTPException(status_code=422, detail="Candidates are required")
    profile_focus = str(
        request.get("profile_focus")
        or PROFILE_FOCUS
    )
    store = get_growth_store()
    preference_memory = store.preference_memory()
    try:
        recommendations = analyze_candidates(candidates, profile_focus, preference_memory)
    except CodexTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except CodexBusyError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CodexConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CodexError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    saved = store.save_recommendations(recommendations)
    return {"ok": True, "recommendations": saved}


@app.post("/api/growth/approve")
def growth_approve(payload: dict[str, Any], http_request: Request) -> dict[str, Any]:
    _require_local_owner_session(http_request)
    request = payload
    action = str(request.get("action", "")).strip()
    tweet_id = str(request.get("tweet_id", "")).strip()
    comment_text = str(request.get("comment_text", "") or "")
    recommendation_id = request.get("recommendation_id")
    raw_metadata = request.get("metadata")
    if raw_metadata is not None and not isinstance(raw_metadata, dict):
        raise HTTPException(status_code=422, detail="Action metadata must be an object.")
    action_metadata = raw_metadata or {}
    if action_metadata.get("source_tweet") is not None and not isinstance(action_metadata["source_tweet"], dict):
        raise HTTPException(status_code=422, detail="Source post metadata must be an object.")
    try: json.dumps(action_metadata, allow_nan=False)
    except (ValueError, TypeError): raise HTTPException(status_code=422, detail="Action metadata contains invalid values.") from None
    if action == "skip":
        if not tweet_id:
            raise HTTPException(status_code=422, detail="Tweet id is required")
        record = get_growth_store().record_action(
            recommendation_id=recommendation_id,
            action=action,
            tweet_id=tweet_id,
            comment_text=comment_text,
            status="approved",
            command=[],
            result={"ok": True, "skipped": True},
            metadata=action_metadata,
        )
        return {"ok": True, "record": record}

    action_environment = None
    account_id = ""
    if action in {"like", "bookmark"}:
        if not tweet_id:
            raise HTTPException(status_code=422, detail="Tweet id is required")
        try:
            action_environment = {**os.environ, **twitter_auth.cli_environment()}
        except twitter_auth.CredentialsReadError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        try:
            account_id = get_twitter_account_id(environment=action_environment)
        except OSError as exc:
            raise HTTPException(status_code=503, detail="Could not verify the active X account before acting.") from exc
        except (CliNotFoundError, CliTimeoutError, CliExecutionError, InvalidCliOutputError) as exc:
            raise HTTPException(status_code=503, detail="Could not verify the active X account before acting.") from exc
    try:
        result = (run_growth_action(action, tweet_id, comment_text, environment=action_environment)
                  if action_environment is not None else run_growth_action(action, tweet_id, comment_text))
    except GrowthValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except CliNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CliTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except (CliExecutionError, InvalidCliOutputError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    if account_id:
        action_metadata = {**action_metadata, "account_id": account_id}
        fingerprint = hashlib.sha256("\0".join(action_environment.get(key, "") for key in ("TWITTER_AUTH_TOKEN", "TWITTER_CT0")).encode()).hexdigest()
        VERIFIED_ACCOUNT_BINDINGS[fingerprint] = (account_id, None)
    record = get_growth_store().record_action(
        recommendation_id=recommendation_id,
        action=action,
        tweet_id=tweet_id,
        comment_text=comment_text,
        status="approved",
        command=result.command,
        result=result.data,
        metadata=action_metadata,
    )
    return {"ok": True, "record": record}


def required_editorial_context():
    try:
        return load_editorial_context()
    except EditorialContextError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/posts/editorial-direction")
def editorial_direction():
    return {"ok": True, "direction": required_editorial_context()}


@app.get("/api/posts/saved")
def saved_posts(request: Request, kind: str = Query("likes", pattern="^(likes|bookmarks)$")):
    _require_local_owner_session(request)
    fetch = fetch_recent_liked_posts if kind == "likes" else fetch_recent_bookmarked_posts
    try:
        posts = fetch(40)
    except CliNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except twitter_auth.CredentialsReadError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CliTimeoutError as exc:
        raise HTTPException(status_code=504, detail="Loading saved posts timed out. Please retry.") from exc
    except (CliExecutionError, InvalidCliOutputError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"ok": True, "posts": posts}


@app.get("/api/posts/essay", response_class=PlainTextResponse)
def editorial_essay():
    return required_editorial_context()["content"]


@app.post("/api/posts/ideas")
def post_ideas(request: dict[str, Any], http_request: Request) -> dict[str, Any]:
    editorial = required_editorial_context()
    source_mode = str(request.get("source_mode") or "trends")
    _require_local_owner_session(http_request)
    if source_mode not in {"trends", "interests", "essay"}:
        raise HTTPException(status_code=422, detail="Choose essay research, recent interests, or essay only.")
    idea_type = str(request.get("idea_type") or "mix")
    if idea_type not in {"mix", "thought_leadership", "insight", "project", "experiment", "evidence", "counterpoint"}:
        raise HTTPException(status_code=422, detail="Choose a valid idea type.")
    profile_focus = str(request.get("profile_focus") or "").strip()
    themes = str(request.get("themes") or "").strip()
    try:
        count = max(1, min(8, int(request.get("count", 5) or 5)))
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail="Ideas must be a number from 1 to 8.") from exc
    store = get_growth_store()
    now = datetime.now(timezone.utc)
    context = {"likes": [], "bookmarks": [], "since": (now - timedelta(days=7)).isoformat(), "until": now.isoformat(), "warning": None}
    research = None
    if source_mode == "trends":
        try:
            research = fetch_trending_research(editorial_context=editorial)
            context.update(since=research["since"], until=research["researched_at"], warning=research["warning"])
        except ResearchError:
            context["warning"] = "Recent research was unavailable. Drafts will draw only from your essay, without new factual claims."
    elif source_mode == "interests":
        try:
            interest_environment = {**os.environ, **twitter_auth.cli_environment()}
        except twitter_auth.CredentialsReadError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        fingerprint = hashlib.sha256("\0".join(interest_environment.get(key, "") for key in ("TWITTER_AUTH_TOKEN", "TWITTER_CT0")).encode()).hexdigest()
        identity_unverified = False
        try:
            account_id, account_handle = get_twitter_account_identity(environment=interest_environment)
            VERIFIED_ACCOUNT_BINDINGS[fingerprint] = (account_id, account_handle)
        except (OSError, CliNotFoundError, CliTimeoutError, CliExecutionError, InvalidCliOutputError):
            account_id, account_handle = VERIFIED_ACCOUNT_BINDINGS.get(fingerprint, ("", None))
            identity_unverified = True
        context = collect_interest_context(
            store,
            lambda limit: fetch_recent_liked_posts(limit=limit, environment=interest_environment, handle=account_handle),
            lambda limit: fetch_recent_bookmarked_posts(limit=limit, environment=interest_environment),
            account_id=account_id,
        )
        if identity_unverified and not account_id and (context["likes"] or context["bookmarks"]):
            context["warning"] = " ".join(filter(None, [context["warning"], "Account verification failed, so local activity was excluded."]))
        if not context["likes"] and not context["bookmarks"]:
            detail = ("The active account could not be verified. A prior verified account binding was used if available; otherwise account-scoped local activity was excluded. Reconnect X credentials and retry." if identity_unverified else
                      "No eligible likes or bookmarks found for the last 48 hours. Choose Essay only to draft directly from your essay.")
            if context["warning"]:
                detail += " " + context["warning"]
            raise HTTPException(status_code=422, detail=detail)
    try:
        selected = curate_research_for_essay(research["sources"], editorial, themes) if research else []
        if research and not selected:
            context["warning"] = " ".join(filter(None, [context["warning"], "No recent sources had a direct connection to your essay. These drafts use the essay only."]))
        sources = [essay_source(editorial), *selected]
        ideas = generate_post_ideas(
            profile_focus, themes, preference_memory=store.preference_memory(), count=count,
            recent_liked_posts=context["likes"], recent_bookmarked_posts=context["bookmarks"],
            research_sources=sources, editorial_context=editorial, idea_type=idea_type,
        )
    except CodexTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except CodexBusyError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CodexConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CodexError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    by_id = {source["id"]: source for source in sources}
    grounded = []
    for idea in ideas[:count]:
        connection = idea.get("essay_connection", "")
        ids = [source_id for source_id in dict.fromkeys(idea.get("source_ids", [])) if source_id in by_id]
        if ids and isinstance(connection, str) and len(connection.strip()) >= 20:
            grounded.append({**idea, "source_ids": ids, "sources": [by_id[source_id] for source_id in ids], "essay_version": editorial["version"]})
    if not grounded:
        raise HTTPException(status_code=502, detail="Codex returned no drafts with a clear essay connection and valid references. Please try again.")
    return {
        "ok": True, "ideas": grounded,
        "liked_posts_used": len(context["likes"]), "bookmarked_posts_used": len(context["bookmarks"]),
        "unique_posts_used": len({post["id"] for post in context["likes"] + context["bookmarks"]}),
        "context_since": context["since"], "context_until": context["until"],
        "context_warning": context["warning"], "likes_warning": context["warning"],
        "source_mode": source_mode, "research_sources": selected,
        "researched_at": research["researched_at"] if research else None,
        "editorial_direction": {key: editorial[key] for key in ("title", "file", "version", "updated_at")},
    }


@app.post("/api/posts/approve")
def approve_post(request: dict[str, Any], http_request: Request) -> dict[str, Any]:
    _require_local_owner_session(http_request)
    post_text = str(request.get("post_text", "") or "").strip()
    metadata = request.get("metadata") if isinstance(request.get("metadata"), dict) else {}
    try: json.dumps(metadata, allow_nan=False)
    except (ValueError, TypeError): raise HTTPException(status_code=422, detail="Post metadata contains invalid values.") from None
    try:
        post_idea = metadata.get('post_idea')
        if isinstance(post_idea, dict) and post_idea.get('essay_version'):
            if post_idea['essay_version'] != required_editorial_context()['version']:
                raise GrowthValidationError('essay.md has changed since this draft was generated. Generate a fresh draft before posting.')
        if request.get("image_id"):
            raise GrowthValidationError('Image attachments are no longer supported. Refresh the app and approve the text-only draft.')
        result = run_post_action(post_text)
        if isinstance(result.data, dict) and result.data.get("ok") is False:
            raise CliExecutionError("X did not publish this post. Check the session and retry.")
    except GrowthValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except CliNotFoundError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except CliTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except (CliExecutionError, InvalidCliOutputError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    result_data = result.data if isinstance(result.data, dict) else {"data": result.data}
    post_data = result_data.get("data") if isinstance(result_data.get("data"), dict) else result_data
    tweet_id = str(
        post_data.get("id")
        or post_data.get("tweet_id")
        or post_data.get("tweetId")
        or ""
    )
    record = get_growth_store().record_action(
        recommendation_id=None,
        action="post",
        tweet_id=tweet_id,
        comment_text=post_text,
        status="approved",
        command=result.command,
        result=result_data,
        metadata=metadata,
    )
    return {"ok": True, "record": record}


@app.post("/api/growth/reject")
def growth_reject(request: dict[str, Any], http_request: Request) -> dict[str, Any]:
    _require_local_owner_session(http_request)
    action = str(request.get("action", "")).strip() or "skip"
    tweet_id = str(request.get("tweet_id", "")).strip()
    if not tweet_id:
        raise HTTPException(status_code=422, detail="Tweet id is required")
    record = get_growth_store().record_action(
        recommendation_id=request.get("recommendation_id"),
        action=action,
        tweet_id=tweet_id,
        comment_text=str(request.get("comment_text", "") or ""),
        status="rejected",
        command=[],
        result={"ok": True},
        metadata=request.get("metadata") if isinstance(request.get("metadata"), dict) else {},
    )
    return {"ok": True, "record": record}


@app.post("/api/growth/history/assign-current-account")
async def assign_legacy_interest_history(request: Request) -> dict[str, Any]:
    await asyncio.to_thread(_require_local_owner_session, request)
    payload_bytes = bytearray()
    try:
        async for chunk in request.stream():
            if len(payload_bytes) + len(chunk) > 4096:
                raise HTTPException(status_code=413, detail="Account confirmation request is too large.")
            payload_bytes.extend(chunk)
        payload = json.loads(payload_bytes)
    except HTTPException:
        raise
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise HTTPException(status_code=422, detail="Enter valid account confirmation JSON.") from None
    expected_account_id = payload.get("account_id", "") if isinstance(payload, dict) else ""
    if not isinstance(expected_account_id, str) or not expected_account_id or not expected_account_id.isascii():
        raise HTTPException(status_code=422, detail="Confirm the X account before assigning local activity.")
    try:
        environment = {**os.environ, **twitter_auth.cli_environment()}
    except twitter_auth.CredentialsReadError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    try:
        account_id = await asyncio.to_thread(get_twitter_account_id, environment=environment)
    except (OSError, CliNotFoundError, CliTimeoutError, CliExecutionError, InvalidCliOutputError) as exc:
        raise HTTPException(status_code=503, detail="Could not verify the active X account.") from exc
    if (not isinstance(expected_account_id, str) or not expected_account_id.isascii()
            or not str(account_id).isascii() or not hmac.compare_digest(str(account_id), expected_account_id)):
        raise HTTPException(status_code=409, detail="The active X account changed. Verify the account and retry.")
    assigned = await asyncio.to_thread(lambda: get_growth_store().assign_unscoped_interest_actions(account_id))
    return {"ok": True, "assigned": assigned}


@app.get("/api/growth/history")
def growth_history(request: Request) -> dict[str, Any]:
    _require_local_owner_session(request)
    return {"ok": True, "history": get_growth_store().history()}
