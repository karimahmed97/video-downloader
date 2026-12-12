# Video Downloader

A small self-hosted web app: paste a link, pick a quality, get the file.
It runs entirely on your own machine or server. No accounts, no database, no
paid services, no build step.

- **Backend:** Python + Flask, with [yt-dlp](https://github.com/yt-dlp/yt-dlp) doing the downloading
- **Frontend:** one HTML page (`templates/index.html`), plain CSS + JS
- **Works with:** YouTube, Instagram, TikTok, Facebook, X/Twitter, Reddit, Vimeo,
  Dailymotion, SoundCloud and the ~1800 other sites yt-dlp supports
- **Qualities:** best available, 1080p, 720p, 480p, audio-only MP3

Tested end to end on Linux with yt-dlp 2026.10.21, Flask 3.1.3 and ffmpeg 8.1:
4K, 1080p, 720p and MP3 downloads verified with `ffprobe`, plus the error paths
(private, unsupported link, too large, bad link) and the concurrency limit.

```
video-downloader/
├── app.py                 # Flask app + yt-dlp worker (the whole backend)
├── templates/index.html   # the single page
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
├── .env.example
├── .dockerignore
└── README.md
```

## Run it on your own machine

You need Python 3.10+ and **ffmpeg** (used to merge video+audio and to make MP3s).

```bash
# 1. ffmpeg, if you don't have it
#    macOS:   brew install ffmpeg
#    Ubuntu:  sudo apt install ffmpeg
#    Windows: winget install Gyan.FFmpeg

# 2. the app
cd video-downloader
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

Open <http://127.0.0.1:8080>, paste a link, choose a quality, press Download.
The file saves through your browser; the server keeps its copy for an hour.

## Run it on a small server (Docker)

```bash
cd video-downloader
docker compose up --build -d      # first build takes a couple of minutes
docker compose logs -f            # watch it start
```

Open <http://SERVER_IP:8080>. The compose file publishes the port on
`127.0.0.1` only, so from another machine you either change that line or put a
proxy in front (see [Exposing it safely](#exposing-it-safely)).

Without compose:

```bash
docker build -t video-downloader .
docker run -d --name video-downloader -p 127.0.0.1:8080:8080 \
  -v video-downloads:/data/downloads --restart unless-stopped video-downloader
```

The container runs as an unprivileged user (uid 10001), listens on 8080, and
keeps downloads in the `downloads` volume.

## Settings

All optional; set them as environment variables (or in `.env` for compose).

| Variable | Default | What it does |
| --- | --- | --- |
| `PORT` | `8080` | Port to listen on |
| `HOST` | `0.0.0.0` | Bind address (use `127.0.0.1` to keep it local-only) |
| `MAX_FILESIZE_MB` | `2048` | Refuse anything bigger (also passed to yt-dlp as `max-filesize`) |
| `FILE_TTL_MINUTES` | `60` | Delete finished downloads from the server after this long |
| `MAX_CONCURRENT_DOWNLOADS` | `2` | How many downloads can run at once (extra requests get a clear "busy" message) |
| `DOWNLOAD_DIR` | `./downloads` (`/data/downloads` in Docker) | Where files are written |
| `COOKIES_FILE` | – | Netscape `cookies.txt` for private / login-only videos |
| `PROXY_URL` | – | Route yt-dlp through a proxy (helps when a site blocks your IP) |
| `YTDLP_JS_RUNTIMES` | `auto` | `auto` uses deno or node if installed; `none` disables |
| `YTDLP_REMOTE_COMPONENTS` | – | e.g. `ejs:github` to let yt-dlp fetch its JS challenge solver |

## Exposing it safely

The app has **no login**. Anyone who can reach the port can download videos
through it, so do not put it on the open internet as-is.

What is already handled:

- It runs as a non-root user, binds a high port, and needs no privileged flags.
- Your URL is never passed to a shell. yt-dlp is called through its Python API,
  so there is no command injection surface.
- Only `http://` / `https://` links are accepted, and links that resolve to
  private, loopback or link-local addresses are rejected (so the app can't be
  pointed at your own network).
- Request bodies are capped at 16 KB; job output filenames are sanitised.

What you should add if it is public:

```bash
# Option A: nginx / Caddy with basic auth in front, app bound to localhost
#   Caddy:  :443 { basicauth { you <bcrypt-hash> }  reverse_proxy 127.0.0.1:8080 }
# Option B: Tailscale / WireGuard - keep it on your private network
# Option C: SSH tunnel:  ssh -L 8080:127.0.0.1:8080 you@server
```

Also keep an eye on disk: files are deleted after `FILE_TTL_MINUTES`, but a
burst of big videos can fill a small VPS before that.

## Limitations (real ones)

### Platform notes (observed while testing this build)

| Platform | What happened |
| --- | --- |
| YouTube | Works. 4K, 1080p, 720p and MP3 all downloaded and verified. One older video still hit "Sign in to confirm you're not a bot", which is the server-IP check below, not a bug. |
| X / Twitter | Extractor works; posts without a video come back as "That post does not contain a video." |
| Instagram | Extractor works but most posts return "empty media response" without cookies, even public ones. Expect to need `COOKIES_FILE`. |
| TikTok | Extractor works but TikTok answered with an unexpected/blocked response from a datacenter IP. Home connections do better; cookies or a proxy if not. |
| Vimeo | Now requires a logged-in session for many videos (yt-dlp says so outright). Needs cookies. |
| Facebook, Reddit, Dailymotion, SoundCloud, Twitch VODs | Handled by yt-dlp; public links normally work, private ones need cookies. |

- **yt-dlp goes stale.** Sites change constantly. If something that worked last
  month fails, update first: `pip install -U yt-dlp` (or
  `docker compose build --no-cache`).
- **Datacenter IPs get blocked.** YouTube, Instagram and TikTok aggressively
  rate-limit or challenge cloud/VPS addresses ("Sign in to confirm you're not a
  bot"). On a home connection this is much less common. Fixes: cookies from a
  signed-in browser (`COOKIES_FILE`), a residential proxy (`PROXY_URL`), or
  running it at home.
- **Private / age-restricted / login-only videos** need cookies. Export a
  `cookies.txt` from your browser (any "Get cookies.txt" extension), point
  `COOKIES_FILE` at it, and restart. Cookies expire; re-export when they stop
  working. Never commit that file.
- **Region-locked videos** are unavailable from wherever the server sits. No
  setting fixes that except a proxy in the right country.
- **DRM-protected streaming** (Netflix, Disney+, Prime Video, Spotify) is not
  supported and won't be.
- **Live streams** only work while they are live, and often only partially.
- **Playlists**: a playlist link downloads the first video only (keeps the UI
  and disk use predictable).
- **Size**: `MAX_FILESIZE_MB` (2 GB by default). For segmented (HLS) streams the
  total size isn't always known up front, so the limit is enforced during and
  after the download too.
- **Quality**: "Best available" can be 4K but lands in `.webm`/`.mkv` when the
  best codecs don't fit in `.mp4`. 1080p/720p/480p cap the height; if a site has
  nothing at that height, the closest lower one is used.
- **One video at a time per job**, two jobs at once by default. The page shows
  live progress, speed and ETA while it runs.

## How it works
1. The page POSTs `{url, quality}` to `/api/download`.
2. The app validates the URL, starts a background thread and returns a job id.
3. The thread calls `yt_dlp.YoutubeDL(...).extract_info(url, download=True)` with
   a format string for the chosen quality, a `progress_hooks` callback that
   updates the job's percent/speed/ETA, and ffmpeg postprocessing for merges and
   MP3 extraction.
4. The page polls `/api/jobs/<id>` every 0.7 s and fills the progress bar.
5. When the job is done, "Save file" hits `/api/jobs/<id>/file`, which streams
   the file with `Content-Disposition: attachment`.
6. A cleanup thread deletes files older than `FILE_TTL_MINUTES`.

API, if you want to script it:

```bash
curl -s -X POST http://127.0.0.1:8080/api/download \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://www.youtube.com/watch?v=dQw4w9WgXcQ","quality":"720"}'
# {"job":{"id":"...","status":"queued", ...}}

curl -s http://127.0.0.1:8080/api/jobs/<id>            # progress / result
curl -OJ http://127.0.0.1:8080/api/jobs/<id>/file      # download the file
```

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| "ffmpeg is missing" in the technical detail | Install ffmpeg, restart the app |
| "The site is asking for a human check" | You're on a flagged IP: add `COOKIES_FILE`, a proxy, or run it at home |
| "This video is private" / "needs a logged-in session" | Add `COOKIES_FILE` |
| Everything fails suddenly | `pip install -U yt-dlp` and restart |
| Download sits at 0% | The site is slow to start the stream; check `docker compose logs -f` |
| Port already in use | `PORT=8090 python app.py` |

## Legal

Download only what you have the right to download, and respect each site's
terms and local copyright law. This is a personal tool, not a redistribution
service.
