"""Burn periodic subscription reminders into new, non-kids uploads."""
import json
import os
import subprocess
import tempfile
from pathlib import Path
from PIL import Image, ImageDraw
from .cover import font

START = 30
INTERVAL = 900
DURATION = 5

def append(path, brand):
    try:
        return _append(path, brand)
    except (subprocess.SubprocessError, OSError, RuntimeError, ValueError, KeyError, StopIteration) as e:
        print(f'  订阅提醒未完成（{type(e).__name__}），保留原视频继续上传', flush=True)
        return 0


def _append(path, brand):
    path = Path(path)
    def run(args):
        return subprocess.run(args, capture_output=True, check=True, timeout=600).stdout
    def probe(p):
        return json.loads(run(["ffprobe","-v","error","-show_streams","-show_format","-of","json",str(p)]))
    src = probe(path)
    v = next(s for s in src["streams"] if s["codec_type"] == "video")
    w,h = v["width"],v["height"]
    duration = float(src["format"]["duration"])
    start = START if duration > START + DURATION else max(0, duration/3)
    with tempfile.TemporaryDirectory(prefix=".subscribe-",dir=path.parent) as d:
        d=Path(d)
        bw,bh=max(2,int(w*.30)),max(2,int(h*.12))
        im=Image.new("RGBA",(bw,bh),(0,0,0,0))
        draw=ImageDraw.Draw(im)
        draw.rounded_rectangle((0,0,bw-1,bh-1),radius=max(2,bh//5),fill="#bd1833")
        label="Subscribe" if brand=="bl" else "免費訂閱"
        size=max(10,int(bh*.54))
        f=font(size)
        while draw.textlength(label,font=f)>bw*.86 and size>8:
            size-=1
            f=font(size)
        draw.text((bw/2,bh/2),label,font=f,anchor="mm",fill="white")
        png=d/"badge.png"
        im.save(png)
        out=d/"out.mp4"
        expr=f"gte(t,{start})*lt(mod(t-{start},{INTERVAL}),{DURATION})"
        filt=f"[0:v:0][1:v:0]overlay=x=W-w-W*0.035:y=H*0.045:enable='{expr}'[v]"
        base=["ffmpeg","-v","error","-y","-i",str(path),"-i",str(png),"-filter_complex",filt,
              "-map","[v]","-map","0:a?","-map_metadata","-1","-map_chapters","-1"]
        for enc in (["-c:v","h264_nvenc","-preset","p4","-cq","20","-b:v","0"],
                    ):
            try:
                run(base+enc+["-pix_fmt","yuv420p","-c:a","copy","-movflags","+faststart",str(out)])
                break
            except subprocess.CalledProcessError as e:
                raise RuntimeError("GPU subscription overlay unavailable") from e
        actual=float(probe(out)["format"]["duration"])
        if abs(actual-duration)>0.5:
            raise RuntimeError("Subscription overlay changed video duration")
        # Check the rendered badge region at the first reminder.
        frame=d/"verify.png"
        run(["ffmpeg","-v","error","-y","-ss",str(min(start+1,duration*.95)),"-i",str(out),"-frames:v","1",str(frame)])
        with Image.open(frame) as check:
            x=int(w-bw-w*.035)+bw//10
            y=int(h*.045)+bh//2
            red,green,blue=check.convert("RGB").getpixel((x,y))
            if red<100 or red<green*1.5 or red<blue*1.3:
                raise RuntimeError("Subscription overlay verification failed")
        os.replace(out,path)
        print("  已嵌入周期订阅提醒并验证首个提醒画面",flush=True)
        return 0
