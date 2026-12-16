# YT-TIKTOK-MP3

Minimal self-hosted downloader for YouTube, TikTok and Instagram links. Paste a link, pick a
format, click, download. A single Python file, no framework; `yt-dlp` and `ffmpeg` do the work.

| Format | Output |
|---|---|
| **Video (MP4)** | H.264 + AAC, 720p max. Remuxed in seconds when the source is already H.264/AAC, re-encoded otherwise. |
| **MP3** | Best audio, with the thumbnail as cover art. |
| **AVI** | Fullscreen 854x480 or 16:9 1280x720, H.264 + PCM, for portable media players. The *Aigo* preset targets the Aigo player (portrait, all-intra, 20 fps). |
| **Text** | The video transcript as a `.txt`, plain or with `[mm:ss]` timestamps. |

Every YouTube or TikTok download also writes its timestamped transcript next to the media file,
when the transcript budget allows it (see below). A missing transcript never fails the download.

WeChat Channels (视频号) videos are supported through a browser userscript served at
`/wx-userscript.user.js`, which captures the video URL and its decryption key.

Files are deleted from the server 10 minutes after their first download.

## Transcripts

A transcript is read from the video's captions: the original-language track first, then
French or English. Each `.txt` says whether the captions were written by the author or
machine-generated.

### API

```
GET /api/transcript?url=<YouTube or TikTok link>
```

```json
{"ok": true, "lang": "en", "asr": true, "segments": [{"start": 1.57, "text": "..."}]}
```

`start` is in seconds. The full reference, with one anchor per error code, is served at `/api`.
Errors share one envelope, `{"ok": false, "error": {"code", "message", "location", "doc"}}`:
an unknown or missing parameter or a bad link is refused with `422`, a spent budget with `429`
and a `Retry-After` header.

### Hourly budget

The server reads at most `YTMP3_TRANSCRIPT_PER_HOUR` transcripts per hour (default 5), shared by
the API, the Text format and the transcripts written with downloads. Each one is a request to
the platform, and too many of them get the server's IP blocked. A request refused for a bad
parameter does not count. The budget is held in memory and resets when the service restarts.

## Quick start (local)

```bash
# macOS
brew install yt-dlp ffmpeg
git clone https://github.com/xtrack33/yt-mp3.git ~/yt-mp3
cd ~/yt-mp3
python3 yt_mp3.py
```

Open http://localhost:8899

## Install on a server (Debian/Ubuntu)

```bash
cd /opt
git clone https://github.com/xtrack33/yt-mp3.git
cd yt-mp3
chmod +x install.sh
sudo ./install.sh
```

The install script installs `ffmpeg` and `yt-dlp`, creates `/opt/yt-mp3/downloads`, installs
and starts the `yt-mp3` systemd service, and configures an Apache reverse proxy when Apache is
present, under `/yt-mp3/`. The app listens on `http://127.0.0.1:8899`; the page uses relative
paths, so it works at the root of a host or under a prefix:

```apache
ProxyPass /yt-mp3/ http://127.0.0.1:8899/
ProxyPassReverse /yt-mp3/ http://127.0.0.1:8899/
```

## Options

| Flag | Variable | Default |
|---|---|---|
| `-p`, `--port` | `YTMP3_PORT` | `8899` |
| `-d`, `--dir` | `YTMP3_DIR` | `~/Downloads` |
| `--host` | `YTMP3_HOST` | `127.0.0.1` |
| | `YTMP3_TRANSCRIPT_PER_HOUR` | `5` |
| | `YTMP3_PUBLIC_URL` (base of the doc links in API errors) | `https://yt.yumi-lab.com` |

## Update

```bash
cd /opt/yt-mp3
git pull
sudo systemctl restart yt-mp3
```

## Uninstall

```bash
cd /opt/yt-mp3
sudo ./uninstall.sh
```

## License

MIT
