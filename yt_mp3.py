#!/usr/bin/env python3
"""YT-TIKTOK-MP3 — Minimal web server to download YouTube/TikTok videos as MP4, MP3 or AVI via yt-dlp."""

import http.server
import json
import subprocess
import os
import sys
import re
import shutil
import argparse
import mimetypes
import urllib.parse
import urllib.request
import collections
import difflib
import math
import glob
import html
import threading
import uuid
import time
import tempfile
import wave
import xml.etree.ElementTree as ET

DEFAULT_PORT = 8899
DEFAULT_DIR = os.path.join(os.path.expanduser("~"), "Downloads")

# Auto-detect yt-dlp and ffmpeg paths
YTDLP = shutil.which("yt-dlp") or "/opt/homebrew/bin/yt-dlp"
FFMPEG = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
# Transcripts (captions read from YouTube/TikTok, else Whisper) share one server-wide budget:
# every call is one request to the platform, and the ban risk sits on the
# server's outbound IP, so the cap is per server, not per client.
TRANSCRIPT_PER_HOUR = int(os.environ.get("YTMP3_TRANSCRIPT_PER_HOUR", 5))
PUBLIC_URL = os.environ.get("YTMP3_PUBLIC_URL", "https://yt.yumi-lab.com").rstrip("/")
# Speech-to-text (whisper.cpp) for videos without captions. It runs as a child
# process for one transcript and exits, so the model leaves RAM as soon as the
# text is out; nothing stays loaded between transcripts.
WHISPER_BIN = os.environ.get("YTMP3_WHISPER_BIN") or shutil.which("whisper-cli") or ""
# tiny-q5_1: on a 1-core / 422 MB server one minute of audio takes about 67 s; the
# larger models spend minutes in swap for the same 11 s clip (measured).
WHISPER_MODEL = os.environ.get("YTMP3_WHISPER_MODEL",
                               "/opt/whisper.cpp/models/ggml-tiny-q5_1.bin")
# Only the API is limited: it keeps the request open while Whisper runs. Downloads
# and the Text format transcribe the whole video, however long, in the background.
WHISPER_MAX_SECONDS = int(os.environ.get("YTMP3_WHISPER_MAX_SECONDS", 600))
# Audio is always cut into chunks this long, one whisper-cli process each, so RAM
# stays small: on the 422 MB server a single 5-minute run swapped past 55 min,
# while each 1-minute chunk takes about 67 s.
WHISPER_CHUNK_SECONDS = 60
# Each chunk runs this much into the next one; the two transcripts are joined on the
# words they share there, so no word is cut by a chunk boundary.
WHISPER_OVERLAP_SECONDS = 5
# Links accepted for download and transcript alike.
HOST_RE = r"https?://(www\.|vm\.|vt\.)?(youtube\.com|youtu\.be|music\.youtube\.com|tiktok\.com|instagram\.com)/"


# --- WeChat Channels (视频号) decryption --------------------------------------
# 视频号 videos are served (encrypted) from finder.video.qq.com. yt-dlp cannot
# fetch them: the video URL and its numeric `decodeKey` are only returned by an
# authenticated WeChat session, and only the first 128 KB of the file are
# XOR-encrypted with a keystream produced by an ISAAC64 PRNG seeded with that
# decodeKey. The keystream generation below is a pure-Python port of
# github.com/Hanson/WechatSphDecrypt (as used by ltaoo/wx_channels_download),
# so decryption needs no browser/WASM — only the decodeKey captured client-side.
WX_MASK = 0xFFFFFFFFFFFFFFFF
WX_KEYSTREAM_SIZE = 131072
WX_GOLDEN = 0x9E3779B97F4A7C13


class _WxIsaac64:
    __slots__ = ("randcnt", "seed", "mm", "aa", "bb", "cc")

    def __init__(self, enc_key):
        self.randcnt = 255
        self.seed = [0] * 256
        self.mm = [0] * 256
        self.aa = 0
        self.bb = 0
        self.cc = 0
        self._init(enc_key & WX_MASK)

    @staticmethod
    def _mix(v):
        a, b, c, d, e, f, g, h = v
        a = (a - e) & WX_MASK; f ^= (h >> 9);            h = (h + a) & WX_MASK
        b = (b - f) & WX_MASK; g ^= (a << 9) & WX_MASK;  a = (a + b) & WX_MASK
        c = (c - g) & WX_MASK; h ^= (b >> 23);           b = (b + c) & WX_MASK
        d = (d - h) & WX_MASK; a ^= (c << 15) & WX_MASK; c = (c + d) & WX_MASK
        e = (e - a) & WX_MASK; b ^= (d >> 14);           d = (d + e) & WX_MASK
        f = (f - b) & WX_MASK; c ^= (e << 20) & WX_MASK; e = (e + f) & WX_MASK
        g = (g - c) & WX_MASK; d ^= (f >> 17);           f = (f + g) & WX_MASK
        h = (h - d) & WX_MASK; e ^= (g << 14) & WX_MASK; g = (g + h) & WX_MASK
        v[0], v[1], v[2], v[3], v[4], v[5], v[6], v[7] = a, b, c, d, e, f, g, h

    def _regen(self):
        self.cc = (self.cc + 1) & WX_MASK
        self.bb = (self.bb + self.cc) & WX_MASK
        mm, seed, aa, bb = self.mm, self.seed, self.aa, self.bb
        for i in range(256):
            m = i & 3
            if m == 0:
                aa = (~(aa ^ ((aa << 21) & WX_MASK))) & WX_MASK
            elif m == 1:
                aa ^= (aa >> 5)
            elif m == 2:
                aa ^= (aa << 12) & WX_MASK
            else:
                aa ^= (aa >> 33)
            aa = (aa + mm[(i + 128) & 255]) & WX_MASK
            x = mm[i]
            y = (mm[(x >> 3) & 255] + aa + bb) & WX_MASK
            mm[i] = y
            bb = (mm[(y >> 11) & 255] + x) & WX_MASK
            seed[i] = bb
        self.aa, self.bb = aa, bb

    def _init(self, enc_key):
        v = [WX_GOLDEN] * 8
        self.seed[0] = enc_key
        for _ in range(4):
            self._mix(v)
        for i in range(0, 256, 8):
            for j in range(8):
                v[j] = (v[j] + self.seed[i + j]) & WX_MASK
            self._mix(v)
            for j in range(8):
                self.mm[i + j] = v[j]
        for i in range(0, 256, 8):
            for j in range(8):
                v[j] = (v[j] + self.mm[i + j]) & WX_MASK
            self._mix(v)
            for j in range(8):
                self.mm[i + j] = v[j]
        self._regen()

    def next(self):
        result = self.seed[self.randcnt]
        if self.randcnt == 0:
            self._regen()
            self.randcnt = 255
        else:
            self.randcnt -= 1
        return result


def wx_decrypt_head(data, decode_key):
    """XOR-decrypt (in place) the first min(len,128KB) bytes of a 视频号 video.
    `data` is a bytearray; returns it. The rest of the file is plaintext."""
    enc_len = min(len(data), WX_KEYSTREAM_SIZE)
    ctx = _WxIsaac64(decode_key)
    i = 0
    while i < enc_len:
        block = ctx.next().to_bytes(8, "big")
        for j in range(8):
            idx = i + j
            if idx >= enc_len:
                break
            data[idx] ^= block[j]
        i += 8
    return data


HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>YT-TIKTOK-MP3</title>
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
    background: #0f0f0f;
    color: #e1e1e1;
    display: flex;
    align-items: center;
    justify-content: center;
    min-height: 100vh;
  }
  .container {
    background: #1a1a1a;
    border-radius: 16px;
    padding: 40px;
    width: 520px;
    max-width: 95vw;
    box-shadow: 0 8px 32px rgba(0,0,0,.4);
  }
  h1 {
    font-size: 24px;
    font-weight: 700;
    margin-bottom: 24px;
    text-align: center;
  }
  h1 span { color: #ff4444; }
  input {
    width: 100%;
    padding: 14px 16px;
    border: 2px solid #333;
    border-radius: 10px;
    background: #0f0f0f;
    color: #fff;
    font-size: 15px;
    outline: none;
    transition: border-color .2s;
  }
  input:focus { border-color: #ff4444; }
  input::placeholder { color: #666; }
  .format-row {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin-top: 12px;
  }
  .format-btn {
    /* min basis: the five formats fit one row at 520px and wrap, rather than
       being crushed, on a phone */
    flex: 1 1 72px;
    padding: 10px;
    border: 2px solid #333;
    border-radius: 8px;
    background: #0f0f0f;
    color: #888;
    font-size: 14px;
    font-weight: 600;
    cursor: pointer;
    text-align: center;
    transition: all .2s;
  }
  .format-btn.active {
    border-color: #ff4444;
    color: #fff;
    background: #1e1e1e;
  }
  .format-btn:hover { border-color: #555; }
  .format-btn.active:hover { border-color: #ff4444; }
  .format-label { font-size: 11px; color: #666; display: block; margin-top: 2px; font-weight: 400; }
  .quality-row {
    display: none;
    gap: 6px;
    margin-top: 8px;
  }
  .quality-row.visible { display: flex; }
  /* voice-btn: same chip look as quality, kept separate because setQuality
     clears .active on every .quality-btn */
  .quality-btn, .voice-btn {
    flex: 1;
    padding: 8px;
    border: 2px solid #333;
    border-radius: 6px;
    background: #0f0f0f;
    color: #888;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    text-align: center;
    transition: all .2s;
  }
  .quality-btn.active, .voice-btn.active {
    border-color: #ff8800;
    color: #fff;
    background: #1e1e1e;
  }
  .quality-btn:hover, .voice-btn:hover { border-color: #555; }
  .quality-btn.active:hover, .voice-btn.active:hover { border-color: #ff8800; }
  .btn-convert {
    width: 100%;
    margin-top: 16px;
    padding: 14px;
    border: none;
    border-radius: 10px;
    background: #ff4444;
    color: #fff;
    font-size: 16px;
    font-weight: 600;
    cursor: pointer;
    transition: background .2s, transform .1s;
  }
  .btn-convert:hover { background: #e03030; }
  .btn-convert:active { transform: scale(.98); }
  .btn-convert:disabled { background: #555; cursor: wait; }
  #status {
    margin-top: 20px;
    padding: 12px 16px;
    border-radius: 8px;
    font-size: 14px;
    display: none;
    text-align: center;
  }
  .loading { background: #1e293b; color: #93c5fd; }
  .success { background: #052e16; color: #86efac; }
  .error   { background: #350a0a; color: #fca5a5; }
  .spinner {
    display: inline-block;
    width: 14px; height: 14px;
    border: 2px solid #93c5fd;
    border-top-color: transparent;
    border-radius: 50%;
    animation: spin .6s linear infinite;
    vertical-align: middle;
    margin-right: 8px;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  .history, .kids { margin-top: 24px; }
  .kids-row { display: flex; gap: 8px; }
  .kids-row .btn-convert { margin-top: 0; }
  .kids-row .btn-convert:disabled { cursor: default; }
  .kids-row + .kids-row { margin-top: 8px; flex-wrap: wrap; }
  .voice-btn { flex: 1 1 80px; }
  #kidsStatus { margin-top: 8px; font-size: 12px; color: #fca5a5; text-align: center; }
  .history h3, .kids h3 { font-size: 13px; color: #666; margin-bottom: 8px; text-transform: uppercase; letter-spacing: 1px; }
  .history-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 10px 14px;
    background: #0f0f0f;
    border-radius: 8px;
    font-size: 13px;
    margin-bottom: 6px;
    color: #ccc;
  }
  .history-item .name {
    flex: 1;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .btn-dl {
    flex-shrink: 0;
    padding: 6px 14px;
    border: none;
    border-radius: 6px;
    background: #22c55e;
    color: #fff;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    text-decoration: none;
    transition: background .2s;
  }
  .btn-dl:hover { background: #16a34a; }
</style>
</head>
<body>
<div class="container">
  <h1><span>YT</span>-TIKTOK-MP3</h1>
  <input type="text" id="url" placeholder="Paste a YouTube, TikTok or Instagram link here..." autofocus>
  <div class="format-row">
    <div class="format-btn active" data-fmt="mp4" onclick="setFormat(this)">
      Video<span class="format-label">MP4</span>
    </div>
    <div class="format-btn" data-fmt="mp3" onclick="setFormat(this)">
      MP3<span class="format-label">Audio only</span>
    </div>
    <div class="format-btn" data-fmt="avi" onclick="setFormat(this)">
      AVI<span class="format-label">Fullscreen</span>
    </div>
    <div class="format-btn" data-fmt="avi169" onclick="setFormat(this)">
      AVI 16:9<span class="format-label">Letterbox</span>
    </div>
    <div class="format-btn" data-fmt="txt" onclick="setFormat(this)">
      Texte<span class="format-label">Transcript</span>
    </div>
  </div>
  <div class="quality-row" id="qualityRow">
    <div class="quality-btn q-media active" data-q="hq" onclick="setQuality(this)">
      HQ<span class="format-label">Best image</span>
    </div>
    <div class="quality-btn q-media" data-q="light" onclick="setQuality(this)">
      Light<span class="format-label">Smaller</span>
    </div>
    <div class="quality-btn q-media" data-q="aigo" id="aigoBtn" onclick="setQuality(this)">
      Aigo<span class="format-label">Player</span>
    </div>
    <div class="quality-btn q-txt" data-q="plain" style="display:none" onclick="setQuality(this)">
      Brut<span class="format-label">Sans horodatage</span>
    </div>
    <div class="quality-btn q-txt" data-q="stamps" style="display:none" onclick="setQuality(this)">
      Horodate<span class="format-label">[mm:ss]</span>
    </div>
  </div>
  <div id="wxBox" style="display:none;margin-top:12px">
    <input type="text" id="wxkey" placeholder="视频号 decodeKey (nombre)" inputmode="numeric">
    <div style="font-size:11px;color:#888;margin-top:6px;line-height:1.6">
      Lien WeChat 视频号 detecte. Colle l URL video <b>finder.video.qq.com</b> + son
      <b>decodeKey</b>, captures par le userscript.
      <a href="wx-userscript.user.js" style="color:#ff6a6a">Installer le userscript</a>
    </div>
  </div>
  <button class="btn-convert" id="btn" onclick="convert()">Convert</button>
  <div id="status"></div>
  <div class="history" id="historyBox" style="display:none">
    <h3>Files</h3>
    <div id="historyList"></div>
  </div>
  <div class="kids">
    <h3 id="kidsTitle"></h3>
    <div class="kids-row">
      <button class="btn-convert" id="recBtn" onclick="toggleRec()"></button>
      <button class="btn-convert" id="playBtn" onclick="playVoice()" disabled></button>
    </div>
    <div class="kids-row" id="filterRow"></div>
    <div id="kidsStatus"></div>
  </div>
</div>
<script>
const status = document.getElementById('status');
const btn = document.getElementById('btn');
const urlInput = document.getElementById('url');
const historyBox = document.getElementById('historyBox');
const historyList = document.getElementById('historyList');
let currentFormat = 'mp4';
let currentQuality = 'hq';
const qualityRow = document.getElementById('qualityRow');
const wxBox = document.getElementById('wxBox');
const wxkeyInput = document.getElementById('wxkey');
let wxTitle = '';

function isWxUrl(u) {
  return /(weixin\\.qq\\.com|channels\\.weixin|finder\\.video\\.qq\\.com|qq\\.com\\/[^ ]*stodownload)/i.test(u);
}
function refreshWx() {
  wxBox.style.display = isWxUrl(urlInput.value.trim()) ? 'block' : 'none';
}
urlInput.addEventListener('input', refreshWx);

(function () {
  const p = new URLSearchParams(location.search);
  if (p.get('wxurl')) urlInput.value = p.get('wxurl');
  if (p.get('wxkey')) wxkeyInput.value = p.get('wxkey');
  if (p.get('wxtitle')) wxTitle = p.get('wxtitle');
  refreshWx();
})();

function setFormat(el) {
  document.querySelectorAll('.format-btn').forEach(b => b.classList.remove('active'));
  el.classList.add('active');
  currentFormat = el.dataset.fmt;
  const aigoBtn = document.getElementById('aigoBtn');
  const isTxt = currentFormat === 'txt';
  document.querySelectorAll('.q-media').forEach(b => b.style.display = isTxt ? 'none' : '');
  document.querySelectorAll('.q-txt').forEach(b => b.style.display = isTxt ? '' : 'none');
  if (isTxt) {
    qualityRow.classList.add('visible');
    setQuality(document.querySelector('[data-q="plain"]'));
  } else if (currentFormat === 'avi' || currentFormat === 'avi169') {
    qualityRow.classList.add('visible');
    if (currentQuality === 'plain' || currentQuality === 'stamps') {
      setQuality(document.querySelector('[data-q="hq"]'));
    }
    aigoBtn.style.display = currentFormat === 'avi169' ? '' : 'none';
    if (currentFormat !== 'avi169' && currentQuality === 'aigo') {
      setQuality(document.querySelector('[data-q="hq"]'));
    }
  } else {
    qualityRow.classList.remove('visible');
  }
}

function setQuality(el) {
  document.querySelectorAll('.quality-btn').forEach(b => b.classList.remove('active'));
  el.classList.add('active');
  currentQuality = el.dataset.q;
}

urlInput.addEventListener('keydown', e => { if (e.key === 'Enter') convert(); });

const PHASE_LABEL = {
  starting: 'Starting',
  download: 'Downloading',
  encode: 'Converting',
  remux: 'Packaging',
  finalize: 'Finalizing',
  transcribe: 'Transcribing'
};

async function convert() {
  const url = urlInput.value.trim();
  if (!url) return;
  status.style.display = 'block';
  status.className = 'loading';
  status.innerHTML = '<span class="spinner"></span> Starting...';
  btn.disabled = true;
  try {
    const wxkey = wxkeyInput.value.trim();
    const useWx = wxkey && isWxUrl(url);
    const endpoint = useWx ? 'wx' : 'download';
    const payload = useWx
      ? {url, decodeKey: wxkey, format: currentFormat, quality: currentQuality, title: wxTitle}
      : {url, format: currentFormat, quality: currentQuality};
    const res = await fetch(endpoint, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    });
    const data = await res.json();
    if (!data.ok || !data.job_id) {
      status.className = 'error';
      status.textContent = data.error || 'Server error';
      btn.disabled = false;
      return;
    }
    await pollProgress(data.job_id);
  } catch(e) {
    status.className = 'error';
    status.textContent = 'Server connection error';
    btn.disabled = false;
  }
}

async function pollProgress(jobId) {
  let misses = 0;
  while (true) {
    await new Promise(r => setTimeout(r, 800));
    let data;
    try {
      const res = await fetch('progress/' + jobId);
      data = await res.json();
    } catch(e) {
      if (++misses > 15) {
        status.className = 'error';
        status.textContent = 'Lost connection to server';
        btn.disabled = false;
        return;
      }
      continue;
    }
    misses = 0;
    if (data.done) {
      if (data.ok) {
        status.className = 'success';
        status.textContent = data.file;
        addHistory(data.file);
        urlInput.value = '';
        if (data.transcript_job) followTranscript(data.transcript_job);
      } else {
        status.className = 'error';
        status.textContent = data.error || 'Conversion failed';
      }
      btn.disabled = false;
      return;
    }
    const label = PHASE_LABEL[data.phase] || 'Working';
    const pct = (typeof data.percent === 'number') ? Math.round(data.percent) : null;
    status.className = 'loading';
    status.innerHTML = '<span class="spinner"></span> ' + label +
      (pct !== null ? ' ' + pct + '%' : '...');
  }
}

// The transcript of a download runs as its own job (Whisper can take minutes);
// its .txt joins the file list when ready, without blocking the next download.
async function followTranscript(jobId) {
  while (true) {
    await new Promise(r => setTimeout(r, 3000));
    let data;
    try {
      data = await (await fetch('progress/' + jobId)).json();
    } catch(e) {
      continue;
    }
    if (data.done) {
      if (data.ok) addHistory(data.file);
      return;
    }
  }
}

function addHistory(filename) {
  historyBox.style.display = 'block';
  const d = document.createElement('div');
  d.className = 'history-item';
  const name = document.createElement('span');
  name.className = 'name';
  name.title = filename;
  name.textContent = filename;
  const dl = document.createElement('a');
  dl.className = 'btn-dl';
  dl.href = 'files/' + encodeURIComponent(filename);
  dl.download = filename;
  dl.textContent = 'Download';
  d.appendChild(name);
  d.appendChild(dl);
  historyList.prepend(d);
}

// Kids game: record a voice clip, play it back through a voice filter,
// optionally reversed. Browser-only, never sent to the server; a new
// recording replaces the previous one.
const KIDS_LABEL = {
  title: 'Voix rigolotes',
  record: 'Enregistrer',
  stop: 'Stop',
  play: 'Écouter',
  reverse: 'À l’envers',
  noMic: 'Micro indisponible',
  badClip: 'Enregistrement illisible, recommence'
};
// Each filter wires the clip source into `out`, a fresh node per playback.
const VOICE_FILTERS = {
  normal: {label: 'Normal', apply: (src, out) => src.connect(out)},
  chipmunk: {label: 'Écureuil', apply: (src, out) => {
    src.playbackRate.value = 1.8;
    src.connect(out);
  }},
  giant: {label: 'Géant', apply: (src, out) => {
    src.playbackRate.value = 0.6;
    src.connect(out);
  }},
  robot: {label: 'Robot', apply: (src, out) => {
    // ring modulation: the voice multiplied by a 50 Hz sine
    const ring = audioCtx.createGain();
    ring.gain.value = 0;
    const osc = audioCtx.createOscillator();
    osc.frequency.value = 50;
    osc.connect(ring.gain);
    osc.start();
    src.addEventListener('ended', () => osc.stop());
    src.connect(ring).connect(out);
  }},
  echo: {label: 'Écho', apply: (src, out) => {
    const delay = audioCtx.createDelay(1);
    delay.delayTime.value = 0.3;
    const feedback = audioCtx.createGain();
    feedback.gain.value = 0.4;
    src.connect(out);
    src.connect(delay).connect(feedback).connect(delay);
    feedback.connect(out);
  }},
  megaphone: {label: 'Mégaphone', apply: (src, out) => {
    const band = audioCtx.createBiquadFilter();
    band.type = 'bandpass';
    band.frequency.value = 1500;
    const crunch = audioCtx.createWaveShaper();
    crunch.curve = new Float32Array(256).map((_, i) => Math.tanh((i / 255 * 2 - 1) * 4));
    src.connect(band).connect(crunch).connect(out);
  }},
  cave: {label: 'Grotte', apply: (src, out) => {
    // reverb: 2.5 s of fading noise as the room's impulse response
    const ir = audioCtx.createBuffer(2, Math.floor(audioCtx.sampleRate * 2.5), audioCtx.sampleRate);
    for (let c = 0; c < 2; c++) {
      const d = ir.getChannelData(c);
      for (let i = 0; i < d.length; i++) d[i] = (Math.random() * 2 - 1) * Math.pow(1 - i / d.length, 3);
    }
    const reverb = audioCtx.createConvolver();
    reverb.buffer = ir;
    src.connect(out);
    src.connect(reverb).connect(out);
  }},
  alien: {label: 'Alien', apply: (src, out) => {
    // vibrato: a short delay whose length wobbles 6 times a second
    const delay = audioCtx.createDelay(0.1);
    delay.delayTime.value = 0.01;
    const lfo = audioCtx.createOscillator();
    lfo.frequency.value = 6;
    const depth = audioCtx.createGain();
    depth.gain.value = 0.004;
    lfo.connect(depth).connect(delay.delayTime);
    lfo.start();
    src.addEventListener('ended', () => lfo.stop());
    src.connect(delay).connect(out);
  }}
};
const recBtn = document.getElementById('recBtn');
const playBtn = document.getElementById('playBtn');
const kidsStatus = document.getElementById('kidsStatus');
const filterRow = document.getElementById('filterRow');
document.getElementById('kidsTitle').textContent = KIDS_LABEL.title;
recBtn.textContent = KIDS_LABEL.record;
playBtn.textContent = KIDS_LABEL.play;
let audioCtx = null, recorder = null, clips = null, playing = null, playOut = null;
let voiceFilter = 'normal', backwards = true;

function voiceButton(label, onclick) {
  const b = document.createElement('div');
  b.className = 'voice-btn';
  b.textContent = label;
  b.onclick = onclick;
  filterRow.appendChild(b);
  return b;
}
const revBtn = voiceButton(KIDS_LABEL.reverse, () => {
  backwards = !backwards;
  revBtn.classList.toggle('active', backwards);
  if (clips) playVoice();
});
revBtn.classList.add('active');
for (const [key, f] of Object.entries(VOICE_FILTERS)) {
  const b = voiceButton(f.label, () => {
    voiceFilter = key;
    filterRow.querySelectorAll('[data-f]').forEach(x => x.classList.toggle('active', x === b));
    if (clips) playVoice();
  });
  b.dataset.f = key;
  b.classList.toggle('active', key === voiceFilter);
}

function reversedCopy(buf) {
  const r = audioCtx.createBuffer(buf.numberOfChannels, buf.length, buf.sampleRate);
  for (let c = 0; c < buf.numberOfChannels; c++) r.copyToChannel(buf.getChannelData(c).slice().reverse(), c);
  return r;
}

async function toggleRec() {
  if (recorder && recorder.state === 'recording') { recorder.stop(); return; }
  // created inside the click so mobile browsers allow it to play sound
  audioCtx = audioCtx || new AudioContext();
  audioCtx.resume();
  if (navigator.audioSession) navigator.audioSession.type = 'auto';
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({audio: true});
  } catch (e) {
    kidsStatus.textContent = KIDS_LABEL.noMic + ' (' + e.name + ')';
    return;
  }
  if (playing) playing.stop();
  clips = null;
  playBtn.disabled = true;
  kidsStatus.textContent = '';
  const chunks = [];
  recorder = new MediaRecorder(stream);
  recorder.ondataavailable = e => chunks.push(e.data);
  recorder.onstop = async () => {
    stream.getTracks().forEach(t => t.stop());
    recBtn.textContent = KIDS_LABEL.record;
    try {
      const blob = new Blob(chunks, {type: recorder.mimeType});
      const buf = await audioCtx.decodeAudioData(await blob.arrayBuffer());
      clips = {forward: buf, backward: reversedCopy(buf)};
      playBtn.disabled = false;
    } catch (e) {
      kidsStatus.textContent = KIDS_LABEL.badClip + ' (' + e.name + ')';
    }
  };
  recorder.start();
  recBtn.textContent = KIDS_LABEL.stop;
}

function playVoice() {
  // iOS: the mic capture switches the page to call mode (quiet, silenced by
  // the mute switch) and suspends the context; hand it back to playback and
  // wake the context inside this tap
  if (navigator.audioSession) navigator.audioSession.type = 'playback';
  audioCtx.resume();
  if (playing) playing.stop();
  // dropping the previous output also cuts its echo or reverb tail
  if (playOut) playOut.disconnect();
  playOut = audioCtx.createGain();
  playOut.connect(audioCtx.destination);
  playing = audioCtx.createBufferSource();
  playing.buffer = backwards ? clips.backward : clips.forward;
  VOICE_FILTERS[voiceFilter].apply(playing, playOut);
  playing.start();
}
</script>
</body>
</html>"""


# Tampermonkey userscript served at /wx-userscript.user.js. It runs on
# channels.weixin.qq.com, hooks fetch/XHR, and harvests each playing video's
# real CDN url + numeric decodeKey straight from the API JSON (read as raw text
# so large decodeKeys keep full precision), then offers a one-click hand-off to
# this server prefilled via query params.
USERSCRIPT = r'''// ==UserScript==
// @name         视频号 vers yt-mp3
// @namespace    yumi-lab
// @version      1.0
// @description  Capture l URL video + decodeKey des videos WeChat Channels et les envoie a yt-mp3
// @match        https://channels.weixin.qq.com/*
// @match        https://*.weixin.qq.com/*
// @run-at       document-start
// @grant        none
// ==/UserScript==
(function () {
  "use strict";
  var YT = "https://yt.yumi-lab.com";
  var seen = {};
  var pageTitle = "";

  function unesc(s) {
    if (!s) return "";
    return s.split("\\u0026").join("&").split("\\u002F").join("/").split("\\/").join("/");
  }

  function harvest(text) {
    if (!text || text.length < 20) return;
    if (text.indexOf("decodeKey") < 0 && text.indexOf("decode_key") < 0) return;
    var tm = text.match(/"(?:description|title)"\s*:\s*"([^"]{2,120})"/);
    if (tm && !pageTitle) pageTitle = unesc(tm[1]);
    var urlRx = /"(?:url|fileUrl|videoUrl)"\s*:\s*"(https?:[^"]*?(?:finder\.video\.qq\.com|stodownload)[^"]*)"/g;
    var m, changed = false;
    while ((m = urlRx.exec(text))) {
      var vurl = unesc(m[1]);
      var win = text.slice(m.index, m.index + 8000);
      var tok = win.match(/"urlToken"\s*:\s*"([^"]*)"/);
      var dk = win.match(/"decode_?[Kk]ey"\s*:\s*"?(\d{3,})"?/);
      if (!dk) continue;
      var full = vurl + (tok ? unesc(tok[1]) : "");
      var szm = win.match(/"fileSize"\s*:\s*"?(\d+)"?/);
      var key = full.split("&token=")[0];
      if (seen[key]) continue;
      seen[key] = { url: full, decodeKey: dk[1], size: szm ? parseInt(szm[1], 10) : 0, title: pageTitle };
      changed = true;
    }
    if (changed) render();
  }

  var _fetch = window.fetch;
  if (_fetch) {
    window.fetch = function () {
      return _fetch.apply(this, arguments).then(function (resp) {
        try { resp.clone().text().then(harvest).catch(function () {}); } catch (e) {}
        return resp;
      });
    };
  }
  var _send = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.send = function () {
    var xhr = this;
    xhr.addEventListener("load", function () {
      try {
        if (xhr.responseType === "" || xhr.responseType === "text") harvest(xhr.responseText);
      } catch (e) {}
    });
    return _send.apply(this, arguments);
  };

  var panel;
  function ensurePanel() {
    if (panel) return panel;
    panel = document.createElement("div");
    panel.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:2147483647;width:330px;max-height:60vh;overflow:auto;background:#1a1a1a;color:#eee;border:1px solid #333;border-radius:12px;padding:12px;font:13px -apple-system,BlinkMacSystemFont,sans-serif;box-shadow:0 8px 32px rgba(0,0,0,.5)";
    panel.innerHTML = "<div style=\"font-weight:700;margin-bottom:8px;color:#ff5a5a\">视频号 vers yt-mp3</div><div id=\"wxlist\"></div>";
    (document.body || document.documentElement).appendChild(panel);
    return panel;
  }
  function render() {
    ensurePanel();
    var list = panel.querySelector("#wxlist");
    var keys = Object.keys(seen);
    if (!keys.length) {
      list.innerHTML = "<div style=\"color:#888\">Lance la lecture d une video pour la capturer.</div>";
      return;
    }
    list.innerHTML = "";
    keys.forEach(function (k) {
      var it = seen[k];
      var t = it.title ? it.title : "Video 视频号";
      var mb = it.size ? (" &middot; " + (it.size / 1048576).toFixed(1) + " Mo") : "";
      var href = YT + "/?wxurl=" + encodeURIComponent(it.url) + "&wxkey=" + encodeURIComponent(it.decodeKey) + "&wxtitle=" + encodeURIComponent(it.title || "");
      var row = document.createElement("div");
      row.style.cssText = "padding:8px;margin-bottom:6px;background:#0f0f0f;border-radius:8px";
      row.innerHTML =
        "<div style=\"overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-bottom:6px\">" +
        t.replace(/</g, "&lt;") + "<span style=\"color:#777\">" + mb + "</span></div>" +
        "<a href=\"" + href + "\" target=\"_blank\" style=\"display:inline-block;background:#ff4444;color:#fff;text-decoration:none;padding:6px 12px;border-radius:6px;font-weight:600\">Ouvrir dans yt-mp3</a> " +
        "<button data-k=\"" + encodeURIComponent(k) + "\" style=\"background:#333;color:#ccc;border:none;padding:6px 10px;border-radius:6px;cursor:pointer\">Copier decodeKey</button>";
      list.appendChild(row);
    });
    Array.prototype.forEach.call(list.querySelectorAll("button[data-k]"), function (b) {
      b.onclick = function () {
        var it = seen[decodeURIComponent(b.getAttribute("data-k"))];
        if (navigator.clipboard) navigator.clipboard.writeText(it.decodeKey);
        b.textContent = "Copie ok";
      };
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", render);
  } else {
    render();
  }
})();
'''


def patch_avi_sps(filepath):
    """Patch H.264 SPS in AVI to remove VUI and strip SEI for portable player compatibility."""
    with open(filepath, "rb") as f:
        avi = bytearray(f.read())

    # Minimal SPS: baseline, level 4.1, no VUI (matches cheap player decoders)
    new_sps = bytes.fromhex("000000016742c029da0f0964")
    sps_prefix = bytes.fromhex("000000016742c029")

    pos = 0
    while True:
        idx = avi.find(sps_prefix, pos)
        if idx < 0:
            break
        j = idx + len(sps_prefix)
        while j < len(avi) - 3:
            if avi[j:j + 4] == b'\x00\x00\x00\x01' or avi[j:j + 3] == b'\x00\x00\x01':
                break
            j += 1
        old_len = j - idx
        diff = old_len - len(new_sps)
        if diff > 4:
            filler = b'\x00\x00\x00\x01\x0c' + b'\xff' * (diff - 5)
        elif diff > 0:
            filler = b'\xff' * diff
        else:
            filler = b''
        avi[idx:idx + old_len] = new_sps + filler
        pos = idx + old_len

    # Strip SEI NALs (replace with filler, same size)
    for sei_pat in [b'\x00\x00\x00\x01\x06', b'\x00\x00\x01\x06']:
        p = 0
        while True:
            idx = avi.find(sei_pat, p)
            if idx < 0:
                break
            j = idx + len(sei_pat)
            while j < len(avi) - 3:
                if avi[j:j + 4] == b'\x00\x00\x00\x01' or avi[j:j + 3] == b'\x00\x00\x01':
                    break
                j += 1
            filler = sei_pat[:-1] + b'\x0c' + b'\xff' * (j - idx - len(sei_pat))
            avi[idx:j] = filler
            p = idx + (j - idx)

    with open(filepath, "wb") as f:
        f.write(bytes(avi))


class HourlyQuota:
    """Sliding window of one hour, in memory.
    ponytail: single process only; a restart resets the window. Upgrade path:
    a shared store (Redis or a file lock) once more than one worker runs."""

    def __init__(self, limit, window=3600, clock=time.monotonic):
        if limit < 1:
            raise ValueError("YTMP3_TRANSCRIPT_PER_HOUR must be at least 1, got %d" % limit)
        self.limit, self.window, self.clock = limit, window, clock
        self._stamps = collections.deque()
        self._lock = threading.Lock()

    def take(self):
        """-> (True, 0) when a slot was taken, else (False, seconds until one frees)."""
        with self._lock:
            now = self.clock()
            while self._stamps and now - self._stamps[0] >= self.window:
                self._stamps.popleft()
            if len(self._stamps) < self.limit:
                self._stamps.append(now)
                return True, 0
            return False, math.ceil(self.window - (now - self._stamps[0]))


TRANSCRIPT_QUOTA = HourlyQuota(TRANSCRIPT_PER_HOUR)


# code -> (HTTP status, what the caller should do). Feeds the API answers and both
# renderings of the docs (/api and /llms.txt).
API_ERRORS = {
    "unknown_parameter": (422, "Only `url` is accepted. Drop the other parameters and send the "
                               "request again."),
    "missing_parameter": (422, "Add `url=<video link>` to the query string."),
    "invalid_url": (422, "Send a YouTube (youtube.com, youtu.be), TikTok (tiktok.com) or "
                         "Instagram (instagram.com) video link."),
    "audio_too_long": (422, "The video has no captions and its audio is longer than the "
                            "API's speech-to-text limit (%d minutes). Retrying will not help: "
                            "download it from the web page, which transcribes any length." % (WHISPER_MAX_SECONDS // 60)),
    "quota_exceeded": (429, "The hourly limit is reached. Wait the number of seconds given in "
                            "the `Retry-After` header (also in the message), then send the "
                            "same request again."),
    "no_audio": (404, "The video has no captions and no sound track: there is nothing to "
                      "transcribe. Retrying will not help."),
    "no_captions": (404, "The video has no captions and this server has no speech-to-text. "
                         "Retrying will not help."),
    "timeout": (504, "The platform or the speech-to-text did not finish in time. Retry once, "
                     "later."),
    "upstream_error": (502, "The video could not be read; the message says what failed. Retry "
                            "once, later. If it fails again, the video is probably private, "
                            "deleted or blocked in the server's region."),
}


class TranscriptError(Exception):
    """A refusal or failure, carrying the fields of the API error envelope."""

    def __init__(self, code, message, location=None, retry_after=None):
        super().__init__(message)
        self.status = API_ERRORS[code][0]
        self.code, self.message = code, message
        self.location, self.retry_after = location, retry_after


def _render_captions(items, timestamps):
    """[(ms, text)] -> transcript. Shared by every caption format we read."""
    lines = [("[%02d:%02d] %s" % (ms // 60000, ms // 1000 % 60, txt))
             if timestamps else txt for ms, txt in items]
    if timestamps:
        return "\n".join(lines)
    return re.sub(r"(?<=[.!?…]) +", "\n", " ".join(lines))   # 1 phrase/ligne


def _vtt_ms(stamp):
    """'01:02:03.400' or '02:03.400' -> milliseconds."""
    parts = stamp.replace(",", ".").split(":")
    sec = float(parts[-1])
    mins = int(parts[-2]) if len(parts) > 1 else 0
    hrs = int(parts[-3]) if len(parts) > 2 else 0
    return int((hrs * 3600 + mins * 60 + sec) * 1000)


def _dedupe(items):
    """Drop empty cues and repeats: rolling captions repeat the previous line."""
    out, prev = [], None
    for ms, txt in items:
        if txt and txt != prev:
            out.append((ms, txt))
            prev = txt
    return out


# A sentence running longer than this is also cut at its next comma or segment end,
# so every line can still be located precisely (small Whisper models punctuate
# sparsely).
SENTENCE_MAX_MS = 10000
_CLAUSE_END = re.compile(r"[,;:\uff0c\u3001]$")
_SENTENCE_END = re.compile(r"[.!?…。！？][\"'»”)\]]*$")


def _whisper_words(data, offset_ms, length_ms):
    """whisper-cli -ojf output -> [(ms, word, ends_segment)], times from the start of
    the audio. Tokens are joined into words: a token without a leading space continues
    the word before it. Whisper may stamp a word just past the end of its chunk
    (length_ms long), so times are clamped to it."""
    out = []
    for seg in data["transcription"]:
        words = []
        for tok in seg["tokens"]:
            if tok["text"].startswith("[_"):          # [_BEG_], [_TT_n]
                continue
            if words and not tok["text"].startswith(" "):
                words[-1][1] += tok["text"]
            else:
                words.append([offset_ms + min(tok["offsets"]["from"], length_ms), tok["text"]])
        out += [(ms, text, i == len(words) - 1) for i, (ms, text) in enumerate(words)]
    return out


def _stitch(done, new, overlap_start, overlap_end):
    """Join the words of the next chunk to the words so far; both transcribed the audio
    between overlap_start and overlap_end (ms). The splice goes in the middle of the
    longest run of words both read alike, away from either chunk's cut edge, so no
    word is lost or doubled. Without two such words, it falls back to the middle of the
    overlap by time.
    ponytail: Whisper's word times are off by up to ~0.5 s, so that fallback can
    double or drop one word."""
    def key(w):
        return re.sub(r"\W", "", w[1].lower())
    i0 = next((i for i, w in enumerate(done) if w[0] >= overlap_start - 1000), len(done))
    j1 = next((j for j, w in enumerate(new) if w[0] > overlap_end + 1000), len(new))
    a, b = [key(w) for w in done[i0:]], [key(w) for w in new[:j1]]
    m = difflib.SequenceMatcher(None, a, b, autojunk=False).find_longest_match(
        0, len(a), 0, len(b))
    if m.size >= 2:
        half = m.size // 2
        return done[:i0 + m.a + half] + new[m.b + half:]
    mid = (overlap_start + overlap_end) // 2
    return [w for w in done if w[0] < mid] + [w for w in new if w[0] >= mid]


def _by_sentence(segments):
    """Segments -> one (ms, sentence) per sentence, timed at the unit where the
    sentence starts. A segment is a list of (ms, text) units: a caption cue is one
    unit, a Whisper segment one unit per token; each text carries its own leading
    space. Past SENTENCE_MAX_MS a sentence also ends at a comma or a segment end.
    Text without any sentence end (YouTube automatic captions, sometimes Whisper)
    cannot be split: its segments are kept as they are.
    ponytail: a period inside an abbreviation ("M. Dupont") ends a sentence;
    a real sentence splitter would be the upgrade."""
    joined = [(seg[0][0], "".join(t for _, t in seg).strip()) for seg in segments if seg]
    if not any(_SENTENCE_END.search(t) or re.search(r"[.!?…。！？] ", t)
               for _, t in joined):
        return [(ms, t) for ms, t in joined if t]
    out, words, start = [], [], [None]

    def close():
        text = "".join(words).strip()
        if text:
            out.append((start[0], text))
        words.clear()
        start[0] = None

    for seg in segments:
        for ms, text in seg:
            # A cue may close one sentence and open the next one.
            for piece in re.split(r"(?<=[.!?…。！？])(?= )", text):
                if not piece.strip():
                    continue
                if start[0] is None:
                    start[0] = ms
                words.append(piece)
                if _SENTENCE_END.search(piece.strip()) or (
                        ms - start[0] >= SENTENCE_MAX_MS and _CLAUSE_END.search(piece.strip())):
                    close()
        if words and seg and seg[-1][0] - start[0] >= SENTENCE_MAX_MS:
            close()
    close()
    return out


def captions_to_items(path):
    """Caption file -> (asr, [(ms, text)]). asr is True for machine transcription,
    False for author-written subtitles, None when the format does not say.

    YouTube serves srv3 (XML); TikTok only ever serves WebVTT."""
    if path.endswith(".srv3"):
        root = ET.parse(path).getroot()
        # Word-level timing (<s t="...">) only appears on machine-transcribed tracks.
        asr = any(s.get("t") for p in root.iter("p") for s in p.iter("s"))
        items = [(int(p.get("t") or 0),
                  re.sub(r"\s+", " ", "".join(p.itertext())).strip())
                 for p in root.iter("p")]
        return asr, _by_sentence([[(ms, " " + t)] for ms, t in _dedupe(items)])

    items = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for block in fh.read().split("\n\n"):
            rows = [r.strip() for r in block.strip().splitlines() if r.strip()]
            stamp = next((i for i, r in enumerate(rows) if "-->" in r), None)
            if stamp is None:
                continue        # WEBVTT header, NOTE/STYLE/REGION block
            txt = re.sub(r"<[^>]+>", "", " ".join(rows[stamp + 1:]))   # <c>, <00:00:01.000>
            items.append((_vtt_ms(rows[stamp].split("-->")[0].strip()),
                          re.sub(r"\s+", " ", txt).strip()))
    return None, _by_sentence([[(ms, " " + t)] for ms, t in _dedupe(items)])


def api_doc_markdown():
    """The API guide, written for AI agents first. /llms.txt serves it as is."""
    errors = "\n\n".join("### %s (%d)\n\n%s" % (code, status, fix)
                         for code, (status, fix) in API_ERRORS.items())
    return """# YT-TIKTOK-MP3 API

> Timestamped transcript of a YouTube, TikTok or Instagram video, one sentence per segment, as JSON.
> No key, no account: one GET request, which stays open until the transcript is ready.

## transcript: GET /api/transcript?url=<video link>

    curl '%(base)s/api/transcript?url=https://www.youtube.com/watch?v=UF8uR6Z6KLc'

URL-encode the link if it carries its own `&` parameters.

Answer (200):

    {"ok": true, "lang": "en-orig", "asr": true, "source": "captions",
     "segments": [{"start": 7.52, "text": "this program is brought to you by"},
                  {"start": 8.96, "text": "Stanford University please visit us at"}]}

(This video only has YouTube's unpunctuated automatic captions, hence one caption line per
segment. Punctuated sources give one sentence per segment.)

- `segments`: the transcript in order, one entry per sentence. A sentence running past
  %(sentence_s)d seconds is cut at its next comma or pause. `start` is the second where the segment
  begins, counted from the start of the video. To point at a moment, quote
  `start`; on YouTube, `&t=<start rounded down>s` opens the video there.
- Text without punctuation (YouTube automatic captions, sometimes Whisper) cannot be cut
  into sentences: each segment is then one caption line, or one stretch of speech.
- `source`: `captions` when the video has its own subtitles (answers within seconds), `whisper`
  when the speech is transcribed on this server. Whisper takes about the audio length
  (one minute of audio in about 67 s) and this API accepts up to %(max_min)d minutes of audio;
  the web page transcribes longer videos. The audio is cut into %(chunk_min)d-minute
  chunks that overlap by %(overlap_s)d s and are joined on the words they share; `start` stays
  continuous across them.
- `asr`: `true` for machine transcription (automatic captions or Whisper), `false` for
  subtitles written by the author, `null` when the platform does not say. Machine text can
  misspell names and rare words.
- `lang`: the language code as the source gives it (`en`, `fr`, `en-orig`, `fra-FR`, ...).

Limit: %(per_hour)d transcripts per hour for the whole server, shared with the web page. Every
request that reaches the platform counts, whatever its outcome; a request refused for a bad
parameter does not. Keep the result instead of asking twice for the same video.

## Errors

Every error has the same shape:

    {"ok": false, "error": {"code": "quota_exceeded", "message": "...",
     "location": null, "doc": "%(base)s/api#quota_exceeded"}}

`code` never changes; `message` says what was wrong; `location` names the query parameter
at fault (`["query", "url"]`), or is `null`. Find the code below and do what it says.

%(errors)s
""" % {"base": PUBLIC_URL, "per_hour": TRANSCRIPT_PER_HOUR, "max_min": WHISPER_MAX_SECONDS // 60,
       "chunk_min": WHISPER_CHUNK_SECONDS // 60, "overlap_s": WHISPER_OVERLAP_SECONDS,
       "sentence_s": SENTENCE_MAX_MS // 1000,
       "errors": errors}


def api_doc_html():
    """/api: the same guide for a browser, each lowercase heading an anchor the
    error envelope links to (/api#quota_exceeded)."""
    lines = [re.sub(r"^(#{2,3}) ([a-z_]+)(.*)$", r'<b id="\2">\1 \2\3</b>', line)
             for line in html.escape(api_doc_markdown(), quote=False).split("\n")]
    return ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
            '<title>YT-TIKTOK-MP3 API</title></head><body><pre style="white-space:pre-wrap;'
            'max-width:100ch;margin:40px auto;font:14px/1.5 ui-monospace,monospace">'
            + "\n".join(lines) + "</pre></body></html>\n")


class YTHandler(http.server.BaseHTTPRequestHandler):

    download_dir = DEFAULT_DIR
    # Files scheduled for deferred deletion (avoids piling up timers per file)
    _delete_lock = threading.Lock()
    _scheduled_delete = set()
    # Conversion jobs: id -> progress state, polled by the client at /progress/<id>
    jobs = {}
    _jobs_lock = threading.Lock()
    # One speech-to-text at a time: on a small server two models side by side
    # would push each other into swap.
    _whisper_lock = threading.Lock()

    @classmethod
    def schedule_delete(cls, filepath, delay=600):
        """Delete the file after `delay` seconds instead of right after the first
        request. Mobile browsers (iOS Safari) issue several requests per download
        (a Range probe, then the real transfer, sometimes in parallel); deleting
        on the first one makes every later request 404. A deferred sweep lets all
        of them succeed while still keeping the server disk clean."""
        with cls._delete_lock:
            if filepath in cls._scheduled_delete:
                return
            cls._scheduled_delete.add(filepath)

        def _rm():
            try:
                os.remove(filepath)
                print(f"  Deleted: {os.path.basename(filepath)}")
            except OSError:
                pass
            finally:
                with cls._delete_lock:
                    cls._scheduled_delete.discard(filepath)

        t = threading.Timer(delay, _rm)
        t.daemon = True
        t.start()

    def do_GET(self):
        if self.path == "/" or self.path == "":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(HTML.encode())
        elif self.path.startswith("/files/"):
            self.serve_file()
        elif self.path.startswith("/progress/"):
            self.serve_progress()
        elif urllib.parse.urlparse(self.path).path == "/api/transcript":
            self.serve_api_transcript()
        elif urllib.parse.urlparse(self.path).path in ("/api", "/llms.txt"):
            raw = self.path.startswith("/llms.txt")
            body = (api_doc_markdown() if raw else api_doc_html()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/markdown; charset=utf-8" if raw
                             else "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path.startswith("/wx/resolve"):
            self.serve_wx_resolve()
        elif self.path.startswith("/wx-userscript.user.js"):
            self.send_response(200)
            self.send_header("Content-Type",
                             "application/javascript; charset=utf-8")
            self.send_header("Content-Disposition",
                             'inline; filename="wx-channels-ytmp3.user.js"')
            self.end_headers()
            self.wfile.write(USERSCRIPT.encode())
        else:
            self.send_error(404)

    def serve_wx_resolve(self):
        q = urllib.parse.urlparse(self.path).query
        u = (urllib.parse.parse_qs(q).get("u") or [""])[0]
        m = re.search(r"/sph/([A-Za-z0-9]+)", u)
        code = m.group(1) if m else u.strip()
        if not re.match(r"^[A-Za-z0-9]+$", code or ""):
            self.respond({"ok": False, "error": "Lien 视频号 invalide"})
            return
        self.respond(self.wx_resolve(code))

    def serve_progress(self):
        job_id = self.path[len("/progress/"):]
        with YTHandler._jobs_lock:
            state = YTHandler.jobs.get(job_id)
            snapshot = dict(state) if state else None
            # Drop the job once the client has seen its final state.
            if state and state.get("done"):
                YTHandler.jobs.pop(job_id, None)
        if snapshot is None:
            self.respond({"done": True, "ok": False, "error": "Job expired"})
        else:
            snapshot.pop("_t", None)
            self.respond(snapshot)

    def serve_file(self):
        filename = urllib.parse.unquote(self.path[7:])  # strip /files/
        # Security: prevent path traversal
        filename = os.path.basename(filename)
        filepath = os.path.join(self.download_dir, filename)
        if not os.path.isfile(filepath):
            self.send_error(404, "File not found")
            return

        filesize = os.path.getsize(filepath)
        mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        # RFC 5987: ASCII fallback + UTF-8 encoded filename
        ascii_name = filename.encode("ascii", "replace").decode("ascii")
        utf8_name = urllib.parse.quote(filename)
        disposition = (f'attachment; filename="{ascii_name}"; '
                       f"filename*=UTF-8''{utf8_name}")

        # Honour HTTP Range requests: iOS Safari and media players send a Range
        # probe before the real download and open parallel range connections.
        # Without 206 support they misbehave or retry, which (with deletion)
        # broke mobile downloads entirely.
        start, end = 0, filesize - 1
        is_range = False
        range_header = self.headers.get("Range")
        if range_header:
            m = re.match(r"bytes=(\d*)-(\d*)\s*$", range_header.strip())
            if m:
                g1, g2 = m.group(1), m.group(2)
                if g1 == "" and g2 != "":            # suffix range: last N bytes
                    start = max(0, filesize - int(g2))
                    end = filesize - 1
                else:
                    start = int(g1) if g1 else 0
                    end = int(g2) if g2 else filesize - 1
                end = min(end, filesize - 1)
                if start > end or start >= filesize:  # unsatisfiable
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{filesize}")
                    self.end_headers()
                    return
                is_range = True

        length = end - start + 1
        if is_range:
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{filesize}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Disposition", disposition)
        self.end_headers()

        try:
            with open(filepath, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            # Client aborted (common on mobile) — keep the file, a retry will come.
            return

        # Defer deletion so every request in a mobile download sequence succeeds.
        self.schedule_delete(filepath)

    def do_POST(self):
        if self.path == "/wx":
            self.handle_wx_post()
            return
        if self.path != "/download":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length))
        url = body.get("url", "")
        fmt = body.get("format", "mp3")
        quality = body.get("quality", "hq")

        if not re.match(HOST_RE, url):
            self.respond({"ok": False,
                          "error": "Invalid YouTube, TikTok or Instagram link"})
            return

        self.respond({"ok": True, "job_id": self._start_job(
            lambda prog: self._convert(url, fmt, quality, prog))})

    @staticmethod
    def _start_job(work):
        """Run work(progress) -> result dict in a background thread. The client
        polls /progress/<id>, so the UI shows real download/encode percentages
        instead of a mute spinner. Returns the job id."""
        job_id = uuid.uuid4().hex
        with YTHandler._jobs_lock:
            cutoff = time.time() - 3600
            for jid in [j for j, s in YTHandler.jobs.items() if s.get("_t", 0) < cutoff]:
                YTHandler.jobs.pop(jid, None)
            YTHandler.jobs[job_id] = {"phase": "starting", "percent": 0,
                                      "done": False, "_t": time.time()}

        def prog(**kw):
            with YTHandler._jobs_lock:
                j = YTHandler.jobs.get(job_id)
                if j is not None:
                    j.update(kw)

        def run():
            try:
                res = work(prog)
            except Exception as e:
                res = {"ok": False, "error": str(e)[:200]}
            res["done"] = True
            res["_t"] = time.time()
            with YTHandler._jobs_lock:
                YTHandler.jobs[job_id] = res

        threading.Thread(target=run, daemon=True).start()
        return job_id

    def _convert(self, url, fmt, quality, prog):
        if fmt in ("avi", "avi169"):
            res = self.convert_avi(url, letterbox=(fmt == "avi169"),
                                   quality=quality, progress=prog)
        elif fmt == "mp4":
            res = self.convert_mp4(url, progress=prog)
        elif fmt == "txt":
            return self.convert_txt(url, timestamps=(quality == "stamps"), progress=prog)
        else:
            res = self.convert_mp3(url, progress=prog)
        if res.get("ok") and re.match(HOST_RE, url):
            # The media link goes out now; the transcript (minutes when Whisper
            # has to run) follows as its own job, reading the file on disk.
            media = os.path.join(self.download_dir, res["file"])
            res["transcript_job"] = self._start_job(
                lambda p: self.convert_txt(url, True, p, media))
        return res

    def handle_wx_post(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length))
        url = (body.get("url") or "").strip()
        key_raw = str(body.get("decodeKey", "")).strip()
        fmt = body.get("format", "mp4")
        quality = body.get("quality", "hq")
        title = body.get("title", "") or ""

        if fmt == "txt":
            self.respond({"ok": False,
                          "error": "视频号 n expose pas de sous-titres : transcript impossible"})
            return
        if not re.match(r"https://[\w.-]*qq\.com/", url):
            self.respond({"ok": False,
                          "error": "URL video 视频号 invalide (finder.video.qq.com attendu)"})
            return
        if not re.match(r"^\d+$", key_raw):
            self.respond({"ok": False, "error": "decodeKey invalide (nombre attendu)"})
            return
        decode_key = int(key_raw)
        self.respond({"ok": True, "job_id": self._start_job(
            lambda prog: self.convert_wx(url, decode_key, fmt, quality, title, prog))})

    # --- subprocess helpers with live progress -----------------------------

    def _stream_process(self, cmd, timeout, line_cb=None):
        """Run cmd, invoking line_cb(line) for each stdout line as it arrives.
        A watchdog kills the process after `timeout` seconds. Returns
        (returncode, stdout, stderr); returncode is -9 on timeout."""
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, bufsize=1)
        done = threading.Event()
        timed_out = {"v": False}

        def _watchdog():
            if not done.wait(timeout):
                timed_out["v"] = True
                try:
                    p.kill()
                except Exception:
                    pass

        threading.Thread(target=_watchdog, daemon=True).start()
        out = []
        try:
            for line in p.stdout:
                out.append(line)
                if line_cb:
                    try:
                        line_cb(line)
                    except Exception:
                        pass
        finally:
            p.wait()
            done.set()
        stderr = p.stderr.read() if p.stderr else ""
        rc = -9 if timed_out["v"] else p.returncode
        return rc, "".join(out), stderr

    def _probe(self, path):
        """Return (duration_seconds, video_codec, audio_codec) via ffprobe."""
        ffprobe = "ffprobe"
        if FFMPEG:
            cand = os.path.join(os.path.dirname(FFMPEG), "ffprobe")
            if os.path.isfile(cand):
                ffprobe = cand
        try:
            r = subprocess.run(
                [ffprobe, "-v", "error", "-of", "json",
                 "-show_entries", "format=duration:stream=codec_type,codec_name",
                 path],
                capture_output=True, text=True, timeout=30)
            data = json.loads(r.stdout or "{}")
            dur = float(data.get("format", {}).get("duration", 0) or 0)
            vcodec = acodec = None
            for s in data.get("streams", []):
                if s.get("codec_type") == "video" and not vcodec:
                    vcodec = s.get("codec_name")
                elif s.get("codec_type") == "audio" and not acodec:
                    acodec = s.get("codec_name")
            return dur, vcodec, acodec
        except Exception:
            return 0.0, None, None

    def _ytdlp_cb(self, progress):
        """Line callback parsing yt-dlp download percentage (needs --newline)."""
        pct_re = re.compile(r"\[download\]\s+([\d.]+)%")

        def cb(line):
            m = pct_re.search(line)
            if m:
                progress(phase="download", percent=float(m.group(1)))
            elif any(t in line for t in ("[ExtractAudio]", "[Merger]",
                                         "[EmbedThumbnail]", "[ThumbnailsConvertor]",
                                         "[VideoConvertor]")):
                progress(phase="finalize", percent=100.0)
        return cb

    def _ffmpeg_cb(self, duration, progress, phase):
        """Line callback parsing ffmpeg -progress pipe:1 output (out_time=)."""
        def cb(line):
            line = line.strip()
            if line.startswith("out_time="):
                t = line[len("out_time="):]
                try:
                    h, m, s = t.split(":")
                    sec = int(h) * 3600 + int(m) * 60 + float(s)
                    if duration > 0:
                        progress(phase=phase,
                                 percent=min(99.0, sec / duration * 100.0))
                except Exception:
                    pass
            elif line == "progress=end":
                progress(phase=phase, percent=100.0)
        return cb

    def _download_tmp(self, url, fmt_selector, progress):
        """Download to a *_tmp file with yt-dlp; return (tmp_path, None) or
        (None, error_message)."""
        tmp_template = os.path.join(self.download_dir, "%(title)s_tmp.%(ext)s")
        cmd = [YTDLP, "--newline"]
        if FFMPEG:
            cmd += ["--ffmpeg-location", FFMPEG]
        cmd += ["-f", fmt_selector, "-S", "vcodec:h264",
                "-o", tmp_template, "--no-playlist", url]
        progress(phase="download", percent=0)
        rc, out, err = self._stream_process(cmd, 300, self._ytdlp_cb(progress))
        if rc != 0:
            if rc == -9:
                return None, "Timeout (>5min)"
            e = err.strip().split("\n")[-1] if err.strip() else "yt-dlp error"
            return None, e[:200]
        tmp_file = None
        # Split on "\n" only (see convert_mp3): titles may contain U+2028/U+2029.
        for line in out.split("\n"):
            if "[download] Destination:" in line:
                tmp_file = line.split("Destination: ", 1)[1].strip()
            elif "[download] " in line and " has already been downloaded" in line:
                tmp_file = line.split("[download] ", 1)[1].split(" has already")[0].strip()
            elif "[Merger] Merging formats into" in line:
                tmp_file = line.split("Merging formats into \"", 1)[1].rstrip('"').strip()
        if not tmp_file or not os.path.isfile(tmp_file):
            candidates = glob.glob(os.path.join(self.download_dir, "*_tmp.*"))
            if candidates:
                tmp_file = max(candidates, key=os.path.getmtime)
            else:
                return None, "Download failed"
        return tmp_file, None

    def convert_mp3(self, url, progress):
        try:
            cmd = [YTDLP, "--newline"]
            if FFMPEG:
                cmd += ["--ffmpeg-location", FFMPEG]
            cmd += [
                "-x", "--audio-format", "mp3", "--audio-quality", "0",
                "--embed-thumbnail",
                # TikTok lists bytevc1 (H.265) formats as "best" but they are
                # video-only despite claiming aac audio, which breaks audio
                # extraction. Prefer H.264 formats, which carry real audio.
                "-S", "vcodec:h264",
                "-o", os.path.join(self.download_dir, "%(title)s.%(ext)s"),
                "--no-playlist",
                url,
            ]
            progress(phase="download", percent=0)
            rc, out, err = self._stream_process(cmd, 300, self._ytdlp_cb(progress))
            if rc == 0:
                # Split on "\n" only, not str.splitlines(): some titles contain
                # U+2028/U+2029 (line/paragraph separators) which splitlines()
                # treats as line breaks, truncating the parsed filename.
                # ExtractAudio wins: "has already been downloaded" may refer to a
                # leftover video file of the same title, not the produced .mp3.
                extracted = already = None
                for line in out.split("\n"):
                    if "[ExtractAudio] Destination:" in line:
                        extracted = os.path.basename(line.split("Destination: ", 1)[1])
                    elif "[download] " in line and " has already been downloaded" in line:
                        already = os.path.basename(
                            line.split("[download] ", 1)[1].split(" has already")[0])
                if extracted:
                    return {"ok": True, "file": extracted}
                if already and already.lower().endswith(".mp3"):
                    return {"ok": True, "file": already}
                mp3s = glob.glob(os.path.join(self.download_dir, "*.mp3"))
                if mp3s:
                    return {"ok": True,
                            "file": os.path.basename(max(mp3s, key=os.path.getmtime))}
                return {"ok": True, "file": "MP3 converted"}
            if rc == -9:
                return {"ok": False, "error": "Timeout (>5min)"}
            e = err.strip().split("\n")[-1] if err.strip() else "yt-dlp error"
            return {"ok": False, "error": e[:200]}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def send_json(self, status, data, headers=None):
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def send_api_error(self, err):
        headers = {"Retry-After": str(err.retry_after)} if err.retry_after else None
        self.send_json(err.status, {"ok": False, "error": {
            "code": err.code, "message": err.message, "location": err.location,
            "doc": "%s/api#%s" % (PUBLIC_URL, err.code)}}, headers)

    def _transcript(self, url, progress=lambda **kw: None, media=None, limit=None):
        """Caption track of a video -> {lang, base, asr, items}. The only place that
        asks the platform for captions: .txt, the API and the transcript written with
        each download all go through here, so they share TRANSCRIPT_QUOTA."""
        ok, wait = TRANSCRIPT_QUOTA.take()
        if not ok:
            raise TranscriptError("quota_exceeded",
                                  "Transcript limit reached (%d per hour). Retry in %d s."
                                  % (TRANSCRIPT_PER_HOUR, wait), retry_after=wait)
        progress(phase="download", percent=0)
        with tempfile.TemporaryDirectory() as tmp:
            cap = None
            # Original track first (no machine translation); the second pass
            # catches fr-CA, en-US, TikTok's eng-US, and the like.
            for langs in (".*-orig", "fr.*,en.*"):
                cmd = [YTDLP, "--newline", "--skip-download",
                       "--write-subs", "--write-auto-subs", "--sub-langs", langs,
                       "--sub-format", "srv3/vtt/best", "--no-playlist",
                       "-o", os.path.join(tmp, "%(title)s.%(ext)s"), url]
                rc, out, err = self._stream_process(cmd, 180)
                if rc == -9:
                    raise TranscriptError("timeout", "Caption fetch timed out (>3 min).")
                found = sorted(f for f in os.listdir(tmp)
                               if f.endswith((".srv3", ".vtt")))
                if found:
                    # A multi-audio video exposes one "original" track per dub;
                    # keep a language we can read rather than an arbitrary one.
                    cap = next((f for f in found
                                if re.search(r"\.(fr|en)[\w-]*\.(srv3|vtt)$", f)),
                               found[0])
                    break
            if not cap:
                return self._whisper(url, tmp, progress, media, limit)
            progress(phase="encode", percent=50)
            asr, items = captions_to_items(os.path.join(tmp, cap))
        base, lang = os.path.splitext(cap)[0].rsplit(".", 1)
        return {"lang": lang, "base": base, "asr": asr, "items": items,
                "source": "captions"}

    def _whisper(self, url, tmp, progress, media=None, limit=None):
        """No caption track: transcribe the speech of `media` (the file a download
        just wrote), or of the audio fetched from the platform. `limit` (seconds)
        refuses longer audio; None transcribes it all."""
        if not (os.path.isfile(WHISPER_BIN) and os.path.isfile(WHISPER_MODEL)):
            raise TranscriptError("no_captions",
                                  "This video has no caption track and speech-to-text "
                                  "is not installed on this server.")
        too_long = TranscriptError("audio_too_long",
                                   "This video has no captions and lasts more than %d s, "
                                   "the speech-to-text limit." % (limit or 0),
                                   location=["query", "url"])
        if media and os.path.isfile(media):
            src = media
        else:
            # The filter refuses long videos before any byte is fetched; `?` lets
            # an unknown duration through to the ffprobe check below.
            cmd = [YTDLP, "--newline", "-f", "bestaudio/best", "-S", "vcodec:h264",
                   "--no-playlist", "-o", os.path.join(tmp, "%(title)s.%(ext)s"), url]
            if limit:
                cmd[1:1] = ["--match-filter", "duration<=?%d" % limit]
            rc, out, err = self._stream_process(cmd, 300, self._ytdlp_cb(progress))
            if rc == -9:
                raise TranscriptError("timeout", "Audio download timed out (>5 min).")
            if "does not pass filter" in out:
                raise too_long
            got = [f for f in os.listdir(tmp) if not f.endswith(".part")]
            if not got:
                raise TranscriptError("upstream_error", "Audio download failed: %s"
                                      % (err.strip().split("\n")[-1][:200] or "no audio"))
            src = os.path.join(tmp, got[0])
        duration, vcodec, acodec = self._probe(src)
        if limit and duration > limit:
            raise too_long
        if vcodec and not acodec:
            raise TranscriptError("no_audio", "This video has no captions and no sound track.")
        # whisper.cpp reads 16 kHz mono PCM only.
        audio = os.path.join(tmp, "audio.wav")
        rc, out, err = self._stream_process(
            [FFMPEG or "ffmpeg", "-nostdin", "-y", "-i", src, "-vn",
             "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", audio], max(300, int(duration)))
        if rc != 0 or not os.path.isfile(audio):
            raise TranscriptError("upstream_error", "Audio conversion failed: %s"
                                  % (err.strip().split("\n")[-1][:200] or "rc=%d" % rc))
        chunk = os.path.join(tmp, "chunk.wav")
        progress(phase="transcribe", percent=0)
        words, lang = [], None
        with YTHandler._whisper_lock, wave.open(audio, "rb") as pcm:
            rate, total = pcm.getframerate(), pcm.getnframes()
            step, extra = WHISPER_CHUNK_SECONDS * rate, WHISPER_OVERLAP_SECONDS * rate
            # The last chunk must reach past the overlap of the one before it.
            starts = range(0, max(total - extra, 1), step)
            for i, start in enumerate(starts):
                pcm.setpos(start)
                frames = pcm.readframes(step + extra)
                with wave.open(chunk, "wb") as out_wav:
                    out_wav.setparams(pcm.getparams())
                    out_wav.writeframes(frames)
                seconds = len(frames) / pcm.getsampwidth() / rate
                # One process per chunk: it exits after its chunk, handing its RAM
                # back. One thread at the lowest priority, so the site and the
                # downloads keep the CPU first. -ojf adds the timing of every token.
                rc, out, err = self._stream_process(
                    ["nice", "-n", "19", WHISPER_BIN, "-m", WHISPER_MODEL, "-f", chunk,
                     "-l", "auto", "-t", "1", "-np",
                     "-ojf", "-of", chunk], 300 + int(10 * seconds))
                if rc == -9:
                    raise TranscriptError("timeout", "Speech-to-text timed out.")
                if rc != 0 or not os.path.isfile(chunk + ".json"):
                    raise TranscriptError("upstream_error", "Speech-to-text failed: %s"
                                          % (err.strip().split("\n")[-1][:200] or "rc=%d" % rc))
                with open(chunk + ".json", encoding="utf-8", errors="replace") as fh:
                    data = json.load(fh)
                os.remove(chunk + ".json")
                lang = lang or data["result"]["language"]
                start_ms = start * 1000 // rate
                new = _whisper_words(data, start_ms, int(seconds * 1000))
                words = _stitch(words, new, start_ms, start_ms + extra * 1000 // rate) \
                    if i else new
                progress(phase="transcribe", percent=100.0 * (i + 1) / len(starts))
        segments, cur = [], []
        for ms, text, ends_segment in words:
            cur.append((ms, text))
            if ends_segment:
                segments.append(cur)
                cur = []
        segments += [cur] if cur else []
        return {"lang": lang, "base": os.path.splitext(os.path.basename(src))[0],
                "asr": True, "source": "whisper", "items": _by_sentence(segments)}

    def write_transcript(self, url, timestamps, progress=lambda **kw: None, media=None):
        """Write the transcript as a .txt in the download folder. Returns its name."""
        t = self._transcript(url, progress, media)
        if t["source"] == "whisper":
            origin = "speech transcribed by Whisper (%s)" % os.path.basename(WHISPER_MODEL)
        else:
            origin = {True: "machine-generated captions (approximate)",
                      False: "captions written by the author"}.get(
                          t["asr"], "platform captions (origin not stated)")
        name = "%s.%s.txt" % (t["base"], t["lang"])
        with open(os.path.join(self.download_dir, name), "w", encoding="utf-8") as fh:
            fh.write("# %s\n%s | language %s | %s\n\n%s\n"
                     % (t["base"], url, t["lang"], origin,
                        _render_captions(t["items"], timestamps)))
        progress(phase="encode", percent=100)
        return name

    def convert_txt(self, url, timestamps, progress, media=None):
        """Save the video's transcript as a .txt (no media download unless Whisper
        needs the audio). Also run as its own job after every YouTube/TikTok/Instagram
        download: best-effort, it never fails the media file."""
        try:
            return {"ok": True,
                    "file": self.write_transcript(url, timestamps, progress, media)}
        except TranscriptError as e:
            return {"ok": False, "error": e.message}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def serve_api_transcript(self):
        params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query,
                                       keep_blank_values=True)
        for key in params:
            if key != "url":
                return self.send_api_error(TranscriptError(
                    "unknown_parameter",
                    "Unknown parameter `%s`. The only accepted parameter is `url`." % key,
                    location=["query", key]))
        url = (params.get("url") or [""])[0]
        if not url:
            return self.send_api_error(TranscriptError(
                "missing_parameter", "Parameter `url` is required.",
                location=["query", "url"]))
        if not re.match(HOST_RE, url):
            return self.send_api_error(TranscriptError(
                "invalid_url", "`url` must be a YouTube, TikTok or Instagram video link.",
                location=["query", "url"]))
        try:
            t = self._transcript(url, limit=WHISPER_MAX_SECONDS)
        except TranscriptError as e:
            return self.send_api_error(e)
        except Exception as e:
            return self.send_api_error(TranscriptError("upstream_error", str(e)[:200]))
        self.send_json(200, {"ok": True, "lang": t["lang"], "asr": t["asr"],
                             "source": t["source"],
                             "segments": [{"start": ms / 1000, "text": txt}
                                          for ms, txt in t["items"]]})

    def convert_mp4(self, url, progress):
        # Instagram's combined files are H.264/AAC but carry no codec label, so
        # "-S vcodec:h264" cannot see them and the 720p pick lands on VP9 DASH,
        # which then needs a full re-encode. Take the combined file first there.
        first = "best/" if "instagram.com/" in url else ""
        try:
            tmp_file, err = self._download_tmp(
                url, first + "bestvideo[height<=720]+bestaudio/best[height<=720]/best", progress)
            if not tmp_file:
                return {"ok": False, "error": err}
            base_name = os.path.basename(tmp_file).rsplit("_tmp.", 1)[0]
            return self._finalize_mp4(tmp_file, base_name, progress)
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def _finalize_mp4(self, tmp_file, base_name, progress):
        """Turn a downloaded/decrypted temp file into a QuickTime-friendly MP4:
        remux if already H.264/AAC (fast), else transcode. Removes tmp_file."""
        try:
            mp4_file = os.path.join(self.download_dir, base_name + ".mp4")
            ffmpeg_bin = FFMPEG or "ffmpeg"
            dur, vcodec, acodec = self._probe(tmp_file)

            if vcodec == "h264" and acodec == "aac":
                # Source is already QuickTime/iOS-compatible (typical for TikTok
                # and many YouTube videos): just remux + faststart. Near-instant,
                # no CPU-heavy re-encode — this is what made MP4 feel "infinite".
                progress(phase="remux", percent=0)
                ff_cmd = [ffmpeg_bin, "-nostats", "-progress", "pipe:1", "-y",
                          "-i", tmp_file, "-c", "copy", "-movflags", "+faststart",
                          mp4_file]
                phase = "remux"
            else:
                # Needs a real transcode (VP9/AV1/HEVC source). veryfast keeps it
                # bearable on a single core.
                progress(phase="encode", percent=0)
                ff_cmd = [ffmpeg_bin, "-nostats", "-progress", "pipe:1", "-y",
                          "-i", tmp_file,
                          "-c:v", "libx264", "-profile:v", "high", "-level:v", "4.1",
                          "-preset", "veryfast", "-crf", "23",
                          "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
                          "-movflags", "+faststart", mp4_file]
                phase = "encode"

            rc, _, ferr = self._stream_process(
                ff_cmd, 600, self._ffmpeg_cb(dur, progress, phase))
            try:
                os.remove(tmp_file)
            except OSError:
                pass
            if rc == 0 and os.path.isfile(mp4_file):
                return {"ok": True, "file": os.path.basename(mp4_file)}
            if rc == -9:
                return {"ok": False, "error": "Timeout (>10min)"}
            e = ferr.strip().split("\n")[-1] if ferr.strip() else "ffmpeg error"
            return {"ok": False, "error": e[:200]}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def convert_avi(self, url, letterbox=False, quality="hq", progress=None):
        if progress is None:
            progress = lambda **k: None
        try:
            tmp_file, err = self._download_tmp(url, "best[height<=480]/best", progress)
            if not tmp_file:
                return {"ok": False, "error": err}
            base_name = os.path.basename(tmp_file).rsplit("_tmp.", 1)[0]
            return self._encode_avi(tmp_file, base_name, letterbox, quality, progress)
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def _encode_avi(self, tmp_file, base_name, letterbox, quality, progress):
        """Encode a downloaded/decrypted temp file to AVI (standard or Aigo).
        Removes tmp_file."""
        try:
            avi_file = os.path.join(self.download_dir, base_name + ".avi")
            ffmpeg_bin = FFMPEG or "ffmpeg"
            dur, _, _ = self._probe(tmp_file)

            # Aigo player mode: AVI 16:9 letterbox + rotation + special stack
            is_aigo = letterbox and quality == "aigo"

            if is_aigo:
                vf = "scale=288:162,transpose=2,pad=240:288:(240-iw)/2:0:black,setsar=1:1"
                avi_cmd = [
                    ffmpeg_bin, "-y", "-i", tmp_file,
                    "-c:v", "libx264",
                    "-profile:v", "baseline", "-level:v", "4.1",
                    "-preset", "ultrafast", "-tune", "fastdecode",
                    "-x264-params",
                    "bframes=0:ref=1:annexb=1:no-deblock=1:no-psy=1:no-mbtree=1:"
                    "aq-mode=0:chroma-qp-offset=0:partitions=none:me=dia:subme=0:"
                    "trellis=0:weightp=0:colorprim=undef:transfer=undef:colormatrix=undef",
                    "-qp", "38", "-g", "1",
                    "-vtag", "H264",
                    "-vf", vf,
                    "-r", "20",
                    "-c:a", "pcm_s16le", "-ar", "16000", "-ac", "1",
                    avi_file,
                ]
            else:
                # Standard mobile-compatible encoding, no rotation
                if letterbox:
                    vf = "scale=1280:720,setsar=1:1"
                else:
                    vf = "scale=854:480,setsar=1:1"
                crf = {"hq": "20", "light": "26"}.get(quality, "20")
                avi_cmd = [
                    ffmpeg_bin, "-y", "-i", tmp_file,
                    "-c:v", "libx264", "-profile:v", "high", "-level:v", "4.1",
                    "-preset", "fast", "-crf", crf,
                    "-vf", vf,
                    "-r", "30",
                    "-c:a", "libmp3lame", "-b:a", "128k", "-ar", "44100", "-ac", "2",
                    avi_file,
                ]

            # Inject live progress reporting (writes to stdout / pipe:1).
            avi_cmd = avi_cmd[:1] + ["-nostats", "-progress", "pipe:1"] + avi_cmd[1:]
            progress(phase="encode", percent=0)
            rc, _, ferr = self._stream_process(
                avi_cmd, 600, self._ffmpeg_cb(dur, progress, "encode"))

            # Clean up temp file
            try:
                os.remove(tmp_file)
            except OSError:
                pass

            if rc == 0 and os.path.isfile(avi_file):
                if is_aigo:
                    patch_avi_sps(avi_file)
                return {"ok": True, "file": os.path.basename(avi_file)}
            if rc == -9:
                return {"ok": False, "error": "Timeout (>10min)"}
            e = ferr.strip().split("\n")[-1] if ferr.strip() else "ffmpeg error"
            return {"ok": False, "error": e[:200]}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    # --- WeChat Channels (视频号) -------------------------------------------

    _WX_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

    @staticmethod
    def _safe_name(title):
        if not title:
            return ""
        name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", title).strip()
        name = re.sub(r"\s+", " ", name)
        return name[:80]

    def _download_url_tmp(self, url, out_path, progress):
        """Stream an HTTP(S) GET to out_path with download-percent progress.
        Returns None on success or an error string."""
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": self._WX_UA,
                "Referer": "https://channels.weixin.qq.com/",
            })
            with urllib.request.urlopen(req, timeout=60) as resp:
                total = int(resp.headers.get("Content-Length", 0) or 0)
                done = 0
                with open(out_path, "wb") as f:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                        done += len(chunk)
                        if total > 0:
                            progress(phase="download",
                                     percent=min(99.0, done / total * 100.0))
            if not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
                return "Telechargement vide (URL expiree ?)"
            return None
        except Exception as e:
            return "Telechargement echoue: " + str(e)[:150]

    def _finalize_mp3_from_file(self, tmp_file, base_name, progress):
        """Extract MP3 audio from a local decrypted file. Removes tmp_file."""
        try:
            mp3_file = os.path.join(self.download_dir, base_name + ".mp3")
            ffmpeg_bin = FFMPEG or "ffmpeg"
            dur, _, _ = self._probe(tmp_file)
            progress(phase="encode", percent=0)
            ff_cmd = [ffmpeg_bin, "-nostats", "-progress", "pipe:1", "-y",
                      "-i", tmp_file, "-vn",
                      "-c:a", "libmp3lame", "-q:a", "0", mp3_file]
            rc, _, ferr = self._stream_process(
                ff_cmd, 600, self._ffmpeg_cb(dur, progress, "encode"))
            try:
                os.remove(tmp_file)
            except OSError:
                pass
            if rc == 0 and os.path.isfile(mp3_file):
                return {"ok": True, "file": os.path.basename(mp3_file)}
            if rc == -9:
                return {"ok": False, "error": "Timeout (>10min)"}
            e = ferr.strip().split("\n")[-1] if ferr.strip() else "ffmpeg error"
            return {"ok": False, "error": e[:200]}
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def convert_wx(self, url, decode_key, fmt, quality, title, progress):
        """Download an encrypted 视频号 video, XOR-decrypt its first 128 KB with
        the ISAAC64 keystream derived from decode_key, then finalize to the
        requested format using the same pipeline as YouTube/TikTok."""
        try:
            base_name = self._safe_name(title) or ("wx_" + str(decode_key)[:12])
            tmp_file = os.path.join(self.download_dir, base_name + "_wxtmp.mp4")
            progress(phase="download", percent=0)
            err = self._download_url_tmp(url, tmp_file, progress)
            if err:
                return {"ok": False, "error": err}

            # Decrypt the encrypted header in place (first 128 KB), keep the rest.
            with open(tmp_file, "r+b") as f:
                head = bytearray(f.read(WX_KEYSTREAM_SIZE))
                wx_decrypt_head(head, decode_key)
                f.seek(0)
                f.write(head)

            if bytes(head[4:8]) != b"ftyp":
                try:
                    os.remove(tmp_file)
                except OSError:
                    pass
                return {"ok": False,
                        "error": "decodeKey invalide (signature MP4 'ftyp' absente)"}

            if fmt in ("avi", "avi169"):
                return self._encode_avi(tmp_file, base_name,
                                        fmt == "avi169", quality, progress)
            if fmt == "mp3":
                return self._finalize_mp3_from_file(tmp_file, base_name, progress)
            return self._finalize_mp4(tmp_file, base_name, progress)
        except Exception as e:
            return {"ok": False, "error": str(e)[:200]}

    def wx_resolve(self, short_uri):
        """Resolve a /sph/<code> share link to public metadata (cover, title,
        author) via the finder-preview API. No auth: this never yields the
        video URL or decodeKey (WeChat withholds them), it only prefills the UI."""
        try:
            payload = json.dumps({"baseReq": {"generalToken": ""},
                                  "shortUri": short_uri}).encode()
            req = urllib.request.Request(
                "https://channels.weixin.qq.com/finder-preview/api/feed/get_feed_info",
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": self._WX_UA,
                    "Origin": "https://channels.weixin.qq.com",
                    "Referer": ("https://channels.weixin.qq.com/finder-preview/"
                                "pages/sph?id=" + short_uri),
                })
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read())
            d = data.get("data", {}) or {}
            fi = d.get("feedInfo", {}) or {}
            ai = d.get("authorInfo", {}) or {}
            desc = (fi.get("description") or "").split("\n")[0].strip()
            return {"ok": True, "title": desc[:80],
                    "cover": fi.get("coverUrl", ""),
                    "author": ai.get("nickname", "")}
        except Exception as e:
            return {"ok": False, "error": str(e)[:150]}

    def respond(self, data):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def log_message(self, fmt, *args):
        print(f"  {args[0]}")


def main():
    parser = argparse.ArgumentParser(description="YT-TIKTOK-MP3 — YouTube/TikTok to MP4/MP3/AVI downloader")
    parser.add_argument("-p", "--port", type=int, default=int(os.environ.get("YTMP3_PORT", DEFAULT_PORT)))
    parser.add_argument("-d", "--dir", default=os.environ.get("YTMP3_DIR", DEFAULT_DIR))
    parser.add_argument("--host", default=os.environ.get("YTMP3_HOST", "127.0.0.1"))
    args = parser.parse_args()

    os.makedirs(args.dir, exist_ok=True)
    YTHandler.download_dir = os.path.abspath(args.dir)

    # Threading server: mobile browsers open several parallel connections per
    # download (Range requests); a single-threaded server would serialise them.
    server = http.server.ThreadingHTTPServer((args.host, args.port), YTHandler)
    print(f"\n  YT-TIKTOK-MP3 ready on http://{args.host}:{args.port}")
    print(f"  Download dir: {YTHandler.download_dir}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Bye!")


if __name__ == "__main__":
    main()
