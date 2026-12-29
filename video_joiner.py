#!/usr/bin/env python3
"""把每个文件夹里的小视频按顺序拼成一个长视频，并上传到 YouTube。

用法:
  python video_joiner.py            全流程: (可选)百度下载 -> 拼接 -> 上传
  python video_joiner.py plan       只看拼接顺序，不做任何事
  python video_joiner.py merge      只拼接，不上传
  python video_joiner.py upload     只上传已经拼好的
  python video_joiner.py download   只从百度网盘下载
"""
import argparse
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED
from threading import BoundedSemaphore, Event, Lock, local
from fractions import Fraction
from pathlib import Path

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".flv", ".wmv", ".ts",
             ".m2ts", ".mts", ".webm", ".mpg", ".mpeg", ".3gp", ".rmvb", ".rm", ".vob"}
PARTIAL_EXT = {".downloading", ".part", ".crdownload", ".tmp", ".download"}
DEFAULTS = {
    "input_dir": "素材",
    "output_dir": "成品",
    "baidu_auto_download": False,
    "baidu_remote_dir": "/",
    "privacy": "private",
    "category_id": "22",
    "made_for_kids": False,
    "tags": [],
    "description": "",
    "delete_merged_after_upload": False,
}
CPU_COUNT = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 2)
WORKERS = max(1, min(4, CPU_COUNT))
ENCODE_WORKERS = max(1, min(2, CPU_COUNT // 2))
ENCODE_THREADS = max(1, CPU_COUNT // ENCODE_WORKERS)
_CPU_SLOTS = BoundedSemaphore(ENCODE_WORKERS)
YT_MAX_SECONDS = 12 * 3600
YT_MAX_BYTES = 256 * 1000 ** 3
SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


class JobError(Exception):
    """一个文件夹处理失败；其他文件夹继续。"""


class DeferredJoin(JobError):
    """超出单剧处理预算，留待人工重试。"""


class GPUUnavailable(DeferredJoin):
    """需要视频转码但当前没有可用 GPU；跳过本任务。"""


class StopUploads(Exception):
    """今天的额度用完等情况；没必要再试其他视频。"""


# ---------- 工具 ----------

def find_tools():
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        try:
            import static_ffmpeg
            print("没有找到 ffmpeg，正在自动下载（只需一次）...")
            static_ffmpeg.add_paths()
        except Exception as e:
            print(f"自动下载 ffmpeg 失败: {e}")
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        sys.exit("需要 ffmpeg。Mac: brew install ffmpeg    Windows: winget install Gyan.FFmpeg\n"
                 "装好后重新打开窗口再运行。")


_here, _halt, _live, _live_lock = local(), Event(), set(), Lock()


def say(*a, **k):
    """打印进度；后台线程把 _here.show 设成返回假的函数，就不出声。"""
    if getattr(_here, "show", lambda: True)():
        print(*a, **k)


def halt(on):
    """on=True：结束所有正在跑的 ffmpeg，并且不再开新的；on=False：恢复。"""
    with _live_lock:
        _halt.set() if on else _halt.clear()
        if on:
            for p in _live:
                p.kill()


JOIN_LIMIT = 1800
STALL_LIMIT = 300
_join_deadline = None
_join_abort = Event()


def join_guard():
    if _join_deadline is not None and (_join_abort.is_set() or time.monotonic() >= _join_deadline):
        raise DeferredJoin("拼接超过30分钟预算或已取消")


def run(cmd):
    join_guard()
    with _live_lock:
        if _halt.is_set():
            raise JobError("已停止")
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding="utf-8", errors="replace")
        _live.add(p)
    try:
        while True:
            join_guard()
            try:
                out, err = p.communicate(timeout=5 if _join_deadline is not None else 300)
                break
            except subprocess.TimeoutExpired:
                if _join_deadline is None:
                    raise JobError("媒体检查或处理单次命令超过5分钟")
    except BaseException:
        p.kill()
        p.wait()
        raise
    finally:
        with _live_lock:
            _live.discard(p)
    if _halt.is_set():
        raise JobError("已停止")
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


def ffmpeg(args):
    r = run(["ffmpeg", "-hide_banner", "-nostats", "-loglevel", "error", "-y", *args])
    if r.returncode:
        raise JobError("ffmpeg 出错: " + r.stderr.strip()[-800:])


def write_json(path, data):
    tmp = path.with_name(path.name + ".new")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def hms(seconds):
    s = int(round(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


# ---------- 排序 ----------

CN = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"两": 2, "〇": 0}


def cn_number(text):
    """一 -> 1, 十二 -> 12, 二十 -> 20, 一百零三 -> 103"""
    total, cur = 0, 0
    for ch in text:
        if ch in CN:
            cur = CN[ch]
        else:
            total += (cur or 1) * {"十": 10, "百": 100}[ch]
            cur = 0
    return total + cur


def natural_key(name):
    # 只转换 "第十二集" 这类明确的编号，不动普通文字里的 "一"
    name = re.sub(r"第([零〇一二两三四五六七八九十百]+)", lambda m: f"第{cn_number(m[1])}", name)
    return [(0, int(p), "") if p.isdecimal() else (1, 0, p.lower())
            for p in re.split(r"(\d+)", name) if p]


def list_clips(folder):
    files = [f for f in folder.iterdir() if f.is_file() and not f.name.startswith(".")]
    partial = [f.name for f in files if f.suffix.lower() in PARTIAL_EXT]
    if partial:
        raise JobError(f"还有文件没下载完: {partial[0]}，下载完再运行")
    clips = {f.name: f for f in files if f.suffix.lower() in VIDEO_EXT}
    order = folder / "order.txt"
    if order.exists():
        names = [l.strip() for l in order.read_text(encoding="utf-8-sig").splitlines() if l.strip()]
        missing = [n for n in names if n not in clips]
        extra = [n for n in clips if n not in names]
        if missing or extra or len(set(names)) != len(names):
            raise JobError(f"order.txt 和视频文件对不上。找不到: {missing}  没列出: {extra}")
        return [clips[n] for n in names]
    return sorted(clips.values(), key=lambda f: natural_key(f.stem))


def gap_warning(clips):
    """文件名只有一处数字在变时，检查是否缺号。"""
    keys = [natural_key(c.stem) for c in clips]
    if len({len(k) for k in keys}) != 1:
        return None
    varying = [col for col in zip(*keys) if len(set(col)) > 1]
    if len(varying) != 1 or any(p[0] != 0 for p in varying[0]):
        return None
    nums = {p[1] for p in varying[0]}
    if max(nums) - min(nums) > 5 * len(nums):  # 是日期/时间戳之类，不是编号
        return None
    missing = sorted(set(range(min(nums), max(nums) + 1)) - nums)
    return f"编号好像缺了: {missing[:10]}" if missing else None


# ---------- 拼接 ----------

def probe(path):
    r = run(["ffprobe", "-v", "error", "-show_streams", "-show_format",
             "-show_data_hash", "md5", "-of", "json", str(path)])
    if r.returncode:
        raise JobError(f"视频损坏或没下载完整: {path.name}  ({r.stderr.strip()[-200:]})")
    data = json.loads(r.stdout)
    streams = data.get("streams", [])
    v = next((s for s in streams if s["codec_type"] == "video"
              and not s.get("disposition", {}).get("attached_pic")), None)
    a = next((s for s in streams if s["codec_type"] == "audio"), None)
    if not v:
        raise JobError(f"文件里没有画面: {path.name}")
    duration = float(data["format"].get("duration") or v.get("duration") or 0)
    if duration <= 0:
        raise JobError(f"读不出时长，文件可能损坏: {path.name}")
    rotation = next((int(d["rotation"]) for d in v.get("side_data_list", []) if "rotation" in d), 0)
    try:
        fps = Fraction(v.get("avg_frame_rate") or "0")
    except ZeroDivisionError:
        fps = Fraction(0)
    w, h = v["width"], v["height"]
    try:
        sar = Fraction((v.get("sample_aspect_ratio") or "1:1").replace(":", "/")) or Fraction(1)
    except ZeroDivisionError:
        sar = Fraction(1)
    w = round(w * sar)
    if rotation % 180:
        w, h = h, w
    v_sig = [v.get(k) for k in ("index", "codec_name", "profile", "width", "height", "pix_fmt",
                                "sample_aspect_ratio", "time_base", "color_transfer", "extradata_hash")]
    a_sig = [a.get(k) for k in ("index", "codec_name", "profile", "sample_rate", "channels",
                                "time_base", "extradata_hash")] if a else None
    channels = a.get("channels") if a else None
    return {"path": path, "path_area": int(min(v["width"] * v["height"], w * h) * 0.98), "duration": duration, "start": float(data["format"].get("start_time") or 0), "w": w, "h": h, "fps": fps, "rotation": rotation,
            "v": v["index"], "a": a["index"] if a else None,
            "vcodec": v.get("codec_name"),
            "vkey": (v.get("codec_name"), v["width"], v["height"], v.get("pix_fmt"), str(sar), rotation, round(float(fps))),
            # 只有普通 AAC（LC）能放心原样拼；HE-AAC 和别的格式只重做声音，很快
            "akey": (int(a["sample_rate"]), channels) if a and a.get("codec_name") == "aac" and a.get("profile") == "LC"
            and channels in (1, 2) else None,
            "sig": json.dumps([v_sig, a_sig, rotation, round(float(fps), 1),
                               [s["codec_type"] for s in streams]])}


def check_complete(info):
    """文件头写着 10 分钟、数据却只有 5 分钟的残缺文件，在这里拦下。"""
    path, end = info["path"], info["start"] + info["duration"]
    r = run(["ffprobe", "-v", "error", "-read_intervals", f"{max(info['start'], end - 10):.3f}%",
             "-show_entries", "packet=pts_time,dts_time", "-of", "json", str(path)])
    times = [float(t) for p in json.loads(r.stdout or "{}").get("packets", [])
             for t in (p.get("pts_time"), p.get("dts_time")) if t]
    if not times or max(times) < end - 3:
        raise JobError(f"视频不完整（后半段数据缺失），请重新下载: {path.name}")


def concat_copy(paths, maps, out, workdir):
    lst = workdir / "list.txt"
    lst.write_text("".join("file '%s'\n" % p.resolve().as_posix().replace("'", "'\\''")
                           for p in paths), encoding="utf-8")
    ffmpeg(["-f", "concat", "-safe", "0", "-i", str(lst), *maps, "-c", "copy",
            "-movflags", "+faststart", str(out)])


def check_output(out, expected, clips, audio=False, area=0):
    """确认成品时长正确，而且画面和声音都完整；audio=原片有声音，area=原片最大画面。"""
    r = run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration,width,height",
             "-of", "json", str(out)])
    if r.returncode:
        raise JobError("成品无法读取")
    streams = json.loads(r.stdout)["streams"]
    got = {s["codec_type"]: float(s.get("duration") or 0) for s in streams}
    if audio and "audio" not in got:
        raise JobError("成品没有声音")
    if max((s.get("width", 0) * s.get("height", 0) for s in streams), default=0) < area:
        raise JobError("成品分辨率变小了")
    tolerance = 1 + 0.15 * clips
    kinds = ["video"] + (["audio"] if "audio" in got else [])
    for kind in kinds:
        if abs(got.get(kind, 0) - expected) > tolerance:
            raise JobError(f"成品时长不对({kind}): 应为 {hms(expected)}，实际 {hms(got.get(kind, 0))}")


_GPU = None


def gpu():
    """真的用 NVENC 编一小段，能成功才算有 GPU（只看编码器列表不准）。"""
    global _GPU
    if _GPU is None:
        _GPU = run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=640x360:d=0.2", "-pix_fmt", "yuv420p",
                    "-c:v", "h264_nvenc", "-f", "null", "-"]).returncode == 0
        say("  转码方式：" + ("GPU（NVENC）" if _GPU else "无 GPU，仅允许无损拼接及音频转换"), flush=True)
    return _GPU


CPU_ENC = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]
GPU_ENC = ["-c:v", "h264_nvenc", "-preset", "p3", "-rc", "vbr", "-cq", "19", "-b:v", "0"]
CPU_ENC265 = ["-c:v", "libx265", "-preset", "ultrafast", "-crf", "20", "-x265-params", "log-level=error"]
GPU_ENC265 = ["-c:v", "hevc_nvenc", "-preset", "p3", "-rc", "vbr", "-cq", "21", "-b:v", "0"]


CPU_CLIP_LIMIT = 5


def encode(cmd, part, *, allow_cpu=False):
    """强制 NVENC；失败立即报告，不回退 CPU。"""
    mark, on_gpu, on_cpu = ("ENC265", GPU_ENC265, CPU_ENC265) if "ENC265" in cmd else ("ENC", GPU_ENC, CPU_ENC)

    def fill(enc):
        n = cmd.index(mark)
        return cmd[:n] + enc + cmd[n + 1:] + [str(part)]
    if not gpu():
        if allow_cpu:
            return ffmpeg(fill(on_cpu))
        raise GPUUnavailable("需要视频转码，但 NVENC 不可用；跳过本任务，保留已有缓存")
    try:
        return ffmpeg(fill(on_gpu))
    except DeferredJoin:
        raise
    except JobError as e:
        if allow_cpu:
            join_guard()
            return ffmpeg(fill(on_cpu))
        raise DeferredJoin(f"强制 GPU 模式：NVENC 编码失败，不回退 CPU：{e}") from e


def convert(cmd, part, info, cache, *, allow_cpu=False):
    """转换一集。给了 cache 就存一份，断线后再运行可以直接用（换了 GPU/CPU 也能用）。"""
    keep = None
    if cache:
        src = info["path"]
        # 参数里去掉临时路径，换了设置或换了原片就不会误用旧的
        digest = hashlib.sha256()
        with src.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                join_guard()
                digest.update(chunk)
        tag = json.dumps(["v2", src.name, digest.hexdigest(), [c for c in cmd if c != str(src)]], ensure_ascii=False)
        keep = cache / (hashlib.md5(tag.encode()).hexdigest() + part.suffix)
        if keep.is_file() and keep.stat().st_size > 0:
            # Keep a local alias: cleanup removes only the alias, never the cache.
            try:
                part.symlink_to(keep.resolve())
            except OSError:
                shutil.copyfile(keep, part)
            return True
    # Preserve the legacy cache key above. Only cache misses use the new budget.
    # Estimate source total bitrate from actual bytes and duration; reserve audio.
    duration = max(float(info["duration"]), 0.1)
    source_rate = int(info["path"].stat().st_size * 8 / duration)
    target = max(80000, int(source_rate * 1.15) - 192000)
    peak = max(target, int(target * 1.5))
    # Explicit bitrate options are appended after encoder defaults, for both CPU and GPU.
    bounded = [*cmd[:-2], "-b:v", str(target), "-maxrate", str(peak),
               "-bufsize", str(peak * 2), *cmd[-2:]]
    encode(bounded, part, allow_cpu=allow_cpu)
    if part.stat().st_size > max(info["path"].stat().st_size * 3, 2_000_000):
        part.unlink(missing_ok=True)
        raise DeferredJoin("新转码体积超过原片三倍，已停止；旧缓存保留")
    if keep and cache.name != "028":
        tmp = None
        try:
            cache.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix=keep.name + ".", suffix=".new", dir=cache)
            os.close(fd)
            tmp = Path(name)
            shutil.copyfile(part, tmp)
            os.replace(tmp, keep)
        except OSError as e:
            say(f"  Drive 缓存写入失败，保留本轮本地分集：{e}", flush=True)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
    return False


def time_left(spent, groups):
    """groups 是每类的 (已做秒数, 总秒数)。重新编码比原样保留慢几十倍，要分开算，取最慢的一类。
    某一类还没做完一集时算不出来，返回 None。"""
    if any(total and not done for done, total in groups):
        return None
    return max((spent * (total - done) / done for done, total in groups if total), default=0)


def run_all(one, infos, label, slow=lambda i: True):
    """同时处理几集，显示进度和预计剩余时间；有一集失败就不再开始后面的。
    slow(i) 为真的要重新编码，单独排队，不挡住原样保留的那些。"""
    kinds = [bool(slow(i)) for i in infos]
    count, done, total = {True: 0, False: 0}, {True: 0, False: 0}, {True: 0, False: 0}
    for k, i in zip(kinds, infos):
        total[k] += i["duration"]
    encoders = (2 if gpu() else ENCODE_WORKERS) if any(kinds) else 0
    if encoders:
        say(f"  编码并发：{encoders}，CPU 核数：{CPU_COUNT}，GPU：{gpu()}，NVENC 预设：P3", flush=True)
    pools = {True: ThreadPoolExecutor(max(1, encoders)), False: ThreadPoolExecutor(max(1, WORKERS - encoders))}
    parts, t0 = [None] * len(infos), time.monotonic()
    reused = encoded = 0
    last_progress = t0
    try:
        jobs = {pools[kinds[n]].submit(one, n, i): n for n, i in enumerate(infos)}
        pending = set(jobs)
        while pending:
            ready, pending = wait(pending, timeout=15, return_when=FIRST_COMPLETED)
            join_guard()
            if not ready:
                if time.monotonic() - last_progress >= STALL_LIMIT:
                    raise DeferredJoin(f"{label}连续5分钟无分集完成：{sum(count.values())}/{len(infos)}")
                say(f"  {label}仍在运行：{sum(count.values())}/{len(infos)}，等待分集完成，已耗时 {hms(time.monotonic() - t0)}", flush=True)
                continue
            last_progress = time.monotonic()
            for job in ready:
                n = jobs[job]
                parts[n], hit = job.result()
                k = kinds[n]
                reused += int(hit)
                encoded += int(k and not hit)
                count[k] += 1
                done[k] += infos[n]["duration"]
                left = time_left(time.monotonic() - t0, [(done[x], total[x]) for x in (True, False)])
                say(f"\r  {label} {sum(count.values())}/{len(infos)}"
                    + f"（缓存复用 {reused}，本轮重新编码 {encoded}）"
                    + ("，缓存混合任务暂不估算剩余时间" if reused else ("，正在估算时间" if left is None else f"，约剩 {hms(left)}")) + "   ", end="", flush=True)
            if not reused and left is not None and encoded >= 3 and time.monotonic() - t0 + left > JOIN_LIMIT:
                raise DeferredJoin(f"{label}预计总耗时 {hms(time.monotonic()-t0+left)}，超过30分钟预算")
    except BaseException:
        if _join_deadline is not None:
            _join_abort.set()
        raise
    finally:
        for ex in pools.values():
            ex.shutdown(wait=False, cancel_futures=True)
        for ex in pools.values():
            ex.shutdown()
        say()
    return parts


def join_ts(parts, infos, out, workdir):
    lst = workdir / "parts.txt"
    lst.write_text("".join(f"file '{p.name}'\nduration {i['duration']:.6f}\n" for p, i in zip(parts, infos)),
                   encoding="utf-8")
    ffmpeg(["-f", "concat", "-safe", "0", "-i", str(lst), "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
            "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", str(out)])
    with ThreadPoolExecutor(WORKERS) as ex:
        total = sum(ex.map(packets, parts))
    if packets(out) != total:
        raise JobError("拼接后画面数量不对")


def reencode(infos, out, workdir, cache=None):
    big = max(infos, key=lambda i: i["w"] * i["h"])
    w, h = big["w"] // 2 * 2, big["h"] // 2 * 2
    rates = Counter()
    for i in infos:
        if 10 <= i["fps"] <= 61:
            rates[i["fps"].limit_denominator(1001)] += i["duration"]
    fps = rates.most_common(1)[0][0] if rates else Fraction(30)
    # 先按 SAR 还原成方形像素，否则人物会被拉宽或压扁
    vf = (f"scale=trunc(iw*sar/2)*2:ih,scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
          f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p")

    def one(n, i):
        part = workdir / f"r{n:05d}.ts"
        cmd = ["-i", str(i["path"])]
        if i["a"] is None:
            cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-map", f"0:{i['v']}", "-map", "1:a"]
        else:
            cmd += ["-map", f"0:{i['v']}", "-map", f"0:{i['a']}"]
        cmd += ["-vf", vf, "-af", "aresample=48000:async=1:first_pts=0,apad",
                "-t", f"{i['duration']:.3f}", "ENC", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                "-f", "mpegts"]
        hit = convert(cmd, part, i, cache)
        if hit:
            say(f"\n    {i['path'].name}（上次做好的）", flush=True)
        return part, hit

    gpu()  # 先测好，免得几个线程同时测
    parts = run_all(one, infos, "转换")
    join_ts(parts, infos, out, workdir)
    for p in parts:
        p.unlink()


def packets(path):
    r = run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets", "-show_entries",
             "stream=nb_read_packets", "-of", "csv=p=0", str(path)])
    return int(re.search(r"\d+", r.stdout or "0")[0])


# 能原样拼接的画面格式：(转成 TS 用的过滤器, 编码器, 编码比 H.264 慢几倍)
COPYABLE = {"h264": ("h264_mp4toannexb", "ENC", 1), "hevc": ("hevc_mp4toannexb", "ENC265", 3)}


NEAR = 0.9  # 画面面积只差 10% 以内（如 1882x1080 和 1920x1080）算一样清晰


def pick_base(infos):
    """选一种格式当标准，让需要重新编码的画面最少；明显更清晰的几集绝不缩小。"""
    total, area = sum(i["duration"] for i in infos), max(i["w"] * i["h"] for i in infos)
    best, why = None, []
    for key in dict.fromkeys(i["vkey"] for i in infos):
        codec, w, h, pix, sar, rotation, fps = key
        same = [i for i in infos if i["vkey"] == key]
        odd = total - sum(i["duration"] for i in same)
        name = f"{len(same)} 集 {codec} {w}x{h} {pix} {fps}fps"
        if codec not in COPYABLE or rotation or not fps or not (
                pix == "yuv420p" or pix == "yuv420p10le" and len(same) == len(infos)):
            why.append(f"{name}：这种格式不能原样拼")
        elif same[0]["w"] * same[0]["h"] < area * NEAR:
            why.append(f"{name}：有几集分辨率更高，会降低它们的画质")
        elif len(infos) - len(same) > CPU_CLIP_LIMIT and odd * COPYABLE[codec][2] >= total:
            why.append(f"{name}：其余几集转换起来更慢")
        elif best is None or odd * COPYABLE[codec][2] < best[0]:
            best = odd * COPYABLE[codec][2], key
    if not best:
        raise JobError("；".join(why[:4]))
    return best[1]


def differences(infos, key):
    """说明要重新编码的几集和多数集差在哪，例如「40 集：高 1920（多数 1922）」。"""
    names, why, first = ("编码", "宽", "高", "像素格式", "像素比例", "旋转", "帧率"), Counter(), {}
    for i in infos:
        if i["vkey"] != key:
            text = "，".join(f"{n} {a}（多数 {b}）" for n, a, b in zip(names, i["vkey"], key) if a != b)
            why[text] += 1
            first.setdefault(text, i["path"].name)
    return [f"{n} 集：{text}，如 {first[text]}" for text, n in why.most_common(5)]


def quick_merge(infos, out, workdir, cache=None, redo=()):
    """画面格式相同的原样保留，只转换不同的，再拼起来。声音不同时只重做声音。
    redo：格式虽然相同、也要重新编码的序号。workdir 里已经做好的集直接用。"""
    key = pick_base(infos)
    codec, w, h, pix, sar, _, fps = key
    to_ts, enc, _ = COPYABLE[codec]
    weight = Counter()
    for i in infos:
        weight[i["akey"]] += i["duration"]
    weight.pop(None, None)
    sound = weight.most_common(1)[0][0] if weight else (48000, 2)
    rate, channels = sound
    turn = {id(i) for n, i in enumerate(infos) if i["vkey"] != key or n in redo}
    odd = len(turn)
    voice = sum(id(i) not in turn and i["akey"] != sound for i in infos)
    if not redo:
        say(f"  {codec} {w}x{h}：{len(infos) - odd} 集画面原样保留"
            + (f"（其中 {voice} 集只重做声音）" if voice else "") + f"，{odd} 集需要转换")
        for line in differences(infos, key):
            say(f"    {line}")
    exact = Counter(i["fps"] for i in infos if i["vkey"] == key).most_common(1)[0][0]
    vf = (f"scale=iw*sar:ih,scale={w}:{h}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
          f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar={sar},fps={exact},format={pix}")

    def one(n, i):
        part, same = workdir / f"q{n:05d}.ts", id(i) not in turn
        if part.exists():
            return part, True
        cmd = ["-i", str(i["path"])]
        if i["a"] is None:
            cmd += ["-f", "lavfi", "-i", f"anullsrc=r={rate}:cl=stereo:d={i['duration']:.3f}",
                    "-map", f"0:{i['v']}", "-map", "1:a"]
        else:
            cmd += ["-map", f"0:{i['v']}", "-map", f"0:{i['a']}"]
        aac = ["-c:a", "aac", "-aac_coder", "fast", "-b:a", "160k", "-ar", str(rate), "-ac", str(channels)]
        if same:
            cmd += ["-c:v", "copy", "-bsf:v", to_ts]
            # 画面原样时不能用 -t，免得切掉最后几帧；声音自己补到一样长
            cmd += ["-c:a", "copy"] if i["akey"] == sound else [
                "-af", f"aresample={rate}:async=1:first_pts=0,apad=whole_dur={i['duration']:.3f}", *aac]
            ffmpeg([*cmd, "-f", "mpegts", str(part)])
        else:
            cmd += ["-vf", vf, "-af", f"aresample={rate}:async=1:first_pts=0,apad", "-t", f"{i['duration']:.3f}",
                    enc, *aac, "-f", "mpegts"]
            return part, convert(cmd, part, i, cache, allow_cpu=odd <= CPU_CLIP_LIMIT)
        return part, False

    if odd and not gpu():
        if odd > CPU_CLIP_LIMIT:
            raise GPUUnavailable(f"{odd} 集需要视频转码，超过 CPU 局部转码上限 {CPU_CLIP_LIMIT}；当前无 GPU，暂缓")
        say(f"  仅 {odd} 集需要转码，允许 CPU 局部转换（保留时间预算）", flush=True)
    parts = run_all(one, infos, "处理", lambda i: id(i) in turn)
    say("  合成整部视频…", flush=True)
    join_ts(parts, infos, out, workdir)


def bad_seams(out, infos):
    """每个接缝前后真正解码一次，看画面有没有坏；三种拼接方式都查。
    返回 {接缝前那一集的序号: ffmpeg 说的问题}。"""
    def seam(t):
        r = run(["ffmpeg", "-v", "error", "-ss", f"{max(0, t - 1):.3f}", "-i", str(out), "-t", "2", "-f", "null", "-"])
        said = r.stderr.strip()
        return said.splitlines()[0][-160:] if said else "无法解码" if r.returncode else ""
    at, seams = 0, []
    for i in infos[:-1]:
        at += i["duration"]
        seams.append(at)
    bad = {}
    with ThreadPoolExecutor(WORKERS) as ex:
        for n, said in enumerate(ex.map(seam, seams)):
            if said:
                bad[n] = said
            say(f"\r  检查接缝 {n + 1}/{len(seams)}  ", end="", flush=True)
    if seams:
        say()
    return bad


def check_seams(out, infos):
    bad = bad_seams(out, infos)
    if bad:
        n, said = next(iter(bad.items()))
        raise JobError(f"接缝处画面有问题（{len(bad)} 处，如 {infos[n]['path'].name} 之后：{said}）")


def quick_and_repair(infos, draft, tmp, cache, want):
    """快速拼接；接缝有问题时只重新编码它两边的集，不必整部重来。"""
    redo = set()
    for _ in range(3):
        quick_merge(infos, draft, tmp, cache, redo)
        check_output(draft, sum(i["duration"] for i in infos), len(infos), **want)
        bad = bad_seams(draft, infos)
        if not bad:
            break
        for n, said in list(bad.items())[:3]:
            say(f"    {infos[n]['path'].name} 和 {infos[n + 1]['path'].name} 之间：{said}")
        fresh = {m for n in bad for m in (n, n + 1)} - redo
        if not fresh:
            raise JobError(f"接缝处画面有问题，重新编码两边也没用（{len(bad)} 处）：{next(iter(bad.values()))}")
        say(f"  {len(bad)} 处接缝有问题，只重新编码旁边的 {len(fresh)} 集")
        for m in fresh:
            (tmp / f"q{m:05d}.ts").unlink(missing_ok=True)
        redo |= fresh
    else:
        raise JobError("接缝处画面有问题，修了几次还有")
    for p in tmp.glob("q*.ts"):
        p.unlink()


def merge(clips, out, cache=None, *, verified=None, quick_only=False):
    global _join_deadline
    _join_abort.clear()
    _join_deadline = time.monotonic() + JOIN_LIMIT
    try:
        return _merge(clips, out, cache, verified=verified, quick_only=quick_only)
    finally:
        _join_deadline = None
        _join_abort.clear()


def _merge(clips, out, cache=None, *, verified=None, quick_only=False):
    """quick_only：需要全部重新转码时直接报错，不做那件慢事。"""
    # Reuse checks from the same download attempt only if the files are unchanged.
    def identity(p):
        st = p.stat()
        return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
    def inspect(p):
        entry = (verified or {}).get(p)
        if entry is not None and entry[0] == identity(p):
            return entry[1]
        info = probe(p)
        check_complete(info)
        return info
    with ThreadPoolExecutor(WORKERS) as ex:
        infos = list(ex.map(inspect, clips))
    want = {"audio": any(i["a"] is not None for i in infos),
            "area": int(max(i["path_area"] for i in infos) * NEAR)}
    expected = sum(i["duration"] for i in infos)
    size = sum(c.stat().st_size for c in clips)
    # A complete standalone MP4 needs no concat or codec conversion.
    if len(clips) == 1 and clips[0].suffix.lower() == ".mp4":
        with tempfile.TemporaryDirectory(prefix=".tmp-", dir=out.parent) as tmp:
            draft = Path(tmp) / "out.mp4"
            shutil.copyfile(clips[0], draft)
            if draft.stat().st_size != size:
                raise JobError("单视频复制不完整")
            os.replace(draft, out)
        say("  单个完整 MP4，跳过拼接和转码，保留原画质")
        return expected
    if shutil.disk_usage(out.parent).free < size * 1.2:
        raise JobError(f"硬盘空间不够，至少需要 {size * 1.2 / 1e9:.1f} GB")
    with tempfile.TemporaryDirectory(prefix=".tmp-", dir=out.parent) as tmp:
        tmp = Path(tmp)
        draft = tmp / "out.mp4"
        done = False
        # Resume 028 using the exact legacy full-conversion commands and cache keys.
        resume = cache is not None and cache.name == "028" and any(cache.glob("*.ts"))
        if resume and gpu():
            say("  028 恢复模式：优先复用旧缓存，新分集限制码率")
            reencode(infos, draft, tmp, cache)
            check_output(draft, expected, len(clips), **want)
            check_seams(draft, infos)
            done = True
        if not done and len({i["sig"] for i in infos}) == 1:
            try:
                first = infos[0]
                maps = ["-map", f"0:{first['v']}"]
                if first["a"] is not None:
                    maps += ["-map", f"0:{first['a']}"]
                concat_copy(clips, maps, draft, tmp)
                check_output(draft, expected, len(clips), **want)
                check_seams(draft, infos)
                if probe(draft)["rotation"] != first["rotation"]:
                    raise JobError("画面方向丢失")
                say("  格式一致，直接拼接（无画质损失）")
                done = True
            except DeferredJoin:
                raise
            except JobError as e:
                say(f"  直接拼接不行，改用转换方式。原因: {e}")
        if not done:
            try:
                quick_and_repair(infos, draft, tmp, cache, want)
                done = True
            except DeferredJoin:
                raise
            except JobError as e:
                if quick_only:
                    raise
                reason = str(e)
                say(f"  快速拼接不行，改用全部转换（较慢）。原因: {e}")
                if expected / 4 > JOIN_LIMIT:
                    raise DeferredJoin(f"完整转码按4倍实时速度粗估 {hms(expected/4)}，超过30分钟预算；原因：{reason}") from e
                for p in tmp.glob("*.ts"):
                    p.unlink()
        if not done:
            if not gpu():
                raise GPUUnavailable("需要完整视频转码，当前无 GPU；跳过本任务，保留缓存")
            reencode(infos, draft, tmp, cache)
            check_output(draft, expected, len(clips), **want)
            check_seams(draft, infos)
        join_guard()
        os.replace(draft, out)
    return expected


# ---------- 上传 ----------

def youtube_client(base):
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    token, secret = base / "token.json", base / "client_secret.json"
    creds = Credentials.from_authorized_user_file(str(token), SCOPES) if token.exists() else None
    if creds and not creds.valid:
        try:
            creds.refresh(Request())
        except RefreshError:
            print("YouTube 登录已过期，需要重新登录。")
            creds = None
    if not creds:
        if not secret.exists():
            sys.exit(f"缺少 {secret.name}，请先按「使用说明.md」第 2 步设置 YouTube。拼好的视频已保存。")
        print("浏览器会打开 Google 登录页，请选择要上传到的频道。")
        creds = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES).run_local_server(port=0)
    token.touch(mode=0o600, exist_ok=True)
    token.write_text(creds.to_json(), encoding="utf-8")
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def send(request, sleep=time.sleep):
    """断点续传；网络出错时自动重试。"""
    import httplib2
    from googleapiclient.errors import HttpError
    failures, response = 0, None
    while response is None:
        try:
            status, response = request.next_chunk()
            failures = 0
            if status:
                print(f"\r  上传 {status.progress():.0%}", end="", flush=True)
        except HttpError as e:
            text = e.content.decode("utf-8", "replace") if isinstance(e.content, bytes) else str(e)
            if re.search(r"quotaExceeded|uploadLimitExceeded|rateLimitExceeded|dailyLimitExceeded", text):
                raise StopUploads("YouTube 今天的上传额度用完了，明天再运行会接着传") from e
            if e.resp.status < 500:
                raise JobError(f"YouTube 拒绝了上传: {text[:500]}") from e
            failures += 1
            problem = e
        except (OSError, httplib2.HttpLib2Error) as e:
            failures += 1
            problem = e
        else:
            continue
        if failures > 8:
            raise JobError(f"网络一直失败: {problem}")
        wait = min(60, 2 ** failures) + random.random()
        print(f"\n  网络出错，{wait:.0f} 秒后重试")
        sleep(wait)
    print("\r  上传 100%")
    return response


def upload(yt, path, title, description, cfg):
    from googleapiclient.http import MediaFileUpload
    body = {
        "snippet": {"title": re.sub(r"[<>]", "", title)[:100], "description": description,
                    "tags": cfg["tags"], "categoryId": str(cfg["category_id"])},
        "status": {"privacyStatus": cfg["privacy"], "selfDeclaredMadeForKids": cfg["made_for_kids"]},
    }
    media = MediaFileUpload(str(path), mimetype="video/mp4", chunksize=16 * 1024 * 1024, resumable=True)
    return send(yt.videos().insert(part="snippet,status", body=body, media_body=media))


# ---------- 主流程 ----------

def fingerprint(clips):
    text = json.dumps([[c.name, c.stat().st_size] for c in clips], ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def baidu_download(cfg, dest):
    print("从百度网盘下载（已下载过的会跳过）...")
    r = subprocess.run([sys.executable, "-m", "bypy", "syncdown", cfg["baidu_remote_dir"], str(dest)])
    if r.returncode:
        sys.exit("百度网盘下载没有全部成功，先不拼接，以免缺片段。请重新运行，会接着下载。")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", nargs="?", default="run", choices=["run", "plan", "merge", "upload", "download"])
    ap.add_argument("--dir", default=Path(__file__).resolve().parent, type=Path, help="工作目录")
    args = ap.parse_args(argv)
    base, cmd = args.dir.resolve(), args.command

    cfg_path = base / "config.json"
    user = json.loads(cfg_path.read_text(encoding="utf-8-sig")) if cfg_path.exists() else {}
    if set(user) - set(DEFAULTS):
        sys.exit(f"config.json 里有不认识的设置: {sorted(set(user) - set(DEFAULTS))}")
    cfg = DEFAULTS | user
    if cfg["privacy"] not in ("private", "unlisted", "public"):
        sys.exit("config.json 的 privacy 只能是 private / unlisted / public")
    src, dst = base / cfg["input_dir"], base / cfg["output_dir"]
    src.mkdir(parents=True, exist_ok=True)
    dst.mkdir(parents=True, exist_ok=True)

    if cmd == "download" or (cmd == "run" and cfg["baidu_auto_download"]):
        baidu_download(cfg, src)
        if cmd == "download":
            return 0

    find_tools()
    state_path = dst / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    folders = sorted((d for d in src.iterdir() if d.is_dir() and not d.name.startswith(".")),
                     key=lambda d: natural_key(d.name))
    loose = [f.name for f in src.iterdir() if f.suffix.lower() in VIDEO_EXT]
    if loose:
        print(f"注意: 「{src.name}」里有 {len(loose)} 个视频没放进子文件夹，会被忽略。")
    if not folders:
        print(f"「{src}」里还没有文件夹。每个长视频建一个文件夹，把小视频放进去再运行。")
        return 0

    yt, failed = None, []
    for folder in folders:
        name = folder.name
        print(f"\n【{name}】")
        try:
            clips = list_clips(folder)
            if not clips:
                print("  没有视频，跳过")
                continue
            job, fp = state.get(name, {}), fingerprint(clips)
            if job.get("youtube_id") and cmd != "plan":
                note = "" if job["fingerprint"] == fp else "（之后素材有变化；要重传请给文件夹改名）"
                print(f"  已上传过: https://youtu.be/{job['youtube_id']}{note}")
                continue
            out = dst / f"{name}.mp4"
            merged = job.get("fingerprint") == fp and out.exists()
            if cmd == "plan" or (cmd != "upload" and not merged):
                for n, c in enumerate(clips, 1):
                    print(f"  {n:>3}. {c.name}")
                warning = gap_warning(clips)
                if warning:
                    print(f"  ⚠ {warning}")
            if cmd == "plan":
                continue
            if not merged:
                if cmd == "upload":
                    print("  还没拼接（或素材有变化），跳过")
                    continue
                seconds = merge(clips, out)
                job = state[name] = {"fingerprint": fp, "seconds": seconds}
                write_json(state_path, state)
                print(f"  拼好了: {out.name}  时长 {hms(seconds)}  {out.stat().st_size / 1e6:.0f} MB")
            if cmd == "merge":
                continue
            if job["seconds"] > YT_MAX_SECONDS or out.stat().st_size > YT_MAX_BYTES:
                raise JobError("超过 YouTube 上限（12 小时 / 256 GB），请拆成两个文件夹")
            yt = yt or youtube_client(base)
            desc = folder / "description.txt"
            text = desc.read_text(encoding="utf-8-sig") if desc.exists() else cfg["description"]
            res = upload(yt, out, name, text, cfg)
            job["youtube_id"] = res["id"]
            write_json(state_path, state)
            actual = res.get("status", {}).get("privacyStatus")
            print(f"  已上传到频道「{res.get('snippet', {}).get('channelTitle', '?')}」({actual}): "
                  f"https://youtu.be/{res['id']}")
            if actual and actual != cfg["privacy"]:
                print(f"  ⚠ 设置的是 {cfg['privacy']}，YouTube 实际给的是 {actual}，请到 YouTube Studio 查看")
            if cfg["delete_merged_after_upload"]:
                out.unlink()
        except StopUploads as e:
            print(f"\n  {e}")
            failed.append(name)
            break
        except (JobError, OSError) as e:
            print(f"  ✗ {e}")
            failed.append(name)
    print("\n" + (f"有 {len(failed)} 个没完成: {'、'.join(failed)}" if failed else "全部完成"))
    return 1 if failed else 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    sys.exit(main())
