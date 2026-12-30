"""封面：1280×720。只裁切、模糊背景和加字，不重画人物，所以长相和服装一定和原剧一致。"""
import io
import json
import re
import subprocess
import warnings
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from . import ItemError, meta

W, H, MAX_BYTES = 1280, 720, 2_000_000
GOOD = re.compile(r"海报|封面|poster|cover|主图|宣传", re.I)
BAD = re.compile(r"二维码|扫码|广告|群|公众号|微信|关注|qr|logo|说明|必看|防", re.I)
FONTS = ["/usr/share/fonts/opentype/noto/NotoSansCJK-Black.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"]


@lru_cache(maxsize=64)
def font(size):
    for f in FONTS:
        if Path(f).exists():
            for i in range(12):
                try:
                    got = ImageFont.truetype(f, size, index=i)
                except OSError:
                    break
                if "TC" in got.getname()[0]:
                    return got
            return ImageFont.truetype(f, size)
    raise ItemError("缺少中文字体（fonts-noto-cjk）")


def load(path):
    try:
        im = ImageOps.exif_transpose(Image.open(path))
        im.load()
        return im.convert("RGB")
    except Exception:
        return None


def has_qr(im):
    small = np.array(ImageOps.contain(im, (1000, 1000)).convert("L"))
    try:
        ok, pts = cv2.QRCodeDetector().detect(small)
        if not ok:
            return False
        return cv2.contourArea(np.asarray(pts, np.float32).reshape(-1, 1, 2)) > small.size * 0.004
    except cv2.error:
        return False


def sharpness(gray):
    return float(cv2.Laplacian(cv2.resize(gray, (480, max(1, 480 * gray.shape[0] // gray.shape[1]))), cv2.CV_64F).var())


def pick_file(images):
    """按文件名先排好候选海报；明显是二维码、广告的不要。"""
    ok = [i for i in images if not BAD.search(i["name"]) and i["size"] > 20_000]
    return sorted(ok, key=lambda i: (not GOOD.search(i["name"]), i.get("dir", "").count("/"), -i["size"]))[:6]


def pick_poster(paths):
    """从下载好的候选里选清晰、够大、不带二维码的。没有合适的返回 None。"""
    best = None
    for rank, p in enumerate(paths):
        im = load(p)
        if im is None or min(im.size) < 360 or not 0.4 <= im.width / im.height <= 2.6 or has_qr(im):
            continue
        g = np.array(im.convert("L"))
        s = min(im.width * im.height / 1e6, 3) + min(sharpness(g) / 300, 2) + (2 if GOOD.search(Path(p).name) else 0) - rank * .1
        if g.std() > 18 and (best is None or s > best[0]):
            best = (s, p)
    return best and best[1]


def _faces(gray):
    if not hasattr(cv2, "CascadeClassifier"):
        return []
    c = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    return list(c.detectMultiScale(gray, 1.1, 6, minSize=(gray.shape[1] // 10,) * 2))


def frame_score(im):
    a = np.array(im)
    g = cv2.cvtColor(a, cv2.COLOR_RGB2GRAY)
    mean, std = g.mean(), g.std()
    if not 35 < mean < 225 or std < 28:  # 黑场、白场、纯色
        return -1
    hsv = cv2.cvtColor(a, cv2.COLOR_RGB2HSV)
    h, w = g.shape
    edges = cv2.Canny(cv2.resize(g, (320, 320 * h // w)), 80, 160)
    mid = edges[edges.shape[0] // 6: edges.shape[0] * 3 // 4, 60:260].mean() / (edges.mean() + 1)
    face = max((fw * fh / (w * h) for _, _, fw, fh in _faces(g)), default=0)
    return min(sharpness(g) / 200, 2.5) + hsv[..., 1].mean() / 128 + std / 60 + min(mid, 1.5) + min(face * 15, 3)


def best_frame(video, out, samples=36):
    """没有海报时，从前面几集里取清晰、主体居中的原始画面。"""
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(video)],
                       capture_output=True, text=True)
    try:
        total = float(json.loads(r.stdout)["format"]["duration"])
    except (ValueError, KeyError):
        raise ItemError("读不出成品时长，无法取封面画面") from None
    end, best = min(total, 1500), None
    for n in range(samples):
        t = end * (n + .5) / samples
        r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1",
                            "-f", "image2pipe", "-c:v", "bmp", "-"], stdin=subprocess.DEVNULL, capture_output=True)
        try:
            im = Image.open(io.BytesIO(r.stdout)).convert("RGB")
        except Exception:
            continue
        s = frame_score(im)
        if best is None or s > best[0]:
            best = (s, im, t)
    if best is None or best[0] < 0:
        raise ItemError("视频里找不到能做封面的画面")
    best[1].save(out, quality=95)
    return best[2]


def _words(text):
    """按词切开，换行时不把「空間」拆成两行；没装 jieba 就按字。"""
    if not re.search(r"[\u3400-\u9fff]", text):
        return re.findall(r"\S+\s*", text) or [text]
    try:
        with warnings.catch_warnings():  # jieba 自己的语法警告，看着像报错
            warnings.simplefilter("ignore")
            import jieba
        jieba.setLogLevel(60)
        out, at = [], 0
        for w in jieba.cut(meta.simp(text)):  # 简繁一字对一字，长度相同
            out.append(text[at:at + len(w)])
            at += len(w)
        words = out if at == len(text) else list(text)
    except ImportError:
        words = list(text)
    out = []
    for w in words:  # 标点跟着前一个词，太长的词拆开
        if out and w[0] in "，。、！？：；）」』》…,.!?":
            out[-1] += w
        else:
            out += [w[i:i + 6] for i in range(0, len(w), 6)]
    return out


def _wrap(text, n):
    """分成最多 n 行，长度尽量平均。"""
    words = _words(text)
    for size in range(-(-len(text) // n), len(text) + 1):
        lines = [""]
        for w in words:
            if lines[-1] and len(lines[-1]) + len(w) > size:
                lines.append("")
            lines[-1] += w
        if len(lines) <= n:
            return lines
    return [text]


def fit_text(text, width, height, biggest=170, smallest=40):
    """选能放下的最大字号；太长放不下就截断。"""
    text = text or '…'
    while True:
        best = None
        for n in range(1, 6):
            lines = _wrap(text, n)
            for size in range(biggest, smallest - 1, -4):
                f = font(size)
                if len(lines) * size * 1.18 <= height and max(f.getlength(l) for l in lines) + size * .2 <= width:
                    if best is None or size > best[1]:
                        best = (lines, size)
                    break
        if best:
            return best
        if len(text) <= 2:
            return [text], smallest
        text = text[:-2].rstrip("…") + "…"


def _text(im, xy, lines, size, center=False, fill=(255, 226, 64)):
    d, y = ImageDraw.Draw(im), xy[1]
    f, edge = font(size), max(4, size // 13)
    for n, l in enumerate(lines):
        x = xy[0] - (f.getlength(l) / 2 if center else 0)
        d.text((x + edge * .8, y + edge * .8), l, font=f, fill=(0, 0, 0), stroke_width=edge + 2, stroke_fill=(0, 0, 0))
        d.text((x, y), l, font=f, fill=fill, stroke_width=edge, stroke_fill=(25, 8, 8))
        y += int(size * 1.18)
    return y


def _badge(im, x, y, text, size=44):
    d, f = ImageDraw.Draw(im), font(size)
    w = f.getlength(text)
    d.rounded_rectangle((x, y, x + w + 44, y + size + 26), 14, fill=(206, 24, 38), outline=(255, 255, 255), width=3)
    d.text((x + 22, y + 13 + size / 2), text, font=f, fill=(255, 255, 255), anchor="lm")


def make(poster, name, info, out):
    """横版：铺满，标题压在下方；竖版/方形：模糊背景 + 完整海报在右 + 大标题在左。"""
    im = load(poster)
    if im is None:
        raise ItemError("海报打不开")
    title, mark = meta.trad(name), meta.span(info)
    season_match = re.search(r"第\s*[0-9０-９一二三四五六七八九十百兩]+\s*季$", title)
    season = season_match.group().replace(" ", "") if season_match else ""
    if season:
        title = title[:season_match.start()].rstrip() or title
    if im.width / im.height >= 1.5:
        if season:
            title += " " + season
        cv = ImageOps.fit(im, (W, H), Image.LANCZOS, centering=(.5, .3))
        shade = Image.new("L", (1, H))
        shade.putdata([int(max(0, (y - H * .5) / (H * .5)) ** .8 * 215) for y in range(H)])
        cv.paste((8, 6, 14), mask=shade.resize((W, H)))
        lines, size = fit_text(title, W - 110, 235, 150)
        _text(cv, (W / 2, H - 28 - int(len(lines) * size * 1.18)), lines, size, center=True)
        if mark:
            _badge(cv, 32, 28, mark)
    else:
        cv = ImageOps.fit(im, (W, H), Image.BILINEAR, centering=(.5, .25)).filter(ImageFilter.GaussianBlur(32))
        cv = Image.blend(cv, Image.new("RGB", (W, H), (14, 8, 22)), .48)
        # Fill the right panel with original artwork; no generated faces.
        panel_w = 610
        x = W - panel_w
        fg = ImageOps.contain(im, (panel_w, H), Image.LANCZOS)
        panel = ImageOps.fit(im, (panel_w, H), Image.BILINEAR).filter(ImageFilter.GaussianBlur(24))
        panel.paste(fg, ((panel_w - fg.width) // 2, (H - fg.height) // 2))
        fg = panel
        mask = Image.new("L", (panel_w, 1))
        mask.putdata([min(255, int(i * 255 / 90)) for i in range(panel_w)])
        cv.paste(fg, (x, 0), mask.resize((panel_w, H)))
        shade = Image.new("L", (W, 1))
        shade.putdata([int(155 * max(0, min(1, (x + 90 - i) / 150))) for i in range(W)])
        cv.paste((10, 8, 12), mask=shade.resize((W, H)))
        room = x - 82
        season_size = 72
        reserve = (96 if season else 0) + (100 if mark else 0)
        lines, size = fit_text(title, room, 600 - reserve, 230)
        tall = int(len(lines) * size * 1.18) + reserve
        y = _text(cv, (44, max(24, (H - tall) // 2 - 12)), lines, size)
        if season:
            y = _text(cv, (44, y + 6), [season], season_size, fill=(255, 255, 255))
        if mark:
            _badge(cv, 46, y + 14, mark)
    for q in range(92, 40, -6):
        buf = io.BytesIO()
        cv.save(buf, "JPEG", quality=q, optimize=True, subsampling=0)
        if buf.tell() <= MAX_BYTES:
            break
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".new")
    tmp.write_bytes(buf.getvalue())
    tmp.replace(out)
    check(out)
    return out


def check(path):
    im = load(path)
    if im is None or im.size != (W, H) or Path(path).stat().st_size > MAX_BYTES:
        raise ItemError("封面不合格")
