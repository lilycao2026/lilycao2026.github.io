"""剧情与市场调查。查不到就写 Unknown，绝不编；失败不影响制作。"""
import re
import statistics
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import requests

from . import SystemPause, meta

U = "Unknown"
BAIKE = "https://baike.baidu.com/api/openapi/BaikeLemmaCardApi"


def baike(name, get=requests.get):
    """百度百科：必须同名，而且条目说明是漫剧/短剧/动画，否则当成没查到（避免拿到同名小说或别的作品）。"""
    r = get(BAIKE, params={"scope": 103, "format": "json", "appid": 379020, "bk_key": name, "bk_length": 600},
            headers={"User-Agent": "Mozilla/5.0"}, timeout=15).json()
    text = f"{r.get('desc') or ''} {r.get('abstract') or ''}"
    if meta.simp(r.get("title") or "") != meta.simp(name) or not re.search(r"漫剧|动态漫|短剧|动画|动漫", text):
        return None
    card = {re.sub(r"\s", "", c.get("name", "")): re.sub(r"<[^>]+>", "", " ".join(c.get("value") or []))
            for c in r.get("card") or [] if isinstance(c, dict)}
    when = next((v for k, v in card.items() if re.search(r"首播|上映|上线|播出时间|发行", k)), U)
    return {"synopsis": meta.clean_synopsis(r.get("abstract")), "release_date": when or U,
            "url": r.get("url") or "https://baike.baidu.com/item/" + name}


def investigate(name, tags, yt, cache, row=None, episodes=None, finished=False, get=requests.get, max_search=2, known=None):
    """known：提前同时查好的百科结果 {剧名: 结果或异常}。"""
    row = row or {}
    out = {"name": name, "release_date": U, "domestic_heat": U, "finished": "是" if finished else U,
           "episodes": episodes or U, "synopsis": U, "genres": tags or U, "youtube_same": U, "same_videos": [],
           "rival_median_views": U, "rival_titles": [], "licensor": row.get("版权方") or U, "sources": [],
           "date": date.today().isoformat(), "errors": [], "searches": 0}
    try:
        b = known[name] if known and name in known else baike(name, get)
        if isinstance(b, Exception):
            raise b
        if b:
            out.update(synopsis=b["synopsis"] or U, release_date=b["release_date"])
            out["sources"].append(b["url"])
    except Exception as e:
        out["errors"].append(f"百度百科：{type(e).__name__}")
    if yt:
        try:
            t = meta.trad(name)
            if max_search > 0:
                out["searches"] += 1
                got = yt.search(t)
                bare = lambda s: re.sub(r"\W", "", meta.simp(s))
                same = [v for v in got if bare(name) in bare(v["title"])]
                out["youtube_same"] = len(same)
                out["same_videos"] = sorted(same, key=lambda v: -v["views"])[:5]
                out["sources"].append(f"YouTube 搜索：{t}")
            if tags:
                q = "漫劇 " + " ".join(tags[:2])
                if q not in cache and max_search > 1:
                    out["searches"] += 1
                    cache[q] = yt.search(q)
                if q in cache:
                    top = sorted(cache[q], key=lambda v: -v["views"])
                    out["rival_median_views"] = int(statistics.median([v["views"] for v in top])) if top else U
                    out["rival_titles"] = [v["title"] for v in top[:8]]
                    out["sources"].append(f"YouTube 搜索：{q}")
        except SystemPause as e:  # 搜索额度用完只是不再调查，不影响上传
            out["errors"].append(str(e))
            out["quota_out"] = True
        except Exception as e:
            out["errors"].append(f"YouTube：{e}"[:200])
    return out


def baike_many(names):
    """同时查多部；单部出错就把异常留在结果里，不影响别的。"""
    def one(name):
        try:
            return baike(name)
        except Exception as e:
            return e
    with ThreadPoolExecutor(8) as ex:
        return dict(zip(names, ex.map(one, names)))


def score(job):
    """越大越先做：完结、题材有市场、YouTube 上还没有同剧、较新的优先。"""
    r = job.get("research") or {}
    s = 30 if job.get("finished") or r.get("finished") == "是" else 0
    v = r.get("rival_median_views")
    if isinstance(v, int) and v > 0:
        s += min(40, len(str(v)) * 6)
    n = r.get("youtube_same")
    if isinstance(n, int):
        s += 15 if n == 0 else -min(15, n * 3)
    m = re.search(r"20\d\d", str(r.get("release_date", "")))
    if m:
        s += max(0, 15 - 5 * (date.today().year - int(m[0])))
    return s
