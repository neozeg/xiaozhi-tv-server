> **历史资料**：本文档描述早期的「小智 + 电视」集成版（语音控制、LVGL 显示、MCP 工具），
> 与当前两个独立仓库的实现不一致，仅供追溯改动时参考。

# 星智 Cube 1.54 电视直播方案

## 一、这套程序做了什么

星智 Cube 1.54 的 ESP32-S3 不能直接解码 H.264/AAC，所以采用“电脑转码 + 小屏播放”的结构：

```
直播源 http://192.168.6.212:1905/  (M3U，1084 个频道)
        │
        ▼  ffmpeg 转码
电脑服务 server/tv_server.py  (监听 1906)
        ├─ /video/<id>  长度前缀 JPEG 帧，240×240，约 10fps
        └─ /audio/<id>  24kHz 单声道 PCM
        │
        ▼  HTTP
星智 Cube 固件：JPEG 解码 → LVGL 全屏显示 + I2S 喇叭出声
```

语音和按键都能控制：

| 操作 | 说法 / 按键 |
|---|---|
| 播放指定频道 | “播放 CCTV1”“看第 5 频道”“打开新闻频道” |
| 下一个频道 | “下一个频道” / 短按 VOL+ |
| 上一个频道 | “上一个频道” / 短按 VOL- |
| 关闭电视 | “关闭电视” / 短按 BOOT |
| 列出频道 | “有哪些电视频道” |
| 改服务器地址 | “把电视服务器改成 http://192.168.6.176:1906” |
| 音量 / 静音 | 电视模式下长按 VOL+ / VOL- 仍然有效 |

播放时屏幕顶部会显示当前频道名。

## 二、部署服务端

### 方案 A：Docker 部署（推荐，可开机自启 / 一键删除）

见 `docker/Docker部署说明.md`。适合部署在 `192.168.6.212` 那台 Ubuntu 上，容器随 Docker 自启，不要了执行 `docker/remove.sh` 即可删除，不留 systemd 服务。

### 方案 B：直接跑 Python（临时测试用）

1. 在一台常开的电脑上运行（建议就是 `192.168.6.212` 这台机器）。
2. 需要 Python 3 和 ffmpeg。若系统没有 ffmpeg，执行：

   ```bat
   python -m pip install -i https://pypi.org/simple imageio-ffmpeg
   ```

   服务会自动使用自带 ffmpeg。
3. 双击 `server\启动电视服务.bat`，看到下面这行即成功：

   ```
   [tv-server] 服务已启动: http://0.0.0.0:1906
   ```

4. 自检：浏览器打开 `http://127.0.0.1:1906/api/channels`，应返回频道 JSON。
5. 若服务跑在别的机器，需改固件里的 `TV_SERVER_URL`：
   `xiaozhi-v2.6.0\main\tv\tv_player.h` 顶部宏，改成 `http://<服务器IP>:1906`，然后重新编译烧录。

环境变量可覆盖默认配置：`TV_PLAYLIST_URL`、`TV_SERVER_PORT`、`TV_FPS`、`TV_WIDTH`、`TV_HEIGHT`、`TV_JPEG_QUALITY`、`TV_MAX_DEVICE_CHANNELS`（默认 200，见下方说明）。

> ⚠️ **重要（设备端内存限制）**：`/api/channels` 默认给设备返回**精简列表**（只含 id/name/group，前 200 个频道，约 14KB），因为 ESP32-S3 空闲 SRAM 仅约 130KB、最大连续块约 43KB。若返回完整 1219 个频道（约 283KB），设备端 `HttpClient::ReadAll()` 一次性 `reserve` 会内存分配失败，而 ESP-IDF 禁用了 C++ 异常，抛 `bad_alloc` 时直接 `abort()` 导致设备重启。浏览器调试可加 `?full=1` 看完整列表。需要更多可选频道时调大 `TV_MAX_DEVICE_CHANNELS`，但不建议超过 300。

## 三、烧录固件

成品固件：`firmware\xingzhi-tv-240tft.bin`（约 13.8MB，已含原有“你好抵迪 / 你好小智”唤醒词、男孩表情、WS2812 状态灯）。

> ⚠️ 整片烧录会覆盖 NVS（WiFi 配置），刷机前务必先备份当前 16MB 整机，刷完把 NVS 写回去。

以 COM4 为例：

```powershell
# 1) 备份整机（含 NVS）
esptool.exe --port COM4 --chip esp32s3 -b 921600 read_flash 0x0 0x1000000 full_before_tv.bin

# 2) 整片写入新固件
esptool.exe --port COM4 --chip esp32s3 -b 921600 write_flash 0x0 firmware\xingzhi-tv-240tft.bin

# 3) 恢复 NVS（从刷机前备份提取 0x9000 开始的 0x4000 字节）
esptool.exe --port COM4 --chip esp32s3 read_flash 0x9000 0x4000 nvs_restore.bin
esptool.exe --port COM4 --chip esp32s3 write_flash 0x9000 nvs_restore.bin
```

实际上第 3 步的 `nvs_restore.bin` 必须在**刷机之前**从设备读出。原资料目录里已有：
`D:\Documents\WorkBuddy\2026-11-23-17-21-32\firmware\v2.6.0\nvs_restore.bin` 和
`full_16mb_before_ws2812.bin`，可继续复用。

启动后串口应看到：

```
I (xxx) MCP: Add tool: self.tv.play
I (xxx) MCP: Add tool: self.tv.stop
I (xxx) MCP: Add tool: self.tv.next
I (xxx) MCP: Add tool: self.tv.prev
I (xxx) MCP: Add tool: self.tv.list
I (xxx) MCP: Add tool: self.tv.set_server
```

## 四、使用体验与限制

- 频道数量很多（当前 1084 个）。语音说“播放 CCTV1”会匹配名称关键字；说“播放第 5 频道”按列表序号播放（从 1 开始）。
- 240×240 小屏 + 10fps 是 ESP32-S3 和 SPI 屏的现实上限，画面流畅度类似早期手机视频；声音走 I2S 喇叭。
- 首帧大约 1~3 秒（等待 HLS 切片 + ffmpeg 启动），换台也需要同样时间。
- 转码吃电脑 CPU。若卡顿，可把 `TV_FPS` 调成 8，或把 `TV_JPEG_QUALITY` 调大（数字越大越省流量）。
- 设备和服务端必须在同一个局域网，且设备能访问服务端的 1906 端口。
- 电视播放期间麦克风仍开着；小智回应时会自动压低电视声音约 1.5~2.5 秒。

## 五、常见问题

| 现象 | 排查 |
|---|---|
| 说“播放 CCTV1”后没画面 | 服务端是否启动；设备 IP 能否 `ping` 通服务器；`TV_SERVER_URL` 是否正确 |
| 有画面没声音 | 设备是否被长按 VOL- 静音；服务端 `/audio/0` 是否有数据；换一个频道试试 |
| 画面卡顿/花屏 | 降低 `TV_FPS`；确认 WiFi 信号；关闭电脑上占用 CPU 的程序 |
| 刷机后连不上 WiFi | NVS 被覆盖，按第三节第 3 步恢复 |
| 说“播放 CCTV1”后设备直接重启 | 服务端 `/api/channels` 返回过大导致设备堆耗尽。确认服务端已更新（默认列表应约 14KB/200 频道），重建容器后重试 |
| 想退回旧固件 | 用 `full_16mb_before_ws2812.bin` 整片写回，再恢复 NVS |

## 六、源码改动位置

| 文件 | 改动 |
|---|---|
| `main/tv/tv_player.h/.cc` | 新增：HTTP 拉流、JPEG 解码、LVGL 全屏显示、PCM 音频、频道列表、播放控制 |
| `main/CMakeLists.txt` | 加入 `tv/tv_player.cc`、`tv` 头文件目录、`esp_new_jpeg` 依赖 |
| `main/boards/nologo/xingzhi-cube-1.54tft-wifi/xingzhi-cube-1.54tft-wifi.cc` | 注册 6 个电视 MCP 工具；BOOT/VOL+/VOL- 在电视模式下改为退出/下一台/上一台 |

原始文件备份在 `patches/` 目录。

## 七、纯电视版与服务端流畅度优化（2026-11-30）

集成版（小智+电视）即使修好重启/死机，实测仍"有画面但卡"。因此做了两件事：

1. **纯电视版**：`standalone/`，去掉全部小智语音栈、LVGL、MQTT、表情/assets，视频直刷 ST7789。
   整机固件 `xingzhi-tv-standalone.bin`（1.09MB），详见 `standalone/纯电视版说明.md`。
   主项目源码已还原到无电视的 WS2812 稳定版；含电视的完整源码另存为
   `xiaozhi-v2.6.0-full-with-tv-backup`。

2. **服务端帧节流优化**（已部署到 Ubuntu 并验证）：
   - 视频按 `1/FPS` 均匀发送，消除 HLS 突发帧 → 实测帧间隔恒定 0.1s（10fps），零突发；
   - 首帧探测 1s→800ms → 首帧 0.59s；加 `-rtbufsize 8M` 吸收抖动；
   - 音频按 100ms 块节流 → 稳态 47998 B/s（精确匹配 24kHz mono）；
   - 新增 `/stats` 端点查看帧率与连接数。
   - 回退备份：`tv_server.py.bak-flow`、`docker-compose.yml.bak-flow`。

| 现象 | 排查 |
|---|---|
| 集成版仍卡 | 改用纯电视版 `standalone/`，或把 `TV_FPS` 降到 8 |
| 想看服务端实际帧率 | `curl http://192.168.6.212:1906/stats` |
