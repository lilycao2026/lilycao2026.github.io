"""从文件名认出集数，检查缺集和重复，给出正确顺序。认不出就报错，绝不瞎猜顺序。"""
import re
from collections import defaultdict
from pathlib import PurePosixPath

import video_joiner as vj
from . import ItemError

MAX_EP = 3000
EXTRA = re.compile(r"预告|花絮|片花|彩蛋|先导|宣传片|trailer", re.I)
FINALE = re.compile(r"大结局|大結局|终章")
NOISE = re.compile(r"(?<!\d)(?:2160|1440|1080|720|540|480)[pP]?(?!\d)|(?<![A-Za-z0-9])[248][kK](?![A-Za-z0-9])|[hHxX]\.?26[45]|\d+\s*fps", re.I)
COPY = re.compile(r"\s*(?:[(（]\d{1,2}[)）]|-?\s*副本)$")
HASHY = re.compile(r"^(?=.*[a-z])(?=.*\d)[0-9a-z]{20,}$", re.I)
PART = re.compile(r"(?<=[\d集话話回）)\s_-])[(（]?([上中下])[)）]?$")

RANGES = [r"第?\s*(\d+)\s*(?:集|话|話)?\s*[-~～—至到]\s*第?\s*(\d+)\s*(?:集|话|話)?"]
SINGLES = [r"第\s*(\d+)\s*[集话話回章]", r"(?<![A-Za-z])[Ee][Pp]?\s*[._-]?\s*(\d+)", r"(?:S\d+)[Ee](\d+)",
           r"(\d+)\s*[集话話]", r"^\D?(\d+)(?!\d)", r"(\d+)\D*$"]


def declared(folder):
    """文件夹名写了多少集、有没有明说完结。返回 (集数或 None, 是否写明完结)。"""
    m = re.search(r"全\s*(\d+)\s*集|(\d+)\s*集\s*全|(\d+)\s*集", folder)
    count = int(next(g for g in m.groups() if g)) if m else None
    done = bool(re.search(r"全集|全\s*\d+\s*集|\d+\s*集\s*全|完结|完結|大结局|大結局", folder))
    if re.search(r"未完结|未完結|连载|連載|更新中|更新至|更新到|更至", folder):
        done = False
    return count, done


def _stem(name):
    s = PurePosixPath(name).stem
    s = re.sub(r"第([零〇一二两三四五六七八九十百]+)", lambda m: f"第{vj.cn_number(m[1])}", s)
    return NOISE.sub(" ", COPY.sub("", s)).strip()


def _split(stem):
    m = PART.search(stem)
    return (stem[:m.start()].strip(), "上中下".index(m[1]) + 1) if m else (stem, 0)


def _numbers(stems):
    """试每一种编号写法，选能让所有文件编号都不同（或几乎都不同）的那一种。"""
    if sum(bool(HASHY.match(s)) for s in stems) * 2 > len(stems):
        return None
    got = []
    for pat in RANGES:
        hit = [re.search(pat, s) for s in stems]
        if all(hit):
            spans = sorted((int(m[1]), int(m[2])) for m in hit)
            if all(a <= b <= MAX_EP for a, b in spans) and any(a < b for a, b in spans) \
                    and all(x[1] < y[0] for x, y in zip(spans, spans[1:])):
                return [(int(m[1]), int(m[2])) for m in hit]
    for rank, pat in enumerate(SINGLES):
        hit = [re.search(pat, s) for s in stems]
        if all(hit):
            nums = [int(m[1]) for m in hit]
            if max(nums) <= MAX_EP:
                got.append((nums, rank))
    columns = [re.findall(r"\d+", s) for s in stems]
    if len({len(c) for c in columns}) == 1:
        for col in zip(*columns):
            nums = [int(n) for n in col]
            if max(nums) <= MAX_EP:
                got.append((nums, 50))
    if not got:
        return None
    uniq = lambda n: len(set(n))
    nums, _ = max(got, key=lambda g: (uniq(g[0]), -(max(g[0]) - min(g[0]) + 1 - uniq(g[0])), -g[1]))
    return [(n, n) for n in nums]


def _order(files):
    """一个文件夹内排序。返回 (有序列表, 覆盖的集数集合, 提示)。"""
    notes = []
    main = [f for f in files if not EXTRA.search(f["name"])]
    if len(main) < len(files):
        notes.append(f"跳过预告/花絮 {len(files) - len(main)} 个")
    if not main:
        raise ItemError("只有预告或花絮，没有正片")
    if len(main) == 1:
        return main, set(), notes
    split = [_split(_stem(f["name"])) for f in main]
    last = [i for i, (s, _) in enumerate(split) if FINALE.search(s) and not re.search(r"\d", s)]
    rest = [i for i in range(len(main)) if i not in last]
    if len(last) > 1 or not rest:
        raise ItemError("有几个「大结局」文件，分不清先后")
    nums = _numbers([split[i][0] for i in rest])
    if nums is None:
        raise ItemError("文件名看不出集数，无法确定顺序（例如乱码文件名）。请在百度网盘里把文件改成 001、002… 后重试")
    keyed = [(a, b, split[i][1], main[i]) for i, (a, b) in zip(rest, nums)]
    if last:
        end = max(b for _, b, _, _ in keyed) + 1
        keyed.append((end, end, split[last[0]][1], main[last[0]]))
    slots = defaultdict(list)
    for k in keyed:
        slots[k[0], k[2]].append(k)
    out = []
    for (n, part), same in sorted(slots.items(), key=lambda x: x[0]):
        if len({k[3]["size"] for k in same}) > 1:
            raise ItemError(f"第 {n} 集有 {len(same)} 个不同的文件：" + "、".join(k[3]["name"] for k in same[:3]))
        if len(same) > 1:
            notes.append(f"第 {n} 集重复，只用一份")
        out.append(same[0])
    for n in {k[0] for k in out}:
        parts = sorted(k[2] for k in out if k[0] == n)
        if parts != [0] and parts not in ([1, 2], [1, 2, 3], [1, 3]):
            raise ItemError(f"第 {n} 集的上/中/下不完整")
    cover = {e for a, b, _, _ in out for e in range(a, b + 1)}
    return [k[3] for k in out], cover, notes


def arrange(files, folder_name=""):
    """files: [{name, size, dir, ...}] -> {files, episodes, first, last, declared, finished, notes}"""
    if not files:
        raise ItemError("文件夹里没有视频")
    want, finished = declared(folder_name)
    groups = defaultdict(list)
    for f in files:
        groups[f.get("dir", "")].append(f)
    parts, notes, problems = [], [], []
    for d in sorted(groups, key=vj.natural_key):
        if EXTRA.search(PurePosixPath(d).name):
            notes.append(f"跳过文件夹：{PurePosixPath(d).name}")
            continue
        try:
            got, cover, more = _order(groups[d])
            parts.append((got, cover, more))
        except ItemError as e:
            problems.append(e)
    if problems and (len(groups) == 1 or not parts):
        raise problems[0]
    if len(parts) > 1:
        covers = [c for _, c, _ in parts]
        if all(covers) and len(set().union(*covers)) == sum(map(len, covers)) and not problems:
            parts.sort(key=lambda p: min(p[1]))  # 1-50、51-100 这样分开放的，接起来
        else:  # 同一部的不同版本：选集数最全、文件最大的一份
            parts.sort(key=lambda p: (len(p[1]) or 1, sum(f["size"] for f in p[0])), reverse=True)
            notes.append(f"有 {len(parts)} 份版本，用了集数最全、最清晰的一份")
            parts = parts[:1]
    if not parts:
        raise ItemError("没有正片")
    ordered = [f for got, _, _ in parts for f in got]
    cover = set().union(*(c for _, c, _ in parts))
    for _, _, more in parts:
        notes += more
    if cover:
        top = max(max(cover), want or 0)
        lack = sorted(set(range(1, top + 1)) - cover)
        if lack:
            raise ItemError(f"缺集：{'、'.join(map(str, lack[:15]))}{'…' if len(lack) > 15 else ''}（共缺 {len(lack)} 集）")
    if any(re.search(r"大结局|大結局|全集|完结|完結", f["name"]) for f in ordered) and "未完" not in folder_name:
        finished = finished or bool(cover) or len(ordered) == 1
    return {"files": ordered, "episodes": len(cover - {0}) or None, "first": min(cover) if cover else None,
            "last": max(cover) if cover else None, "declared": want, "finished": finished, "notes": notes}
