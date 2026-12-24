#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
卷子拍照归档小工具（零依赖，单文件）
用法：
    python server.py [端口]
或直接双击打包好的 exe。
手机与电脑都开着 Tailscale，手机浏览器打开终端里打印的地址：
  - https://<机器名>.ts.net:8443  网页内连拍（点一下拍一张，不弹确认）
  - http://100.x.x.x:8000         备用（系统相机逐张拍）
照片自动保存到 photos/<姓名>/01.jpg、02.jpg ...
"""
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

PHOTO_DIR = os.path.join(BASE_DIR, "photos")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
MAX_BYTES = 30 * 1024 * 1024
LOCK = threading.Lock()

EXT_BY_TYPE = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/heif": ".heif",
}


def safe_name(raw):
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", raw or "").strip(" .")
    return name[:40] or "未命名"


def next_index(folder):
    """返回该文件夹下一个可用序号（不创建文件夹）。"""
    if not os.path.isdir(folder):
        return 1
    nums = []
    for f in os.listdir(folder):
        m = re.match(r"^(\d+)\.", f)
        if m:
            nums.append(int(m.group(1)))
    return max(nums, default=0) + 1


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def ts_exe():
    candidates = ["tailscale"]
    if sys.platform == "win32":
        candidates.append(r"C:\Program Files\Tailscale\tailscale.exe")
        candidates.append(r"C:\Program Files (x86)\Tailscale\tailscale.exe")
    for exe in candidates:
        try:
            subprocess.check_output([exe, "version"], stderr=subprocess.DEVNULL, timeout=3)
            return exe
        except Exception:
            continue
    return None


def tailscale_ip(exe):
    if not exe:
        return None
    try:
        out = subprocess.check_output([exe, "ip", "-4"], stderr=subprocess.DEVNULL, timeout=4)
        lines = out.decode("utf-8", "ignore").strip().splitlines()
        if lines and lines[0].strip():
            return lines[0].strip()
    except Exception:
        pass
    return None


def tailscale_dns(exe):
    if not exe:
        return None
    try:
        out = subprocess.check_output([exe, "status", "--json"], stderr=subprocess.DEVNULL, timeout=5)
        d = json.loads(out.decode("utf-8", "ignore"))
        dns = ((d.get("Self") or {}).get("DNSName") or "").rstrip(".")
        return dns or None
    except Exception:
        return None


def ensure_cert(exe, dns):
    """尝试用 tailscale cert 获取 Let's Encrypt 证书；失败返回 (None, None)。"""
    if not exe or not dns:
        return None, None
    cert_dir = os.path.join(BASE_DIR, "certs")
    cert_path = os.path.join(cert_dir, dns + ".crt")
    key_path = os.path.join(cert_dir, dns + ".key")
    fresh = False
    if os.path.isfile(cert_path) and os.path.isfile(key_path):
        fresh = (time.time() - os.path.getmtime(cert_path)) < 60 * 24 * 3600
    if not fresh:
        os.makedirs(cert_dir, exist_ok=True)
        try:
            subprocess.check_output(
                [exe, "cert", "--cert-file", cert_path, "--key-file", key_path, dns],
                stderr=subprocess.STDOUT, timeout=30)
        except Exception:
            return None, None
    if os.path.isfile(cert_path) and os.path.isfile(key_path):
        return cert_path, key_path
    return None, None


PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="theme-color" content="#0f766e">
<title>卷子拍照归档</title>
<style>
  :root {
    --bg: #f4f6f8; --card: #ffffff; --ink: #17202a; --muted: #6b7683;
    --brand: #0f766e; --brand-dark: #0b5d57; --brand-soft: #e7f4f2;
    --line: #e4e8ec; --err: #d64545;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { margin: 0; min-height: 100%; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: var(--bg); color: var(--ink); display: flex; justify-content: center;
  }
  .app { width: 100%; max-width: 520px; padding: 22px 16px calc(28px + env(safe-area-inset-bottom)); }
  header { margin-bottom: 18px; }
  h1 { font-size: 21px; margin: 0 0 4px; letter-spacing: .5px; }
  .sub { margin: 0; color: var(--muted); font-size: 13px; line-height: 1.5; }
  .card {
    background: var(--card); border: 1px solid var(--line); border-radius: 16px;
    padding: 18px; box-shadow: 0 1px 2px rgba(16, 24, 40, .04);
  }
  .hidden { display: none !important; }
  label { display: block; font-size: 14px; color: var(--muted); margin-bottom: 8px; }
  input[type=text] {
    width: 100%; height: 52px; padding: 0 14px; font-size: 18px; color: var(--ink);
    border: 1.5px solid var(--line); border-radius: 12px; outline: none; background: #fff;
    transition: border-color .15s;
  }
  input[type=text]:focus { border-color: var(--brand); }
  .btn {
    width: 100%; height: 52px; border: 0; border-radius: 12px; font-size: 17px; font-weight: 600;
    cursor: pointer; transition: transform .06s, background .15s; user-select: none;
  }
  .btn:active { transform: scale(.985); }
  .btn.primary { background: var(--brand); color: #fff; }
  .btn.primary:active { background: var(--brand-dark); }
  .btn.ghost { background: var(--brand-soft); color: var(--brand-dark); }
  #startBtn { margin-top: 14px; }
  .who { display: flex; align-items: center; gap: 10px; }
  .who-label { font-size: 13px; color: var(--muted); }
  .who strong { font-size: 20px; flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .link {
    background: none; border: 0; color: var(--brand); font-size: 14px; font-weight: 600;
    padding: 8px 6px; cursor: pointer;
  }
  .count { margin-top: 6px; font-size: 13px; color: var(--muted); }
  .count span { color: var(--brand-dark); font-weight: 700; font-size: 15px; }
  .count .fail { color: var(--err); font-weight: 600; font-size: 13px; }
  .thumbs { display: flex; gap: 8px; overflow-x: auto; padding: 12px 0 2px; min-height: 4px; }
  .thumb {
    position: relative; width: 66px; height: 66px; flex: 0 0 auto;
  }
  .thumb img {
    width: 100%; height: 100%; object-fit: cover; border-radius: 10px;
    border: 1px solid var(--line); background: #eef1f4; display: block;
  }
  .thumb .num {
    position: absolute; left: 3px; top: 3px; background: rgba(0, 0, 0, .58); color: #fff;
    font-size: 10px; padding: 0 4px; border-radius: 4px; line-height: 15px;
  }
  .thumb.uploading img { opacity: .4; }
  .thumb.uploading::after {
    content: "上传中"; position: absolute; inset: 0; display: flex; align-items: center;
    justify-content: center; font-size: 11px; color: var(--brand-dark);
  }
  .thumb.failed img { border-color: var(--err); opacity: .55; }
  .thumb.failed::after {
    content: "失败 点此重试"; position: absolute; inset: 0; display: flex; align-items: center;
    justify-content: center; text-align: center; padding: 2px; font-size: 10px; line-height: 1.3;
    color: #fff; background: rgba(214, 69, 69, .78); border-radius: 10px;
  }
  .stage {
    position: relative; border-radius: 14px; overflow: hidden; background: #0b0f14;
    aspect-ratio: 4 / 3; margin-top: 12px;
  }
  .stage video { width: 100%; height: 100%; object-fit: cover; display: block; }
  .stage .flash {
    position: absolute; inset: 0; background: #fff; opacity: 0; pointer-events: none;
    transition: opacity .09s;
  }
  .stage .flash.on { opacity: .8; }
  #shotBtn { margin-top: 12px; }
  .actions { display: flex; gap: 10px; margin-top: 12px; }
  .btn.big { height: 88px; font-size: 21px; border-radius: 18px; flex: 1; letter-spacing: 2px; }
  .btn.ghost.side { width: 108px; height: 88px; border-radius: 18px; font-size: 15px; flex: 0 0 auto; }
  .hint { margin: 14px 0 0; font-size: 13px; color: var(--muted); text-align: center; min-height: 18px; }
  .hint.err { color: var(--err); }
</style>
</head>
<body>
<div class="app">
  <header>
    <h1>卷子拍照归档</h1>
    <p class="sub">照片自动存到电脑 photos/姓名/ 文件夹，按拍摄顺序编号</p>
  </header>

  <section id="namePanel" class="card">
    <label for="nameInput">学生姓名</label>
    <input id="nameInput" type="text" maxlength="20" placeholder="输入姓名，如 张三" autocomplete="off" enterkeyhint="go">
    <button id="startBtn" class="btn primary">开始拍摄</button>
  </section>

  <section id="shootPanel" class="card hidden">
    <div class="who">
      <span class="who-label">正在拍</span>
      <strong id="whoName">—</strong>
      <button id="switchBtn" class="link">下一位</button>
    </div>
    <div class="count"><span id="countNum">0</span> 张已上传<span id="failInfo" class="fail"></span></div>
    <div class="thumbs" id="thumbs"></div>

    <div id="liveWrap" class="hidden">
      <div class="stage">
        <video id="video" autoplay playsinline muted></video>
        <div id="flash" class="flash"></div>
      </div>
      <button id="shotBtn" class="btn primary big">拍一张</button>
    </div>

    <div id="snapWrap" class="hidden">
      <div class="actions">
        <button id="cameraBtn" class="btn primary big">拍照</button>
        <button id="albumBtn" class="btn ghost side">从相册选</button>
      </div>
    </div>

    <p class="hint" id="hint">拍完一张会自动上传，可连续拍多张</p>
  </section>
</div>

<input id="cameraInput" type="file" accept="image/*" capture="environment" hidden>
<input id="albumInput" type="file" accept="image/*" multiple hidden>

<script>
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var MAX_SIDE = 1800;
  var currentName = '';
  var nextOrder = 1;
  var nextReady = Promise.resolve();
  var items = [];
  var liveStream = null;
  var liveStarting = null;

  function setHint(msg, isErr) {
    var el = $('hint');
    el.textContent = msg;
    el.classList.toggle('err', !!isErr);
  }

  function refreshCount() {
    var done = 0, failed = 0;
    for (var i = 0; i < items.length; i++) {
      if (items[i].status === 'done') done++;
      else if (items[i].status === 'failed') failed++;
    }
    $('countNum').textContent = done;
    $('failInfo').textContent = failed ? '  ·  失败 ' + failed + ' 张' : '';
  }

  function canLive() {
    return !!(window.isSecureContext && navigator.mediaDevices && navigator.mediaDevices.getUserMedia);
  }

  function ensureLive() {
    if (liveStream) return Promise.resolve(true);
    if (!canLive()) return Promise.resolve(false);
    if (liveStarting) return liveStarting;
    liveStarting = navigator.mediaDevices.getUserMedia({
      video: { facingMode: { ideal: 'environment' }, width: { ideal: 1920 }, height: { ideal: 1440 } },
      audio: false
    }).then(function (s) {
      liveStream = s;
      liveStarting = null;
      $('video').srcObject = s;
      var p = $('video').play();
      if (p && p.catch) p.catch(function () {});
      return true;
    }).catch(function () {
      liveStarting = null;
      return false;
    });
    return liveStarting;
  }

  function applyMode(live) {
    if (live) {
      $('liveWrap').classList.remove('hidden');
      $('snapWrap').classList.add('hidden');
      setHint('连拍已就绪：点“拍一张”或点画面直接拍，不弹确认');
    } else {
      $('liveWrap').classList.add('hidden');
      $('snapWrap').classList.remove('hidden');
      setHint(canLive() ? '拍完一张会自动上传，可连续拍多张'
                        : '当前不是 HTTPS 地址，网页内连拍不可用，用系统相机逐张拍');
    }
  }

  function compress(file) {
    return new Promise(function (resolve) {
      var url = URL.createObjectURL(file);
      var img = new Image();
      img.onload = function () {
        var w = img.naturalWidth, h = img.naturalHeight;
        var maxSide = Math.max(w, h);
        if (maxSide <= MAX_SIDE && file.size <= 800 * 1024) {
          URL.revokeObjectURL(url);
          resolve(file);
          return;
        }
        var scale = Math.min(1, MAX_SIDE / maxSide);
        var cw = Math.max(1, Math.round(w * scale));
        var ch = Math.max(1, Math.round(h * scale));
        var canvas = document.createElement('canvas');
        canvas.width = cw;
        canvas.height = ch;
        var ctx = canvas.getContext('2d');
        ctx.fillStyle = '#fff';
        ctx.fillRect(0, 0, cw, ch);
        ctx.drawImage(img, 0, 0, cw, ch);
        canvas.toBlob(function (blob) {
          URL.revokeObjectURL(url);
          resolve(blob && blob.size < file.size ? blob : file);
        }, 'image/jpeg', 0.8);
      };
      img.onerror = function () {
        URL.revokeObjectURL(url);
        resolve(file);
      };
      img.src = url;
    });
  }

  function renderItem(item) {
    item.el.className = 'thumb ' + item.status;
  }

  function processItem(item) {
    item.status = 'uploading';
    renderItem(item);
    refreshCount();
    setHint('上传中…');
    var p = item.blob ? Promise.resolve(item.blob) : compress(item.file).then(function (b) {
      item.blob = b;
      return b;
    });
    p.then(function (blob) {
      var ctrl = new AbortController();
      var timer = setTimeout(function () { ctrl.abort(); }, 25000);
      return fetch('/upload?name=' + encodeURIComponent(item.name) + '&order=' + item.order, {
        method: 'POST',
        headers: { 'Content-Type': blob.type || 'image/jpeg' },
        body: blob,
        signal: ctrl.signal
      }).then(function (res) {
        clearTimeout(timer);
        if (!res.ok) throw new Error('HTTP ' + res.status);
        return res.json();
      }, function (err) {
        clearTimeout(timer);
        throw err;
      });
    }).then(function (data) {
      item.status = 'done';
      item.saved = data.file;
      renderItem(item);
      refreshCount();
      setHint('已保存 ' + data.file + '，继续拍下一张');
      if (navigator.vibrate) navigator.vibrate(25);
    }).catch(function () {
      if (item.attempts < 2) {
        item.attempts++;
        setHint('网络慢，正在重试…');
        setTimeout(function () { processItem(item); }, 1000);
      } else {
        item.status = 'failed';
        renderItem(item);
        refreshCount();
        setHint('有照片上传失败，点红色缩略图重试', true);
      }
    });
  }

  function createItem(source, name, order, precompressed) {
    var el = document.createElement('div');
    el.className = 'thumb uploading';
    var img = document.createElement('img');
    img.alt = name + ' ' + order;
    var preview = URL.createObjectURL(source);
    img.src = preview;
    el.appendChild(img);
    var num = document.createElement('span');
    num.className = 'num';
    num.textContent = String(order);
    el.appendChild(num);
    var item = {
      file: precompressed ? null : source,
      blob: precompressed ? source : null,
      name: name, order: order,
      status: 'uploading', attempts: 0, el: el, preview: preview
    };
    el.onclick = function () {
      if (item.status === 'failed') {
        item.attempts = 0;
        processItem(item);
      }
    };
    items.push(item);
    $('thumbs').appendChild(el);
    refreshCount();
    processItem(item);
  }

  function flash() {
    var f = $('flash');
    f.classList.add('on');
    setTimeout(function () { f.classList.remove('on'); }, 90);
    if (navigator.vibrate) navigator.vibrate(15);
  }

  function shoot() {
    if (!currentName) return;
    var name = currentName;
    nextReady.then(function () {
      if (currentName !== name) return;
      var v = $('video');
      if (!v.videoWidth) return;
      var order = nextOrder++;
      flash();
      var maxSide = Math.max(v.videoWidth, v.videoHeight);
      var scale = Math.min(1, MAX_SIDE / maxSide);
      var canvas = document.createElement('canvas');
      canvas.width = Math.max(1, Math.round(v.videoWidth * scale));
      canvas.height = Math.max(1, Math.round(v.videoHeight * scale));
      var ctx = canvas.getContext('2d');
      ctx.fillStyle = '#fff';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(v, 0, 0, canvas.width, canvas.height);
      canvas.toBlob(function (blob) {
        if (blob) createItem(blob, name, order, true);
      }, 'image/jpeg', 0.8);
    });
  }

  function start(name) {
    name = (name || '').trim();
    if (!name) { $('nameInput').focus(); return; }
    currentName = name;
    nextOrder = 1;
    items = [];
    $('thumbs').innerHTML = '';
    $('whoName').textContent = name;
    $('countNum').textContent = '0';
    $('failInfo').textContent = '';
    $('namePanel').classList.add('hidden');
    $('shootPanel').classList.remove('hidden');
    setHint('正在准备相机…');
    nextReady = fetch('/next?name=' + encodeURIComponent(name))
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (currentName === name) {
          nextOrder = d.next || 1;
        }
      })
      .catch(function () {});
    ensureLive().then(function (ok) {
      if (currentName !== name) return;
      applyMode(ok);
      if (ok) setHint('连拍已就绪：点“拍一张”或点画面直接拍，不弹确认');
    });
  }

  function onPick(files) {
    if (!currentName) return;
    var name = currentName;
    var picked = Array.prototype.slice.call(files);
    if (!picked.length) return;
    nextReady.then(function () {
      for (var i = 0; i < picked.length; i++) {
        createItem(picked[i], name, nextOrder++, false);
      }
    });
  }

  $('startBtn').onclick = function () { start($('nameInput').value); };
  $('nameInput').addEventListener('keydown', function (e) {
    if (e.key === 'Enter') start($('nameInput').value);
  });
  $('switchBtn').onclick = function () {
    currentName = '';
    $('nameInput').value = '';
    $('namePanel').classList.remove('hidden');
    $('shootPanel').classList.add('hidden');
    $('nameInput').focus();
  };
  $('cameraBtn').onclick = function () { $('cameraInput').click(); };
  $('albumBtn').onclick = function () { $('albumInput').click(); };
  $('shotBtn').onclick = shoot;
  $('video').onclick = shoot;
  $('cameraInput').addEventListener('change', function (e) {
    var files = e.target.files;
    e.target.value = '';
    if (files && files.length) onPick(files);
  });
  $('albumInput').addEventListener('change', function (e) {
    var files = e.target.files;
    e.target.value = '';
    if (files && files.length) onPick(files);
  });
})();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PaperScan/1.2"
    timeout = 60

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/next":
            qs = urllib.parse.parse_qs(parsed.query)
            name = safe_name((qs.get("name") or [""])[0])
            folder = os.path.join(PHOTO_DIR, name)
            with LOCK:
                idx = next_index(folder)
                count = 0
                if os.path.isdir(folder):
                    count = len([x for x in os.listdir(folder) if not x.startswith(".")])
            self._json(200, {"ok": True, "next": idx, "count": count})
        else:
            self._send(404, b"not found")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/upload":
            self._send(404, b"not found")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BYTES:
            self._json(400, {"ok": False, "error": "bad size"})
            return
        qs = urllib.parse.parse_qs(parsed.query)
        raw_name = (qs.get("name") or [""])[0]
        name = safe_name(raw_name)
        try:
            data = self.rfile.read(length)
        except Exception:
            self._json(400, {"ok": False, "error": "read failed"})
            return
        if len(data) != length or not data:
            self._json(400, {"ok": False, "error": "incomplete"})
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        ext = EXT_BY_TYPE.get(ctype, ".jpg")
        try:
            order = int((qs.get("order") or ["0"])[0])
        except ValueError:
            order = 0
        with LOCK:
            folder = os.path.join(PHOTO_DIR, name)
            os.makedirs(folder, exist_ok=True)
            if order <= 0:
                order = next_index(folder)
            filename = "%02d%s" % (order, ext)
            with open(os.path.join(folder, filename), "wb") as f:
                f.write(data)
            count = len([x for x in os.listdir(folder) if not x.startswith(".")])
        print("[%s] %s/%s  %.0f KB" % (
            time.strftime("%H:%M:%S"), name, filename, len(data) / 1024.0), flush=True)
        self._json(200, {"ok": True, "name": name, "file": filename, "count": count})


def start_https(cert_path, key_path, port):
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_path, key_path)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def main():
    os.makedirs(PHOTO_DIR, exist_ok=True)
    exe = ts_exe()
    ts_ip = tailscale_ip(exe)
    dns = tailscale_dns(exe)
    cert_path, key_path = ensure_cert(exe, dns)
    https_srv = None
    https_port = None
    if cert_path:
        for p in (8443, 8444):
            try:
                https_srv = start_https(cert_path, key_path, p)
                https_port = p
                break
            except Exception:
                continue
    lan = lan_ip()
    print("=" * 56)
    print("  卷子拍照归档 已启动")
    if https_port and dns:
        print("  手机连拍（HTTPS，推荐）：https://%s:%d" % (dns, https_port))
    if ts_ip:
        print("  手机备用（HTTP）：http://%s:%d" % (ts_ip, PORT))
    else:
        print("  [未检测到 Tailscale] 请先打开并登录 Tailscale")
        print("  临时局域网地址：http://%s:%d" % (lan, PORT))
    print("  本机访问：http://127.0.0.1:%d" % PORT)
    if not https_port:
        print("  [连拍未启用] 没有 HTTPS 证书，手机只能用系统相机逐张拍")
        print("  开启方法：Tailscale 管理台 → DNS → HTTPS Certificates → Enable")
        print("  开启后重启本程序，会自动获取证书并开启连拍")
    print("  照片保存到：%s" % PHOTO_DIR)
    print("  关闭本窗口即停止服务")
    print("=" * 56)
    sys.stdout.flush()
    try:
        server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError as e:
        print("启动失败：端口 %d 被占用或不可用（%s）" % (PORT, e))
        print("可以换个端口：在命令行运行 server.py 8001")
        if getattr(sys, "frozen", False):
            input("按回车退出...")
        sys.exit(1)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
