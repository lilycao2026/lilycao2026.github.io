"""标题、简介、标签。只用能核实的信息：剧名、实际集数、素材自带或查到的简介；没有就写基础版，不编剧情。"""
import re

CHANNEL = "桃桃漫劇"
TITLE_MAX, DESC_MAX_BYTES = 100, 5000
# 只在剧名或已核实的简介里真的出现这些字时，才加对应题材
GENRES = [
    (r"重生", "重生"), (r"逆袭|翻身|崛起", "逆襲"), (r"萌宝|萌娃|奶娃|幼崽|小奶包|宝宝", "萌寶"),
    (r"团宠", "團寵"), (r"穿越|穿成|穿书|胎穿|魂穿", "穿越"), (r"王府|王爷|王妃|皇帝|皇后|皇子|太子|公主|侯府|嫡女|庶女|将军|丞相|皇宫|后宫|宫斗", "古風"),
    (r"总裁|豪门|千金", "豪門"), (r"首富|经商|开店|赚钱", "致富"), (r"真假千金|假千金|真千金|马甲|隐藏身份|身份曝光", "身份反轉"),
    (r"修仙|仙尊|仙帝|剑仙|宗门|飞升|渡劫", "修仙"), (r"玄幻|武魂|斗气|神帝", "玄幻"), (r"末世|丧尸|天灾|末日", "末世"),
    (r"系统", "系統"), (r"随身空间|空间|囤货", "空間囤貨"), (r"神医|医妃|医圣", "神醫"), (r"复仇|报仇", "復仇"),
    (r"甜宠|宠妻|宠上天", "甜寵"), (r"七零|八零|九零|年代", "年代"), (r"种田|农门|农家", "種田"), (r"虐渣|打脸", "虐渣打臉"),
    (r"流放|逃荒", "流放逃荒"), (r"悬疑|诡异|灵异|捉鬼|鬼王|闹鬼", "懸疑靈異"),
]
KIDS = re.compile(r"儿歌|早教|启蒙|幼儿|童谣|儿童故事|睡前故事|识字|宝宝巴士")
AD = re.compile(r"微信|公众号|关注|扫码|二维码|加群|QQ|VX|V信|https?:|www\.|网盘|资源|倒卖|更多.*剧", re.I)
_cc = {}


def _convert(mode, text):
    if mode not in _cc:
        from opencc import OpenCC
        _cc[mode] = OpenCC(mode)
    return _cc[mode].convert(text)


def trad(text):
    # 剧名里的「冷面」都是说人冷淡，OpenCC 却当成吃的面
    return re.sub(r"冷麵(?![館店攤條湯])", "冷面", _convert("s2tw", text))


def simp(text):
    return _convert("t2s", text)


def clean_name(folder):
    """「184.搬空王府成女首富（173集）」->「搬空王府成女首富」；《1980重生》这类开头的数字保留。"""
    s = re.sub(r"^\s*\d+\s*[.、．,，_\-—\s:：]+", "", folder).strip()
    book = re.search(r"《([^》]+)》", s)
    if book:
        return book[1].strip()
    info = r"\d+\s*[集话]|完结|完結|全集|高清|超清|蓝光|1080|720|4[kK]|更新|连载|漫剧|动态漫|短剧|无水印|原版|字幕"
    s = re.sub(rf"[（(【\[][^）)】\]]*(?:{info})[^）)】\]]*[）)】\]]", "", s)
    s = re.sub(r"[\s_\-—·]*(?:第?\d+\s*[-~—至]\s*\d+\s*集|[全共]?\s*\d+\s*集全?|全集|已?完结|已?完結|高清|超清|1080[pP]?|4[kK]|\s)+$", "", s)
    return s.strip(" -_—·.") or folder.strip()


def clean_synopsis(text):
    """去掉资源包简介里的广告行；太短就当没有。"""
    lines = [l.strip() for l in (text or "").splitlines()]
    out = " ".join(l for l in lines if l and not AD.search(l))
    out = re.sub(r"^(?:剧情)?(?:简介|介绍)\s*[:：]\s*", "", re.sub(r"[<>]", "", out)).strip()
    return out[:1200] if len(out) >= 20 else ""


def genres(name, synopsis=""):
    text = simp(name + " " + synopsis)
    return [g for pat, g in GENRES if re.search(pat, text)]


def made_for_kids(name, synopsis, row_value=""):
    """返回 (True/False/None, 依据)。None = 不替你申报，由你在 Studio 决定（公开前 YouTube 会要求选）。"""
    v = (row_value or "").lower()
    from .store import NO, YES
    if v in YES or v in NO:
        return v in YES, "授權清單填寫"
    text = simp(name + synopsis)
    if KIDS.search(text):
        return None, "像兒童內容，需要你確認"
    found = genres(name, synopsis)
    if found:
        return False, "劇情題材面向一般觀眾：" + "、".join(found[:4])
    return None, "資料不足，需要你確認"


def span(info):
    if info.get("finished"):
        return "全集完結"
    if info.get("last") and info["last"] > 1:
        return f"第1-{info['last']}集"
    return ""


def clip(text, limit):
    return text if len(text) <= limit else text[:limit - 1] + "…"


def title(name, info, tags):
    t = trad(name)
    s = span(info)
    out = t + (f"【{s}】" if s else "")
    words = [g for g in tags if g not in out][:3]
    for extra in (["｜" + " ".join(words)] if words else []) + ["｜漫劇"]:
        if len(out + extra) <= TITLE_MAX:
            out += extra
    return clip(re.sub(r"[<>]", "", out), TITLE_MAX)


def valid_title(text, name, info):
    """精品标题必须含原剧名、不超长、没确认完结就不能写完结。"""
    t = (text or "").strip()
    return bool(t) and "\n" not in t and len(t) <= TITLE_MAX and not re.search(r"[<>]", t) and trad(name) in t \
        and (info.get("finished") or not re.search(r"全集|完結|完结|大結局", t))


def hashtags(tags):
    return " ".join("#" + re.sub(r"\W", "", t) for t in ["漫劇", *tags[:5], CHANNEL])


def description(name, info, tags, synopsis="", licensor="", authorized=False):
    t = trad(name)
    eps = {"全集完結": f"全 {info['last']} 集完整收錄。" if info.get("last") else "全集完整收錄。"}.get(
        span(info), f"本影片收錄第 1 至 {info['last']} 集。" if span(info) else "")
    blocks = [f"《{t}》" + (f"\n原名：{name}" if name != t else "")]
    blocks.append(trad(synopsis) if synopsis else
                  f"漫劇《{t}》" + (f"，題材：{'、'.join(tags)}" if tags else "") + "。")
    if eps:
        blocks.append(eps)
    if tags and synopsis:
        blocks.append("題材：" + "、".join(tags))
    blocks.append(f"歡迎訂閱「{CHANNEL}」，持續更新繁體中文漫劇。")
    blocks.append((f"版權方：{trad(licensor)}。" if licensor else "") + ("本影片經授權發佈，" if authorized else "")
                  + "版權歸原權利人所有，未經許可請勿轉載。")
    blocks.append(hashtags(tags))
    out = "\n\n".join(re.sub(r"[<>]", "", b) for b in blocks)
    while len(out.encode()) > DESC_MAX_BYTES:
        blocks[1] = blocks[1][:-100]
        out = "\n\n".join(blocks)
    return out


def video_tags(name, tags, marker):
    """YouTube 标签总长上限 500；marker 用来核实某部有没有传过。"""
    out, size = [marker], len(marker)
    for t in dict.fromkeys([trad(name), name, "漫劇", *tags, "漫劇全集", CHANNEL]):
        if t == "漫劇全集":
            continue
        t = t.replace(",", " ").replace('"', "")
        if size + len(t) + 3 <= 450:
            out.append(t)
            size += len(t) + 3
    return out


def premium_title(name, info, tags, synopsis, rivals, ask):
    """精品模式：只有拿到可靠简介才让 AI 改写；结果不合格就返回 None，用快速标题。"""
    if not synopsis or not ask:
        return None
    prompt = (f"為漫劇寫一個 YouTube 標題，繁體中文，最多 80 字，只輸出標題本身。\n必須原樣包含劇名「{trad(name)}」。\n"
              f"只能使用下面簡介裡有的情節，不可編造。{'可加「全集完結」。' if info.get('finished') else '不可寫完結或全集。'}\n"
              f"簡介：{trad(synopsis)[:600]}\n題材：{'、'.join(tags)}\n"
              f"同類熱門標題（只參考風格）：{' / '.join(rivals[:5])}")
    try:
        got = trad(str(ask(prompt)).strip().strip("「」\"'"))
    except Exception:  # AI 服务不可用不能挡住整批
        return None
    return got if valid_title(got, name, info) else None
