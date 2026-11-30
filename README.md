# xiaozhi-tv-server

星智 Cube 1.54TFT 电视直播方案的**服务端**：把局域网 HLS 直播流转成 ESP32-S3 能直接处理的格式。

配套的 ESP32 固件源码在独立仓库：<https://github.com/neozeg/xiaozhi-tv-esp32>。

## 架构

```
直播源 M3U (TV_PLAYLIST_URL, 默认 http://127.0.0.1:1905/)
        │
        ▼  ffmpeg 按需转码（只有设备连接时才启动）
tv_server.py  监听 0.0.0.0:1906
        ├─ /api/channels   精简频道列表 JSON（给设备）
        ├─ /video/<id>     4 字节大端长度 + JPEG 帧（240×240，默认 10fps）
        ├─ /audio/<id>     24000 Hz / 单声道 / s16le 裸 PCM
        └─ /preview/…      MJPEG，浏览器预览用
        │  HTTP
        ▼
ESP32-S3：esp_new_jpeg 解码 → RGB565_BE 直刷 ST7789；PCM 直写 I2S
```

**没有设备连接时不会转码**，ffmpeg 是按需拉起、连接断开即回收，不会空转占 CPU。

## 快速开始

### Docker（推荐，开机自启 / 一键删除）

```bash
git clone <本仓库地址>
cd xiaozhi-tv-server/docker
chmod +x deploy.sh remove.sh
./deploy.sh
```

详细步骤、host 网络说明和日常管理见 `docs/Docker部署说明.md`。

### 裸机 Python（临时调试）

需要 Python 3.8+ 和 ffmpeg（系统 PATH 里，或 `pip install -r requirements.txt` 用 imageio-ffmpeg 自带的二进制）。

```bash
export TV_PLAYLIST_URL=http://127.0.0.1:1905/
python3 tv_server.py
```

Windows 可直接双击 `run_windows.bat`。

自检：

```bash
curl http://127.0.0.1:1906/health
curl http://127.0.0.1:1906/api/channels
curl http://127.0.0.1:1906/stats
```

## HTTP 接口

| 路径 | 说明 |
|---|---|
| `GET /health` | 健康检查 |
| `GET /api/channels` | 设备用频道列表（限量、精简字段）；`?full=1` 返回完整列表 |
| `GET /api/resolve?name=…` | 按名称/序号解析频道 |
| `GET /api/channel-config` | 查看当前生效的频道覆盖配置（频道 id + 参数 + 加载路径），用于线上核对 |
| `GET /api/volume` | 查询/设置全局音频增益，`?set=0.3` 运行时生效，无需重启 |
| `GET /video/<id>` | 长度前缀 JPEG 帧流 |
| `GET /audio/<id>` | 24kHz mono s16le PCM 流 |
| `GET /preview/<id>.mjpg` | 浏览器 MJPEG 预览 |
| `GET /stats` | 连接数、已发送帧数/音频块数，用于验证实际帧率 |
| `GET /` | 接口索引与当前配置 |

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `TV_PLAYLIST_URL` | `http://192.168.6.212:1905/` | 直播源 M3U 地址；Docker 里由 compose 覆盖为 `127.0.0.1:1905` |
| `TV_SERVER_PORT` | `1906` | 监听端口 |
| `TV_FPS` | `10` | 视频帧率，卡顿可降到 8 |
| `TV_WIDTH` / `TV_HEIGHT` | `240` | 输出画面尺寸 |
| `TV_JPEG_QUALITY` | `8` | ffmpeg `q:v`，2 最好 31 最差 |
| `TV_AUDIO_VOLUME` | `1.0` | 全局增益 0.0~1.0；设备端也有本地音量，避免双重衰减 |
| `TV_MAX_DEVICE_CHANNELS` | `200` | **仅 `/api/channels` 默认列表**的上限（早期集成版 `ReadAll()` 分配整块响应，283KB 会 `bad_alloc`）。纯电视版固件已改读 `?full=1` 全量列表并放 PSRAM 流式解析，不受此限制 |
| `TV_FRAME_THROTTLE` | `1` | 按 `next_due += frame_interval` 匀速发帧，避免突发帧堆在设备 HTTP 缓冲里造成卡顿 |
| `TV_STREAM_SEND_TIMEOUT` | `5` | 推流 socket 发送超时（秒） |
| `TV_ANALYZE_MS` / `TV_PROBE_SIZE` | `3000000` / `3000000` | ffmpeg 首帧探测（单位：微秒 / 字节，变量名沿用历史叫法）。早期 `800` / `800000` 太小，`proxy/sztv-*` 会报 `Could not find codec parameters ... unspecified size` 而整路无帧；调大后正常台首帧不变慢（ffmpeg 探测够信息会提前结束） |
| `TV_RELAY_TO_PROXY` | `1` | 频道覆盖配置里 `source_mode=proxy` 规则的**总开关**，设 `0` 时所有源保持播放列表原 URL（方便对照测试） |
| `TV_CHANNEL_CONFIG` | 同目录 `channel_overrides.json` | 频道覆盖配置文件路径；Docker 里由 compose 挂到 `/app/channel_overrides.json` |
| `TV_RTBUF_SIZE` | `8M` | 输入缓冲，吸收 HLS 抖动 |
| `TV_FPS_MODE_PASSTHROUGH` | `0` | 高版本 ffmpeg 可开 `fps_mode passthrough` |

## 实现要点（继续开发时留意）

- **同 IP 同类流互斥** (`_register_stream` / `_evict_old`)：ESP32 硬复位或切台时旧 TCP 不会正常挥手，若不主动置位取消事件并终止旧 ffmpeg，会累积僵尸进程。
- **帧节流用固定步长**：`next_due += frame_interval`，不能每次重算 `time.time() + interval`，否则 10fps 会退化成 0/5fps 抖动。
- **默认列表限量是历史兼容设计**：`/api/channels` 只发前 200 台（7 组），会导致设备切组时从「广东」直接绕回「央视频」。纯电视版 v9 起改请求 `/api/channels?full=1`（1258 台 / 63 组，约 258KB），在 PSRAM 里一次性解析；`/video/<id>` / `/audio/<id>` 始终按服务端**全量**列表索引取流，无需改服务端。若开发新客户端，直接用 `?full=1` 即可，或按需调大 `TV_MAX_DEVICE_CHANNELS`。
- **直播源两类坑（2026-11-30 广东组排查）**：
  - iptv 的 `/relay/gdtv-*` 走「清单直出」，清单里分片是上游 CDN 带签名的绝对外链（`tx-wslizhi.gdtv.cn/...ts?txSecret=...`）。ffmpeg 按标准 HLS 往后追分片会连续 `HTTP 403 Forbidden`，**整组 0 帧**。改走 `/proxy/gdtv-*` 由 iptv 服务器代拉分片即恢复（实测 5 秒 51 帧）；原本能播的 `gdtv-15` 等走 proxy 仍是 60 帧，不误伤。现在由 `channel_overrides.json` 按频道 id 配置，`normalize_source_url()` 不再硬编码前缀。
  - `proxy/sztv-*` 的分片是相对路径、码流探测信息靠后，`analyzeduration=800`（0.8 毫秒）太短会报 `Could not find codec parameters ... unspecified size` 而**整路无帧**。调到 `3000000` 后稳定出帧。
  - 排查手法：先看 ffmpeg 的 stderr（服务端 `popen_ffmpeg` 把 stderr 丢到 `DEVNULL`，排查时临时改成 `PIPE` 或在容器内手跑 `ffmpeg -loglevel warning`），比只看设备端 OSD 的 `[故障]` 有效得多。
- **频道列表会动态变化**：iptv 每次刷新返回的频道数在 1220~1261 之间波动，服务端 `CACHE_TTL=60` 秒刷新，而设备开机只缓存一次列表并按**数组索引**请求 `/video/<id>`。长时间运行若上游增删频道，可能出现索引漂移、OSD 台名与实际画面不符。要彻底解决需两端改成用稳定 id（如 `gdtv-43`）。
- **音量**：服务端留了全局增益接口，实际调节主要由设备端按键长按完成，见固件仓库 README。
- **并发能力实测**：4 核 Ubuntu VM 上建议 4 台设备同时看，约 6 台是上限，8 台以上开始掉流。压测工具 `stress_test.py`。

## 频道覆盖配置（channel_overrides.json）

按**频道 id** 指定源地址模式和 ffmpeg 参数，替代在代码里硬编码「哪些源要改」。
id 取自播放列表 URL 的路径末段去掉扩展名：`/relay/gdtv-43.m3u8` → `gdtv-43`。

```json
{
  "version": 1,
  "defaults": { "source_mode": "direct", "analyzeduration": 3000000, "probesize": 3000000 },
  "channels": [
    { "id": "gdtv-43", "name": "广东卫视", "group": "广东",
      "source_mode": "proxy", "analyzeduration": 3000000, "probesize": 3000000 }
  ]
}
```

| 字段 | 作用 |
|---|---|
| `id` | **必填**，匹配键。`/relay/gdtv-43.m3u8`、`gztv-3001` 这类 URL 都能提取 |
| `name` / `group` | 仅供人阅读和排查，不参与匹配 |
| `source_mode` | `proxy` → 把 `/relay/` 重写成 `/proxy/`（iptv 全代理，规避 CDN 403）；`direct`（默认）→ 保持原 URL |
| `analyzeduration` / `probesize` | 该频道专用的 ffmpeg 探测参数（微秒 / 字节），未命中配置的频道用 `TV_ANALYZE_MS` / `TV_PROBE_SIZE` |

- 配置**按 mtime 热加载**，改完 json 不用重启容器；`GET /api/channel-config` 可看当前生效内容。
- 未命中的频道一律保持播放列表原 URL，`gdsport-` / `gztv-` / `proxy/*` / 外链都不会被误改。
- `TV_RELAY_TO_PROXY=0` 可一键关闭所有 proxy 重写，用于 A/B 对照。
- 当前文件收录 **17 个 id**，正好是播放列表里 `/relay/gdtv-*` 去重后的全部频道：11 个是本次故障台（182–192），另 6 个原本能播，但线上已按前缀走 proxy，为保持行为不变一并写入配置。
- 新增频道时只要往 `channels` 数组加一条 `{"id": "...", "source_mode": "proxy"}` 即可，不用改 `tv_server.py`。
- Docker：compose 把仓库根的 `channel_overrides.json` 只读挂到 `/app/channel_overrides.json`；镜像内也 COPY 了一份，直接 `docker build` 同样可用。

## 目录

```
tv_server.py              转码服务主体（单文件，标准库 + ffmpeg）
channel_overrides.json    频道覆盖配置：按 id 指定 proxy 模式与 ffmpeg 参数
stress_test.py            多设备并发压测
requirements.txt          可选依赖（imageio-ffmpeg）
run_windows.bat           Windows 本地启动
docker/
  Dockerfile              python:3.11-slim + imageio-ffmpeg
  docker-compose.yml      host 网络、restart: unless-stopped、全部环境变量
  deploy.sh / remove.sh   一键部署 / 删除
docs/
  Docker部署说明.md        Ubuntu 部署与运维
  legacy-集成版使用说明.md  历史集成版（小智+电视）资料，仅供参考
```

## 注意

源码默认 `TV_PLAYLIST_URL` 与文档示例里带有开发时的局域网 IP（192.168.x.x），
部署到你自己的环境时请用环境变量或 compose 覆盖，不要依赖默认值。
