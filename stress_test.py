#!/usr/bin/env python3
"""模拟多台设备同时拉流，测量服务端并发能力。
每组测试同时开 N 路 /video + /audio，持续 DURATION 秒，
统计每路实际帧率、总 CPU 占用，判断服务端能带几台。
"""
import urllib.request, struct, threading, time, sys

BASE = "http://127.0.0.1:1906"
DURATION = 8
CH = 0


def read_video(result, idx, stop):
    frames = 0
    first = None
    try:
        r = urllib.request.urlopen("%s/video/%d" % (BASE, CH), timeout=20)
        buf = b""
        while not stop.is_set():
            while len(buf) < 4:
                c = r.read(4096)
                if not c:
                    break
                buf += c
            if len(buf) < 4:
                break
            n = struct.unpack(">I", buf[:4])[0]
            buf = buf[4:]
            while len(buf) < n:
                c = r.read(4096)
                if not c:
                    break
                buf += c
            if len(buf) < n:
                break
            buf = buf[n:]
            frames += 1
            if first is None:
                first = time.time()
        r.close()
    except Exception as e:
        result[idx] = ("err", str(e))
        return
    elapsed = time.time() - first if first else DURATION
    result[idx] = ("ok", frames, round(frames / elapsed, 1) if elapsed else 0)


def read_audio(result, idx, stop):
    chunks = 0
    try:
        r = urllib.request.urlopen("%s/audio/%d" % (BASE, CH), timeout=20)
        while not stop.is_set():
            c = r.read(4800)
            if not c:
                break
            chunks += 1
        r.close()
    except Exception:
        pass
    result[idx] = chunks


def cpu_percent():
    """读取 /proc/stat 计算瞬时 CPU 使用率。"""
    def sample():
        with open("/proc/stat") as f:
            parts = f.readline().split()[1:]
        vals = list(map(int, parts))
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        return sum(vals), idle
    t1, i1 = sample()
    time.sleep(1.0)
    t2, i2 = sample()
    return round(100.0 * (1 - (i2 - i1) / (t2 - t1)), 1)


def run_group(n):
    print("\n=== 模拟 %d 台设备（%d 路视频 + %d 路音频）===" % (n, n, n), flush=True)
    vres = [None] * n
    ares = [None] * (2 * n)
    stop = threading.Event()
    threads = []
    for i in range(n):
        tv = threading.Thread(target=read_video, args=(vres, i, stop), daemon=True)
        ta = threading.Thread(target=read_audio, args=(ares, n + i, stop), daemon=True)
        tv.start(); ta.start()
        threads += [tv, ta]
    # 等待全部建立首帧
    time.sleep(2.0)
    cpu = cpu_percent()
    time.sleep(DURATION - 2.0)
    stop.set()
    for t in threads:
        t.join(timeout=3)

    fps_list = []
    for i, r in enumerate(vres):
        if r and r[0] == "ok":
            fps_list.append(r[2])
        else:
            fps_list.append(0)
    ok = sum(1 for f in fps_list if f >= 7)
    print("  视频路在线: %d/%d  帧率: %s" % (ok, n, fps_list), flush=True)
    print("  CPU 使用率: %s%%  (4核=400%%)" % cpu, flush=True)
    print("  音频块: %s" % [ares[n + i] if ares[n + i] else 0 for i in range(n)], flush=True)
    return ok, n, cpu


if __name__ == "__main__":
    groups = [int(x) for x in sys.argv[1:]] or [1, 2, 4, 6, 8]
    for g in groups:
        run_group(g)
        time.sleep(1)
    print("\n=== 完成 ===")
