#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""星智 Cube 电视直播转码服务.

把局域网 HLS 直播流转成 ESP32-S3 能直接处理的格式：
  /video/<id>  -> 4 字节大端长度 + JPEG 帧（设备端解码到 240x240 TFT）
  /audio/<id>  -> 24000 Hz / 单声道 / s16le 裸 PCM（设备端送 I2S）
  /api/channels -> 频道列表 JSON

依赖：Python 3.8+，ffmpeg（系统 PATH 或 imageio-ffmpeg 自带）。
默认监听 0.0.0.0:1906，直播列表来自 http://192.168.6.212:1905/ 。
"""

import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PLAYLIST_URL = os.environ.get("TV_PLAYLIST_URL", "http://192.168.6.212:1905/")
PORT = int(os.environ.get("TV_SERVER_PORT", "1906"))
FPS = int(os.environ.get("TV_FPS", "10"))
WIDTH = int(os.environ.get("TV_WIDTH", "240"))
HEIGHT = int(os.environ.get("TV_HEIGHT", "240"))
QUALITY = int(os.environ.get("TV_JPEG_QUALITY", "8"))  # ffmpeg q:v, 2 最好 31 最差
CACHE_TTL = 60
# ESP32-S3 内部 SRAM 只有 ~130KB 空闲、最大连续块 ~43KB。
# HttpClient::ReadAll() 会按 Content-Length 一次性 reserve，完整频道列表
# （1219 个频道约 283KB）会导致 new 失败 -> std::bad_alloc -> abort 重启。
# 所以给设备的默认列表只返回精简字段并限量；浏览器可用 ?full=1 取完整列表。
MAX_DEVICE_CHANNELS = int(os.environ.get("TV_MAX_DEVICE_CHANNELS", "200"))
# 推流 socket 发送超时（秒）：设备卡住不读时尽快释放连接和 ffmpeg 进程
STREAM_SEND_TIMEOUT = int(os.environ.get("TV_STREAM_SEND_TIMEOUT", "5"))
# ---- 流畅度优化参数 ----
# 视频帧按 FPS 均匀节流发送，避免 ffmpeg 突发输出在设备 HTTP 缓冲里堆积
# （设备端 JPEG 解码 + SPI 刷屏是串行的，突发帧会造成"一串卡顿"）
FRAME_THROTTLE = os.environ.get("TV_FRAME_THROTTLE", "1") != "0"
# ffmpeg 首帧探测参数（单位：微秒 / 字节；变量名 ANALYZE_MS 沿用历史叫法）。
# 实测 800 / 800000 太小：iptv 的 proxy/sztv-* 会报
# "Could not find codec parameters ... unspecified size" 而整路无帧（广东组 203/204/205/207）。
# 3000000 / 3000000 后稳定出帧；ffmpeg 探测到足够信息会提前结束，正常台首帧不会变慢。
ANALYZE_MS = os.environ.get("TV_ANALYZE_MS", "3000000")
PROBE_SIZE = os.environ.get("TV_PROBE_SIZE", "3000000")
# ---- 频道覆盖配置（channel_overrides.json）----
# 把「哪些频道要走 /proxy/ 全代理」和「该频道专用的 ffmpeg 探测参数」从代码挪到
# 配置文件，按频道 id 匹配（/relay/gdtv-43.m3u8 -> gdtv-43）。配置改完按 mtime
# 自动热加载，无需重启容器。背景：iptv 的 /relay/gdtv-* 是「清单直出」，分片为
# 上游 CDN 带签名的绝对外链，ffmpeg 往后追分片会连续 HTTP 403，整组无画面。
CHANNEL_CONFIG_PATH = os.environ.get(
    "TV_CHANNEL_CONFIG",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "channel_overrides.json"),
)
# 总开关：设 0 时忽略配置里的 source_mode，所有源保持播放列表原样（便于对照测试）
RELAY_TO_PROXY = os.environ.get("TV_RELAY_TO_PROXY", "1") == "1"

_channel_overrides = {}            # id -> 该频道的完整参数
_channel_overrides_defaults = {}   # defaults 段
_channel_config_mtime = 0.0
_channel_config_lock = threading.Lock()
# 输入缓冲：吸收 HLS 网络抖动，减少丢帧/马赛克
RTBUF_SIZE = os.environ.get("TV_RTBUF_SIZE", "8M")
# 高版本 ffmpeg 可用 fps_mode passthrough 避免重复帧；默认关闭保证兼容
FPS_MODE_PASSTHROUGH = os.environ.get("TV_FPS_MODE_PASSTHROUGH", "0") == "1"
# 音频输出增益（0.0~1.0）：默认压到 15%，调试时不吵。
# 可用 /api/volume?set=0.3 运行时调整，无需重启容器 / 重新烧录固件。
DEFAULT_AUDIO_VOLUME = float(os.environ.get("TV_AUDIO_VOLUME", "1.0"))

_channel_cache = []
_channel_cache_ts = 0.0
_cache_lock = threading.Lock()
# 运行时统计（用于 /stats 验证实际帧率与连接数）
_stats = {"video_clients": 0, "audio_clients": 0, "frames_sent": 0, "chunks_sent": 0}
_stats_lock = threading.Lock()
# 当前音量增益，运行时可调（新连接建立时读取）
_audio_volume = DEFAULT_AUDIO_VOLUME
_volume_lock = threading.Lock()
# 同一设备 IP 的同类流互斥表：(client_ip, "video"/"audio") -> 记录
# ESP32 硬复位/切台时旧 TCP 连接不会正常挥手，sendall 会先填满内核缓冲才报超时
# （10fps×4.7KB≈47KB/s，可能几十秒才满），再叠加帧节流 sleep，旧流线程迟迟不退出，
# 累积僵尸 ffmpeg。新流建立时：置位旧流取消事件 + 直接终止旧 ffmpeg（读立即 EOF）。
_active_streams = {}
_active_lock = threading.Lock()


def _register_stream(client_ip, kind):
    """登记新流，返回 (本流记录, 旧流记录)。记录含 ev 与 proc 占位。"""
    rec = {"ev": threading.Event(), "proc": [None]}
    key = (client_ip, kind)
    with _active_lock:
        old = _active_streams.get(key)
        _active_streams[key] = rec
    return rec, old


def _evict_old(old):
    if old is None:
        return
    old["ev"].set()
    p = old["proc"][0]
    if p is not None:
        stop_proc(p)  # 让旧流的 stdout 读立即 EOF，线程马上进入 finally 回收


def _unregister_stream(client_ip, kind, rec):
    key = (client_ip, kind)
    with _active_lock:
        if _active_streams.get(key) is rec:
            del _active_streams[key]


def get_audio_volume():
    with _volume_lock:
        return _audio_volume


def set_audio_volume(value):
    global _audio_volume
    value = max(0.0, min(1.0, float(value)))
    with _volume_lock:
        _audio_volume = value
    log("音量调整为 %d%%" % round(value * 100))
    return value


def _stats_add(key, n=1):
    with _stats_lock:
        _stats[key] += n


def _stats_snapshot():
    with _stats_lock:
        return dict(_stats)


def log(msg):
    print("[tv-server] %s" % msg, flush=True)


def find_ffmpeg():
    candidate = os.environ.get("FFMPEG")
    if candidate and os.path.isfile(candidate):
        return candidate
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


FFMPEG = find_ffmpeg()


def _attr(line, key):
    token = key + '="'
    pos = line.find(token)
    if pos < 0:
        return ""
    rest = line[pos + len(token):]
    end = rest.find('"')
    return rest[:end] if end >= 0 else rest


def fetch_channels(force=False):
    global _channel_cache, _channel_cache_ts
    with _cache_lock:
        now = time.time()
        if not force and _channel_cache and now - _channel_cache_ts < CACHE_TTL:
            return _channel_cache
        try:
            with urllib.request.urlopen(PLAYLIST_URL, timeout=6) as resp:
                text = resp.read().decode("utf-8", "replace")
        except Exception as exc:
            log("拉取频道列表失败: %s" % exc)
            if _channel_cache:
                return _channel_cache
            return []

        channels = []
        info = {}
        base = PLAYLIST_URL.rsplit("/", 1)[0] + "/"
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#EXTINF"):
                name = _attr(line, "tvg-name") or _attr(line, "tvg-id")
                if not name and "," in line:
                    name = line.split(",", 1)[1].strip()
                info = {
                    "name": name or ("频道%d" % len(channels)),
                    "group": _attr(line, "group-title"),
                    "logo": _attr(line, "tvg-logo"),
                }
            elif not line.startswith("#"):
                url = urllib.parse.urljoin(base, line)
                if url.startswith("http://") or url.startswith("https://"):
                    channels.append({
                        "id": len(channels),
                        "name": info.get("name", "频道%d" % len(channels)),
                        "group": info.get("group", ""),
                        "logo": info.get("logo", ""),
                        "url": url,
                    })
                info = {}
        _channel_cache = channels
        _channel_cache_ts = now
        log("频道列表已刷新，共 %d 个" % len(channels))
        return channels


def get_channel(channel_id):
    channels = fetch_channels()
    if 0 <= channel_id < len(channels):
        return channels[channel_id]
    return None


def resolve_channel(token):
    """按数字序号或名称模糊匹配频道."""
    channels = fetch_channels()
    token = (token or "").strip()
    if not token:
        return None
    if token.isdigit():
        idx = int(token)
        # 用户习惯从 1 开始数；同时也支持 0
        if idx == 0:
            return channels[0] if channels else None
        if 1 <= idx <= len(channels):
            return channels[idx - 1]
    lowered = token.lower()
    for ch in channels:
        if lowered == ch["name"].lower():
            return ch
    for ch in channels:
        if lowered in ch["name"].lower():
            return ch
    for ch in channels:
        if lowered in (ch["group"] or "").lower():
            return ch
    return None


def popen_ffmpeg(args):
    if not FFMPEG:
        raise RuntimeError("未找到 ffmpeg，请安装后重试")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    return subprocess.Popen(
        [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error"] + args,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
        creationflags=creationflags,
    )


def load_channel_overrides():
    """读取频道覆盖配置；仅当文件 mtime 变化才重新解析，线程安全。

    文件不存在 / 解析失败时返回空配置（或上一次成功加载的配置），
    保证服务在没有配置文件时也能照常启动。
    """
    global _channel_overrides, _channel_overrides_defaults, _channel_config_mtime
    try:
        mtime = os.path.getmtime(CHANNEL_CONFIG_PATH)
    except OSError:
        return {}, {}
    with _channel_config_lock:
        if mtime == _channel_config_mtime:
            return _channel_overrides, _channel_overrides_defaults
        try:
            with open(CHANNEL_CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            defaults = data.get("defaults") or {}
            overrides = {}
            for item in data.get("channels") or []:
                cid = str(item.get("id", "")).strip()
                if cid:
                    overrides[cid] = item
            _channel_overrides = overrides
            _channel_overrides_defaults = defaults
            _channel_config_mtime = mtime
            log("频道覆盖配置已加载: %d 条 (%s)" %
                (len(overrides), os.path.basename(CHANNEL_CONFIG_PATH)))
        except Exception as exc:
            log("频道覆盖配置读取失败，沿用上次配置: %s" % exc)
        return _channel_overrides, _channel_overrides_defaults


def channel_id_from_url(url):
    """播放列表 URL 路径末段去掉扩展名：/relay/gdtv-43.m3u8 -> gdtv-43。"""
    try:
        token = urllib.parse.urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
    except Exception:
        return ""
    for ext in (".m3u8", ".m3u", ".ts", ".flv", ".mp4"):
        if token.lower().endswith(ext):
            return token[:-len(ext)]
    return token


def channel_override(url):
    """按频道 id 查配置，命中时把 defaults 与该频道参数合并后返回；否则 None。"""
    overrides, defaults = load_channel_overrides()
    item = overrides.get(channel_id_from_url(url))
    if not item:
        return None
    merged = dict(defaults)
    merged.update(item)
    return merged


def normalize_source_url(url):
    """按 channel_overrides.json 决定是否把 /relay/ 改走 iptv 的 /proxy/ 全代理。

    配置是唯一来源：只有配了 source_mode=proxy 的频道才重写；
    未命中的频道保持播放列表原 URL。TV_RELAY_TO_PROXY=0 可整体关闭。
    """
    if not RELAY_TO_PROXY or "/relay/" not in url:
        return url
    ov = channel_override(url)
    if ov and str(ov.get("source_mode", "")).lower() == "proxy":
        return url.replace("/relay/", "/proxy/", 1)
    return url


def probe_options(url):
    """返回 (analyzeduration, probesize)：配置命中用频道专用参数，否则用全局环境变量。"""
    ov = channel_override(url)
    an = ov.get("analyzeduration", ANALYZE_MS) if ov else ANALYZE_MS
    pb = ov.get("probesize", PROBE_SIZE) if ov else PROBE_SIZE
    return str(an), str(pb)


def video_cmd(url):
    an, pb = probe_options(url)
    vf = (
        "fps=%d,scale=%d:%d:force_original_aspect_ratio=decrease,"
        "pad=%d:%d:(ow-iw)/2:(oh-ih)/2,setsar=1" % (FPS, WIDTH, HEIGHT, WIDTH, HEIGHT)
    )
    cmd = [
        "-rw_timeout", "15000000", "-analyzeduration", an,
        "-probesize", pb, "-rtbufsize", RTBUF_SIZE,
        "-i", normalize_source_url(url), "-an", "-vf", vf,
        "-c:v", "mjpeg", "-q:v", str(QUALITY),
    ]
    if FPS_MODE_PASSTHROUGH:
        cmd += ["-fps_mode", "passthrough"]
    cmd += ["-threads", "2", "-f", "mjpeg", "pipe:1"]
    return cmd


def audio_cmd(url):
    # volume 滤镜放在最前面压低增益；每次新连接读取当前音量，动态调整即时生效
    af = "volume=%.3f,aresample=async=1:first_pts=0" % get_audio_volume()
    an, pb = probe_options(url)
    return [
        "-rw_timeout", "15000000", "-analyzeduration", an,
        "-probesize", pb, "-rtbufsize", RTBUF_SIZE,
        "-i", normalize_source_url(url), "-vn", "-ac", "1", "-ar", "24000",
        "-af", af, "-c:a", "pcm_s16le",
        "-threads", "1", "-f", "s16le", "pipe:1",
    ]


def iter_jpeg_frames(stdout):
    """从连续 MJPEG 字节流中切出完整 JPEG 帧。"""
    buf = bytearray()
    while True:
        chunk = stdout.read(65536)
        if not chunk:
            break
        buf.extend(chunk)
        while True:
            start = buf.find(b"\xff\xd8")
            if start < 0:
                if len(buf) > 1:
                    del buf[:-1]  # 只保留 1 字节，避免 SOI 被切断
                break
            if start > 0:
                del buf[:start]
            end = buf.find(b"\xff\xd9", 2)
            if end < 0:
                if len(buf) > 4 * 1024 * 1024:
                    buf.clear()
                break
            end += 2
            yield bytes(buf[:end])
            del buf[:end]


def stop_proc(proc):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
    except Exception:
        pass
    try:
        if proc.stdout:
            proc.stdout.close()
    except Exception:
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "XiaoZhiTV/1.0"

    def log_message(self, fmt, *args):
        # 减少刷屏，只记录非 200
        if args and str(args[1]).startswith("200"):
            return
        log("%s - %s" % (self.address_string(), fmt % args))

    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_text(self, text, status=404):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _open_stream(self, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        # 关键：给推流 socket 设发送超时。设备端卡住/切台/掉线时，
        # sendall 会在超时内抛错并进入 finally 回收 ffmpeg，避免连接和进程泄漏。
        try:
            self.connection.settimeout(STREAM_SEND_TIMEOUT)
        except OSError:
            pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/health":
            self._send_json({"ok": True, "ffmpeg": FFMPEG or "", "playlist": PLAYLIST_URL})
            return

        if path == "/stats":
            st = _stats_snapshot()
            st.update({
                "ok": True,
                "fps_target": FPS,
                "frame_throttle": FRAME_THROTTLE,
                "quality": QUALITY,
                "size": "%dx%d" % (WIDTH, HEIGHT),
                "volume": round(get_audio_volume(), 3),
            })
            self._send_json(st)
            return

        if path == "/api/volume":
            # ?set=0.3 设置音量（0.0 静音 ~ 1.0 原音量）；不带参数则查询
            if "set" in query:
                try:
                    set_audio_volume(query["set"][0])
                except (ValueError, TypeError):
                    self._send_error_text("bad volume", 400)
                    return
            v = get_audio_volume()
            self._send_json({"ok": True, "volume": round(v, 3), "percent": round(v * 100)})
            return

        if path == "/api/channel-config":
            # 查看当前生效的频道覆盖配置（含热加载后的内容），便于线上核对
            overrides, defaults = load_channel_overrides()
            self._send_json({
                "ok": True,
                "path": CHANNEL_CONFIG_PATH,
                "enabled": RELAY_TO_PROXY,
                "count": len(overrides),
                "defaults": defaults,
                "channels": list(overrides.values()),
            })
            return

        if path == "/api/channels":
            force = query.get("refresh", ["0"])[0] == "1"
            channels = fetch_channels(force)
            full = query.get("full", ["0"])[0] == "1"
            if not full:
                # 设备端：精简字段 + 限量，避免大 JSON 撑爆 ESP32 的堆
                channels = [
                    {"id": c["id"], "name": c["name"], "group": c.get("group", ""), "url": "/"}
                    for c in channels[:MAX_DEVICE_CHANNELS]
                ]
            self._send_json({"ok": True, "count": len(channels), "channels": channels})
            return

        if path == "/api/resolve":
            token = query.get("name", [""])[0]
            ch = resolve_channel(token)
            self._send_json({"ok": bool(ch), "channel": ch})
            return

        if path == "/":
            self._send_json({
                "name": "星智 Cube 电视转码服务",
                "endpoints": ["/api/channels", "/api/channel-config", "/video/<id>", "/audio/<id>", "/preview/<id>.mjpg", "/stats", "/api/volume?set=0.3"],
                "playlist": PLAYLIST_URL,
                "channel_config": CHANNEL_CONFIG_PATH,
            })
            return

        if path.startswith("/preview/") and path.endswith(".mjpg"):
            self._serve_video(path.split("/")[2].split(".")[0], multipart=True)
            return

        if path.startswith("/video/"):
            self._serve_video(path.split("/")[2], multipart=False)
            return

        if path.startswith("/audio/"):
            self._serve_audio(path.split("/")[2])
            return

        self._send_error_text("not found", 404)

    def _serve_video(self, channel_id_text, multipart=False):
        try:
            channel_id = int(channel_id_text)
        except ValueError:
            self._send_error_text("bad channel id", 400)
            return
        ch = get_channel(channel_id)
        if not ch:
            self._send_error_text("channel not found", 404)
            return

        proc = None
        client_ip = self.client_address[0]
        rec, old = _register_stream(client_ip, "video")
        ev = rec["ev"]
        _evict_old(old)  # 同设备上一条 video 流立即退出
        _stats_add("video_clients")
        try:
            proc = popen_ffmpeg(video_cmd(ch["url"]))
            rec["proc"][0] = proc
            if multipart:
                self._open_stream("multipart/x-mixed-replace; boundary=frame")
            else:
                self._open_stream("application/octet-stream")
            # 均匀节流：ffmpeg 的 fps 滤镜是"平均帧率"，HLS 源抖动时会突发多帧，
            # 设备端解码+刷屏串行，突发帧会在 HTTP 缓冲堆积造成"一顿一顿"。
            # 这里按 1/FPS 的节奏发送，让设备端匀速消费。
            frame_interval = 1.0 / FPS if FRAME_THROTTLE else 0.0
            next_due = 0.0
            for frame in iter_jpeg_frames(proc.stdout):
                if ev.is_set():
                    break  # 本设备已建立更新的连接，让位
                if frame_interval:
                    base = time.monotonic()
                    due = next_due
                    # 分段睡到目标时刻（每段 <=50ms），中途可被取消事件打断。
                    # next_due 按固定步长推进（用睡前的 base，不用睡后的实际时刻），
                    # 避免把 sleep 超调累积进去导致帧间隔抖动。
                    t = base
                    while due and t < due and not ev.is_set():
                        time.sleep(min(due - t, 0.05))
                        t = time.monotonic()
                    if ev.is_set():
                        break
                    next_due = max(due, base) + frame_interval
                if multipart:
                    self.connection.sendall(
                        b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                        + str(len(frame)).encode("ascii") + b"\r\n\r\n" + frame + b"\r\n"
                    )
                else:
                    self.connection.sendall(struct.pack(">I", len(frame)) + frame)
                _stats_add("frames_sent")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        except Exception as exc:
            log("video %s error: %s" % (channel_id, exc))
        finally:
            _unregister_stream(client_ip, "video", rec)
            _stats_add("video_clients", -1)
            stop_proc(proc)

    def _serve_audio(self, channel_id_text):
        try:
            channel_id = int(channel_id_text)
        except ValueError:
            self._send_error_text("bad channel id", 400)
            return
        ch = get_channel(channel_id)
        if not ch:
            self._send_error_text("channel not found", 404)
            return

        proc = None
        client_ip = self.client_address[0]
        rec, old = _register_stream(client_ip, "audio")
        ev = rec["ev"]
        _evict_old(old)  # 同设备上一条 audio 流立即退出
        _stats_add("audio_clients")
        try:
            proc = popen_ffmpeg(audio_cmd(ch["url"]))
            rec["proc"][0] = proc
            self._open_stream("application/octet-stream")
            # 音频按 100ms 块节奏发送，避免 ffmpeg 突发输出塞满设备 I2S 前的缓冲
            chunk_interval = 0.1
            next_due = 0.0
            while not ev.is_set():
                chunk = proc.stdout.read(4800)  # 100ms @ 24kHz mono s16
                if not chunk:
                    break
                base = time.monotonic()
                due = next_due
                t = base
                while due and t < due and not ev.is_set():
                    time.sleep(min(due - t, 0.05))
                    t = time.monotonic()
                if ev.is_set():
                    break
                next_due = max(due, base) + chunk_interval
                self.connection.sendall(chunk)
                _stats_add("chunks_sent")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        except Exception as exc:
            log("audio %s error: %s" % (channel_id, exc))
        finally:
            _unregister_stream(client_ip, "audio", rec)
            _stats_add("audio_clients", -1)
            stop_proc(proc)


def main():
    if not FFMPEG:
        log("错误：未找到 ffmpeg。请安装 ffmpeg 或 pip install imageio-ffmpeg")
        return 1
    fetch_channels(force=True)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    log("服务已启动: http://0.0.0.0:%d  (直播源 %s)" % (PORT, PLAYLIST_URL))
    log("设备端请设置 TV_SERVER_URL=http://<本机IP>:%d" % PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
