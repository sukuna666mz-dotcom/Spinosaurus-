"""مشغّل موسيقى ويب (Public Music) يشتغل داخل نفس البوت على المنفذ SERVER_PORT."""
import os
import re
import json
import time
import asyncio
import urllib.parse
import urllib.request

import yt_dlp
from aiohttp import web

ALLOWED_HOSTS = (
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be",
    "soundcloud.com", "www.soundcloud.com", "m.soundcloud.com", "on.soundcloud.com",
    "audius.co", "www.audius.co",
)
WEB_KEY = os.environ.get("WEB_KEY", "").strip()  # اختياري: مفتاح دخول للموقع

FLAT_OPTS = {"quiet": True, "extract_flat": True, "ignoreerrors": True, "noplaylist": True}
# للمتصفح نفضّل روابط http مباشرة (mp3/m4a) بدل HLS
WEB_YDL_OPTS = {
    "format": "bestaudio[protocol^=http][protocol!*=m3u8]/bestaudio/best",
    "noplaylist": True,
    "quiet": True,
}

_sem = None   # يحدّ عمليات yt-dlp المتزامنة (الذاكرة قليلة)
_hits = {}    # ip -> [timestamps]


def _host_ok(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return host in ALLOWED_HOSTS


def _rate_ok(ip: str, limit: int = 40, window: int = 60) -> bool:
    now = time.time()
    arr = [t for t in _hits.get(ip, []) if now - t < window]
    if len(arr) >= limit:
        _hits[ip] = arr
        return False
    arr.append(now)
    _hits[ip] = arr
    if len(_hits) > 2000:
        _hits.clear()
    return True


def _search_sync(q: str, audius_search):
    out = []
    for source, prefix in (("youtube", "ytsearch"), ("soundcloud", "scsearch")):
        try:
            with yt_dlp.YoutubeDL(FLAT_OPTS) as ydl:
                info = ydl.extract_info(f"{prefix}6:{q}", download=False)
            for e in (info or {}).get("entries") or []:
                if not e or not e.get("title"):
                    continue
                if source == "youtube":
                    vid = e.get("id")
                    if not vid:
                        continue
                    out.append({
                        "source": "youtube", "id": vid, "title": e["title"],
                        "artist": e.get("uploader") or e.get("channel") or "",
                        "duration": e.get("duration"),
                        "thumb": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                    })
                else:
                    url = e.get("url")
                    if not url:
                        continue
                    thumbs = e.get("thumbnails") or []
                    out.append({
                        "source": "soundcloud", "id": url, "url": url, "title": e["title"],
                        "artist": e.get("uploader") or "",
                        "duration": e.get("duration"),
                        "thumb": thumbs[-1].get("url") if thumbs else None,
                    })
        except Exception:
            continue
    try:
        for a in audius_search(q, 6):
            out.append({
                "source": "audius", "id": a["url"], "url": a["url"], "title": a["title"],
                "artist": a.get("uploader", ""), "duration": a.get("duration"),
                "thumb": a.get("thumbnail"),
            })
    except Exception:
        pass
    return out


def _stream_sync(url: str):
    with yt_dlp.YoutubeDL(WEB_YDL_OPTS) as ydl:
        info = ydl.extract_info(url, download=False)
    if "entries" in info:
        info = info["entries"][0]
    direct = info["url"]
    proto = str(info.get("protocol") or "")
    return {"url": direct, "hls": ("m3u8" in proto) or (".m3u8" in direct)}


def _resolve_sync(q: str):
    u = urllib.parse.urlparse(q)
    host = (u.hostname or "").lower()
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"):
        m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([\w-]{11})", q)
        if not m:
            raise ValueError("رابط يوتيوب غير صالح.")
        vid = m.group(1)
        title, artist = "فيديو يوتيوب", ""
        try:
            oe = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(
                f"https://www.youtube.com/watch?v={vid}", safe="")
            with urllib.request.urlopen(urllib.request.Request(oe, headers={"User-Agent": "Mozilla/5.0"}), timeout=8) as r:
                d = json.loads(r.read().decode())
            title, artist = d.get("title") or title, d.get("author_name") or ""
        except Exception:
            pass
        return {"source": "youtube", "id": vid, "title": title, "artist": artist, "duration": None,
                "thumb": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"}
    # SoundCloud / Audius عبر yt-dlp
    with yt_dlp.YoutubeDL(WEB_YDL_OPTS) as ydl:
        info = ydl.extract_info(q, download=False)
    if "entries" in info:
        info = info["entries"][0]
    direct = info["url"]
    proto = str(info.get("protocol") or "")
    is_audius = host.endswith("audius.co")
    return {
        "source": "audius" if is_audius else "soundcloud",
        "id": info.get("webpage_url") or q, "url": info.get("webpage_url") or q,
        "title": info.get("title") or "بدون عنوان", "artist": info.get("uploader") or "",
        "duration": info.get("duration"), "thumb": info.get("thumbnail"),
        "stream": direct, "hls": ("m3u8" in proto) or (".m3u8" in direct),
    }


def _err(msg: str, status: int = 400):
    return web.json_response({"error": msg}, status=status)


@web.middleware
async def _guard(request, handler):
    if request.path.startswith("/api/"):
        ip = request.headers.get("X-Forwarded-For", request.remote or "?").split(",")[0].strip()
        if not _rate_ok(ip):
            return _err("طلبات كثيرة، انتظر دقيقة.", 429)
        if WEB_KEY and request.headers.get("x-key", "") != WEB_KEY:
            return _err("غير مصرّح", 401)
    return await handler(request)


async def start(audius_search):
    """يشغّل سيرفر الويب. يُستدعى مرة واحدة من on_ready."""
    global _sem
    _sem = asyncio.Semaphore(1)
    loop = asyncio.get_running_loop()

    async def h_index(request):
        return web.Response(text=INDEX_HTML, content_type="text/html", charset="utf-8")

    async def h_search(request):
        q = request.query.get("q", "").strip()[:120]
        if not q:
            return _err("اكتب شيئاً للبحث.")
        async with _sem:
            items = await loop.run_in_executor(None, _search_sync, q, audius_search)
        return web.json_response({"items": items})

    async def h_stream(request):
        url = request.query.get("url", "").strip()
        if not url.startswith("http") or not _host_ok(url):
            return _err("رابط غير مسموح.")
        try:
            async with _sem:
                data = await loop.run_in_executor(None, _stream_sync, url)
            return web.json_response(data)
        except Exception as e:
            return _err("تعذّر جلب المقطع: " + str(e)[:140], 502)

    async def h_resolve(request):
        q = request.query.get("q", "").strip()[:300]
        if not q.startswith("http") or not _host_ok(q):
            return _err("المسموح: روابط يوتيوب وساوند كلاود وAudius فقط.")
        try:
            async with _sem:
                item = await loop.run_in_executor(None, _resolve_sync, q)
            return web.json_response(item)
        except Exception as e:
            return _err("تعذّر قراءة الرابط: " + str(e)[:140], 502)

    app = web.Application(middlewares=[_guard])
    app.router.add_get("/", h_index)
    app.router.add_get("/api/search", h_search)
    app.router.add_get("/api/stream", h_stream)
    app.router.add_get("/api/resolve", h_resolve)

    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("SERVER_PORT") or os.environ.get("PORT") or 8080)
    await web.TCPSite(runner, "0.0.0.0", port).start()
    print(f"Web player running on port {port}")


INDEX_HTML = r'''<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0b1220">
<title>Public Music</title>
<style>
:root{--bg:#0b1220;--card:#111a2e;--line:#1e2c4a;--text:#e8eefc;--mute:#8a98b8;--acc:#2b8de0;--red:#e0475b}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,"Segoe UI",Tahoma,sans-serif}
body{padding:env(safe-area-inset-top) 0 calc(86px + env(safe-area-inset-bottom)) 0}
button{font:inherit;color:inherit;cursor:pointer}
header{position:sticky;top:0;z-index:5;background:var(--bg);padding:12px 12px 6px}
#sf{display:flex;gap:8px}
#q{flex:1;min-width:0;background:var(--card);border:1px solid var(--line);border-radius:24px;padding:12px 16px;color:var(--text);font:inherit;outline:none}
#q:focus{border-color:var(--acc)}
.go{background:var(--acc);border:0;border-radius:24px;padding:0 18px;font-weight:700}
#tabs{display:flex;gap:8px;overflow-x:auto;padding:10px 0 4px;scrollbar-width:none}
#tabs::-webkit-scrollbar{display:none}
#tabs button{flex:none;background:var(--card);border:1px solid var(--line);border-radius:22px;padding:9px 18px;color:var(--mute)}
#tabs button.on{background:var(--acc);border-color:var(--acc);color:#fff}
main{padding:8px 12px}
section[hidden]{display:none}
.card{background:var(--card);border:1px solid var(--line);border-radius:20px;padding:18px}
.art{width:min(62vw,260px);aspect-ratio:1;border-radius:18px;margin:0 auto;background:#16233f center/cover no-repeat;display:block}
.meta{text-align:center;margin-top:14px}
.badge{display:inline-block;font-size:12px;font-weight:700;border-radius:8px;padding:3px 10px;border:1px solid}
.b-youtube{color:#ff5a5a;border-color:#ff5a5a55;background:#ff5a5a14}
.b-soundcloud{color:#ff8a3d;border-color:#ff8a3d55;background:#ff8a3d14}
.b-audius{color:#c26bff;border-color:#c26bff55;background:#c26bff14}
.title{font-size:20px;font-weight:700;margin:10px 0 4px;line-height:1.4;word-break:break-word}
.artist{color:var(--mute);font-size:15px}
.bar{display:flex;align-items:center;gap:10px;margin-top:16px;direction:ltr;color:var(--mute);font-size:13px}
input[type=range]{flex:1;accent-color:var(--acc);height:28px}
.ctl{display:flex;justify-content:center;align-items:center;gap:14px;margin-top:8px;direction:ltr}
.ib{background:none;border:0;font-size:24px;color:var(--mute);padding:8px;line-height:1}
.ib.on{color:var(--acc)}
.play{width:68px;height:68px;border-radius:50%;background:var(--acc);border:0;font-size:28px;color:#fff;display:grid;place-items:center}
.sub{display:flex;justify-content:center;gap:10px;margin-top:10px}
.sub button{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:9px 14px}
.sub button.on{color:var(--red);border-color:var(--red)}
h3{margin:22px 4px 8px;font-size:18px}
.mute{color:var(--mute);text-align:center;padding:24px 8px}
.row{display:flex;align-items:center;gap:10px;background:var(--card);border:1px solid var(--line);border-radius:14px;padding:8px;margin-bottom:8px}
.row.cur{border-color:var(--acc)}
.row img,.row .ph{width:52px;height:52px;border-radius:10px;object-fit:cover;flex:none;background:#16233f}
.row .tx{flex:1;min-width:0;cursor:pointer}
.row .t{font-size:15px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row .a{font-size:12.5px;color:var(--mute);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-top:3px}
.row .a .badge{font-size:10px;padding:1px 6px;margin-inline-end:6px}
.row .rb{background:none;border:0;font-size:19px;padding:8px;color:var(--mute)}
.row .rb.on{color:var(--red)}
.lh{display:flex;align-items:center;gap:8px;margin:14px 4px 8px}
.lh b{flex:1;font-size:16px}
.pill{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:8px 14px}
#mini{position:fixed;inset:auto 0 0 0;z-index:6;background:#0e1730;border-top:1px solid var(--line);padding:8px 12px calc(8px + env(safe-area-inset-bottom));display:flex;align-items:center;gap:10px}
#mini .tx{flex:1;min-width:0;cursor:pointer}
#mini .t{font-size:14px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#mini .a{font-size:12px;color:var(--mute);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#mini img{width:44px;height:44px;border-radius:8px;object-fit:cover;background:#16233f}
#mini .ib{direction:ltr;font-size:22px}
#mprog{position:absolute;top:-2px;inset-inline-start:0;height:2px;background:var(--acc);width:0}
#ytwrap{position:fixed;left:-9999px;top:0;width:200px;height:200px;overflow:hidden}
#toast{position:fixed;left:50%;bottom:calc(100px + env(safe-area-inset-bottom));transform:translateX(-50%);background:#223;color:#fff;border-radius:12px;padding:10px 16px;font-size:14px;opacity:0;pointer-events:none;transition:opacity .25s;z-index:9;max-width:90vw;text-align:center}
#toast.on{opacity:1}
</style>
</head>
<body>
<header>
  <form id="sf" autocomplete="off">
    <input id="q" type="search" placeholder="ابحث عن أغنية أو الصق رابط…" enterkeyhint="search">
    <button class="go" type="submit">بحث</button>
  </form>
  <nav id="tabs">
    <button data-tab="player" class="on">التشغيل</button>
    <button data-tab="search">البحث</button>
    <button data-tab="favs">المفضلة</button>
    <button data-tab="history">سجلي</button>
    <button data-tab="lists">القوائم</button>
  </nav>
</header>
<main>
  <section id="v-player">
    <div class="card">
      <div id="art" class="art"></div>
      <div class="meta">
        <span id="badge" class="badge" hidden></span>
        <div id="title" class="title">لا توجد أغنية قيد التشغيل</div>
        <div id="artist" class="artist">ابحث عن أغنية وابدأ</div>
      </div>
      <div class="bar"><span id="cur">0:00</span><input id="seek" type="range" min="0" max="1000" value="0"><span id="dur">0:00</span></div>
      <div class="ctl">
        <button id="bShuf" class="ib" title="عشوائي">🔀</button>
        <button id="bPrev" class="ib">⏮</button>
        <button id="bPlay" class="play">▶</button>
        <button id="bNext" class="ib">⏭</button>
        <button id="bRep" class="ib" title="تكرار">🔁</button>
      </div>
      <div class="sub">
        <button id="bAdd">➕ قائمة</button>
        <button id="bFav">♡ مفضلة</button>
      </div>
    </div>
    <h3 id="qh">قائمة الانتظار (0)</h3>
    <div id="queue"></div>
  </section>
  <section id="v-search" hidden><div id="results"><p class="mute">اكتب اسم أغنية أو الصق رابطاً في الأعلى.</p></div></section>
  <section id="v-favs" hidden><div id="favlist"></div></section>
  <section id="v-history" hidden>
    <div class="lh"><b>آخر ما شغّلته</b><button class="pill" id="bClrH">مسح</button></div>
    <div id="histlist"></div>
  </section>
  <section id="v-lists" hidden>
    <div class="lh"><b>قوائمي</b><button class="pill" id="bNewL">+ قائمة جديدة</button></div>
    <div id="lists"></div>
  </section>
</main>

<div id="mini" hidden>
  <div id="mprog"></div>
  <img id="mimg" alt="">
  <div class="tx" id="mtx"><div class="t" id="mt"></div><div class="a" id="ma"></div></div>
  <button class="ib" id="mPrev">⏮</button>
  <button class="ib" id="mPlay">▶</button>
  <button class="ib" id="mNext">⏭</button>
</div>
<div id="ytwrap"><div id="ytp"></div></div>
<audio id="au" preload="auto"></audio>
<div id="toast"></div>

<script>
"use strict";
const $ = s => document.querySelector(s);
const LS = {
  get(k, d) { try { const v = JSON.parse(localStorage.getItem(k)); return v === null || v === undefined ? d : v; } catch (e) { return d; } },
  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) {} }
};
let favs = LS.get("favs", []), hist = LS.get("hist", []), lists = LS.get("lists", {});
let queue = LS.get("queue", []), idx = LS.get("idx", -1);
let repeat = LS.get("repeat", 0), shuffle = LS.get("shuffle", false);
let lastResults = [], playToken = 0, mode = null, playing = false, hls = null;
const keyOf = t => t.source + ":" + t.id;
const SRC = { youtube: "YOUTUBE", soundcloud: "SOUNDCLOUD", audius: "AUDIUS" };

function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.classList.add("on");
  clearTimeout(toast.h); toast.h = setTimeout(() => t.classList.remove("on"), 2600);
}
function fmt(s) {
  s = Math.max(0, Math.floor(s || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
  return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(x).padStart(2, "0");
}
async function api(path) {
  const key = LS.get("webkey", "");
  const r = await fetch(path, { headers: key ? { "x-key": key } : {} });
  if (r.status === 401) {
    const k = prompt("أدخل مفتاح الدخول:");
    if (k) { LS.set("webkey", k); return api(path); }
    throw new Error("مطلوب مفتاح الدخول");
  }
  let data = null;
  try { data = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error((data && data.error) || ("خطأ " + r.status));
  return data;
}
function save() {
  LS.set("favs", favs); LS.set("hist", hist); LS.set("lists", lists);
  LS.set("queue", queue); LS.set("idx", idx); LS.set("repeat", repeat); LS.set("shuffle", shuffle);
}

/* ---------- tabs ---------- */
function show(tab) {
  document.querySelectorAll("#tabs button").forEach(b => b.classList.toggle("on", b.dataset.tab === tab));
  document.querySelectorAll("main section").forEach(s => s.hidden = s.id !== "v-" + tab);
  if (tab === "favs") renderList($("#favlist"), favs, "قائمة المفضلة فارغة.");
  if (tab === "history") renderList($("#histlist"), hist, "لم تشغّل شيئاً بعد.");
  if (tab === "lists") renderLists();
  if (tab === "player") renderQueue();
}
$("#tabs").onclick = e => { const b = e.target.closest("button"); if (b) show(b.dataset.tab); };

/* ---------- rows ---------- */
function isFav(t) { return favs.some(f => keyOf(f) === keyOf(t)); }
function toggleFav(t) {
  if (isFav(t)) favs = favs.filter(f => keyOf(f) !== keyOf(t));
  else favs.unshift(t);
  save(); renderPlayer();
}
function makeRow(t, onPlay, opts) {
  opts = opts || {};
  const r = document.createElement("div");
  r.className = "row" + (opts.cur ? " cur" : "");
  let im;
  if (t.thumb) { im = document.createElement("img"); im.loading = "lazy"; im.src = t.thumb; im.alt = ""; im.onerror = () => { im.style.visibility = "hidden"; }; }
  else { im = document.createElement("div"); im.className = "ph"; }
  const tx = document.createElement("div"); tx.className = "tx";
  const tt = document.createElement("div"); tt.className = "t"; tt.textContent = t.title;
  const aa = document.createElement("div"); aa.className = "a";
  const bd = document.createElement("span"); bd.className = "badge b-" + t.source; bd.textContent = SRC[t.source] || t.source;
  aa.appendChild(bd);
  aa.appendChild(document.createTextNode((t.artist || "") + (t.duration ? " · " + fmt(t.duration) : "")));
  tx.append(tt, aa); tx.onclick = onPlay;
  r.append(im, tx);
  (opts.btns || []).forEach(b => {
    const x = document.createElement("button"); x.className = "rb" + (b.on ? " on" : ""); x.textContent = b.txt;
    x.onclick = ev => { ev.stopPropagation(); b.fn(x); }; r.appendChild(x);
  });
  return r;
}
function renderList(box, items, emptyMsg) {
  box.innerHTML = "";
  if (!items.length) { const p = document.createElement("p"); p.className = "mute"; p.textContent = emptyMsg || "لا توجد نتائج."; box.appendChild(p); return; }
  items.forEach((t, i) => box.appendChild(makeRow(t, () => playFrom(items, i), {
    btns: [
      { txt: "➕", fn: () => { queue.push(t); save(); toast("أضيفت للانتظار"); } },
      { txt: isFav(t) ? "♥" : "♡", on: isFav(t), fn: x => { toggleFav(t); x.textContent = isFav(t) ? "♥" : "♡"; x.classList.toggle("on", isFav(t)); } }
    ]
  })));
}
function renderQueue() {
  $("#qh").textContent = "قائمة الانتظار (" + queue.length + ")";
  const box = $("#queue"); box.innerHTML = "";
  queue.forEach((t, i) => box.appendChild(makeRow(t, () => playIdx(i), {
    cur: i === idx,
    btns: [{ txt: "✕", fn: () => { queue.splice(i, 1); if (i < idx) idx--; else if (i === idx) idx = -1; save(); renderQueue(); } }]
  })));
}
function renderLists() {
  const box = $("#lists"); box.innerHTML = "";
  const names = Object.keys(lists);
  if (!names.length) { box.innerHTML = '<p class="mute">لا توجد قوائم. أنشئ قائمة وأضف إليها من زر "➕ قائمة".</p>'; return; }
  names.forEach(n => {
    const wrap = document.createElement("div");
    const h = document.createElement("div"); h.className = "lh";
    const b = document.createElement("b"); b.textContent = n + " (" + lists[n].length + ")";
    const pl = document.createElement("button"); pl.className = "pill"; pl.textContent = "▶ تشغيل";
    pl.onclick = () => { if (lists[n].length) playFrom(lists[n], 0); else toast("القائمة فارغة"); };
    const dl = document.createElement("button"); dl.className = "pill"; dl.textContent = "🗑";
    dl.onclick = () => { if (confirm("حذف القائمة؟")) { delete lists[n]; save(); renderLists(); } };
    h.append(b, pl, dl);
    const inner = document.createElement("div");
    lists[n].forEach((t, i) => inner.appendChild(makeRow(t, () => playFrom(lists[n], i), {
      btns: [{ txt: "✕", fn: () => { lists[n].splice(i, 1); save(); renderLists(); } }]
    })));
    wrap.append(h, inner); box.appendChild(wrap);
  });
}

/* ---------- search ---------- */
$("#sf").onsubmit = async e => {
  e.preventDefault();
  const q = $("#q").value.trim(); if (!q) return;
  show("search");
  $("#results").innerHTML = '<p class="mute">جاري البحث…</p>';
  try {
    let items;
    if (/^https?:\/\//i.test(q)) items = [await api("/api/resolve?q=" + encodeURIComponent(q))];
    else items = (await api("/api/search?q=" + encodeURIComponent(q))).items;
    lastResults = items;
    renderList($("#results"), items, "ما لقيت نتائج.");
  } catch (err) {
    $("#results").innerHTML = ""; const p = document.createElement("p"); p.className = "mute"; p.textContent = "❌ " + err.message; $("#results").appendChild(p);
  }
};

/* ---------- engines ---------- */
const au = $("#au");
let ytp = null, ytReady = false, ytPending = null, ytLoading = false;
function loadYT() {
  if (ytLoading) return; ytLoading = true;
  window.onYouTubeIframeAPIReady = () => {
    ytp = new YT.Player("ytp", {
      width: 200, height: 200, playerVars: { playsinline: 1, controls: 0, rel: 0, origin: location.origin },
      events: {
        onReady: () => { ytReady = true; if (ytPending) { ytp.loadVideoById(ytPending); ytPending = null; } },
        onStateChange: ev => {
          if (mode !== "yt") return;
          if (ev.data === 0) ended();
          else if (ev.data === 1) setPlaying(true);
          else if (ev.data === 2) setPlaying(false);
        },
        onError: () => { if (mode === "yt") { toast("تعذّر تشغيل هذا الفيديو (قد يكون التضمين ممنوعاً). ننتقل للتالي"); next(); } }
      }
    });
  };
  const s = document.createElement("script"); s.src = "https://www.youtube.com/iframe_api"; document.head.appendChild(s);
}
function loadHls(cb) {
  if (window.Hls) return cb();
  const s = document.createElement("script");
  s.src = "https://cdnjs.cloudflare.com/ajax/libs/hls.js/1.5.13/hls.min.js"; s.onload = cb;
  s.onerror = () => toast("تعذّر تحميل مشغّل HLS"); document.head.appendChild(s);
}
function stopAll() {
  try { au.pause(); } catch (e) {}
  if (hls) { try { hls.destroy(); } catch (e) {} hls = null; }
  au.removeAttribute("src"); try { au.load(); } catch (e) {}
  if (ytReady && ytp && ytp.stopVideo) { try { ytp.stopVideo(); } catch (e) {} }
  ytPending = null;
}
function setPlaying(b) {
  playing = b;
  $("#bPlay").textContent = b ? "⏸" : "▶"; $("#mPlay").textContent = b ? "⏸" : "▶";
  if ("mediaSession" in navigator) navigator.mediaSession.playbackState = b ? "playing" : "paused";
}
async function playIdx(i) {
  if (i < 0 || i >= queue.length) return;
  const tok = ++playToken;
  idx = i; const t = queue[i]; save(); stopAll(); renderPlayer(); renderQueue(); addHist(t);
  setMedia(t);
  if (t.source === "youtube") {
    mode = "yt"; loadYT();
    if (ytReady) ytp.loadVideoById(t.id); else ytPending = t.id;
    return;
  }
  mode = "au";
  try {
    let url = t.stream || t.url, isHls = !!t.hls;
    if (t.source === "soundcloud" && !t.stream) {
      const r = await api("/api/stream?url=" + encodeURIComponent(t.url));
      url = r.url; isHls = !!r.hls;
    }
    if (tok !== playToken) return;
    if (isHls && !au.canPlayType("application/vnd.apple.mpegurl")) {
      loadHls(() => {
        if (tok !== playToken) return;
        if (!window.Hls || !Hls.isSupported()) { toast("المتصفح لا يدعم هذا النوع"); return; }
        hls = new Hls(); hls.loadSource(url); hls.attachMedia(au);
        au.play().catch(() => {});
      });
    } else {
      au.src = url; au.play().catch(() => toast("اضغط زر التشغيل"));
    }
  } catch (err) {
    if (tok !== playToken) return;
    toast("❌ " + err.message); setTimeout(() => { if (tok === playToken) next(); }, 1200);
  }
}
function playFrom(items, i) { queue = items.slice(); show("player"); playIdx(i); }
function ended() { if (repeat === 2) { seekTo(0); if (mode === "au") au.play(); else if (ytp) ytp.playVideo(); } else next(); }
function next() {
  if (!queue.length) return;
  let n;
  if (shuffle && queue.length > 1) { do { n = Math.floor(Math.random() * queue.length); } while (n === idx); }
  else n = idx + 1;
  if (n >= queue.length) { if (repeat === 1) n = 0; else { setPlaying(false); return; } }
  playIdx(n);
}
function curTime() { return mode === "au" ? au.currentTime : (ytReady && ytp && ytp.getCurrentTime ? ytp.getCurrentTime() : 0); }
function prev() {
  if (!queue.length) return;
  if (curTime() > 3) { seekTo(0); return; }
  playIdx(idx > 0 ? idx - 1 : (repeat === 1 ? queue.length - 1 : 0));
}
function seekTo(s) {
  if (mode === "au") au.currentTime = s; else if (ytReady && ytp && ytp.seekTo) ytp.seekTo(s, true);
}
function toggle() {
  if (idx < 0 && queue.length) return playIdx(0);
  if (mode === "au") { if (au.paused) au.play().catch(() => {}); else au.pause(); }
  else if (mode === "yt" && ytReady) { if (ytp.getPlayerState() === 1) ytp.pauseVideo(); else ytp.playVideo(); }
}
au.addEventListener("ended", () => { if (mode === "au") ended(); });
au.addEventListener("play", () => { if (mode === "au") setPlaying(true); });
au.addEventListener("pause", () => { if (mode === "au") setPlaying(false); });
au.addEventListener("error", () => { if (mode === "au" && au.getAttribute("src")) { toast("تعذّر تشغيل المقطع. ننتقل للتالي"); next(); } });

let dragging = false;
$("#seek").addEventListener("input", () => { dragging = true; });
$("#seek").addEventListener("change", e => {
  const t = queue[idx]; const d = totalDur(t);
  if (d) seekTo(d * e.target.value / 1000);
  dragging = false;
});
function totalDur(t) {
  let d = 0;
  if (mode === "au") d = au.duration; else if (mode === "yt" && ytReady && ytp && ytp.getDuration) d = ytp.getDuration();
  if (!d || !isFinite(d)) d = (t && t.duration) || 0;
  return d;
}
setInterval(() => {
  const t = queue[idx]; if (!t) return;
  const c = curTime(), d = totalDur(t);
  $("#cur").textContent = fmt(c); $("#dur").textContent = fmt(d);
  if (!dragging && d) $("#seek").value = Math.min(1000, c / d * 1000);
  $("#mprog").style.width = d ? Math.min(100, c / d * 100) + "%" : "0";
}, 500);

/* ---------- ui ---------- */
function addHist(t) {
  hist = hist.filter(h => keyOf(h) !== keyOf(t)); hist.unshift(t); hist = hist.slice(0, 100); save();
}
function setMedia(t) {
  if (!("mediaSession" in navigator)) return;
  try {
    navigator.mediaSession.metadata = new MediaMetadata({ title: t.title, artist: t.artist || "", artwork: t.thumb ? [{ src: t.thumb }] : [] });
    navigator.mediaSession.setActionHandler("play", toggle);
    navigator.mediaSession.setActionHandler("pause", toggle);
    navigator.mediaSession.setActionHandler("previoustrack", prev);
    navigator.mediaSession.setActionHandler("nexttrack", next);
  } catch (e) {}
}
function renderPlayer() {
  const t = queue[idx];
  $("#mini").hidden = !t;
  $("#art").style.backgroundImage = t && t.thumb ? "url('" + t.thumb.replace(/'/g, "%27") + "')" : "";
  const b = $("#badge");
  if (t) { b.hidden = false; b.className = "badge b-" + t.source; b.textContent = SRC[t.source] || t.source; } else b.hidden = true;
  $("#title").textContent = t ? t.title : "لا توجد أغنية قيد التشغيل";
  $("#artist").textContent = t ? (t.artist || "") : "ابحث عن أغنية وابدأ";
  $("#mt").textContent = t ? t.title : ""; $("#ma").textContent = t ? (t.artist || "") : "";
  $("#mimg").src = t && t.thumb ? t.thumb : "";
  $("#mimg").style.visibility = t && t.thumb ? "visible" : "hidden";
  const f = $("#bFav"); const fv = t && isFav(t);
  f.textContent = (fv ? "♥" : "♡") + " مفضلة"; f.classList.toggle("on", !!fv);
  $("#bShuf").classList.toggle("on", shuffle);
  const r = $("#bRep"); r.classList.toggle("on", repeat > 0); r.textContent = repeat === 2 ? "🔂" : "🔁";
}
$("#bPlay").onclick = toggle; $("#mPlay").onclick = toggle;
$("#bNext").onclick = next; $("#mNext").onclick = next;
$("#bPrev").onclick = prev; $("#mPrev").onclick = prev;
$("#mtx").onclick = () => show("player");
$("#bShuf").onclick = () => { shuffle = !shuffle; save(); renderPlayer(); toast(shuffle ? "عشوائي: تشغيل" : "عشوائي: إيقاف"); };
$("#bRep").onclick = () => { repeat = (repeat + 1) % 3; save(); renderPlayer(); toast(["التكرار: إيقاف", "تكرار القائمة", "تكرار الأغنية"][repeat]); };
$("#bFav").onclick = () => { const t = queue[idx]; if (t) toggleFav(t); };
$("#bAdd").onclick = () => {
  const t = queue[idx]; if (!t) return toast("لا توجد أغنية حالية");
  const names = Object.keys(lists);
  const n = prompt("اكتب اسم القائمة (جديدة أو موجودة):" + (names.length ? "\n" + names.join("، ") : ""));
  if (!n || !n.trim()) return;
  const name = n.trim().slice(0, 40);
  if (!lists[name]) lists[name] = [];
  if (!lists[name].some(x => keyOf(x) === keyOf(t))) lists[name].push(t);
  save(); toast("أضيفت إلى: " + name);
};
$("#bNewL").onclick = () => {
  const n = prompt("اسم القائمة الجديدة:"); if (!n || !n.trim()) return;
  const name = n.trim().slice(0, 40); if (!lists[name]) lists[name] = []; save(); renderLists();
};
$("#bClrH").onclick = () => { if (confirm("مسح السجل؟")) { hist = []; save(); show("history"); } };

renderPlayer(); renderQueue();
</script>
</body>
</html>
'''
