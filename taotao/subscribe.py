"""Optional, time-bounded subscription end card. Never re-encode source video."""
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from PIL import Image, ImageDraw
from .cover import font

LIMIT = 60
DURATION = 4

def append(path, brand):
    deadline = time.monotonic() + LIMIT
    def run(args):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("subscription budget exhausted")
        return subprocess.run(args, capture_output=True, check=True, timeout=left).stdout
    def probe(p):
        return json.loads(run(["ffprobe","-v","error","-show_streams","-show_format",
                               "-show_data_hash","md5","-of","json",str(p)]))
    def signature(s):
        return tuple(s.get(k) for k in ("codec_name","profile","width","height","pix_fmt",
                     "sample_aspect_ratio","field_order","sample_rate","channels","channel_layout",
                     "time_base","extradata_hash"))
    try:
        src = probe(path)
        streams = src["streams"]
        if len(streams) != 2 or [s["codec_type"] for s in streams] != ["video","audio"]:
            return 0
        v,a = streams
        if v["codec_name"] != "h264" or a["codec_name"] != "aac" or v["pix_fmt"] != "yuv420p":
            return 0
        if v.get("side_data_list") or v.get("sample_aspect_ratio") not in ("1:1",None):
            return 0
        if v.get("profile") not in ("High","Main","Constrained Baseline","Baseline"):
            return 0
        if a.get("profile") != "LC" or a.get("channels") not in (1,2):
            return 0
        w,h = v["width"],v["height"]
        if min(w,h)<240 or max(w,h)>3840 or w%2 or h%2:
            return 0
        duration = float(src["format"]["duration"])
        if duration + DURATION > 43200:
            return 0
        with tempfile.TemporaryDirectory(prefix=".subscribe-",dir=path.parent) as d:
            d=Path(d)
            im=Image.new("RGB",(w,h),"#181527" if brand=="bl" else "#402437")
            draw=ImageDraw.Draw(im)
            lines = (["BL ROMANCE THEATRE","Love the story?","Stay for more.","Subscribe","More BL romance awaits."]
                     if brand=="bl" else ["桃桃漫劇","好劇不斷","追劇不迷路","免費訂閱","更多精彩漫劇等你來看"])
            accent="#7952b3" if brand=="bl" else "#e34c73"
            for n,(line,y,scale) in enumerate(zip(lines,(.17,.34,.46,.66,.83),(.045,.085,.085,.065,.04))):
                size=max(12,int(min(w,h)*scale))
                f=font(size)
                while draw.textlength(line,font=f)>w*.86 and size>10:
                    size-=2
                    f=font(size)
                if n==3:
                    tw=draw.textlength(line,font=f)
                    draw.rounded_rectangle((w/2-tw/2-size*.65,h*y-size*.85,w/2+tw/2+size*.65,h*y+size*.85),
                                           radius=max(4,size//3),fill=accent)
                draw.text((w/2,h*y),line,font=f,anchor="mm",fill="white")
            im.save(d/"card.png")
            card=d/"card.mp4"
            profile={"High":"high","Main":"main","Baseline":"baseline","Constrained Baseline":"baseline"}[v["profile"]]
            tb=v.get("time_base","1/90000").split("/")
            if tb[0]!="1":
                return 0
            run(["ffmpeg","-v","error","-y","-loop","1","-framerate",v["r_frame_rate"],"-i",str(d/"card.png"),
                 "-f","lavfi","-i","anullsrc=r="+a["sample_rate"]+":cl="+("mono" if a["channels"]==1 else "stereo"),
                 "-t",str(DURATION),"-c:v","libx264","-preset","ultrafast","-profile:v",profile,
                 "-level:v",str(v["level"]/10),"-pix_fmt","yuv420p","-video_track_timescale",tb[1],
                 "-c:a","aac","-ar",a["sample_rate"],"-ac",str(a["channels"]),str(card)])
            cs=probe(card)["streams"]
            if [signature(x) for x in streams] != [signature(x) for x in cs]:
                print("  订阅卡参数不完全兼容，保留原视频",flush=True)
                return 0
            # Relative symlink avoids quoting arbitrary source filenames in concat list.
            (d/"source.mp4").symlink_to(path.resolve())
            (d/"list.txt").write_text("file 'source.mp4'\nfile 'card.mp4'\n",encoding="utf-8")
            out=d/"out.mp4"
            run(["ffmpeg","-v","error","-y","-f","concat","-safe","0","-i",str(d/"list.txt"),
                 "-map","0:v:0","-map","0:a:0","-c","copy","-movflags","+faststart",str(out)])
            result=probe(out)
            actual=float(result["format"]["duration"])
            if abs(actual-duration-DURATION)>0.5 or out.stat().st_size<path.stat().st_size*.98:
                return 0
            run(["ffmpeg","-v","error","-xerror","-ss",str(max(0,duration-1)),"-i",str(out),
                 "-t","5","-f","null","-"])
            os.replace(out,path)
            print("  已追加4秒订阅卡（原视频无损复制）",flush=True)
            return actual-duration
    except Exception as e:
        print(f"  订阅卡跳过，原视频照常上传：{type(e).__name__}: {str(e)[:180]}",flush=True)
        return 0
