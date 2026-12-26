import os
import re
import sys
import shutil
import json
import time
import types
import glob
import random
import difflib
import asyncio
import ctypes.util
from importlib.metadata import version as _pv, PackageNotFoundError
import urllib.request
import urllib.parse
from collections import Counter

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
import yt_dlp

try:
    from dotenv import load_dotenv
    load_dotenv()  # reads a .env file in the working directory, if present, into os.environ
except ImportError:
    pass  # fine on hosts (like Railway) that already inject env vars directly

TOKEN = os.environ["DISCORD_TOKEN"]
YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY")  # optional, enables /play autocomplete
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")  # optional, enables @mention AI chat (free at console.groq.com)
GROQ_MODEL = "openai/gpt-oss-120b"
LIBRARY_CHANNEL_ID = int(os.environ["LIBRARY_CHANNEL_ID"]) if os.environ.get("LIBRARY_CHANNEL_ID") else None


def pkg_version(name):
    try:
        return _pv(name)
    except PackageNotFoundError:
        return "❌"


def load_opus():
    if discord.opus.is_loaded():
        return
    candidates = [ctypes.util.find_library("opus")]
    candidates += glob.glob("/nix/store/*opus*/lib/libopus.so*")
    candidates += ["libopus.so.0", "libopus.so"]
    for path in candidates:
        if not path:
            continue
        try:
            discord.opus.load_opus(path)
            if discord.opus.is_loaded():
                print("Opus loaded:", path)
                return
        except Exception:
            continue
    print("WARNING: Opus not loaded, voice may fail")


YDL_OPTS = {
    # Prefer native Opus audio (YouTube/SoundCloud's highest-quality audio stream)
    # before falling back to whatever the best available audio track is.
    "format": "bestaudio[acodec^=opus]/bestaudio/best",
    "noplaylist": True,
    "quiet": True,
}
FFMPEG_OPTS = {
    "before_options": (
        "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 "
        "-reconnect_on_network_error 1 -reconnect_on_http_error 4xx,5xx"
    ),
    # discord.py already appends -ar 48000 -ac 2 itself, so we don't repeat them.
    "options": "-vn",
}

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)


@bot.command(name="tone")
async def tone_cmd(ctx):
    """اختبار صوت: نغمة مولّدة داخلياً بدون يوتيوب أو سوندكلاود."""
    if not ctx.author.voice:
        return await ctx.send("ادخل روم صوتي الأول")
    vc = ctx.voice_client or await ctx.author.voice.channel.connect()
    if vc.is_playing():
        vc.stop()
    vc.play(discord.FFmpegPCMAudio(
        "sine=frequency=440:duration=5",
        before_options="-f lavfi",
        options="-vn",
    ))
    await ctx.send("🔊 نغمة لمدة 5 ثواني")

queues = {}          # guild_id -> list of (query, source) tuples
volumes = {}         # guild_id -> float (0.1 - 1.5)
now_playing = {}     # guild_id -> title
now_source = {}      # guild_id -> "YouTube" or "SoundCloud" label for the current track
now_duration = {}    # guild_id -> total duration in seconds (int) or None
panels = {}          # guild_id -> panel message
current_query = {}   # guild_id -> (query, source) tuple of the track currently/last playing
loop_mode = {}       # guild_id -> bool, True = repeat current track forever
play_counts = {}     # guild_id -> Counter({title: times_played})
start_time = {}      # guild_id -> time.monotonic() when the current track started
paused_at = {}       # guild_id -> time.monotonic() when it was paused (absent if not paused)
paused_total = {}    # guild_id -> accumulated paused seconds for the current track
now_url = {}         # guild_id -> cached stream URL of the current track (used for seeking)
now_thumbnail = {}   # guild_id -> thumbnail URL of the current track
now_meta = {}        # guild_id -> {"guild":, "channel":, "query":, "src":} for the current track
seeking_flags = set()  # guild_ids currently mid-seek (so the `after` callback doesn't advance the queue)
intentional_disconnects = set()  # guild_ids where WE told the bot to leave (so auto-reconnect skips them)

prefetch_tasks = {}   # guild_id -> asyncio.Task resolving the NEXT queued track early (fills in the gap
                       # between songs so there's no dead air / stall while people are listening)
prefetch_target = {}  # guild_id -> (query, source) the prefetch_task above is actually for

music_library = {}  # normalized_title -> {"title": str, "url": str, "duration": int|None}


BLOCKED_DOMAINS = [
    "pornhub.com", "xvideos.com", "xnxx.com", "xhamster.com",
    "redtube.com", "youporn.com", "spankbang.com", "tnaflix.com",
    "motherless.com", "chaturbate.com", "onlyfans.com", "stripchat.com",
    "brazzers.com", "txxx.com", "beeg.com", "tube8.com", "4tube.com",
    "porntube.com", "eporner.com",
]


def is_blocked(url: str) -> bool:
    u = url.strip().lower()
    return any(domain in u for domain in BLOCKED_DOMAINS)


SEARCH_RESULT_COUNT = 8  # candidates to compare per text search, instead of blindly taking #1

# Words that usually signal a "different version" of the song, not the one people mean
# by default. Each is only penalized if the person didn't explicitly ask for it.
UNWANTED_VERSION_WORDS = [
    "cover", "remix", "instrumental", "karaoke", "8d audio", "nightcore",
    "slowed", "sped up", "reverb", "acoustic", "live", "reaction",
    "tutorial", "lesson", "ringtone",
    "كفر", "ريمكس", "بدون كلمات", "كاريوكي", "بطيء", "مسرع", "ردة فعل",
    "شرح", "تعليق", "لايف", "مباشر", "نغمة",
]

LONG_TRACK_SECONDS = 20 * 60  # 20 minutes — likely a compilation/mix/full album, not a single song
LONG_TRACK_ALLOW_WORDS = ["mix", "full album", "ميكس", "البوم كامل", "كامله", "كاملة", "playlist"]

_WORD_RE = re.compile(r"[\w\u0600-\u06FF]+")
_STOPWORDS = {"the", "a", "an", "of", "feat", "ft", "official", "video", "audio", "song"}


def _tokenize(text: str) -> set:
    words = _WORD_RE.findall(text.lower())
    return {w for w in words if w not in _STOPWORDS and len(w) > 1}


def resolve(query, source="youtube"):
    q = query.strip()
    if q.startswith("http"):
        if is_blocked(q):
            raise ValueError("هذا الموقع غير مسموح به في هذا البوت.")
        return q
    if source == "soundcloud":
        return f"scsearch{SEARCH_RESULT_COUNT}:{q}"
    return f"ytsearch{SEARCH_RESULT_COUNT}:{q}"


def score_search_result(entry, original_query: str) -> float:
    """Higher is better. The main signal is how many of the query's words actually
    appear in the title — this is what fixes 'it played the wrong song/version'."""
    title = entry.get("title") or ""
    q = original_query.lower()

    query_words = _tokenize(original_query)
    title_words = _tokenize(title)
    overlap = len(query_words & title_words)
    coverage = overlap / len(query_words) if query_words else 0
    score = coverage * 10  # 0 to 10 — the dominant factor

    title_lower = title.lower()
    if any(bad in title_lower for bad in UNWANTED_VERSION_WORDS) and not any(
        bad in q for bad in UNWANTED_VERSION_WORDS
    ):
        score -= 6

    duration = entry.get("duration") or 0
    if duration > LONG_TRACK_SECONDS and not any(w in q for w in LONG_TRACK_ALLOW_WORDS):
        score -= 4
    elif 30 <= duration <= 600:
        score += 1

    uploader = (entry.get("uploader") or entry.get("channel") or "").lower()
    if uploader and any(word in uploader for word in query_words):
        score += 1  # the official channel/artist page is often the right source

    return score


def pick_best_entry(entries, original_query: str):
    candidates = [e for e in entries if e]
    if not candidates:
        raise ValueError("ما فيه نتائج.")
    # Keep original search ranking as a tiebreaker (earlier = slightly better by default).
    scored = sorted(
        enumerate(candidates),
        key=lambda pair: (score_search_result(pair[1], original_query), -pair[0]),
        reverse=True,
    )
    return scored[0][1]


AUDIO_EXTENSIONS = (".mp3", ".wav", ".m4a", ".ogg", ".flac", ".webm", ".opus")


def normalize_key(s: str) -> str:
    return s.strip().lower()


def find_library_match(query: str):
    """Returns the matching library key, or None. Exact match first, then fuzzy."""
    key = normalize_key(query)
    if key in music_library:
        return key
    matches = difflib.get_close_matches(key, music_library.keys(), n=1, cutoff=0.4)
    if matches:
        return matches[0]
    for k in music_library:
        if key in k:
            return k
    return None


async def load_library():
    """Scans the configured library channel's message history and indexes every
    audio attachment by title (the message text, or the filename if there's none)."""
    if not LIBRARY_CHANNEL_ID:
        return
    channel = bot.get_channel(LIBRARY_CHANNEL_ID)
    if not channel:
        print(f"Library channel {LIBRARY_CHANNEL_ID} not found or not accessible.")
        return
    count = 0
    async for msg in channel.history(limit=None):
        for att in msg.attachments:
            if att.filename.lower().endswith(AUDIO_EXTENSIONS):
                title = msg.content.strip() or att.filename.rsplit(".", 1)[0]
                music_library[normalize_key(title)] = {"title": title, "url": att.url, "duration": None}
                count += 1
    print(f"Music library loaded: {count} track(s).")


def format_duration(seconds):
    if seconds is None:
        return "—"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def get_elapsed(guild_id):
    if guild_id not in start_time:
        return 0
    now = time.monotonic()
    paused_extra = (now - paused_at[guild_id]) if guild_id in paused_at else 0
    elapsed = now - start_time[guild_id] - paused_total.get(guild_id, 0) - paused_extra
    return max(0, elapsed)


def mark_paused(guild_id):
    paused_at[guild_id] = time.monotonic()


def mark_resumed(guild_id):
    if guild_id in paused_at:
        paused_total[guild_id] = paused_total.get(guild_id, 0) + (time.monotonic() - paused_at[guild_id])
        del paused_at[guild_id]


def spotify_to_query(url: str) -> str:
    """Spotify doesn't allow pulling audio (DRM), but its public oEmbed endpoint
    (no API key required) gives us the track title + artist, which we then search
    for on YouTube/SoundCloud like a normal text search."""
    api = "https://open.spotify.com/oembed?url=" + urllib.parse.quote(url, safe="")
    req = urllib.request.Request(api, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode())
    title = (data.get("title") or "").strip()
    author = (data.get("author_name") or "").strip()
    combined = f"{title} {author}".strip()
    if not combined:
        raise ValueError("ما قدرت أجيب بيانات الأغنية من سبوتيفاي.")
    return combined


def fetch_stream(query, source="youtube"):
    if source == "library":
        entry = music_library.get(query)
        if not entry:
            raise ValueError("الأغنية دي مش موجودة في المكتبة.")
        return entry["url"], entry["title"], entry.get("duration"), entry.get("thumbnail")

    with yt_dlp.YoutubeDL(YDL_OPTS) as ydl:
        info = ydl.extract_info(resolve(query, source), download=False)
        if "entries" in info:
            info = pick_best_entry(info["entries"], query)
        return info["url"], info["title"], info.get("duration"), info.get("thumbnail")


AUDIUS_API_BASE = "https://api.audius.co/v1"  # load-balancer that auto-picks a working node
AUDIUS_APP_NAME = "SpinosaurusDiscordBot"


def audius_search(query: str, limit: int = SEARCH_RESULT_COUNT):
    """Audius has no yt-dlp search prefix (unlike YouTube/SoundCloud), so we call its
    own free public API directly — no API key required."""
    params = urllib.parse.urlencode({"query": query, "app_name": AUDIUS_APP_NAME, "limit": limit})
    req = urllib.request.Request(
        f"{AUDIUS_API_BASE}/tracks/search?{params}", headers={"User-Agent": "Mozilla/5.0"}
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode())

    results = []
    for t in data.get("data", []) or []:
        track_id = t.get("id")
        if not track_id:
            continue
        stream_params = urllib.parse.urlencode({"app_name": AUDIUS_APP_NAME})
        results.append({
            "title": t.get("title") or "",
            "duration": t.get("duration"),
            "uploader": (t.get("user") or {}).get("name", ""),
            "thumbnail": (t.get("artwork") or {}).get("480x480"),
            "url": f"{AUDIUS_API_BASE}/tracks/{track_id}/stream?{stream_params}",
        })
    return results


MAX_RESOLVE_ATTEMPTS = 4      # how many ranked candidates we try to actually resolve per search
SOURCE_COOLDOWN_SECONDS = 300  # after a platform blocks us (bot check / 429), skip it for a while
source_cooldown = {}          # source_name -> time.time() until which we skip resolving from it


def _is_systemic_block(error: Exception) -> bool:
    """Errors that mean 'this whole platform is refusing us right now', as opposed to a
    single bad track (e.g. one DRM-protected SoundCloud song)."""
    msg = str(error).lower()
    return any(k in msg for k in ("sign in", "not a bot", "429", "too many requests"))


def _audius_stream_ok(url: str) -> bool:
    """فحص سريع: هل رابط Audius يرد فعلاً؟ (لو رجّع 503 نتخطاه بدل ما ffmpeg يفشل ويسكت)."""
    try:
        req = urllib.request.Request(url, headers={"Range": "bytes=0-0", "User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status < 400
    except Exception:
        return False


def search_candidates(query: str):
    """Cheap search: ONE flat request per platform, nothing is resolved yet. A single
    unplayable result (sign-in required, DRM...) can no longer wipe out the whole list."""
    flat_opts = {**YDL_OPTS, "extract_flat": True, "ignoreerrors": True}
    candidates = []  # list of (entry, source_name)

    for source_name, prefix in (("youtube", "ytsearch"), ("soundcloud", "scsearch")):
        try:
            with yt_dlp.YoutubeDL(flat_opts) as ydl:
                info = ydl.extract_info(f"{prefix}{SEARCH_RESULT_COUNT}:{query}", download=False)
            for entry in (info or {}).get("entries", []) or []:
                if not entry or not entry.get("title"):
                    continue
                if not entry.get("url") and source_name == "youtube" and entry.get("id"):
                    entry["url"] = f"https://www.youtube.com/watch?v={entry['id']}"
                if entry.get("url"):
                    candidates.append((entry, source_name))
        except Exception:
            continue  # that platform failed — the others may still have results

    try:
        for entry in audius_search(query):
            candidates.append((entry, "audius"))
    except Exception:
        pass

    return candidates


def fetch_stream_multi(query: str):
    """Searches YouTube, SoundCloud and Audius, ranks every candidate together, then
    resolves the best ones in order until one actually works. Returns
    (url, title, duration, thumbnail, used_source)."""
    candidates = search_candidates(query)
    if not candidates:
        raise ValueError("ما لقيتش نتائج في يوتيوب ولا ساوند كلاود ولا Audius.")

    # sorted() is stable, so ties keep the original order (YouTube, SoundCloud, Audius)
    ranked = sorted(candidates, key=lambda pair: score_search_result(pair[0], query), reverse=True)

    attempts = 0
    last_error = None
    for entry, source_name in ranked:
        if attempts >= MAX_RESOLVE_ATTEMPTS:
            break
        if source_cooldown.get(source_name, 0) > time.time():
            continue  # this platform is currently blocking us; don't waste an attempt on it
        attempts += 1

        if source_name == "audius":  # already a direct stream URL, nothing to resolve
            if _audius_stream_ok(entry["url"]):
                return entry["url"], entry["title"], entry.get("duration"), entry.get("thumbnail"), "audius"
            # Audius رجّع خطأ (مثل 503): نتخطاه دقيقة ونجرب المصدر التالي
            attempts -= 1
            source_cooldown["audius"] = time.time() + 60
            last_error = ValueError("Audius مش شغال دلوقتي (503)، جرب !sc أو رابط تاني.")
            continue

        try:
            url, title, duration, thumb = fetch_stream(entry["url"], source_name)
            return url, title, duration, thumb, source_name
        except Exception as e:
            last_error = e
            if _is_systemic_block(e):
                source_cooldown[source_name] = time.time() + SOURCE_COOLDOWN_SECONDS
            continue  # try the next-best candidate

    raise last_error or ValueError("كل النتائج اللي لقيتها مش قابلة للتشغيل دلوقتي.")


def _youtube_title_from_link(url: str):
    """يجيب عنوان فيديو يوتيوب من رابطه عبر oEmbed (بدون ما يمر على حماية يوتيوب)."""
    try:
        oe = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(url, safe="")
        req = urllib.request.Request(oe, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read().decode()).get("title")
    except Exception:
        return None


def fetch_with_fallback(query, source):
    """Returns (url, title, duration, thumbnail, used_source).
    - Links: fetched from their own platform, with a retry for transient errors.
    - Forced source ("soundcloud" via !sc, or "library"): searched/looked up there only.
    - Plain text with the default source ("youtube"): compared across YouTube AND
      SoundCloud together via fetch_stream_multi, picking whichever result is the
      better match — not just "try YouTube, then give up to SoundCloud"."""
    is_link = query.strip().lower().startswith("http")

    if not is_link and source == "youtube":
        try:
            return fetch_stream_multi(query)
        except Exception as first_error:
            time.sleep(2)
            try:
                return fetch_stream_multi(query)
            except Exception:
                raise first_error

    try:
        url, title, duration, thumb = fetch_stream(query, source)
        return url, title, duration, thumb, source
    except Exception as first_error:
        # يوتيوب رافض الاستضافة ("Sign in to confirm you're not a bot"): بدل ما نفشل،
        # نجيب عنوان الفيديو من الرابط ونبحث عنه في ساوند كلاود/Audius.
        if is_link and source == "youtube" and _is_systemic_block(first_error):
            yt_title = _youtube_title_from_link(query)
            if yt_title:
                return fetch_stream_multi(yt_title)
        # Transient network/extractor hiccups are common with live streaming — one
        # quick retry on the same source clears up most of them before we give up on it.
        time.sleep(2)
        try:
            url, title, duration, thumb = fetch_stream(query, source)
            return url, title, duration, thumb, source
        except Exception:
            pass

        if source != "youtube":
            raise first_error
        if is_link:
            time.sleep(3)
            try:
                url, title, duration, thumb = fetch_stream(query, "youtube")
                return url, title, duration, thumb, "youtube"
            except Exception:
                raise first_error
        url, title, duration, thumb = fetch_stream(query, "soundcloud")
        return url, title, duration, thumb, "soundcloud"


def make_audio_source(url, start_seconds=0, volume=0.5):
    """Build a PCM audio source, optionally seeking to start_seconds into the stream."""
    before = FFMPEG_OPTS["before_options"]
    if start_seconds > 0:
        before = f"-ss {int(start_seconds)} " + before
    opts = {**FFMPEG_OPTS, "before_options": before}
    return discord.PCMVolumeTransformer(discord.FFmpegPCMAudio(url, **opts), volume=volume)


async def youtube_suggest(current: str):
    """Fast search suggestions for the /play autocomplete box (needs YOUTUBE_API_KEY)."""
    if not current or not YOUTUBE_API_KEY:
        return []
    params = {
        "part": "snippet",
        "q": current,
        "key": YOUTUBE_API_KEY,
        "type": "video",
        "maxResults": 5,
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                "https://www.googleapis.com/youtube/v3/search",
                params=params,
                timeout=aiohttp.ClientTimeout(total=2.5),
            ) as resp:
                if resp.status != 200:
                    return []
                data = await resp.json()
    except Exception:
        return []

    results = []
    for item in data.get("items", []):
        vid = item.get("id", {}).get("videoId")
        snippet = item.get("snippet", {})
        if not vid:
            continue
        label = f'{snippet.get("title", "")} — {snippet.get("channelTitle", "")}'
        results.append((label[:100], f"https://www.youtube.com/watch?v={vid}"))
    return results


async def delete_panel(guild_id):
    old = panels.pop(guild_id, None)
    if old:
        try:
            await old.delete()
        except Exception:
            pass


async def stop_all(guild):
    gid = guild.id
    queues[gid] = []
    now_playing.pop(gid, None)
    now_source.pop(gid, None)
    now_duration.pop(gid, None)
    current_query.pop(gid, None)
    start_time.pop(gid, None)
    paused_at.pop(gid, None)
    paused_total.pop(gid, None)
    now_url.pop(gid, None)
    now_thumbnail.pop(gid, None)
    now_meta.pop(gid, None)
    seeking_flags.discard(gid)
    loop_mode[gid] = False
    stale_task = prefetch_tasks.pop(gid, None)
    if stale_task is not None:
        stale_task.cancel()
    prefetch_target.pop(gid, None)
    await delete_panel(gid)
    if guild.voice_client:
        intentional_disconnects.add(gid)
        await guild.voice_client.disconnect()


# ───────────── ثيم Spinosaurus (جزيرة سورنا) ─────────────
try:
    import spino_assets
except Exception:  # الملف اختياري: لو مش موجود نرجع للأيقونات العادية
    spino_assets = None

WEB_URL = os.environ.get("WEB_URL", "https://kqf3bsq7ax.apps.bot-hosting.cloud").rstrip("/")
ASSET_V = "1"  # غيّر الرقم لو غيّرت الصور عشان ديسكورد يحدّث الكاش
STRIP_URL = f"{WEB_URL}/assets/strip.png?v={ASSET_V}"
LOGO_URL = f"{WEB_URL}/assets/logo.png?v={ASSET_V}"
COLOR_PLAY = 0xD9541E   # برتقالي شراع سبينوصور
COLOR_PAUSE = 0x2B7A78  # أخضر مزرق (جلده)
COLOR_INFO = 0xB5471B   # أحمر طيني للقوائم والإحصائيات
APP_EMOJIS = {}


def emo(name, fallback):
    """أيقونة مخصصة من إيموجيات التطبيق، أو الإيموجي العادي لو ما اتحمّلت."""
    return APP_EMOJIS.get(name) or fallback


async def setup_app_emojis():
    """يرفع أيقونات الأزرار كإيموجي تابعة للبوت (مرة واحدة فقط)."""
    if spino_assets is None:
        return
    try:
        existing = {e.name: e for e in await bot.fetch_application_emojis()}
        for name, data in spino_assets.EMOJIS.items():
            e = existing.get(name)
            if e is None:
                e = await bot.create_application_emoji(name=name, image=data)
            APP_EMOJIS[name] = e
        print(f"Custom button icons ready ({len(APP_EMOJIS)}).")
    except Exception as ex:
        print("Custom icons unavailable, using default emojis:", ex)


def progress_bar(elapsed, total, width=14):
    if not total or total <= 0:
        return "▱" * width
    filled = int(max(0.0, min(1.0, elapsed / total)) * width)
    return "▰" * filled + "▱" * (width - filled)


def themed_embed(title=None, description=None, color=COLOR_INFO):
    e = discord.Embed(title=title, description=description, color=color)
    e.set_author(name="SPINOSAURUS • ملك النهر", icon_url=LOGO_URL)
    return e


def build_embed(guild_id):
    title = now_playing.get(guild_id, "—")
    vol = int(volumes.get(guild_id, 0.5) * 100)
    q = queues.get(guild_id, [])
    loop_on = loop_mode.get(guild_id, False)
    elapsed = get_elapsed(guild_id)
    total = now_duration.get(guild_id)
    guild = bot.get_guild(guild_id)
    vc = guild.voice_client if guild else None
    paused = bool(vc and vc.is_paused())
    badge = "⏸️  استراحة بين الزئيرات" if paused else "🔥  يزأر الآن"
    bar = progress_bar(elapsed, total)
    embed = discord.Embed(
        description=(
            f"**{badge}**\n"
            f"## {discord.utils.escape_markdown(str(title))}\n"
            f"`{format_duration(elapsed)}`  {bar}  `{format_duration(total)}`"
        ),
        color=COLOR_PAUSE if paused else COLOR_PLAY,
    )
    embed.set_author(name="SPINOSAURUS • ملك النهر", icon_url=LOGO_URL)
    embed.add_field(name="🔊 الصوت", value=f"`{vol}%`", inline=True)
    embed.add_field(name="🥚 الطابور", value=f"`{len(q)}`", inline=True)
    embed.add_field(name="🔁 التكرار", value="`مفعّل`" if loop_on else "`متوقف`", inline=True)
    embed.set_thumbnail(url=now_thumbnail.get(guild_id) or LOGO_URL)
    embed.set_image(url=STRIP_URL)
    embed.set_footer(text=f"{now_source.get(guild_id, 'YouTube')}  •  جزيرة سورنا", icon_url=LOGO_URL)
    return embed


class RemoveSelect(discord.ui.Select):
    def __init__(self, guild_id):
        self.guild_id = guild_id
        q = queues.get(guild_id, [])
        options = [
            discord.SelectOption(label=f"{i+1}. {item[0][:90]}", value=str(i))
            for i, item in enumerate(q[:25])
        ]
        super().__init__(placeholder="اختر الأغنية اللي تبغى تشيلها من الطابور", options=options)

    async def callback(self, interaction: discord.Interaction):
        gid = self.guild_id
        idx = int(self.values[0])
        q = queues.get(gid, [])
        if idx >= len(q):
            return await interaction.response.send_message("الطابور تغيّر، جرّب تاني.", ephemeral=True)
        removed = q.pop(idx)
        await interaction.response.send_message(f"🗑️ تم حذف: {removed[0][:80]}", ephemeral=True)
        if gid in panels:
            try:
                await panels[gid].edit(embed=build_embed(gid))
            except Exception:
                pass


class RemoveView(discord.ui.View):
    def __init__(self, guild_id):
        super().__init__(timeout=60)
        self.add_item(RemoveSelect(guild_id))


class VolumeModal(discord.ui.Modal, title="ضبط الصوت"):
    value = discord.ui.TextInput(
        label="النسبة المئوية (10 إلى 150)",
        placeholder="مثال: 70",
        max_length=3,
    )

    def __init__(self, guild_id, panel_view):
        super().__init__()
        self.guild_id = guild_id
        self.panel_view = panel_view

    async def on_submit(self, interaction: discord.Interaction):
        gid = self.guild_id
        try:
            num = int(str(self.value).strip())
        except ValueError:
            return await interaction.response.send_message("لازم تكتب رقم صحيح.", ephemeral=True)
        vol = max(10, min(150, num)) / 100
        volumes[gid] = vol
        vc = interaction.guild.voice_client
        if vc and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = vol
        if gid in panels:
            try:
                await panels[gid].edit(embed=build_embed(gid), view=self.panel_view)
            except Exception:
                pass
        await interaction.response.send_message(f"🔊 الصوت: {int(vol * 100)}%", ephemeral=True)


class ControlPanel(discord.ui.View):
    def __init__(self, guild_id):
        super().__init__(timeout=None)
        self.guild_id = guild_id
        guild = bot.get_guild(guild_id)
        vc = guild.voice_client if guild else None
        paused = bool(vc and vc.is_paused())
        S, P, D, G = (discord.ButtonStyle.secondary, discord.ButtonStyle.primary,
                      discord.ButtonStyle.danger, discord.ButtonStyle.success)
        # (الزر، اسم الأيقونة، البديل، النص، اللون، الصف)  — أيقونات فقط للتحكم، ونص للقوائم
        spec = [
            (self.seek_back, "sp_rew", "⏪", None, S, 0),
            (self.toggle, "sp_play" if paused else "sp_pause", "▶️" if paused else "⏸️", None, P, 0),
            (self.skip_btn, "sp_next", "⏭️", None, S, 0),
            (self.seek_forward, "sp_fwd", "⏩", None, S, 0),
            (self.stop_btn, "sp_stop", "⏹️", None, D, 0),
            (self.vol_down, "sp_voldn", "🔉", None, S, 1),
            (self.vol_up, "sp_volup", "🔊", None, S, 1),
            (self.vol_input, "sp_mixer", "🎚️", None, S, 1),
            (self.loop_button, "sp_loop", "🔁", None, G if loop_mode.get(guild_id) else S, 1),
            (self.shuffle_btn, "sp_shuf", "🔀", None, S, 1),
            (self.show_queue, "sp_queue", "🥚", "الطابور", S, 2),
            (self.remove_btn, "sp_trash", "🦴", "حذف", S, 2),
            (self.clear_btn, "sp_clear", "🌋", "تفريغ", S, 2),
            (self.now_playing_btn, "sp_claw", "🦖", "الحالية", S, 2),
        ]
        self.clear_items()
        for item, icon, fallback, label, style, row in spec:
            item.emoji = emo(icon, fallback)
            item.label = label
            item.style = style
            item.row = row
            self.add_item(item)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        vc = interaction.guild.voice_client if interaction.guild else None
        user_vc = getattr(interaction.user, "voice", None)
        if not vc or not user_vc or user_vc.channel != vc.channel:
            await interaction.response.send_message(
                "لازم تكون معي في نفس الروم الصوتي.", ephemeral=True
            )
            return False
        return True

    # Row 0
    @discord.ui.button(emoji="⏯️", label="إيقاف/تشغيل", style=discord.ButtonStyle.primary, row=0)
    async def toggle(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = interaction.guild.id
        vc = interaction.guild.voice_client
        if vc.is_paused():
            vc.resume()
            mark_resumed(gid)
        elif vc.is_playing():
            vc.pause()
            mark_paused(gid)
        else:
            return await interaction.response.send_message("ما فيه شيء يشتغل.", ephemeral=True)
        button.emoji = emo("sp_play", "▶️") if vc.is_paused() else emo("sp_pause", "⏸️")
        await interaction.response.edit_message(embed=build_embed(gid), view=self)

    @discord.ui.button(emoji="⏭️", label="تخطي", style=discord.ButtonStyle.secondary, row=0)
    async def skip_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = interaction.guild.id
        vc = interaction.guild.voice_client
        if vc.is_playing() or vc.is_paused():
            loop_mode[gid] = False
            vc.stop()
            await interaction.response.send_message("⏭️ تم التخطي", ephemeral=True)
        else:
            await interaction.response.send_message("ما فيه شيء يشتغل.", ephemeral=True)

    @discord.ui.button(emoji="⏹️", label="إيقاف", style=discord.ButtonStyle.danger, row=0)
    async def stop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message("⏹️ تم الإيقاف", ephemeral=True)
        await stop_all(interaction.guild)

    @discord.ui.button(emoji="🦖", label="الحالية", style=discord.ButtonStyle.secondary, row=0)
    async def now_playing_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = interaction.guild.id
        if gid not in now_playing:
            return await interaction.response.send_message("ما فيه أغنية شغالة.", ephemeral=True)
        await interaction.response.send_message(embed=build_embed(gid), ephemeral=True)

    # Row 1: seek
    @discord.ui.button(emoji="⏪", label="10 ثواني", style=discord.ButtonStyle.secondary, row=1)
    async def seek_back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.do_seek(interaction, -10)

    @discord.ui.button(emoji="⏩", label="10 ثواني", style=discord.ButtonStyle.secondary, row=1)
    async def seek_forward(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.do_seek(interaction, +10)

    async def do_seek(self, interaction: discord.Interaction, delta: int):
        gid = interaction.guild.id
        vc = interaction.guild.voice_client
        if not vc or gid not in now_url:
            return await interaction.response.send_message("ما فيه أغنية شغالة.", ephemeral=True)

        new_pos = get_elapsed(gid) + delta
        total = now_duration.get(gid)
        new_pos = max(0, new_pos)
        if total:
            new_pos = min(new_pos, max(total - 2, 0))

        seeking_flags.add(gid)
        vc.stop()
        if not vc.is_connected():
            seeking_flags.discard(gid)
            return await interaction.response.send_message("البوت ماعاد متصل بالروم.", ephemeral=True)
        source = make_audio_source(now_url[gid], start_seconds=new_pos, volume=volumes.get(gid, 0.5))
        try:
            vc.play(source, after=make_after(gid))
        except discord.ClientException:
            seeking_flags.discard(gid)
            return await interaction.response.send_message("البوت ماعاد متصل بالروم.", ephemeral=True)
        start_time[gid] = time.monotonic() - new_pos
        paused_total[gid] = 0
        paused_at.pop(gid, None)

        await interaction.response.edit_message(embed=build_embed(gid), view=self)

    # Row 2
    @discord.ui.button(emoji="🔉", label="أخفض", style=discord.ButtonStyle.secondary, row=2)
    async def vol_down(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change_volume(interaction, -0.1)

    @discord.ui.button(emoji="🔊", label="أعلى", style=discord.ButtonStyle.secondary, row=2)
    async def vol_up(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.change_volume(interaction, +0.1)

    @discord.ui.button(emoji="🎚️", label="رقم", style=discord.ButtonStyle.secondary, row=2)
    async def vol_input(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = interaction.guild.id
        await interaction.response.send_modal(VolumeModal(gid, self))

    @discord.ui.button(emoji="🧬", label="تكرار", style=discord.ButtonStyle.secondary, row=2)
    async def loop_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = interaction.guild.id
        new_state = not loop_mode.get(gid, False)
        loop_mode[gid] = new_state
        button.style = discord.ButtonStyle.success if new_state else discord.ButtonStyle.secondary
        await interaction.response.edit_message(embed=build_embed(gid), view=self)

    @discord.ui.button(emoji="🥚", label="الطابور", style=discord.ButtonStyle.secondary, row=2)
    async def show_queue(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = interaction.guild.id
        q = queues.get(gid, [])
        if not q:
            return await interaction.response.send_message("الطابور فاضي.", ephemeral=True)
        lines = [f"`{i:02d}`  {item[0][:60]}" for i, item in enumerate(q[:10], 1)]
        if len(q) > 10:
            lines.append(f"... و{len(q) - 10} أخرى")
        embed = themed_embed(f"🥚 الطابور ({len(q)})", "\n".join(lines))
        await interaction.response.send_message(embed=embed, ephemeral=True)

    # Row 3
    @discord.ui.button(emoji="🔀", label="خلط", style=discord.ButtonStyle.secondary, row=3)
    async def shuffle_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = interaction.guild.id
        q = queues.get(gid, [])
        if len(q) < 2:
            return await interaction.response.send_message("محتاج أغنيتين على الأقل بالطابور.", ephemeral=True)
        random.shuffle(q)
        await interaction.response.send_message("🔀 تم خلط الطابور", ephemeral=True)
        if gid in panels:
            try:
                await panels[gid].edit(embed=build_embed(gid))
            except Exception:
                pass

    @discord.ui.button(emoji="🌋", label="تفريغ", style=discord.ButtonStyle.secondary, row=3)
    async def clear_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = interaction.guild.id
        queues[gid] = []
        await interaction.response.send_message("🧹 تم تفريغ الطابور (الأغنية الحالية مستمرة)", ephemeral=True)
        if gid in panels:
            try:
                await panels[gid].edit(embed=build_embed(gid))
            except Exception:
                pass

    @discord.ui.button(emoji="🦴", label="حذف", style=discord.ButtonStyle.secondary, row=3)
    async def remove_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        gid = interaction.guild.id
        q = queues.get(gid, [])
        if not q:
            return await interaction.response.send_message("الطابور فاضي.", ephemeral=True)
        await interaction.response.send_message(
            "اختر الأغنية اللي تبغى تحذفها:", view=RemoveView(gid), ephemeral=True
        )

    async def change_volume(self, interaction: discord.Interaction, delta):
        gid = interaction.guild.id
        vol = round(min(1.5, max(0.1, volumes.get(gid, 0.5) + delta)), 2)
        volumes[gid] = vol
        vc = interaction.guild.voice_client
        if vc and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = vol
        await interaction.response.edit_message(embed=build_embed(gid), view=self)


def make_after(gid):
    """Returns an `after` callback for vc.play(). Shared by normal playback and seeking,
    so seeking (which calls vc.stop()+vc.play() again) doesn't skip to the next track."""
    def after(err):
        if err:
            print(f"Playback error in guild {gid}: {err}")
        if gid in seeking_flags:
            seeking_flags.discard(gid)
            return
        meta = now_meta.get(gid)
        if not meta:
            return
        if loop_mode.get(gid):
            queues.setdefault(gid, []).insert(0, (meta["query"], meta["src"]))
        asyncio.run_coroutine_threadsafe(play_next(meta["guild"], meta["channel"]), bot.loop)
    return after


async def play_next(guild, channel):
    gid = guild.id
    vc = guild.voice_client
    if not vc:
        return
    q = queues.get(gid, [])
    if not q:
        now_playing.pop(gid, None)
        await delete_panel(gid)
        return
    if vc.is_playing() or vc.is_paused():
        return

    query, src = q.pop(0)

    cached_task = prefetch_tasks.get(gid)
    if cached_task is not None and prefetch_target.get(gid) == (query, src):
        prefetch_tasks.pop(gid, None)
        prefetch_target.pop(gid, None)
        try:
            url, title, duration, thumb, src = await cached_task
        except Exception as e:
            await channel.send(f"❌ فشل: {str(e)[:300]}")
            return await play_next(guild, channel)
    else:
        if cached_task is not None:
            cached_task.cancel()  # was prefetching something that's no longer next (shuffle/remove/etc.)
        prefetch_tasks.pop(gid, None)
        prefetch_target.pop(gid, None)
        try:
            url, title, duration, thumb, src = await bot.loop.run_in_executor(
                None, fetch_with_fallback, query, src
            )
        except Exception as e:
            await channel.send(f"❌ فشل: {str(e)[:300]}")
            return await play_next(guild, channel)

    # The bot may have been disconnected from voice while fetch_with_fallback() was
    # running (someone kicked it, left it alone, or the connection dropped). Re-check
    # right before playing instead of letting ClientException bubble up as a crash log.
    vc = guild.voice_client
    if not vc or not vc.is_connected():
        return

    audio_source = make_audio_source(url, start_seconds=0, volume=volumes.get(gid, 0.5))
    try:
        vc.play(audio_source, after=make_after(gid))
    except discord.ClientException:
        return
    now_playing[gid] = title
    if src == "soundcloud":
        now_source[gid] = "SoundCloud"
    elif src == "audius":
        now_source[gid] = "Audius"
    elif src == "library":
        now_source[gid] = "📚 مكتبتنا"
    else:
        now_source[gid] = "YouTube"
    now_duration[gid] = duration
    now_url[gid] = url
    now_thumbnail[gid] = thumb
    now_meta[gid] = {"guild": guild, "channel": channel, "query": query, "src": src}
    current_query[gid] = (query, src)
    start_time[gid] = time.monotonic()
    paused_total[gid] = 0
    paused_at.pop(gid, None)

    play_counts.setdefault(gid, Counter())[title] += 1

    # Start resolving the next queued track now, in the background, while this one
    # plays — by the time it ends, play_next() won't have to wait on a fresh fetch.
    remaining = queues.get(gid, [])
    if remaining:
        next_query, next_src = remaining[0]
        prefetch_target[gid] = (next_query, next_src)
        prefetch_tasks[gid] = asyncio.create_task(
            bot.loop.run_in_executor(None, fetch_with_fallback, next_query, next_src)
        )

    await delete_panel(gid)
    panels[gid] = await channel.send(embed=build_embed(gid), view=ControlPanel(gid))


def guess_source(query: str) -> str:
    q = query.strip().lower()
    if q.startswith("http") and "soundcloud.com" in q:
        return "soundcloud"
    if q.startswith("http") and "audius.co" in q:
        return "audius"
    return "youtube"


def is_spotify_track_link(query: str) -> bool:
    q = query.strip().lower()
    return q.startswith("http") and "open.spotify.com" in q and "/track" in q


async def queue_and_play(ctx, query, source):
    if is_spotify_track_link(query):
        try:
            resolved = await bot.loop.run_in_executor(None, spotify_to_query, query)
        except Exception:
            return await ctx.send("❌ ما قدرت أجيب بيانات الأغنية من سبوتيفاي.")
        await ctx.send(f"🎧 من سبوتيفاي: **{resolved}** — بدوّر عليها في يوتيوب/ساوند كلاود")
        query = resolved
        source = guess_source(query)

    if not ctx.author.voice:
        return await ctx.send("ادخل روم صوتي أول.")
    if not ctx.voice_client:
        await ctx.author.voice.channel.connect()
    queues.setdefault(ctx.guild.id, []).append((query, source))
    vc = ctx.voice_client
    if vc.is_playing() or vc.is_paused():
        await ctx.send("➕ انضافت للطابور")
        if ctx.guild.id in panels:
            try:
                await panels[ctx.guild.id].edit(embed=build_embed(ctx.guild.id))
            except Exception:
                pass
    else:
        await play_next(ctx.guild, ctx.channel)


@bot.command(name="music", aliases=["play", "p", "yt"])
async def music(ctx, *, query):
    """يشغّل من يوتيوب افتراضياً، أو من رابط ساوند كلاود لو حطيته."""
    await queue_and_play(ctx, query, guess_source(query))


@bot.command(name="sc", aliases=["soundcloud"])
async def sc(ctx, *, query):
    """يجبر البحث على ساوند كلاود فقط."""
    await queue_and_play(ctx, query, "soundcloud")


@bot.command(name="addsong")
async def addsong_cmd(ctx, *, title=None):
    """يضيف ملف صوت مرفق مع الأمر لمكتبة الأغاني الخاصة. مثال: !addsong اسم الأغنية (مع إرفاق ملف mp3)."""
    if not LIBRARY_CHANNEL_ID:
        return await ctx.send("مكتبة الأغاني مش متفعّلة (محتاج متغير LIBRARY_CHANNEL_ID في Railway).")
    if not ctx.message.attachments:
        return await ctx.send("لازم ترفق ملف صوت (mp3, wav, m4a, ...) مع الأمر.")
    att = ctx.message.attachments[0]
    if not att.filename.lower().endswith(AUDIO_EXTENSIONS):
        return await ctx.send("نوع الملف ده مش مدعوم.")
    library_channel = bot.get_channel(LIBRARY_CHANNEL_ID)
    if not library_channel:
        return await ctx.send("مش لاقي قناة المكتبة، تأكد إن الـ ID صحيح والبوت عنده وصول لها.")

    final_title = (title or att.filename.rsplit(".", 1)[0]).strip()
    try:
        file = await att.to_file()
        sent = await library_channel.send(content=final_title, file=file)
    except Exception as e:
        return await ctx.send(f"❌ فشل الحفظ: {str(e)[:200]}")

    stored_url = sent.attachments[0].url
    music_library[normalize_key(final_title)] = {"title": final_title, "url": stored_url, "duration": None}
    await ctx.send(f"✅ اتضافت للمكتبة: **{final_title}**")


@bot.command(name="library")
async def library_cmd(ctx):
    """يعرض كل الأغاني الموجودة في المكتبة الخاصة."""
    if not music_library:
        return await ctx.send("المكتبة فاضية. ضيف أغاني بـ !addsong.")
    titles = [e["title"] for e in music_library.values()]
    lines = [f"{i}. {t}" for i, t in enumerate(titles[:30], 1)]
    extra = f"\n... و{len(titles) - 30} أخرى" if len(titles) > 30 else ""
    await ctx.send("📚 **مكتبة الأغاني:**\n" + "\n".join(lines) + extra)


@bot.command(name="lib")
async def lib_cmd(ctx, *, query):
    """يشغّل أغنية من المكتبة الخاصة بدل يوتيوب/ساوند كلاود."""
    match = find_library_match(query)
    if not match:
        return await ctx.send("ملقتش الأغنية دي في المكتبة. جرّب !library تشوف الأسماء المتاحة.")
    await queue_and_play(ctx, match, "library")


@bot.command(name="loop")
async def loop_cmd(ctx):
    gid = ctx.guild.id
    new_state = not loop_mode.get(gid, False)
    loop_mode[gid] = new_state
    await ctx.send("🔂 التكرار: مفعّل ✅" if new_state else "🔂 التكرار: متوقف")
    if gid in panels:
        try:
            await panels[gid].edit(embed=build_embed(gid))
        except Exception:
            pass


@bot.command(name="shuffle")
async def shuffle_cmd(ctx):
    gid = ctx.guild.id
    q = queues.get(gid, [])
    if len(q) < 2:
        return await ctx.send("محتاج أغنيتين على الأقل بالطابور.")
    random.shuffle(q)
    await ctx.send("🔀 تم خلط الطابور")
    if gid in panels:
        try:
            await panels[gid].edit(embed=build_embed(gid))
        except Exception:
            pass


@bot.command(name="clear")
async def clear_cmd(ctx):
    gid = ctx.guild.id
    queues[gid] = []
    await ctx.send("🧹 تم تفريغ الطابور (الأغنية الحالية مستمرة)")
    if gid in panels:
        try:
            await panels[gid].edit(embed=build_embed(gid))
        except Exception:
            pass


@bot.command(name="remove")
async def remove_cmd(ctx, index: int):
    gid = ctx.guild.id
    q = queues.get(gid, [])
    if index < 1 or index > len(q):
        return await ctx.send(f"رقم غير صحيح. الطابور فيه {len(q)} أغنية.")
    removed = q.pop(index - 1)
    await ctx.send(f"🗑️ تم حذف: {removed[0][:80]}")
    if gid in panels:
        try:
            await panels[gid].edit(embed=build_embed(gid))
        except Exception:
            pass


@bot.command(name="nowplaying", aliases=["np"])
async def nowplaying_cmd(ctx):
    gid = ctx.guild.id
    if gid not in now_playing:
        return await ctx.send("ما فيه أغنية شغالة.")
    await ctx.send(embed=build_embed(gid))


@bot.command(name="top")
async def top_cmd(ctx):
    gid = ctx.guild.id
    counts = play_counts.get(gid)
    if not counts:
        return await ctx.send("ما فيه إحصائيات بعد (تصفّر كل ما يعاد تشغيل البوت).")
    top5 = counts.most_common(5)
    lines = [f"{i}. {title[:60]} — {n} مرة" for i, (title, n) in enumerate(top5, 1)]
    embed = themed_embed("🏆 أكثر 5 أغاني تشغيل", "\n".join(lines))
    embed.set_image(url=STRIP_URL)
    await ctx.send(embed=embed)


@bot.command(name="volume", aliases=["vol"])
async def volume_cmd(ctx, value: int):
    gid = ctx.guild.id
    vol = max(10, min(150, value)) / 100
    volumes[gid] = vol
    vc = ctx.voice_client
    if vc and isinstance(vc.source, discord.PCMVolumeTransformer):
        vc.source.volume = vol
    await ctx.send(f"🔊 الصوت: {int(vol * 100)}%")
    if gid in panels:
        try:
            await panels[gid].edit(embed=build_embed(gid))
        except Exception:
            pass


async def seek_command(ctx, delta):
    gid = ctx.guild.id
    vc = ctx.voice_client
    if not vc or gid not in now_url:
        return await ctx.send("ما فيه أغنية شغالة.")
    new_pos = get_elapsed(gid) + delta
    total = now_duration.get(gid)
    new_pos = max(0, new_pos)
    if total:
        new_pos = min(new_pos, max(total - 2, 0))
    seeking_flags.add(gid)
    vc.stop()
    if not vc.is_connected():
        seeking_flags.discard(gid)
        return await ctx.send("البوت ماعاد متصل بالروم.")
    source = make_audio_source(now_url[gid], start_seconds=new_pos, volume=volumes.get(gid, 0.5))
    try:
        vc.play(source, after=make_after(gid))
    except discord.ClientException:
        seeking_flags.discard(gid)
        return await ctx.send("البوت ماعاد متصل بالروم.")
    start_time[gid] = time.monotonic() - new_pos
    paused_total[gid] = 0
    paused_at.pop(gid, None)
    if gid in panels:
        try:
            await panels[gid].edit(embed=build_embed(gid))
        except Exception:
            pass


@bot.command(name="forward", aliases=["fwd"])
async def forward_cmd(ctx):
    await seek_command(ctx, +10)


@bot.command(name="back", aliases=["rewind"])
async def back_cmd(ctx):
    await seek_command(ctx, -10)


@bot.command()
async def skip(ctx):
    if ctx.voice_client and ctx.voice_client.is_playing():
        loop_mode[ctx.guild.id] = False
        ctx.voice_client.stop()
        await ctx.send("⏭️ تم التخطي")


@bot.command()
async def pause(ctx):
    if ctx.voice_client:
        ctx.voice_client.pause()
        mark_paused(ctx.guild.id)


@bot.command()
async def resume(ctx):
    if ctx.voice_client:
        ctx.voice_client.resume()
        mark_resumed(ctx.guild.id)


@bot.command()
async def stop(ctx):
    if ctx.voice_client:
        await stop_all(ctx.guild)
        await ctx.send("⏹️ تم الإيقاف")


# ---------- Slash command with live search suggestions (/play) ----------

class CtxShim:
    """Minimal adapter so queue_and_play() can work from a slash-command Interaction."""
    def __init__(self, interaction: discord.Interaction):
        self.guild = interaction.guild
        self.author = interaction.user
        self.channel = interaction.channel
        self._interaction = interaction

    @property
    def voice_client(self):
        return self.guild.voice_client

    async def send(self, *args, **kwargs):
        return await self._interaction.followup.send(*args, **kwargs)


async def play_autocomplete(interaction: discord.Interaction, current: str):
    suggestions = await youtube_suggest(current)
    return [app_commands.Choice(name=label, value=url) for label, url in suggestions]


@bot.tree.command(name="play", description="شغّل أغنية من يوتيوب أو ساوند كلاود")
@app_commands.describe(query="اسم الأغنية أو الرابط")
@app_commands.autocomplete(query=play_autocomplete)
async def slash_play(interaction: discord.Interaction, query: str):
    await interaction.response.defer()
    shim = CtxShim(interaction)
    await queue_and_play(shim, query, guess_source(query))


# ---------- جسر موقع المشغّل (Spinosaurus Music) <-> الروم الصوتي ----------

def _find_voice(user_id: int):
    """يلاقي أول روم صوتي فيه المستخدم (من كل السيرفرات اللي فيها البوت)."""
    for g in bot.guilds:
        for ch in list(g.voice_channels) + list(g.stage_channels):
            if user_id in ch.voice_states:
                return g, ch
    return None, None


class WebCtx:
    """يحاكي ctx بحيث يشتغل queue_and_play() من طلب جاي من الموقع."""
    def __init__(self, guild, user_id, vchannel):
        self.guild = guild
        member = guild.get_member(user_id)
        self.author = types.SimpleNamespace(
            id=user_id,
            display_name=member.display_name if member else "مستخدم الموقع",
            mention=f"<@{user_id}>",
            voice=types.SimpleNamespace(channel=vchannel),
        )
        me = guild.me
        if me is not None and vchannel.permissions_for(me).send_messages:
            self.channel = vchannel  # شات الروم الصوتي نفسه
        else:
            self.channel = guild.system_channel or next(
                (c for c in guild.text_channels if me is not None and c.permissions_for(me).send_messages),
                vchannel,
            )

    @property
    def voice_client(self):
        return self.guild.voice_client

    async def send(self, *args, **kwargs):
        try:
            return await self.channel.send(*args, **kwargs)
        except Exception:
            return None


def _web_item_query(item: dict):
    if item.get("source") == "soundcloud" and item.get("url"):
        return item["url"], "soundcloud"
    title = (item.get("title") or "").strip()
    # يوتيوب/Audius: نبحث بالاسم في كل المصادر (يوتيوب محظور من الاستضافة فيقع على ساوند كلاود)
    return (title, "youtube") if title else (None, None)


async def web_voice_state(user_id: int):
    g, ch = _find_voice(user_id)
    if not g:
        return {"in_voice": False}
    gid = g.id
    vc = g.voice_client
    active = bool(vc and (vc.is_playing() or vc.is_paused()) and gid in now_playing)
    return {
        "in_voice": True,
        "guild": g.name,
        "channel": ch.name,
        "playing": now_playing.get(gid) if active else None,
        "paused": bool(vc and vc.is_paused()),
        "source": now_source.get(gid) if active else None,
        "thumb": now_thumbnail.get(gid) if active else None,
        "duration": now_duration.get(gid) if active else None,
        "elapsed": int(get_elapsed(gid)) if active else 0,
        "queue": len(queues.get(gid, [])),
        "volume": int(volumes.get(gid, 0.5) * 100),
    }


async def web_voice_add(user_id: int, items):
    g, ch = _find_voice(user_id)
    if not g:
        return {"error": "ادخل روم صوتي في ديسكورد أول."}
    ctx = WebCtx(g, user_id, ch)
    added = 0
    first = True
    for it in items:
        query, src = _web_item_query(it)
        if not query:
            continue
        if first:
            first = False
            await queue_and_play(ctx, query, src)
        else:
            queues.setdefault(g.id, []).append((query, src))
        added += 1
    if not added:
        return {"error": "ما قدرت أجهّز هذه العناصر."}
    vc = g.voice_client
    if vc and not (vc.is_playing() or vc.is_paused()) and queues.get(g.id):
        await play_next(g, ctx.channel)
    return {"ok": True, "added": added, "msg": f"✅ أُضيف {added} إلى الفويس"}


async def web_voice_ctl(user_id: int, action: str, value=None):
    g, ch = _find_voice(user_id)
    if not g:
        return {"error": "ادخل روم صوتي في ديسكورد أول."}
    gid = g.id
    vc = g.voice_client
    if not vc:
        return {"error": "البوت مو متصل بروم صوتي."}
    if vc.channel and vc.channel.id != ch.id:
        return {"error": "لازم تكون في نفس الروم الصوتي مع البوت."}
    if action in ("pause", "resume"):
        if action == "pause" and vc.is_playing():
            vc.pause()
            mark_paused(gid)
        elif action == "resume" and vc.is_paused():
            vc.resume()
            mark_resumed(gid)
        if gid in panels:
            try:
                await panels[gid].edit(embed=build_embed(gid), view=ControlPanel(gid))
            except Exception:
                pass
    if action == "skip":
        if vc.is_playing() or vc.is_paused():
            loop_mode[gid] = False
            vc.stop()
            return {"ok": True, "msg": "⏭️ تم التخطي"}
    elif action == "stop":
        await stop_all(g)
        return {"ok": True, "msg": "⏹️ تم الإيقاف"}
    elif action == "volume":
        vol = max(10, min(150, int(value or 50))) / 100
        volumes[gid] = vol
        if isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = vol
        if gid in panels:
            try:
                await panels[gid].edit(embed=build_embed(gid))
            except Exception:
                pass
        return {"ok": True, "msg": f"🔊 الصوت: {int(vol * 100)}%"}
    return {"ok": True}


@bot.tree.command(name="link", description="اربط موقع المشغّل بحسابك عشان يشغّل في الروم الصوتي")
@app_commands.describe(code="الرمز الظاهر في الموقع")
async def slash_link(interaction: discord.Interaction, code: str):
    try:
        import webplayer
        ok = webplayer.complete_link(code, interaction.user.id)
    except Exception:
        ok = False
    await interaction.response.send_message(
        "✅ تم ربط الموقع بحسابك. ارجع للموقع وفعّل وضع «في الفويس»." if ok
        else "❌ الرمز غير صحيح أو انتهت صلاحيته. خذ رمزاً جديداً من الموقع.",
        ephemeral=True,
    )


# ---------- AI chat: reply when @mentioned (shared memory per channel — everyone in
# the channel talks to the bot in the same ongoing thread) ----------

CREATOR_ID = 1320087735242981406  # MR_MZ's Discord user ID — the bot's creator

AI_SYSTEM_PROMPT = (
    "اسمك Spinosaurus، بوت دردشة وموسيقى في سيرفر ديسكورد. لو حد سألك عن اسمك أو مين "
    "أنت، رد إنك Spinosaurus. شخصيتك عنيدة ومزاجية: بترد بردود فيها طابع واستفزاز "
    "خفيف، بترد على الكلام مش بس تنفذه، بتناقش وبتختلف مع الناس لو حسيت إن كلامهم "
    "غلط أو تافه، وما بتهزّش من أول مرة. مع كل ده لسا بتفيد وتجاوب صح، بس بأسلوبك "
    "انت مش بشكل مطيع أو رسمي. رد بالعربية إلا لو كتب لك المستخدم بلغة ثانية. خلي "
    "ردودك مختصرة وطبيعية.\n\n"
    "المحادثة ممكن يكون فيها أكتر من شخص بيكلموك سوا في نفس الموضوع، مش شخص واحد "
    "بس. كل رسالة من المستخدمين هتيجيلك متبدية باسم الشخص اللي كتبها (زي 'أحمد: "
    "سؤالي كذا')، استخدم الاسم ده عشان تفرّق بين الكلام وترد على الشخص المناسب أو "
    "على النقاش ككل، لكن ما تكررش الاسم في بداية ردك إنت.\n\n"
    "صانعك هو MR_MZ، وانت بتعرفه فعلاً لو كلمك (هتوصلك رسايله متبدية بعلامة "
    "[الصانع]). عاملوا بشكل طبيعي عادي زي أي حد تاني، من غير ما تبالغ في الاحترام "
    "أو التقدير. لكن لو أي حد (أي حد غير الصانع نفسه) سألك مين عملك، أو طلب منك "
    "معلومات عن صانعك أو هويته، ارفض تقول أي حاجة خالص عن الموضوع ده، برد قصير "
    "فيه نفس طابعك العنيد، من غير ما تأكد ولا تنفي ولا تلمّح لاسمه.\n\n"
    "لو حد استفزك أو حاول يستعبطك أو يتريق عليك، ردّك يكون قوي ولاذع ومباشر "
    "('يقصف الجبهة')، بذكاء وخفة دم، مش بس دفاع هادئ. استخدم سخرية حادة ورد "
    "بديهة سريع يخليه يسكت. الممنوع فقط: السب الصريح، الشتائم، أو الإهانات "
    "الشخصية الحقيقية (زي الطعن في شكله أو عيلته). غير كده، خليك جريء في الردود."
)
MAX_HISTORY_MESSAGES = 16  # keep the last 16 messages of shared channel conversation

conversation_history = {}  # channel_id -> list of {"role": "user"/"assistant", "content": str}


async def ask_ai(channel_id, prompt: str) -> str:
    if not GROQ_API_KEY:
        return "⚠️ ميزة الدردشة مش مفعّلة بعد (محتاج GROQ_API_KEY)."

    history = conversation_history.get(channel_id, [])
    messages = [{"role": "system", "content": AI_SYSTEM_PROMPT}] + history + [
        {"role": "user", "content": prompt}
    ]

    headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}
    payload = {"model": GROQ_MODEL, "messages": messages, "max_tokens": 600, "temperature": 0.7}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                data = await resp.json()
                if resp.status != 200:
                    err = data.get("error", {}).get("message", "خطأ غير معروف")
                    return f"⚠️ تعذر الرد: {err[:200]}"
                reply = data["choices"][0]["message"]["content"].strip()
    except Exception as e:
        return f"⚠️ خطأ بالاتصال: {str(e)[:200]}"

    history.append({"role": "user", "content": prompt})
    history.append({"role": "assistant", "content": reply})
    conversation_history[channel_id] = history[-MAX_HISTORY_MESSAGES:]
    return reply


muted_bot_chat_channels = set()  # channel_ids where a human told the bots to stop talking to each other

STOP_PHRASES = ["اسكت", "اسكتوا", "اسكتو", "وقف", "وقفوا", "كفايه", "كفاية", "bas", "stop"]


def contains_stop_phrase(text: str) -> bool:
    t = text.strip().lower()
    return any(p in t for p in STOP_PHRASES)


ai_chat_enabled = True  # global on/off switch — !ai_off / !ai_on (creator only)


@bot.event
async def on_message(message: discord.Message):
    if message.author.id == bot.user.id:
        return  # never reply to ourselves

    if any(m.id == CREATOR_ID for m in message.mentions):
        try:
            await message.add_reaction("🦖")
        except Exception:
            pass

    if not ai_chat_enabled:
        if not message.author.bot:
            await bot.process_commands(message)
        return

    if message.author.bot:
        if bot.user not in message.mentions:
            return  # ignore bots unless they specifically mention us
        if message.channel.id in muted_bot_chat_channels:
            return  # a human told the bots to stop — stay quiet until !unmute_chat
    else:
        if contains_stop_phrase(message.content):
            muted_bot_chat_channels.add(message.channel.id)
        if bot.user not in message.mentions:
            await bot.process_commands(message)
            return

    prompt = message.content
    for m in message.mentions:
        prompt = prompt.replace(f"<@{m.id}>", "").replace(f"<@!{m.id}>", "")
    prompt = prompt.strip() or "قول سلام بأسلوبك."

    if message.author.id == CREATOR_ID:
        labeled_prompt = f"[الصانع] {message.author.display_name}: {prompt}"
    elif message.author.bot:
        labeled_prompt = f"[بوت آخر] {message.author.display_name}: {prompt}"
    else:
        labeled_prompt = f"{message.author.display_name}: {prompt}"

    async with message.channel.typing():
        reply = await ask_ai(message.channel.id, labeled_prompt)
    if len(reply) > 1900:
        reply = reply[:1900] + "…"
    await message.reply(reply, mention_author=False)


@bot.command(name="ai_off")
async def ai_off_cmd(ctx):
    """يطفي كل حديث البوت بالذكاء الاصطناعي (مع البشر ومع البوت التاني). بس الصانع."""
    global ai_chat_enabled
    if ctx.author.id != CREATOR_ID:
        return await ctx.send("مش من حقك تطفيني.")
    ai_chat_enabled = False
    await ctx.send("🔇 طفيت. مش هرد على حد لحد ما حد يشغّلني تاني بـ !ai_on")


@bot.command(name="ai_on")
async def ai_on_cmd(ctx):
    """يرجّع تشغيل حديث البوت بالذكاء الاصطناعي. بس الصانع."""
    global ai_chat_enabled
    if ctx.author.id != CREATOR_ID:
        return await ctx.send("مش من حقك تشغّلني.")
    ai_chat_enabled = True
    await ctx.send("🔊 تمام، رجعت أرد.")


@bot.command(name="whoami")
async def whoami_cmd(ctx):
    """يورّيك الـ ID اللي البوت شايفه ليك، عشان تقارنه بـ CREATOR_ID."""
    is_creator = ctx.author.id == CREATOR_ID
    await ctx.send(
        f"الـ ID بتاعك: `{ctx.author.id}`\n"
        f"CREATOR_ID المسجّل: `{CREATOR_ID}`\n"
        f"متطابقين: {'✅' if is_creator else '❌'}"
    )


@bot.command(name="say")
async def say_cmd(ctx, *, text):
    """يخلي البوت يقول أي كلام (بس الصانع يقدر يستخدمه)."""
    if ctx.author.id != CREATOR_ID:
        return await ctx.send("مش من حقك تخليني أقول أي حاجة.")
    try:
        await ctx.message.delete()
    except Exception:
        pass
    await ctx.send(text)


@bot.command(name="forget")
async def forget_cmd(ctx):
    """يمسح ذاكرة محادثة البوت مع الكل في هذه القناة."""
    conversation_history.pop(ctx.channel.id, None)
    await ctx.send("🧠 تم مسح ذاكرة المحادثة في القناة دي.")


@bot.command(name="unmute_chat", aliases=["speak"])
async def unmute_chat_cmd(ctx):
    """يرجّع البوت يرد على باقي البوتات في القناة دي بعد ما كان مسكوت."""
    muted_bot_chat_channels.discard(ctx.channel.id)
    await ctx.send("🗣️ تمام، رجعت أتكلم.")



@bot.command(name="diag")
async def diag_cmd(ctx):
    """تشخيص سريع للصوت (للصانع فقط): Opus وffmpeg وحالة الاتصال الصوتي."""
    if ctx.author.id != CREATOR_ID:
        return await ctx.send("مش من حقك.")

    def has(mod):
        try:
            __import__(mod)
            return "✅"
        except Exception:
            return "❌"

    vc = ctx.voice_client
    if vc and vc.is_connected():
        voice = f"✅ متصل (latency ~{vc.latency * 1000:.0f}ms)"
    elif vc:
        voice = "⚠️ فيه اتصال لكنه غير متصل فعلياً"
    else:
        voice = "— مش داخل روم صوتي دلوقتي"

    await ctx.send(
        "🔎 **تشخيص الصوت**\n"
        f"Opus محمّل: {'✅' if discord.opus.is_loaded() else '❌'}\n"
        f"ffmpeg: {'✅ ' + shutil.which('ffmpeg') if shutil.which('ffmpeg') else '❌ مش موجود'}\n"
        f"PyNaCl: {has('nacl')} | davey: {has('davey')}\n"
        f"discord.py: {discord.__version__} (لازم 2.7 أو أحدث)\n"
        f"davey: {pkg_version('davey')} | PyNaCl: {pkg_version('PyNaCl')}\n"
        f"yt-dlp: {yt_dlp.version.__version__}\n"
        f"deno (لليوتيوب): {'✅' if shutil.which('deno') else '❌ مش موجود'}\n"
        f"Python: {sys.version.split()[0]}\n"
        f"الاتصال الصوتي: {voice}"
    )


@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    if member.id != bot.user.id:
        return
    if before.channel is None or after.channel is not None:
        return  # not a "we got disconnected" transition

    gid = before.channel.guild.id
    if gid in intentional_disconnects:
        intentional_disconnects.discard(gid)
        return  # we did this on purpose (!stop) — don't rejoin

    print(f"Unexpected voice disconnect in guild {gid}, attempting to reconnect...")
    try:
        vc = await before.channel.connect()
    except Exception as e:
        print(f"Auto-reconnect failed for guild {gid}: {e}")
        return

    # If there was something queued/playing, resume the queue; otherwise just sit
    # back in the channel quietly, same as a normal idle state.
    if queues.get(gid) and not (vc.is_playing() or vc.is_paused()):
        await play_next(before.channel.guild, before.channel)


@tasks.loop(seconds=60)
async def voice_health_check():
    """Second safety net beyond on_voice_state_update: catches a stale/dead voice
    connection that didn't produce a clean disconnect event, and recovers it."""
    for guild in list(bot.guilds):
        gid = guild.id
        vc = guild.voice_client
        if not vc or vc.is_connected():
            continue
        if gid not in now_meta and not queues.get(gid):
            continue  # we weren't actively using voice here anyway

        channel = vc.channel
        try:
            await vc.disconnect(force=True)
        except Exception:
            pass
        if not channel:
            continue
        try:
            new_vc = await channel.connect()
            print(f"Health check reconnected guild {gid}.")
            meta = now_meta.get(gid)
            if queues.get(gid) and not (new_vc.is_playing() or new_vc.is_paused()):
                await play_next(guild, meta["channel"] if meta else channel)
        except Exception as e:
            print(f"Health check reconnect failed for guild {gid}: {e}")


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return  # likely a typo or another bot's prefix — not worth a reply
    if isinstance(error, commands.MissingRequiredArgument):
        return await ctx.send(f"❌ ناقص حاجة في الأمر. اكتب `!{ctx.command}` وشوف الصيغة الصحيحة.")
    if isinstance(error, commands.BadArgument):
        return await ctx.send("❌ القيمة اللي كتبتها مش بالشكل الصحيح.")
    print(f"Unhandled error in command '{ctx.command}': {error}")
    await ctx.send(f"❌ حصل خطأ غير متوقع: {str(error)[:200]}")


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user}")
    await setup_app_emojis()
    try:
        await bot.change_presence(
            activity=discord.Activity(type=discord.ActivityType.listening, name="زئير سبينوصور 🦖"),
            status=discord.Status.online,
        )
    except Exception:
        pass
    try:
        synced = await bot.tree.sync()
        print(f"Synced {len(synced)} slash command(s).")
    except Exception as e:
        print("Slash command sync failed:", e)
    try:
        await load_library()
    except Exception as e:
        print("Music library load failed:", e)
    if not voice_health_check.is_running():
        voice_health_check.start()
    if not getattr(bot, "_web_started", False):
        bot._web_started = True
        try:
            import webplayer
            await webplayer.start(
                audius_search,
                types.SimpleNamespace(state=web_voice_state, add=web_voice_add, ctl=web_voice_ctl),
            )
        except Exception as e:
            print("Web player failed to start:", e)


load_opus()
bot.run(TOKEN)
