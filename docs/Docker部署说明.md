# 电视转码服务 Docker 部署说明

把 `tv_server.py` 做成 Docker 容器，达成两件事：

- **跟服务器一起启动**：容器设了 `restart: unless-stopped`，Ubuntu 重启后 Docker 守护进程会自动拉起它。
- **不需要了就删除**：一条命令删容器、删镜像，不留 systemd 服务、不留后台进程。

## 一、目录结构

```
xiaozhi-tv-server/            # 仓库根目录，也是 docker build context
├── tv_server.py              # 转码服务源码（容器里运行的就是它）
├── channel_overrides.json    # 频道覆盖配置（id + 参数），compose 只读挂载进容器
├── .dockerignore
├── requirements.txt
├── docker/
│   ├── Dockerfile            # 镜像定义：python:3.11-slim + imageio-ffmpeg
│   ├── docker-compose.yml    # 容器配置：自启、host 网络、环境变量
│   ├── deploy.sh             # 一键部署
│   └── remove.sh             # 一键删除
└── docs/
    └── Docker部署说明.md     # 本文档
```

## 二、部署到 Ubuntu

### 1. 前置条件

Ubuntu 上装好 Docker 和 Docker Compose：

```bash
sudo apt update
sudo apt install -y docker.io docker-compose-plugin curl
sudo systemctl enable --now docker
```

确认 `docker compose version` 能输出版本号（注意中间是空格，不是连字符）。

### 2. 拷贝文件

把整个 `xiaozhi-tv-server` 仓库拷到 Ubuntu，例如：

```bash
scp -r xiaozhi-tv-server user@<服务器IP>:/opt/
```

### 3. 启动

```bash
cd /opt/xiaozhi-tv-server/docker
chmod +x deploy.sh remove.sh
./deploy.sh
```

看到下面这行即成功：

```
==> 服务已就绪: http://127.0.0.1:1906
==> 频道数: 1225
```

### 4. 设备端连接

因为容器用了 `network_mode: host`，1906 端口直接暴露在 Ubuntu 主机网络上，跟裸机跑没区别。ESP32 保持原来的 `TV_SERVER_URL=http://<服务器IP>:1906` 即可，**固件不用改、不用重新烧录**。

直播源地址默认 `http://127.0.0.1:1905/`，容器内走 host 网络就能访问宿主机上 1905 的 Docker 容器。如果你的 1905 源在别的机器上，改 `docker-compose.yml` 里的 `TV_PLAYLIST_URL`。

## 三、日常管理

```bash
cd /opt/xiaozhi-tv-server/docker

docker compose logs -f              # 看实时日志
docker compose ps                   # 看容器状态
docker compose restart              # 重启服务
docker stats xiaozhi-tv             # 看 CPU/内存占用
```

改了 `tv_server.py` 或环境变量后，重新部署：

```bash
./deploy.sh                         # 会自动重新构建镜像
```

只改 `channel_overrides.json`（增删频道、调参数）**不用重建、也不用重启**：compose 把项目根的
`channel_overrides.json` 只读挂到 `/app/channel_overrides.json`，服务端检测到 mtime 变化会自动热加载。
改完用 `curl http://127.0.0.1:1906/api/channel-config` 核对条数即可。
注意该文件必须放在**项目根目录**（`docker/` 的上一级），compose 里的 `../channel_overrides.json` 才指向正确。

## 四、不需要了就删除

```bash
cd /opt/xiaozhi-tv-server/docker
./remove.sh
```

这会删掉容器和镜像。因为用了 `restart: unless-stopped`，只要容器存在，Ubuntu 重启就会自动拉起；**删掉容器后就不会再自启了**，这正是你要的效果。目录里的源码文件保留，哪天想用了再 `./deploy.sh` 即可恢复。

想彻底连文件一起删：

```bash
rm -rf /opt/xiaozhi-tv-server
```

## 五、为什么用 `network_mode: host`

- 1905 直播源和转码服务在同一台 Ubuntu 上，容器用 host 网络可以直接 `127.0.0.1:1905` 访问，不用配容器间网络。
- 1906 端口直接监听 Ubuntu 主机，局域网里的 ESP32 能直连，无需端口映射。
- 代价是容器和宿主机共享网络命名空间，1906 端口不能再给别的程序用。这台机器专门跑电视服务，没冲突。

## 六、环境变量

在 `docker-compose.yml` 的 `environment` 里改：

| 变量 | 默认 | 说明 |
|---|---|---|
| `TV_PLAYLIST_URL` | `http://127.0.0.1:1905/` | 直播源 M3U 地址 |
| `TV_SERVER_PORT` | `1906` | 服务监听端口 |
| `TV_FPS` | `10` | 视频帧率，卡顿可降到 8 |
| `TV_WIDTH` / `TV_HEIGHT` | `240` | 输出画面尺寸 |
| `TV_JPEG_QUALITY` | `8` | JPEG 质量，2 最好 31 最差 |
| `TV_FRAME_THROTTLE` | `1` | 按帧率匀速发帧，避免突发帧堆在设备缓冲里 |
| `TV_AUDIO_VOLUME` | `1.0` | 全局增益；设备端另有按键音量 |
| `TV_ANALYZE_MS` / `TV_PROBE_SIZE` | `3000000` / `3000000` | ffmpeg 首帧探测（微秒 / 字节）。太小会让 `proxy/sztv-*` 报 `Could not find codec parameters` 而整路无帧 |
| `TV_RELAY_TO_PROXY` | `1` | 频道覆盖配置里 `source_mode=proxy` 规则的总开关。设 `0` 时所有源保持播放列表原 URL |
| `TV_CHANNEL_CONFIG` | `/app/channel_overrides.json` | 频道覆盖配置路径，对应 compose 挂载的 `../channel_overrides.json`。**改这个 json 不用重启容器**：服务端按 mtime 热加载，`GET /api/channel-config` 可核对 |
| `TV_RTBUF_SIZE` | `8M` | 输入缓冲，吸收 HLS 抖动 |

## 七、常见问题

| 现象 | 排查 |
|---|---|
| `docker compose: command not found` | 装的是老版 `docker-compose`，用连字符；或执行 `sudo apt install docker-compose-plugin` |
| 部署脚本卡在"等待服务就绪" | `docker compose logs -f` 看日志；确认 1905 直播源容器已启动 |
| 频道数 0 | 容器内 `curl http://127.0.0.1:1905/` 看直播源是否可达 |
| 某一组整组无画面、设备显示 `[故障]` | 在容器内手跑 ffmpeg 看 stderr：`403 Forbidden` → 源被防盗链拦，用 `TV_RELAY_TO_PROXY` 走全代理；`Could not find codec parameters` → 调大 `TV_ANALYZE_MS` / `TV_PROBE_SIZE`。参考 README「直播源两类坑」 |
| 探测后大量 ffmpeg 残留、内存吃满 | `docker restart xiaozhi-tv` 清理。**不要用 `timeout + docker exec ffmpeg` 做长测**——被杀的只是 exec 客户端，容器内 ffmpeg 会变孤儿；要测走 `/video/<id>` 接口 |
| 权限报错 | 把当前用户加入 docker 组：`sudo usermod -aG docker $USER`，重新登录 |
| 重启后容器没起来 | 确认 Docker 守护进程开机自启：`sudo systemctl is-enabled docker` 应输出 `enabled` |
