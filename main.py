import os
import base64
import binascii
import shutil
import socket
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, HttpUrl


app = FastAPI(
    title="VaCh yt-dlp + FFmpeg API",
    version="3.0.0",
)


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class MediaRequest(BaseModel):
    url: HttpUrl
    quality: str = "best"
    audio_only: bool = False


# ============================================================
# YOUTUBE COOKIES
# ============================================================

def get_cookie_source():
    """
    Cookie priority:
    1. YOUTUBE_COOKIES_BASE64 (base64-encoded Netscape cookie file)
    2. YOUTUBE_COOKIES (raw Netscape cookie file contents)
    3. YOUTUBE_COOKIE_FILE (explicit file path)
    4. /app/cookie.txt or ./cookie.txt
    """

    encoded_cookies = os.environ.get("YOUTUBE_COOKIES_BASE64", "").strip()
    if encoded_cookies:
        try:
            decoded = base64.b64decode(encoded_cookies, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise RuntimeError("YOUTUBE_COOKIES_BASE64 must contain valid base64-encoded UTF-8 Netscape cookies.") from exc
        if not decoded.lstrip("\ufeff").startswith(("# Netscape HTTP Cookie File", "# HTTP Cookie File")):
            raise RuntimeError("YOUTUBE_COOKIES_BASE64 does not contain a valid Netscape cookie file.")
        return ("env_base64", decoded)

    env_cookies = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if env_cookies:
        if not env_cookies.lstrip("\ufeff").startswith(("# Netscape HTTP Cookie File", "# HTTP Cookie File")):
            raise RuntimeError("YOUTUBE_COOKIES does not contain a valid Netscape cookie file.")
        return ("env", env_cookies)

    configured_path = os.environ.get("YOUTUBE_COOKIE_FILE", "").strip()
    if configured_path:
        cookie_path = Path(configured_path).expanduser()
        if not cookie_path.is_file():
            raise RuntimeError("YOUTUBE_COOKIE_FILE points to a missing or unreadable file.")
        return ("file", cookie_path)

    for candidate in (Path("/app/cookie.txt"), Path("cookie.txt")):
        if candidate.is_file():
            return ("file", candidate)

    return (None, None)


def create_cookie_file(temp_dir: Path):
    """
    Create/use a cookie file for yt-dlp.

    Environment variable has priority over cookie.txt.
    """

    source_type, source = get_cookie_source()

    if source_type in {"env", "env_base64"}:
        cookie_file = temp_dir / "cookies.txt"

        cookie_file.write_text(
            source,
            encoding="utf-8"
        )

        return cookie_file

    if source_type == "file":
        return source

    return None


# ============================================================
# YT-DLP OPTIONS
# ============================================================

def base_ydl_opts(temp_dir: Path) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": False,
        "js_runtimes": {"node": {}},
        "remote_components": {"ejs": ["github"]},
        # Try one YouTube player client at a time in the download route.
        # Mixing several clients in one extractor request can leave yt-dlp
        # with an unusable format list on some server IPs.
        "extractor_args": {
            "youtube": {"player_client": ["default"]},
            "youtubepot-bgutilhttp": {
                "base_url": ["http://127.0.0.1:4416"]
            },
        },
        "retries": 3,
        "fragment_retries": 5,
        "noplaylist": True,
        "nocheckcertificate": False,
        "socket_timeout": 30,
    }

    cookie_file = create_cookie_file(temp_dir)
    if cookie_file:
        opts["cookiefile"] = str(cookie_file)
    return opts


def info_ydl_opts(temp_dir: Path) -> dict:
    opts = base_ydl_opts(temp_dir)
    opts["skip_download"] = True
    return opts


def download_ydl_opts(temp_dir: Path) -> dict:
    opts = base_ydl_opts(temp_dir)
    opts.update({
        "concurrent_fragment_downloads": 2,
        "retries": 3,
        "fragment_retries": 5,
        "continuedl": True,
        "overwrites": True,
    })
    return opts


# ============================================================
# FORMAT
# ============================================================

def build_video_format(quality: str) -> str:

    quality = str(
        quality
    ).lower().strip()

    if quality.endswith("p"):
        quality = quality[:-1]

    if quality.isdigit():

        height = int(quality)

        if height <= 0:
            raise ValueError(
                "Quality must be a positive height."
            )

        # Prefer a progressive MP4 stream first. This avoids an FFmpeg
        # merge when YouTube provides a combined video+audio format.
        # Fall back to separate video/audio streams when required.
        return (
            f"best[height<={height}][ext=mp4]/"
            f"best[height<={height}]/"
            f"bestvideo[height<={height}]+bestaudio/"
            f"bestvideo*+bestaudio/best*"
        )

    # bestvideo* also accepts video streams that already contain audio.
    return "bestvideo*+bestaudio/best*"


# ============================================================
# FIND DOWNLOADED FILE
# ============================================================

def find_downloaded_file(
    temp_dir: Path,
    audio_only: bool
) -> Path:

    if audio_only:
        candidates = list(
            temp_dir.glob("*")
        )

    else:
        candidates = list(
            temp_dir.glob("*.mp4")
        )

    candidates = [
        p for p in candidates
        if p.is_file()
    ]

    if not candidates:

        candidates = [
            p for p in temp_dir.glob("*")
            if p.is_file()
        ]

    if not candidates:

        raise RuntimeError(
            "Downloaded file was not created."
        )

    return max(
        candidates,
        key=lambda p: p.stat().st_mtime
    )


# ============================================================
# HEALTH
# ============================================================

@app.get("/")
def health():

    source_type, _ = get_cookie_source()

    return {
        "status": "online",
        "service": "yt-dlp + FFmpeg API",
        "version": "3.0.0",

        "youtube_js_runtime": "node",
        "youtube_ejs": True,

        "youtube_client_mode": "default,mweb,tv,web_safari",
        "youtube_po_token_forced": True,

        "youtube_cookies": bool(
            source_type
        ),

        "youtube_cookie_source": (
            source_type or "none"
        ),

        "bgutil_plugin": (
            "configured-local-http-provider"
        ),
    }


# ============================================================
# BROWSER DIAGNOSTICS (SAFE: NEVER RETURNS COOKIE VALUES)
# ============================================================

def cookie_diagnostics():
    source_type, source = get_cookie_source()

    result = {
        "configured": bool(source_type),
        "source": source_type or "none",
        "file_exists": False,
        "netscape_header_valid": False,
        "youtube_cookie_count": 0,
        "active_cookie_count": 0,
        "expired_cookie_count": 0,
        "session_cookie_count": 0,
        "auth_cookie_names_present": [],
        "status": "missing",
        "note": "Cookie values are never returned by this endpoint.",
    }

    if not source_type:
        return result

    if source_type in {"env", "env_base64"}:
        raw = source
        result["file_exists"] = True
    else:
        cookie_path = Path(source)
        result["file_exists"] = cookie_path.is_file()
        if not result["file_exists"]:
            result["status"] = "file_missing"
            return result
        try:
            raw = cookie_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            result["status"] = "file_unreadable"
            return result

    lines = raw.lstrip("\ufeff").splitlines()
    first = next((line.strip() for line in lines if line.strip()), "")
    result["netscape_header_valid"] = (
        first in ("# Netscape HTTP Cookie File", "# HTTP Cookie File")
    )

    now = int(datetime.now(timezone.utc).timestamp())
    auth_names = {
        "SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID",
        "SID", "HSID", "SSID", "__Secure-1PSID", "__Secure-3PSID",
        "LOGIN_INFO", "VISITOR_INFO1_LIVE", "PREF",
    }

    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") and not line.startswith("#HttpOnly_"):
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        parts = line.split("\t")
        if len(parts) != 7:
            continue
        domain, _include_subdomains, _path, _secure, expiry, name, _value = parts
        domain = domain.lower().lstrip(".")
        if domain != "youtube.com" and not domain.endswith(".youtube.com") and domain != "google.com" and not domain.endswith(".google.com"):
            continue
        result["youtube_cookie_count"] += 1
        if name in auth_names:
            result["auth_cookie_names_present"].append(name)
        try:
            expires = int(expiry)
        except ValueError:
            expires = -1
        if expires == 0:
            result["session_cookie_count"] += 1
            result["active_cookie_count"] += 1
        elif expires > now:
            result["active_cookie_count"] += 1
        elif expires > 0:
            result["expired_cookie_count"] += 1

    result["auth_cookie_names_present"] = sorted(set(result["auth_cookie_names_present"]))

    if not result["netscape_header_valid"]:
        result["status"] = "invalid_netscape_format"
    elif result["youtube_cookie_count"] == 0:
        result["status"] = "no_youtube_cookies"
    elif result["active_cookie_count"] == 0:
        result["status"] = "all_youtube_cookies_expired"
    else:
        result["status"] = "present_not_live_verified"

    return result


def safe_youtube_url(video_id: str) -> str:
    video_id = (video_id or "").strip()
    if not video_id or len(video_id) > 64 or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for ch in video_id):
        raise HTTPException(status_code=400, detail="Invalid YouTube video ID.")
    return f"https://www.youtube.com/watch?v={video_id}"


def run_youtube_probe(url: str, temp_dir: Path, use_cookies: bool):
    opts = info_ydl_opts(temp_dir)
    if not use_cookies:
        opts.pop("cookiefile", None)

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)

    formats = info.get("formats") or []
    video_formats = [
        item for item in formats
        if item.get("vcodec") not in (None, "none")
        and item.get("height")
        and item.get("ext") != "mhtml"
    ]
    audio_formats = [
        item for item in formats
        if item.get("acodec") not in (None, "none")
        and item.get("ext") != "mhtml"
    ]

    return {
        "success": True,
        "title": info.get("title"),
        "format_count": len(formats),
        "video_format_count": len(video_formats),
        "audio_format_count": len(audio_formats),
        "max_height": max((item.get("height", 0) for item in video_formats), default=0),
        "available_heights": sorted(set(item.get("height") for item in video_formats if item.get("height"))),
        "has_audio": bool(audio_formats),
        "extractor": info.get("extractor"),
    }


@app.get("/diagnostics")
def diagnostics():
    node_ok = shutil.which("node") is not None
    ffmpeg_ok = shutil.which("ffmpeg") is not None
    pot_ok = False
    try:
        with socket.create_connection(("127.0.0.1", 4416), timeout=1):
            pot_ok = True
    except OSError:
        pass

    try:
        ytdlp_version = yt_dlp.version.__version__
    except Exception:
        ytdlp_version = "unknown"

    return {
        "status": "online",
        "service": "YouTube downloader diagnostics",
        "api_version": app.version,
        "yt_dlp_version": ytdlp_version,
        "node_runtime": node_ok,
        "ffmpeg": ffmpeg_ok,
        "bgutil_pot_provider_port_4416": pot_ok,
        "cookies": cookie_diagnostics(),
        "checks": {
            "node_required_for_js_challenge": node_ok,
            "ffmpeg_required_for_merge_and_mp3": ffmpeg_ok,
            "pot_provider_running": pot_ok,
        },
    }


@app.get("/diagnostics/cookies")
def diagnostics_cookies():
    return cookie_diagnostics()


@app.get("/diagnostics/youtube")
def diagnostics_youtube(video_id: str, compare: bool = False):
    url = safe_youtube_url(video_id)
    temp_dir = Path(tempfile.mkdtemp(prefix="vach_probe_"))
    cookie_state = cookie_diagnostics()

    try:
        result = {
            "video_id": video_id,
            "url": url,
            "cookie_file": cookie_state,
            "configured_cookie_test": None,
            "without_cookie_test": None,
            "cookie_assessment": "not_tested",
        }

        configured = bool(get_cookie_source()[0])
        try:
            result["configured_cookie_test"] = run_youtube_probe(
                url, temp_dir, use_cookies=configured
            )
        except Exception as exc:
            result["configured_cookie_test"] = {
                "success": False,
                "error": str(exc)[:1200],
            }

        if compare and configured:
            try:
                result["without_cookie_test"] = run_youtube_probe(
                    url, temp_dir, use_cookies=False
                )
            except Exception as exc:
                result["without_cookie_test"] = {
                    "success": False,
                    "error": str(exc)[:1200],
                }

            with_cookies = result["configured_cookie_test"]["success"]
            without_cookies = result["without_cookie_test"]["success"]
            if with_cookies and not without_cookies:
                result["cookie_assessment"] = "cookies_appear_required_for_this_video"
            elif with_cookies and without_cookies:
                result["cookie_assessment"] = "cookies_not_required_for_this_video"
            elif not with_cookies and without_cookies:
                result["cookie_assessment"] = "configured_cookies_may_be_invalid_or_conflicting_no_cookie_works"
            else:
                result["cookie_assessment"] = "both_tests_failed_check_error_player_client_po_token_or_server_ip"
        elif configured:
            result["cookie_assessment"] = "configured_cookie_test_only_use_compare_1_for_comparison"
        else:
            result["cookie_assessment"] = "no_cookie_configured_tested_without_cookies"

        result["important"] = (
            "A successful metadata probe confirms extraction and available formats, "
            "not that every media URL will download. Cookie expiry timestamps are "
            "checked, but account-session validity is only inferred by the live probe."
        )
        return result
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


# ============================================================
# REAL DOWNLOAD DIAGNOSTICS (BROWSER-ACCESSIBLE)
# ============================================================

@app.get("/diagnostics/download")
def diagnostics_download(
    video_id: str,
    mode: str = "video",
    quality: str = "360",
    use_cookies: bool = True,
    player_client: str = "",
):
    """
    Download a short real media sample to verify cookies, media URLs,
    FFmpeg merging/audio extraction and the final file response.
    The endpoint accepts only a YouTube video ID, never an arbitrary URL.
    """
    url = safe_youtube_url(video_id)
    mode = (mode or "video").lower().strip()
    quality = (quality or "360").lower().strip()

    if mode not in {"video", "audio"}:
        raise HTTPException(status_code=400, detail="mode must be video or audio.")

    allowed_clients = {"default", "mweb", "tv", "web_safari"}
    selected_clients = [item.strip() for item in player_client.split(",") if item.strip()]
    if selected_clients and (len(set(selected_clients)) != len(selected_clients) or not set(selected_clients).issubset(allowed_clients)):
        raise HTTPException(status_code=400, detail="player_client may contain default,mweb,tv,web_safari only.")

    if quality not in {"360", "360p", "720", "720p", "1080", "1080p", "best"}:
        raise HTTPException(
            status_code=400,
            detail="quality must be 360, 720, 1080 or best."
        )

    temp_dir = Path(tempfile.mkdtemp(prefix="vach_download_probe_"))
    output_template = str(temp_dir / "diagnostic_sample.%(ext)s")

    try:
        opts = download_ydl_opts(temp_dir)
        if not use_cookies:
            opts.pop("cookiefile", None)
        if selected_clients:
            opts.setdefault("extractor_args", {}).setdefault("youtube", {})["player_client"] = selected_clients
        opts.update({
            "outtmpl": output_template,
            "restrictfilenames": True,
            "noplaylist": True,
            # Keep the browser test short and sequential on small Render instances.
            # Do not force keyframes: that can trigger expensive FFmpeg re-encoding.
            # The sample may begin/end on a nearby keyframe, which is acceptable
            # for this diagnostic endpoint.
            "download_ranges": yt_dlp.utils.download_range_func(None, [(0, 5)]),
            "overwrites": True,
            "concurrent_fragment_downloads": 1,
            "retries": 1,
            "fragment_retries": 2,
            "socket_timeout": 20,
            "continuedl": False,
        })

        if mode == "audio":
            opts.update({
                "format": "bestaudio/best/best*",
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }],
            })
        else:
            selected_quality = quality[:-1] if quality.endswith("p") else quality
            # Prefer a single progressive stream first. This avoids an
            # unnecessary FFmpeg merge for common 360p/480p downloads and
            # reduces memory/CPU pressure on small Render instances.
            if selected_quality.isdigit():
                h = int(selected_quality)
                opts["format"] = (
                    f"best[height<={h}][ext=mp4]/"
                    f"best[height<={h}]/"
                    f"bestvideo[height<={h}]+bestaudio/"
                    f"bestvideo*+bestaudio/best*"
                )
            else:
                opts["format"] = "best[ext=mp4]/best/bestvideo*+bestaudio"
            opts["merge_output_format"] = "mp4"

        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)

        if mode == "audio":
            candidates = [
                p for p in temp_dir.glob("*.mp3")
                if p.is_file() and p.stat().st_size > 0
            ]
            media_type = "audio/mpeg"
            extension = "mp3"
        else:
            candidates = [
                p for p in temp_dir.glob("*.mp4")
                if p.is_file() and p.stat().st_size > 0
            ]
            media_type = "video/mp4"
            extension = "mp4"

        if not candidates:
            candidates = [
                p for p in temp_dir.iterdir()
                if p.is_file()
                and p.suffix.lower() == f".{extension}"
                and p.stat().st_size > 0
            ]

        if not candidates:
            raise RuntimeError(
                f"yt-dlp completed but no non-empty {extension.upper()} sample was created. "
                "Check FFmpeg, format selection and server logs."
            )

        file_path = max(candidates, key=lambda p: p.stat().st_mtime)
        size_bytes = file_path.stat().st_size
        safe_title = (info.get("title") or "YouTube diagnostic sample")[:150]

        return FileResponse(
            path=str(file_path),
            media_type=media_type,
            filename=f"diagnostic_{video_id}_{mode}.{extension}",
            headers={
                "X-Diagnostics-Status": "success",
                "X-Diagnostics-Video-ID": video_id,
                "X-Diagnostics-Mode": mode,
                "X-Diagnostics-Quality": quality if mode == "video" else "audio-192kbps",
                "X-Diagnostics-Sample-Seconds": "5",
                "X-Diagnostics-File-Size": str(size_bytes),
                "X-Diagnostics-Title": safe_title,
            },
            background=BackgroundTask(shutil.rmtree, temp_dir, ignore_errors=True),
        )

    except HTTPException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "video_id": video_id,
                "mode": mode,
                "quality": quality,
                "stage": "real_media_download",
                "error": str(exc)[:1800],
                "checks": {
                    "cookie_file_configured": bool(get_cookie_source()[0]),
                    "cookies_used_for_test": use_cookies and bool(get_cookie_source()[0]),
                    "player_clients_tested": selected_clients or ["default", "mweb", "tv", "web_safari"],
                    "ffmpeg_available": shutil.which("ffmpeg") is not None,
                    "node_available": shutil.which("node") is not None,
                },
                "note": "This endpoint downloads only a 5-second diagnostic sample; cookie values are never returned.",
            },
        )


# ============================================================
# INFO
# ============================================================

@app.post("/info")
def get_info(
    request: MediaRequest
):

    temp_dir = Path(
        tempfile.mkdtemp(
            prefix="vach_info_"
        )
    )

    try:

        opts = info_ydl_opts(
            temp_dir
        )

        with yt_dlp.YoutubeDL(
            opts
        ) as ydl:

            info = ydl.extract_info(
                str(request.url),
                download=False
            )

        formats = []

        for f in info.get(
            "formats",
            []
        ):

            height = f.get(
                "height"
            )

            vcodec = f.get(
                "vcodec"
            )

            ext = f.get(
                "ext"
            )

            if not height:
                continue

            if not vcodec or vcodec == "none":
                continue

            if ext == "mhtml":
                continue

            if (
                f.get("format_note")
                == "storyboard"
            ):
                continue

            formats.append({
                "format_id":
                    f.get("format_id"),

                "ext":
                    ext,

                "height":
                    height,

                "width":
                    f.get("width"),

                "fps":
                    f.get("fps"),

                "filesize":
                    (
                        f.get("filesize")
                        or
                        f.get(
                            "filesize_approx"
                        )
                    ),

                "vcodec":
                    vcodec,

                "acodec":
                    f.get("acodec"),

                "format_note":
                    f.get(
                        "format_note"
                    ),
            })

        seen = set()

        unique_formats = []

        for item in formats:

            key = (
                item["height"],
                item["ext"],
                item["vcodec"],
                item["acodec"],
            )

            if key in seen:
                continue

            seen.add(key)

            unique_formats.append(
                item
            )

        unique_formats.sort(
            key=lambda x: (
                x["height"] or 0,
                x["width"] or 0
            )
        )

        return {
            "title":
                info.get("title"),

            "thumbnail":
                info.get("thumbnail"),

            "duration":
                info.get("duration"),

            "uploader":
                info.get("uploader"),

            "webpage_url":
                info.get(
                    "webpage_url"
                ),

            "formats":
                unique_formats,
        }

    except Exception as exc:

        raise HTTPException(
            status_code=400,
            detail=f"ERROR: {exc}",
        ) from exc

    finally:

        shutil.rmtree(
            temp_dir,
            ignore_errors=True
        )


# ============================================================
# DOWNLOAD
# ============================================================

@app.post("/download")
def download_media(request: MediaRequest):
    """
    Download YouTube media using a live format inventory and a sequence of
    independent player-client attempts. Existing /download request/response
    contract is preserved for the Telegram bot.
    """
    url = str(request.url)
    quality = str(request.quality or "best").lower().strip()
    if quality in {"bestp", "best-quality", "best_quality"}:
        quality = "best"
    if quality.endswith("p") && quality != "best":
        quality = quality[:-1]
    if quality != "best":
        if not quality.isdigit() or int(quality) <= 0:
            raise HTTPException(status_code=400, detail="Quality must be best or a positive height such as 360/720.")

    # Keep clients isolated: a combined multi-client request can return an
    # inconsistent format inventory. Retry with a different client if needed.
    client_profiles = [
        ["default"],
        ["android_vr"],
        ["ios"],
        ["tv"],
        ["mweb"],
        ["web_safari"],
    ]
    failures = []

    for profile in client_profiles:
        attempt_dir = Path(tempfile.mkdtemp(prefix="yt_download_"))
        try:
            opts = download_ydl_opts(attempt_dir)
            opts["extractor_args"]["youtube"]["player_client"] = profile
            opts["outtmpl"] = str(attempt_dir / "%(title).150B [%(id)s].%(ext)s")
            opts["restrictfilenames"] = True
            opts["noplaylist"] = True

            if request.audio_only:
                opts["postprocessors"] = [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }]

            with yt_dlp.YoutubeDL(opts) as ydl:
                # Extract metadata first, then select a format that actually
                # exists in this response instead of assuming a fixed format.
                info = ydl.extract_info(url, download=False)
                formats = [
                    item for item in (info.get("formats") or [])
                    if item.get("format_id")
                    and item.get("ext") not in ("mhtml",)
                    and item.get("format_note") != "storyboard"
                ]

                if request.audio_only:
                    audio_formats = [
                        item for item in formats
                        if item.get("acodec") not in (None, "none")
                    ]
                    if not audio_formats:
                        raise RuntimeError("This player client returned no downloadable audio formats.")
                    audio_formats.sort(
                        key=lambda item: (
                            item.get("abr") or 0,
                            item.get("tbr") or 0,
                            item.get("filesize") or item.get("filesize_approx") or 0,
                        )
                    )
                    selected = audio_formats[-1]
                    opts["format"] = str(selected["format_id"])
                else:
                    video_formats = [
                        item for item in formats
                        if item.get("vcodec") not in (None, "none")
                        and item.get("height")
                    ]
                    if not video_formats:
                        raise RuntimeError("This player client returned no downloadable video formats.")

                    if quality == "best":
                        eligible = video_formats
                    else:
                        target = int(quality)
                        eligible = [item for item in video_formats if int(item.get("height") or 0) <= target]
                        if not eligible:
                            # If the requested resolution is absent, use the
                            # smallest available video instead of failing.
                            eligible = [min(video_formats, key=lambda item: int(item.get("height") or 10**9))]

                    def rank(item):
                        return (
                            int(item.get("height") or 0),
                            item.get("fps") or 0,
                            item.get("tbr") or 0,
                            item.get("filesize") or item.get("filesize_approx") or 0,
                        )

                    # Prefer progressive MP4 when available (fast, no merge).
                    progressive_mp4 = [
                        item for item in eligible
                        if item.get("acodec") not in (None, "none")
                        and item.get("ext") == "mp4"
                    ]
                    progressive = [
                        item for item in eligible
                        if item.get("acodec") not in (None, "none")
                    ]

                    if progressive_mp4 or progressive:
                        selected = max(progressive_mp4 or progressive, key=rank)
                        opts["format"] = str(selected["format_id"])
                    else:
                        # Adaptive video + audio: choose real IDs from the
                        # same extractor response, then let FFmpeg merge.
                        selected_video = max(eligible, key=rank)
                        audio_formats = [
                            item for item in formats
                            if item.get("acodec") not in (None, "none")
                            and item.get("vcodec") in (None, "none")
                        ]
                        if not audio_formats:
                            # Some extractors mark audio on a combined format.
                            audio_formats = [
                                item for item in formats
                                if item.get("acodec") not in (None, "none")
                            ]
                        if not audio_formats:
                            raise RuntimeError("Video exists but no compatible audio format was returned.")
                        selected_audio = max(
                            audio_formats,
                            key=lambda item: (
                                item.get("abr") or 0,
                                item.get("tbr") or 0,
                                item.get("filesize") or item.get("filesize_approx") or 0,
                            ),
                        )
                        if selected_video["format_id"] == selected_audio["format_id"]:
                            opts["format"] = str(selected_video["format_id"])
                        else:
                            opts["format"] = f"{selected_video['format_id']}+{selected_audio['format_id']}"
                        opts["merge_output_format"] = "mp4"

                # Apply the selected real format to this same YoutubeDL instance
                # and reuse extracted metadata (avoids a second extraction).
                ydl.params["format"] = opts["format"]
                if not request.audio_only:
                    ydl.params["merge_output_format"] = opts.get("merge_output_format", "mp4")
                ydl.process_ie_result(info, download=True)

            candidates = [
                path for path in attempt_dir.iterdir()
                if path.is_file() and path.stat().st_size > 0
                and not path.name.endswith((".part", ".ytdl"))
            ]
            if request.audio_only:
                mp3_files = [path for path in candidates if path.suffix.lower() == ".mp3"]
                candidates = mp3_files or candidates
            if not candidates:
                raise RuntimeError("yt-dlp finished without creating a media file.")

            file_path = max(candidates, key=lambda path: path.stat().st_size)
            suffix = file_path.suffix.lower()
            if request.audio_only:
                media_type = "audio/mpeg" if suffix == ".mp3" else "application/octet-stream"
            else:
                media_type = {
                    ".mp4": "video/mp4",
                    ".webm": "video/webm",
                    ".mkv": "video/x-matroska",
                    ".mov": "video/quicktime",
                }.get(suffix, "application/octet-stream")

            return FileResponse(
                path=str(file_path),
                media_type=media_type,
                filename=file_path.name,
                background=BackgroundTask(shutil.rmtree, attempt_dir, ignore_errors=True),
            )

        except Exception as exc:
            failures.append({
                "player_client": profile[0],
                "error": str(exc)[:500],
            })
            shutil.rmtree(attempt_dir, ignore_errors=True)
            continue

    summary = " | ".join(
        f"{item['player_client']}: {item['error']}"
        for item in failures
    )
    raise HTTPException(
        status_code=400,
        detail=f"All YouTube player-client attempts failed. {summary[:2200]}",
    )


# ============================================================
# RUN
# ============================================================

if __name__ == "__main__":

    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(
            os.environ.get(
                "PORT",
                8000
            )
        )
    )
