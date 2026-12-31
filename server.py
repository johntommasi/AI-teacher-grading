#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
卷子拍照归档小工具 v2（单文件，免安装）
用法：
    python server.py [端口]
或直接双击打包好的 exe。

启动后自动开本地服务 + 免费公网 HTTPS 隧道（cloudflared 快速隧道，免注册），
终端打印访问地址并弹出二维码，手机扫码即可网页内连拍；
照片自动保存到 photos/<姓名>/01.jpg、02.jpg ...

"""
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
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
PORT = next((int(a) for a in sys.argv[1:] if a.isdigit()), 8000)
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


STATE_DIR = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "PaperScan")


# ---------------- 公网通道（cloudflared 免费快速隧道，免注册） ----------------
def cloudflared_path():
    if getattr(sys, "frozen", False):
        p = os.path.join(getattr(sys, "_MEIPASS", ""), "cloudflared.exe")
        if os.path.isfile(p):
            return p
    p = os.path.join(BASE_DIR, "cloudflared.exe")
    if os.path.isfile(p):
        return p
    return shutil.which("cloudflared")


def _kill_old_tunnel():
    """结束上次残留的隧道进程（窗口被强制关闭时可能留下）。"""
    pid_file = os.path.join(STATE_DIR, "tunnel.pid")
    try:
        with open(pid_file) as f:
            pid = int(f.read().strip())
        os.kill(pid, 9)
    except Exception:
        pass
    try:
        os.remove(pid_file)
    except Exception:
        pass


def _tail_reason(log_path):
    """从隧道日志里提炼一句失败原因（如 HTTP 429 限流），便于终端里直接看懂。"""
    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            txt = f.read()
        m = re.search(r"status (\d{3})", txt)
        if m:
            return "Cloudflare 返回 %s" % m.group(1)
        lines = [l.strip() for l in txt.splitlines() if l.strip()]
        return lines[-1][:90] if lines else ""
    except Exception:
        return ""


def _start_cloudflared(port, timeout=22):
    """主通道：Cloudflare 快速隧道。返回 (进程, 地址, 失败原因)。"""
    exe = cloudflared_path()
    if not exe:
        return None, None, "未找到 cloudflared"
    _kill_old_tunnel()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    log_path = os.path.join(tempfile.gettempdir(), "paperscan_tunnel.log")
    try:
        logf = open(log_path, "wb")
        proc = subprocess.Popen(
            [exe, "tunnel", "--url", "http://127.0.0.1:%d" % port, "--no-autoupdate"],
            stdout=subprocess.DEVNULL, stderr=logf, stdin=subprocess.DEVNULL,
            creationflags=flags)
    except Exception:
        return None, None, "cloudflared 启动失败"
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(os.path.join(STATE_DIR, "tunnel.pid"), "w") as f:
            f.write(str(proc.pid))
    except Exception:
        pass
    deadline = time.time() + timeout
    url = None
    while time.time() < deadline:
        try:
            logf.flush()
            with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                txt = f.read()
            m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", txt)
            if m:
                url = m.group(0)
                break
            if "quick tunnel provisioning failed" in txt:
                break
        except Exception:
            pass
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    try:
        logf.close()
    except Exception:
        pass
    if url:
        return proc, url, ""
    reason = _tail_reason(log_path)
    try:
        proc.terminate()
    except Exception:
        pass
    return None, None, reason


def _start_lhr(port, timeout=20):
    """备用通道：localhost.run（系统自带 ssh，免注册，HTTPS）。返回 (进程, 地址, 失败原因)。"""
    ssh = shutil.which("ssh")
    if not ssh:
        for cand in (r"C://Windows//System32//OpenSSH//ssh.exe", r"C://Program Files//OpenSSH//ssh.exe"):
            if os.path.isfile(cand):
                ssh = cand
                break
    if not ssh:
        return None, None, "系统没有 ssh 客户端"
    _kill_old_tunnel()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    log_path = os.path.join(tempfile.gettempdir(), "paperscan_tunnel_lhr.log")
    try:
        logf = open(log_path, "wb")
        proc = subprocess.Popen(
            [ssh, "-T", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
             "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
             "-o", "ConnectTimeout=8", "-o", "ExitOnForwardFailure=yes",
             "-R", "80:127.0.0.1:%d" % port, "nokey@localhost.run"],
            stdout=logf, stderr=logf, stdin=subprocess.DEVNULL, creationflags=flags)
    except Exception:
        return None, None, "ssh 启动失败"
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(os.path.join(STATE_DIR, "tunnel.pid"), "w") as f:
            f.write(str(proc.pid))
    except Exception:
        pass
    deadline = time.time() + timeout
    url = None
    while time.time() < deadline:
        try:
            logf.flush()
            with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                txt = f.read()
            m = re.search(r"https://[a-z0-9.-]+\.lhr\.life", txt)
            if m:
                url = m.group(0)
                break
        except Exception:
            pass
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    try:
        logf.close()
    except Exception:
        pass
    if url:
        return proc, url, ""
    reason = _tail_reason(log_path)
    try:
        proc.terminate()
    except Exception:
        pass
    return None, None, reason


def named_tunnel_cfg():
    """固定域名通道配置：环境变量或程序目录下 tunnel.json（{"token":"...","hostname":"data789.ccwu.cc"}）。"""
    tok = os.environ.get("PAPERSCAN_TUNNEL_TOKEN")
    host = os.environ.get("PAPERSCAN_HOSTNAME")
    p = os.path.join(BASE_DIR, "tunnel.json")
    if os.path.isfile(p):
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            tok = tok or d.get("token")
            host = host or d.get("hostname")
        except Exception:
            pass
    if tok and host:
        return tok.strip(), host.strip().lower()
    return None, None


def _start_named(port, token, hostname, timeout=25):
    """固定域名通道：cloudflared 命名隧道（token 方式，路由在 Cloudflare 后台配好）。
    返回 (进程, 固定地址, 失败原因)。"""
    exe = cloudflared_path()
    if not exe:
        return None, None, "未找到 cloudflared"
    _kill_old_tunnel()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    log_path = os.path.join(tempfile.gettempdir(), "paperscan_named.log")
    try:
        logf = open(log_path, "wb")
        proc = subprocess.Popen(
            [exe, "tunnel", "--no-autoupdate", "run", "--token", token],
            stdout=subprocess.DEVNULL, stderr=logf, stdin=subprocess.DEVNULL,
            creationflags=flags)
    except Exception:
        return None, None, "cloudflared 启动失败"
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(os.path.join(STATE_DIR, "tunnel.pid"), "w") as f:
            f.write(str(proc.pid))
    except Exception:
        pass
    deadline = time.time() + timeout
    ok = False
    while time.time() < deadline:
        try:
            logf.flush()
            with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
                txt = f.read()
            if "Registered tunnel connection" in txt:
                ok = True
                break
        except Exception:
            pass
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    try:
        logf.close()
    except Exception:
        pass
    if ok:
        return proc, "https://" + hostname, ""
    reason = _tail_reason(log_path)
    try:
        proc.terminate()
    except Exception:
        pass
    return None, None, reason


def start_tunnel(port, timeout=22):
    """建立公网通道：配了固定域名(tunnel.json)优先用它；否则 Cloudflare 快速隧道，
    失败（如被 429 限流）自动切 localhost.run 备用通道。返回 (进程, 公网 https 地址)。"""
    tok, host = named_tunnel_cfg()
    if tok:
        print("  [公网通道] 固定域名 %s ..." % host, flush=True)
        proc, url, reason = _start_named(port, tok, host)
        if url:
            return proc, url
        print("  [固定域名] 失败%s，改用临时地址..." % ("（%s）" % reason if reason else ""), flush=True)
    proc, url, reason = _start_cloudflared(port, timeout)
    if url:
        return proc, url
    print("  [公网通道] Cloudflare 暂不可用%s，切换备用通道（localhost.run）..." % ("（%s）" % reason if reason else ""), flush=True)
    proc, url, reason2 = _start_lhr(port, 20)
    if url:
        print("  [公网通道] 备用通道已建立（localhost.run）", flush=True)
        return proc, url
    if reason2:
        print("  [备用通道] 失败：%s" % reason2, flush=True)
    return None, None


QR_TARGET = ""  # 当前访问地址，供 /qr 扫码页使用
QR_FIXED = False  # 是否固定域名（决定扫码页底部提示语）


def qr_page_html(url, fixed=False):
    """生成扫码页 HTML（内嵌 SVG 二维码）；失败返回 None。"""
    try:
        import qrcode
        import qrcode.image.svg
        img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=2)
        svg = img.to_string()
        if isinstance(svg, bytes):
            svg = svg.decode("utf-8")
        svg = svg.replace("<svg ", "<svg style='width:100%;height:100%' ", 1)
        return (
            "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>手机扫码进入</title></head>"
            "<body style='margin:0;display:flex;flex-direction:column;align-items:center;justify-content:center;"
            "min-height:100vh;font-family:\"Microsoft YaHei\",sans-serif;background:#f4f6f8'>"
            "<div style='font-size:24px;color:#0f766e;font-weight:700;margin-bottom:4px'>手机扫码，打开拍照页</div>"
            "<div style='font-size:14px;color:#6b7683;margin-bottom:18px'>用手机相机或微信扫一扫，即可开始拍照</div>"
            "<div style='width:320px;height:320px;background:#fff;padding:10px;border-radius:16px;"
            "box-shadow:0 2px 12px rgba(0,0,0,.08)'>" + svg + "</div>"
            "<div style='margin-top:16px;font-size:12px;color:#98a2b3;word-break:break-all;max-width:420px;"
            "text-align:center'>" + url + "</div>"
            + ("<div style='margin-top:10px;font-size:13px;color:#178a52'>地址固定不变，可添加到手机主屏，下次直接打开</div>"
               if fixed else
               "<div style='margin-top:10px;font-size:13px;color:#d64545'>每次重启程序地址会变，请重新扫码</div>")
            + "</body></html>")
    except Exception as e:
        print("  [二维码生成失败] %s" % e)
        return None


def show_qr(url, fixed=False):
    """打开本地 HTTP 扫码页（http://127.0.0.1:端口/qr），避免 file:// 在部分浏览器下卡加载。"""
    global QR_TARGET, QR_FIXED
    QR_TARGET = url
    QR_FIXED = bool(fixed)
    if os.environ.get("PAPERSCAN_NO_QR"):
        return
    try:
        webbrowser.open("http://127.0.0.1:%d/qr" % PORT)
    except Exception as e:
        print("  [扫码页打开失败] %s（可手动浏览器打开 http://127.0.0.1:%d/qr）" % (e, PORT))


def print_terminal_qr(url):
    """在终端直接打印二维码（半块字符），手机可对着屏幕扫。"""
    try:
        import qrcode
        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.make(fit=True)
        qr.print_ascii(invert=True)
    except Exception as e:
        print("  [终端二维码绘制失败] %s" % e)


PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, user-scalable=no">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="theme-color" content="#0b0f14">
<title>卷子拍照归档</title>
<style>
  :root {
    --bg: #f4f6f8; --card: #ffffff; --ink: #17202a; --muted: #6b7683;
    --brand: #0f766e; --brand-dark: #0b5d57; --brand-soft: #e7f4f2;
    --line: #e4e8ec; --err: #d64545;
  }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: var(--bg); color: var(--ink); touch-action: manipulation;
  }
  body.live-on { background: #000; overflow: hidden; position: fixed; inset: 0; }
  .app { width: 100%; max-width: 520px; margin: 0 auto; padding: 22px 16px calc(28px + env(safe-area-inset-bottom)); }
  body.live-on .app { max-width: none; margin: 0; padding: 0; }
  header { margin-bottom: 18px; }
  body.live-on header { display: none; }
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
    border: 0; border-radius: 12px; font-size: 17px; font-weight: 600;
    cursor: pointer; transition: transform .06s, background .15s; user-select: none;
  }
  .btn:active { transform: scale(.985); }
  .btn.primary { background: var(--brand); color: #fff; }
  .btn.primary:active { background: var(--brand-dark); }
  .btn.ghost { background: var(--brand-soft); color: var(--brand-dark); }
  #startBtn { width: 100%; height: 52px; margin-top: 14px; }
  .btn.big { height: 84px; font-size: 21px; border-radius: 18px; flex: 1; letter-spacing: 2px; }
  .btn.ghost.side { width: 108px; height: 84px; border-radius: 18px; font-size: 15px; flex: 0 0 auto; }

  /* ---- 顶部信息（两种模式共用同一组节点） ---- */
  .topbar { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
  .who { display: flex; align-items: baseline; gap: 8px; min-width: 0; }
  .who-label { font-size: 13px; color: var(--muted); white-space: nowrap; }
  .who strong { font-size: 20px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .top-right { display: flex; align-items: center; gap: 10px; flex: 0 0 auto; }
  .count { font-size: 13px; color: var(--muted); white-space: nowrap; }
  .count span { color: var(--brand-dark); font-weight: 700; font-size: 15px; }
  .count .fail { color: var(--err); font-weight: 600; font-size: 13px; }
  .pill {
    background: var(--brand-soft); color: var(--brand-dark); border: 0; border-radius: 999px;
    padding: 8px 14px; font-size: 14px; font-weight: 600; cursor: pointer;
  }
  .thumbs { display: flex; gap: 8px; overflow-x: auto; padding: 12px 0 2px; min-height: 4px; }
  .thumb { position: relative; width: 62px; height: 62px; flex: 0 0 auto; }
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
    justify-content: center; font-size: 11px; color: #fff; text-shadow: 0 1px 2px rgba(0,0,0,.7);
  }
  .thumb.failed img { border-color: var(--err); opacity: .55; }
  .thumb.failed::after {
    content: "失败 点此重试"; position: absolute; inset: 0; display: flex; align-items: center;
    justify-content: center; text-align: center; padding: 2px; font-size: 10px; line-height: 1.3;
    color: #fff; background: rgba(214, 69, 69, .78); border-radius: 10px;
  }
  .hint { margin: 12px 0 0; font-size: 13px; color: var(--muted); text-align: center; min-height: 18px; transition: opacity .5s; }
  .hint.err { color: var(--err); }
  .hint.fade { opacity: 0; }

  /* ---- 全屏实拍模式 ---- */
  #shootPanel { background: var(--card); border: 1px solid var(--line); border-radius: 16px; padding: 18px; }
  body.live-on #shootPanel {
    position: fixed; inset: 0; z-index: 100; background: #000;
    border: 0; border-radius: 0; padding: 0; overflow: hidden;
  }
  body.live-on .topbar {
    position: absolute; top: 0; left: 0; right: 0; z-index: 12;
    padding: calc(12px + env(safe-area-inset-top)) 14px 28px;
    background: linear-gradient(to bottom, rgba(0, 0, 0, .62), rgba(0, 0, 0, 0));
    color: #fff;
  }
  body.live-on .who-label, body.live-on .count { color: rgba(255, 255, 255, .82); }
  body.live-on .who strong { color: #fff; }
  body.live-on .count span { color: #fff; }
  body.live-on .count .fail { color: #ff9a9a; }
  body.live-on .pill {
    background: rgba(0, 0, 0, .42); color: #fff; border: 1px solid rgba(255, 255, 255, .38);
    backdrop-filter: blur(6px); -webkit-backdrop-filter: blur(6px);
  }
  body.live-on .thumbs {
    position: absolute; left: 0; right: 0; bottom: calc(170px + env(safe-area-inset-bottom));
    z-index: 12; padding: 0 14px; margin: 0;
  }
  body.live-on .thumbs:empty { display: none; }
  body.live-on .thumb img { border-color: rgba(255, 255, 255, .35); background: rgba(255, 255, 255, .12); }

  #liveWrap { position: absolute; inset: 0; z-index: 1; }
  .stage { position: absolute; inset: 0; background: #000; overflow: hidden; }
  .stage video { width: 100%; height: 100%; object-fit: contain; display: block; }
  body.live-fit .stage video { object-fit: cover; }
  .stage .flash {
    position: absolute; inset: 0; background: #fff; opacity: 0; pointer-events: none;
    transition: opacity .09s;
  }
  .stage .flash.on { opacity: .8; }
  body.live-on .hint {
    position: absolute; left: 0; right: 0; bottom: calc(134px + env(safe-area-inset-bottom));
    z-index: 12; margin: 0; padding: 0 16px; color: rgba(255, 255, 255, .92);
    font-size: 13px; text-shadow: 0 1px 3px rgba(0, 0, 0, .8); pointer-events: none;
  }
  body.live-on .hint.err { color: #ffb3b3; }
  body.live-on .bar {
    position: absolute; left: 0; right: 0; bottom: 0; z-index: 13;
    display: flex; align-items: center; justify-content: space-between;
    padding: 0 30px calc(24px + env(safe-area-inset-bottom));
  }
  .shutter {
    width: 84px; height: 84px; border-radius: 50%; background: #fff; cursor: pointer;
    border: 5px solid rgba(255, 255, 255, .5);
    box-shadow: 0 0 0 4px rgba(0, 0, 0, .3), 0 6px 18px rgba(0, 0, 0, .45);
    flex: 0 0 auto; padding: 0; transition: transform .06s;
  }
  .shutter:active { transform: scale(.92); }
  .shutter:disabled { opacity: .55; }
  .round {
    width: 64px; height: 64px; border-radius: 50%; background: rgba(0, 0, 0, .42); color: #fff;
    border: 1px solid rgba(255, 255, 255, .42); font-size: 13px; line-height: 1.15;
    display: flex; align-items: center; justify-content: center; text-align: center;
    backdrop-filter: blur(8px); -webkit-backdrop-filter: blur(8px); flex: 0 0 auto;
    padding: 0; cursor: pointer;
  }
  .round:active { background: rgba(0, 0, 0, .62); }

  /* ---- 回退模式（无 HTTPS / 无相机权限） ---- */
  .bar.snap { display: flex; gap: 10px; margin-top: 12px; }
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

  <section id="shootPanel" class="hidden">
    <div class="topbar">
      <div class="who">
        <span class="who-label">正在拍</span>
        <strong id="whoName">—</strong>
      </div>
      <div class="top-right">
        <div class="count"><span id="countNum">0</span> 张<span id="failInfo" class="fail"></span></div>
        <button id="switchBtn" class="pill">下一位</button>
      </div>
    </div>
    <div class="thumbs" id="thumbs"></div>

    <div id="liveWrap" class="hidden">
      <div class="stage">
        <video id="video" autoplay playsinline muted></video>
        <div id="flash" class="flash"></div>
      </div>
      <p class="hint" id="hint">正在准备相机…</p>
      <div class="bar">
        <button id="albumBtnLive" class="round">相册</button>
        <button id="shotBtn" class="shutter" aria-label="拍一张"></button>
        <button id="sysCamBtn" class="round">系统<br>相机</button>
      </div>
    </div>

    <div id="snapWrap" class="hidden">
      <p class="hint" id="hint2">拍完一张会自动上传，可连续拍多张</p>
      <div class="bar snap">
        <button id="cameraBtn" class="btn primary big">拍照</button>
        <button id="albumBtnSnap" class="btn ghost side">从相册选</button>
      </div>
    </div>
  </section>
</div>

<input id="cameraInput" type="file" accept="image/*" capture="environment" hidden>
<input id="albumInput" type="file" accept="image/*" multiple hidden>

<script>
(function () {
  var $ = function (id) { return document.getElementById(id); };
  var MAX_SIDE = 2400;
  var JPEG_Q = 0.88;
  var currentName = '';
  var nextOrder = 1;
  var nextReady = Promise.resolve();
  var items = [];
  var liveStream = null;
  var liveW = 0;
  var liveH = 0;
  var liveStarting = null;
  var shotChain = Promise.resolve();
  var hintTimer = null;

  function setHint(msg, isErr) {
    ['hint', 'hint2'].forEach(function (id) {
      var el = $(id);
      if (!el) return;
      el.textContent = msg;
      el.classList.toggle('err', !!isErr);
      el.classList.remove('fade');
    });
    clearTimeout(hintTimer);
    if (!isErr) {
      hintTimer = setTimeout(function () {
        ['hint', 'hint2'].forEach(function (id) {
          var el = $(id);
          if (el) el.classList.add('fade');
        });
      }, 2800);
    }
  }

  function refreshCount() {
    var done = 0, failed = 0;
    for (var i = 0; i < items.length; i++) {
      if (items[i].status === 'done') done++;
      else if (items[i].status === 'failed') failed++;
    }
    $('countNum').textContent = done;
    $('failInfo').textContent = failed ? ' · 失败 ' + failed + ' 张' : '';
  }

  function canLive() {
    return !!(window.isSecureContext && navigator.mediaDevices && navigator.mediaDevices.getUserMedia);
  }

  function stopLive() {
    if (liveStream) {
      try { liveStream.getTracks().forEach(function (t) { t.stop(); }); } catch (e) {}
    }
    liveStream = null;
    liveW = 0;
    liveH = 0;
    try { $('video').srcObject = null; } catch (e) {}
  }

  function ensureLive() {
    if (liveStream) return Promise.resolve(true);
    if (!canLive()) return Promise.resolve(false);
    if (liveStarting) return liveStarting;
    var wantPortrait = window.innerHeight >= window.innerWidth;
    var scr = Math.max(1, Math.min(window.innerWidth, window.innerHeight) / Math.max(window.innerWidth, window.innerHeight));
    var env = { facingMode: { ideal: 'environment' } };
    function vc(w, h, ar) {
      var c = { width: { ideal: w }, height: { ideal: h } };
      if (ar) c.aspectRatio = { ideal: ar };
      return { video: Object.assign({}, env, c), audio: false };
    }
    // 按屏幕方向尝试各种分辨率：即使浏览器只给横屏传感器流，也继续试到拿到竖屏流为止
    var tries = wantPortrait ? [
      vc(1080, Math.round(1080 * Math.max(window.innerWidth, window.innerHeight) / Math.max(1, Math.min(window.innerWidth, window.innerHeight))), scr),
      vc(1080, 1920, 9 / 16),
      vc(720, 1280, 9 / 16),
      vc(1080, 1440, 3 / 4),
      vc(1920, 1080),
      vc(1280, 720),
      { video: env, audio: false },
      { video: true, audio: false }
    ] : [
      vc(1920, 1080, 16 / 9),
      vc(1280, 720, 16 / 9),
      vc(1440, 1080, 4 / 3),
      { video: env, audio: false },
      { video: true, audio: false }
    ];
    function readDims(v) {
      return new Promise(function (resolve) {
        var done = false, timer = null;
        function finish() {
          if (done) return;
          done = true;
          clearTimeout(timer);
          v.onloadedmetadata = null;
          resolve({ w: v.videoWidth || 0, h: v.videoHeight || 0 });
        }
        v.onloadedmetadata = finish;
        timer = setTimeout(finish, 1200);
      });
    }
    function attempt(i) {
      if (i >= tries.length) return Promise.resolve(false);
      return navigator.mediaDevices.getUserMedia(tries[i]).then(function (s) {
        var v = $('video');
        v.srcObject = s;
        var p = v.play();
        if (p && p.catch) p.catch(function () {});
        return readDims(v).then(function (d) {
          var gotPortrait = d.h > d.w && d.h > 0;
          if (d.w > 0 && gotPortrait !== wantPortrait && i + 1 < tries.length) {
            try { s.getTracks().forEach(function (t) { t.stop(); }); } catch (e) {}
            return attempt(i + 1);
          }
          liveStream = s;
          liveW = d.w;
          liveH = d.h;
          return true;
        });
      }).catch(function () {
        return attempt(i + 1);
      });
    }
    liveStarting = attempt(0).then(function (ok) {
      liveStarting = null;
      return ok;
    }).catch(function () {
      liveStarting = null;
      return false;
    });
    return liveStarting;
  }

  function liveInfo() {
    if (liveW && liveH) return liveW + '×' + liveH;
    try {
      var t = liveStream && liveStream.getVideoTracks()[0];
      var s = t && t.getSettings ? t.getSettings() : null;
      if (s && s.width) return s.width + '×' + s.height;
    } catch (e) {}
    return '';
  }

  function applyMode(live) {
    document.body.classList.toggle('live-on', !!live);
    if (live) {
      $('liveWrap').classList.remove('hidden');
      $('snapWrap').classList.add('hidden');
      var gotPortrait = liveH > liveW;
      document.body.classList.toggle('live-fit', (gotPortrait === (window.innerHeight >= window.innerWidth)));
      var info = liveInfo();
      setHint('已就绪' + (info ? '（' + info + '）' : '') + '：点白色圆钮或画面即拍，无需确认，可连续拍');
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
        if (maxSide <= MAX_SIDE && file.size <= 600 * 1024) {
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
          resolve(blob || file);
        }, 'image/jpeg', JPEG_Q);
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

  function canvasFrame(v) {
    return new Promise(function (resolve) {
      if (!v.videoWidth) { resolve(null); return; }
      var maxSide = Math.max(v.videoWidth, v.videoHeight);
      var scale = Math.min(1, MAX_SIDE / maxSide);
      var canvas = document.createElement('canvas');
      canvas.width = Math.max(1, Math.round(v.videoWidth * scale));
      canvas.height = Math.max(1, Math.round(v.videoHeight * scale));
      var ctx = canvas.getContext('2d');
      ctx.fillStyle = '#fff';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(v, 0, 0, canvas.width, canvas.height);
      canvas.toBlob(function (blob) { resolve(blob || null); }, 'image/jpeg', JPEG_Q);
    });
  }

  // 取一帧：优先 ImageCapture.takePhoto（原图清晰度），不支持时退回 canvas 抓帧
  function grabFrame() {
    var v = $('video');
    var track = liveStream && liveStream.getVideoTracks()[0];
    if (window.ImageCapture && track && track.readyState === 'live') {
      try {
        var ic = new ImageCapture(track);
        if (ic && ic.takePhoto) {
          return ic.takePhoto().then(function (blob) {
            return compress(blob);
          }).catch(function () {
            return canvasFrame(v);
          });
        }
      } catch (e) {}
    }
    return canvasFrame(v);
  }

  function shoot() {
    if (!currentName) return;
    var name = currentName;
    nextReady.then(function () {
      if (currentName !== name) return;
      var order = nextOrder++;
      flash();
      shotChain = shotChain.then(function () {
        if (currentName !== name) return;
        return grabFrame().then(function (blob) {
          if (blob) createItem(blob, name, order, true);
        });
      }).catch(function () {});
    });
  }

  function start(name) {
    name = (name || '').trim();
    if (!name) { $('nameInput').focus(); return; }
    currentName = name;
    nextOrder = 1;
    items = [];
    shotChain = Promise.resolve();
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
        if (currentName === name) nextOrder = d.next || 1;
      })
      .catch(function () {});
    ensureLive().then(function (ok) {
      if (currentName !== name) return;
      applyMode(ok);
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
    // 系统相机回来 / 相册选图后，若实拍流已停掉就重新拉起
    if (!liveStream && canLive()) {
      ensureLive().then(function (ok) {
        if (currentName && ok && currentName === name) applyMode(true);
      });
    }
  }

  $('startBtn').onclick = function () { start($('nameInput').value); };
  $('nameInput').addEventListener('keydown', function (e) {
    if (e.key === 'Enter') start($('nameInput').value);
  });
  $('switchBtn').onclick = function () {
    currentName = '';
    document.body.classList.remove('live-on');
    $('nameInput').value = '';
    $('namePanel').classList.remove('hidden');
    $('shootPanel').classList.add('hidden');
    $('nameInput').focus();
    window.scrollTo(0, 0);
  };
  $('cameraBtn').onclick = function () { $('cameraInput').click(); };
  $('albumBtnSnap').onclick = function () { $('albumInput').click(); };
  $('albumBtnLive').onclick = function () { $('albumInput').click(); };
  $('sysCamBtn').onclick = function () {
    stopLive();                       // 先释放相机，避免与系统相机冲突
    $('cameraInput').click();
  };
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
  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'visible' && currentName && canLive() && !liveStream) {
      ensureLive().then(function (ok) {
        if (currentName && ok) applyMode(true);
        else if (currentName) applyMode(false);
      });
    }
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
        elif path == "/qr":
            url = QR_TARGET or ("http://127.0.0.1:%d" % PORT)
            html = qr_page_html(url, QR_FIXED)
            if html is None:
                html = ("<!doctype html><meta charset='utf-8'><title>手机扫码进入</title>"
                        "<body style='font-family:sans-serif;padding:24px'><h3>请用手机访问下面的地址：</h3>"
                        "<p style='word-break:break-all'>%s</p></body>" % url)
            self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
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
    global PORT
    pos = [a for a in sys.argv[1:] if not a.startswith("-")]
    if pos:
        try:
            PORT = int(pos[0])
        except ValueError:
            pass
    os.makedirs(PHOTO_DIR, exist_ok=True)

    try:
        server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError as e:
        print("启动失败：端口 %d 被占用或不可用（%s）" % (PORT, e))
        print("可以换个端口：卷子拍照.exe 8001")
        if getattr(sys, "frozen", False):
            input("按回车退出...")
        sys.exit(1)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    print("=" * 56, flush=True)
    print("  卷子拍照归档 已启动", flush=True)

    # 首选 Tailscale 内网 HTTPS 直连（速度快；已用第一版方式恢复）
    ts_exe_path = ts_exe()
    ts_ip = tailscale_ip(ts_exe_path)
    ts_dns = tailscale_dns(ts_exe_path)
    cert_path, key_path = None, None
    if ts_exe_path and ts_dns:
        print("  正在准备 Tailscale HTTPS 通道...", flush=True)
        cert_path, key_path = ensure_cert(ts_exe_path, ts_dns)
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

    proc = None
    url = None
    if https_port and ts_dns:
        url = "https://%s:%d" % (ts_dns, https_port)
        print("  手机访问（Tailscale 直连，速度快）：%s" % url, flush=True)
        print("  手机需登录同一 Tailscale 账号", flush=True)
        print_terminal_qr(url)
    else:
        if ts_exe_path is None:
            print("  [未检测到 Tailscale] 改用公网通道...", flush=True)
        elif not ts_dns:
            print("  [Tailscale 未登录] 改用公网通道...", flush=True)
        else:
            print("  [未获取到 Tailscale HTTPS 证书] 可在管理台开启 DNS → HTTPS Certificates 后重试", flush=True)
            print("  暂时改用公网通道...", flush=True)
        print("  正在建立公网通道（约 10 秒）...", flush=True)
        proc, url = start_tunnel(PORT)
        if url:
            print("  手机访问（扫码或输入）：%s" % url, flush=True)
            print_terminal_qr(url)
        else:
            lan_url = "http://%s:%d" % (lan_ip(), PORT)
            print("  [公网通道建立失败] 手机需与电脑在同一 WiFi，访问：%s" % lan_url, flush=True)
            print_terminal_qr(lan_url)
    if ts_ip and url and not url.startswith("http://" + ts_ip):
        print("  Tailscale HTTP 备用：http://%s:%d" % (ts_ip, PORT), flush=True)
    print("  本机访问：http://127.0.0.1:%d" % PORT, flush=True)
    print("  照片保存到：%s" % PHOTO_DIR, flush=True)
    print("  关闭本窗口即停止服务", flush=True)
    print("=" * 56, flush=True)
    if url:
        _host = named_tunnel_cfg()[1] or ""
        show_qr(url, fixed=bool(https_port or (_host and _host in url)))
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        if proc:
            try:
                proc.terminate()
            except Exception:
                pass
        if https_srv:
            try:
                https_srv.shutdown()
                https_srv.server_close()
            except Exception:
                pass
        try:
            server.server_close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
