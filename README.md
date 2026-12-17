# YT-TIKTOK-MP3

Minimal self-hosted downloader for YouTube, TikTok and Instagram links. Paste a link, pick a
format, click, download. A single Python file, no framework; `yt-dlp` and `ffmpeg` do the work.

| Format | Output |
|---|---|
| **Video (MP4)** | H.264 + AAC, 720p max. Remuxed in seconds when the source is already H.264/AAC, re-encoded otherwise. |
| **MP3** | Best audio, with the thumbnail as cover art. |
| **AVI** | Fullscreen 854x480 or 16:9 1280x720, H.264 + PCM, for portable media players. The *Aigo* preset targets the Aigo player (portrait, all-intra, 20 fps). |
| **Text** | The video transcript as a `.txt`, plain or with `[mm:ss]` timestamps. |

Every YouTube, TikTok or Instagram download also writes its timestamped transcript next to the media file,
when the transcript budget allows it (see below). The media link comes first; the `.txt` joins
the file list when ready, which can take minutes when the speech has to be transcribed. A missing
transcript never fails the download.

WeChat Channels (视频号) videos are supported through a browser userscript served at
`/wx-userscript.user.js`, which captures the video URL and its decryption key.

Files are deleted from the server 10 minutes after their first download.

## Transcripts

A transcript is read from the video's captions: the original-language track first, then
French or English (TikTok's automatic captions included). When the video has no captions (always
the case on Instagram), the speech is transcribed on the server by [whisper.cpp](https://github.com/ggml-org/whisper.cpp),
from the file just downloaded, or from the audio fetched for an API call.
Each `.txt` says where its text comes from: author captions, machine captions or Whisper.

The transcript has one line per sentence, timed at the sentence's first word (Whisper) or the
caption line it starts in. A sentence running past 10 s is cut at its next comma or at the end of a caption or Whisper segment. YouTube's
automatic captions carry no punctuation, so they keep one line per caption.

### Speech-to-text (optional)

The audio is cut into 1-minute chunks. Each chunk gets its own `whisper-cli` process, on one
thread at the lowest priority (`nice 19`): it loads the model, transcribes its minute and
exits, handing its RAM back, so the site and the downloads keep the CPU first. Each chunk runs
5 s into the next one, and the two transcripts are joined in the middle of the words they both
read there, so no word is cut at a chunk boundary and none is doubled; sentences run across
chunks. On a 5-minute speech every join was found that way (4 to 8 shared words); without a
shared word, the join falls back to the middle of the overlap by time. Timings stay continuous.
One transcript runs at a time.

Downloads and the Text format transcribe the whole video, however long, in the background.
Only the API, which keeps its request open, refuses videos longer than
`YTMP3_WHISPER_MAX_SECONDS` (default 600), before downloading anything.

```bash
git clone --depth 1 https://github.com/ggml-org/whisper.cpp /opt/whisper.cpp
cd /opt/whisper.cpp
cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF
cmake --build build --target whisper-cli
cp build/bin/whisper-cli /usr/local/bin/
sh models/download-ggml-model.sh tiny-q5_1
```

On a server with little RAM, compile elsewhere for the same distribution and copy the binary:
the compiler alone pushes a 422 MB server deep into swap.

Measured on the production server (1 vCPU AMD EPYC, 422 MB RAM) with an 11 s clip:

| Model | Time | CPU time |
|---|---|---|
| `tiny-q5_1` (default) | 28 s | 6 s |
| `tiny` | 120 to 170 s | 7 s |
| `base-q5_1` | 205 s | 16 s |
| `base` | 273 s | n/a |

The gap between time and CPU time is swap: with more RAM, `base` becomes usable and is more
accurate. Point `YTMP3_WHISPER_MODEL` at it.

On that server one minute of audio takes about 67 s, so a 10-minute video gets its
transcript about 11 minutes after its media link. Chunks matter: a single 5-minute run swapped
for more than 55 minutes. End to end, caption lookups and audio included, a 19 s video took 93 s
through the API. In French,
`tiny-q5_1` is readable but misspells words (`polymique` for `polémique`), and on music it can
report the wrong language.

When the API needs Whisper, the request stays open until the text is ready (about the audio
length here), so a reverse proxy in front needs a long timeout (`ProxyTimeout 1800`).

### API

```
GET /api/transcript?url=<YouTube, TikTok or Instagram link>
```

```json
{"ok": true, "lang": "en", "asr": true, "source": "captions", "segments": [{"start": 1.57, "text": "..."}]}
```

`segments` holds one entry per sentence; `start` is in seconds; `source` is `captions` or
`whisper`. The full reference is written for AI agents and served twice from one source: as
Markdown at `/llms.txt`, and as a page at `/api` with one anchor per error code, each code
saying what the caller should do. Errors share one envelope, `{"ok": false, "error": {"code", "message", "location", "doc"}}`:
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
| | `YTMP3_WHISPER_BIN` | `whisper-cli` on the `PATH` |
| | `YTMP3_WHISPER_MODEL` | `/opt/whisper.cpp/models/ggml-tiny-q5_1.bin` |
| | `YTMP3_WHISPER_MAX_SECONDS` | `600` |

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
