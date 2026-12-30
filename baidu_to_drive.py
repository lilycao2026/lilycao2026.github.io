"""百度网盘文件夹 -> 按顺序拼好 -> Google Drive。在 Colab 里运行，不经过手机。"""
import json, os, re, shutil, time
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED
from pathlib import Path
import requests
import video_joiner as vj

API = "https://pan.baidu.com/rest/2.0/xpan/"
OAUTH = "https://openapi.baidu.com/oauth/2.0/"
UA = {"User-Agent": "pan.baidu.com"}
START = "/我的资源/桃桃"
WORK = Path("/content/搬运中")
OUT = Path("/content/drive/MyDrive/百度搬来")
SAVED = Path("/content/drive/MyDrive/百度搬来/百度登录.json")
APP, TOKEN = {}, ""


class Stop(Exception):
    pass


class NoRoom(Stop):
    pass


class Offline(Stop):
    """登录失效、限流、断网：继续做下一部也没用。"""


def app_key():
    if not APP:
        import importlib.util
        src = Path(importlib.util.find_spec("bypy").origin).with_name("const.py").read_text(encoding="utf-8")
        for name, var in (("client_id", "ApiKey"), ("client_secret", "SecretKey")):
            APP[name] = re.search(rf"^{var} = .*else '(\w+)'", src, re.M)[1]
    return APP


def oauth(**k):
    return requests.get(OAUTH + "token", params={**k, **app_key()}, timeout=30).json()


def get(path, **k):
    for n in range(6):
        try:
            r = requests.get(API + path, params={**k, "access_token": TOKEN}, headers=UA, timeout=40).json()
        except (requests.RequestException, ValueError):  # 不打印原文，网址里带登录信息
            if n == 5:
                raise Offline("一直连不上百度，过几分钟再运行") from None
            time.sleep(min(30, 2 ** n))
            continue
        if r.get("errno") in (-6, 110, 111):
            raise Offline("百度登录失效，请重新运行并登录")
        if r.get("errno") == 31034:  # 太频繁，等一下
            time.sleep(5 * (n + 1))
            continue
        if r.get("errno"):
            raise Stop(f"百度返回错误，请截图发给 Claude：{r}")
        return r
    raise Offline("百度说访问太频繁，过几分钟再运行")


def save_login(t):
    """登录信息只存在自己的 Drive 里；先写临时文件，断电也不会弄坏旧的。"""
    global TOKEN
    t["saved_at"] = time.time()
    tmp = SAVED.with_name(SAVED.name + ".new")
    tmp.write_text(json.dumps(t))
    os.replace(tmp, SAVED)
    TOKEN = t["access_token"]


def works(token):
    r = requests.get(API + "nas", params={"method": "uinfo", "access_token": token}, headers=UA, timeout=30).json()
    return r.get("errno") == 0


def saved_login():
    """存过的登录还能用就直接用，快到期才续。成功返回 True。"""
    global TOKEN
    if not SAVED.exists():
        return False
    try:
        t = json.loads(SAVED.read_text())
        age = time.time() - t.get("saved_at", 0)
        if age < t.get("expires_in", 0) * 0.7 and works(t["access_token"]):
            TOKEN = t["access_token"]
            return True
        new = oauth(grant_type="refresh_token", refresh_token=t["refresh_token"])
        if "access_token" in new:
            save_login({**t, **new})
            return True
        if works(t["access_token"]):
            TOKEN = t["access_token"]
            return True
    except requests.RequestException:
        raise Stop("连不上百度，登录信息还在，过一会儿再点一次 ① 就行，不用重新拿码")
    except (ValueError, KeyError):
        pass
    return False


def login():
    OUT.mkdir(parents=True, exist_ok=True)
    if saved_login():
        print("已用上次的登录，不用再贴码")
        return
    print("打开这个网址，用短信登录百度，点同意，页面会显示一串「百度登录码」，复制它：\n（这只是登录百度，跟版权授权书无关）\n")
    print(f"{OAUTH}authorize?client_id={app_key()['client_id']}&response_type=code&redirect_uri=oob&scope=basic+netdisk\n")
    t = oauth(grant_type="authorization_code", code=input("把百度登录码贴在这里，回车：").strip(), redirect_uri="oob")
    if "access_token" not in t:
        raise Stop(f"登录码不对或过期了（每个码只能用一次），请重新运行 ①。{t.get('error_description', '')}")
    save_login(t)
    print("登录已保存，以后不用再贴码")


def ls(d):
    out = []
    while True:
        page = get("file", method="list", dir=d, start=len(out), limit=1000, order="name")["list"]
        out += page
        if len(page) < 1000:
            return out


CHANNEL_LIBRARIES = {
    "/我的资源/桃桃": "2026.12.24 AI短剧漫剧动漫更新汇总",
    "/我的资源/BL": "海外短剧更新汇总",
}


def folders():
    """Both channels: direct titles first, then children of their own library."""
    root = START.rstrip("/")
    library = CHANNEL_LIBRARIES.get(root)
    if library is None:
        raise Stop("未配置频道素材目录：" + root)
    direct, nested = [], []
    for item in ls(root):
        if not item["isdir"]:
            continue
        if item["server_filename"] == library:
            nested.extend(x for x in ls(item["path"]) if x["isdir"])
        elif item["server_filename"] not in set(CHANNEL_LIBRARIES.values()) | {"桃桃", "BL"}:
            direct.append(item)
    out, seen = [], set()
    for group in (direct, nested):
        for item in sorted(group, key=lambda x: vj.natural_key(x["server_filename"])):
            if item["fs_id"] not in seen:
                seen.add(item["fs_id"])
                out.append(item)
    print(f"素材扫描：外层精选 {len(direct)} 部，总库 {len(nested)} 个目录", flush=True)
    return out


def show():
    print(f"\n✅ 百度已连接。「{START.strip('/')}」里的文件夹：")
    names = folders()
    for i in names[:15]:
        print("  ", i["server_filename"])
    if len(names) > 15:
        print(f"   …… 一共 {len(names)} 个，在 ② 填编号就行")
    left = room()
    if left is not None:
        print(f"\nDrive 还剩约 {left / 1e9:.1f} GB，按平均每部 1 GB 算，大约能放 {int(left / 1.2e9)} 部")
    print("一次做几部就填 1-5，或 1,3,55")


def pick(word):
    word = word.strip()
    if not word:
        raise Stop("请先填编号或名字")
    names = folders()
    if word.isdigit():  # 45 只匹配开头编号，不会误中 145 或 "45集"
        hit = [i for i in names if re.match(rf"0*{int(word)}(?!\d)", i["server_filename"])]
    else:
        hit = [i for i in names if i["server_filename"] == word] or [i for i in names if word in i["server_filename"]]
    if len({i["server_filename"] for i in hit}) == 1:  # 同一部存了两份，用一份就行
        hit = hit[:1]
    if len(hit) != 1:
        raise Stop("没找到，请先在百度 App 里点「保存」存到「我的资源」" if not hit else
                   "找到好几个，请填完整名字：\n  " + "\n  ".join(i["server_filename"] for i in hit))
    return hit[0]


def groups(d):
    """每个直接放着视频的文件夹算一组。"""
    items = ls(d)
    vids = [i for i in items if not i["isdir"] and Path(i["server_filename"]).suffix.lower() in vj.VIDEO_EXT]
    found = [(d, vids)] if vids else []
    for i in items:
        if i["isdir"]:
            found += groups(i["path"])
    return found


def links(files):
    out = {}
    for n in range(0, len(files), 100):
        ids = json.dumps([f["fs_id"] for f in files[n:n + 100]])
        for m in get("multimedia", method="filemetas", fsids=ids, dlink=1)["list"]:
            out[m["fs_id"]] = m["dlink"]
    return out


def fetch(url, dest, size, http=requests, tries=8, stop=None):
    if dest.exists() and dest.stat().st_size == size:
        return
    part, err = dest.with_name(dest.name + ".part"), ""
    for n in range(tries):
        if stop and stop.is_set():
            raise Stop("已停止下载")
        have = part.stat().st_size if part.exists() else 0
        if have > size:
            part.unlink()
            have = 0
        try:
            if have < size:
                with http.get(url, params={"access_token": TOKEN}, headers={**UA, "Range": f"bytes={have}-"},
                              stream=True, timeout=(20, 60)) as r:
                    if r.status_code not in (200, 206):
                        raise OSError(f"百度返回 {r.status_code}")
                    with open(part, "ab" if r.status_code == 206 else "wb") as o:
                        for c in r.iter_content(1 << 20):
                            o.write(c)
                            if stop and stop.is_set():
                                raise Stop("已停止下载")
            if part.stat().st_size == size:
                os.replace(part, dest)
                return
            err = "大小不对"
        except (requests.RequestException, OSError) as e:
            # 不打印网址，里面带登录信息
            err = str(e) if type(e) is OSError else type(e).__name__
        delay = min(30, 2 ** n)
        if stop is not None:
            if stop.wait(delay):
                raise Stop("已停止下载")
        else:
            time.sleep(delay)
    raise Stop(f"{dest.name} 下载失败（{err}）。再运行一次会接着下")


FAST, SAFE = 8, 4  # 同时下载几个文件；百度嫌多时自动退回 SAFE
lanes = FAST


def download(files, folder, show=lambda: True, stop=None):
    """show() 为假时不打印进度（后台下载用）；stop 是可以随时喊停的 Event。"""
    global lanes
    folder.mkdir(parents=True, exist_ok=True)
    if show():
        print("  正在获取百度下载链接…", flush=True)
    url, total = links(files), sum(f["size"] for f in files)
    if show():
        print("  下载链接已取得", flush=True)
    stop = stop if stop is not None else __import__("threading").Event()
    lost = [f["server_filename"] for f in files if f["fs_id"] not in url]
    if lost:
        raise Stop(f"百度没给下载地址：{lost[:5]}")
    have = sum(p.stat().st_size for f in files for p in [folder / f["server_filename"]] if p.exists())
    if shutil.disk_usage(folder).free < total * 2.5 - have:
        raise Stop("云端空间不够装这部剧")
    t0, sizes, todo = time.time(), {}, files
    while True:
        bad, again, width = [], [], lanes
        # 共用连接：几百个小文件不用每个都重新握手
        http = requests.Session()
        http.mount("https://", requests.adapters.HTTPAdapter(pool_maxsize=width))
        ex = ThreadPoolExecutor(width)
        try:
            jobs = {ex.submit(fetch, url[f["fs_id"]], folder / f["server_filename"], f["size"], http,
                              3 if width > SAFE else 8, stop): f for f in todo}
            pending = set(jobs)
            last_bytes, last_progress = -1, time.monotonic()
            while pending:
                done_jobs, pending = wait(pending, timeout=10, return_when=FIRST_COMPLETED)
                for j in done_jobs:
                    f = jobs[j]
                    try:
                        j.result()
                        sizes[f["fs_id"]] = f["size"]
                    except Stop as e:
                        bad.append(str(e))
                        again.append(f)
                done = 0
                for f in files:
                    dest = folder / f["server_filename"]
                    part = dest.with_name(dest.name + ".part")
                    try:
                        done += min(f["size"], dest.stat().st_size if dest.exists() else part.stat().st_size)
                    except FileNotFoundError:
                        pass
                if done > last_bytes:
                    last_bytes, last_progress = done, time.monotonic()
                if show():
                    print(f"\r  下载 {len(sizes)}/{len(files)}  {done / 1e6:.0f}/{total / 1e6:.0f} MB  "
                          f"{max(0, done - have) / 1e6 / max(1, time.time() - t0):.1f} MB/秒  ", end="", flush=True)
                if pending and time.monotonic() - last_progress >= 300:
                    stop.set()
                    raise Stop("下载连续5分钟无字节进展，保留断点，暂缓本剧")
        finally:
            ex.shutdown(cancel_futures=True)
            http.close()
        if not bad or width <= SAFE or stop and stop.is_set():
            break
        lanes, todo = SAFE, again
        if show():
            print(f"\n  {len(again)} 个文件没下好，改用 {SAFE} 条线路接着下")
    if show():
        print()
    if bad:
        raise Stop("\n".join(bad[:5]))


def to_drive(src, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".复制中")
    shutil.copyfile(src, tmp)
    if tmp.stat().st_size != src.stat().st_size:
        raise Stop("存到 Drive 时不完整，可能是 Drive 空间不够")
    os.replace(tmp, dest)


def room():
    """Drive 还剩多少字节；看不出来就返回 None。"""
    try:
        return shutil.disk_usage(OUT).free
    except OSError:
        return None


def numbers(word):
    """「1-5」「1,3,55」-> 编号列表；其他写法返回 None。"""
    word = re.sub(r"[，、\s]+", ",", word.strip()).replace("到", "-").replace("~", "-").strip(",")
    if not re.fullmatch(r"\d+(-\d+)?(,\d+(-\d+)?)*", word) or word.isdigit():
        return None
    out = []
    for part in word.split(","):
        a, _, b = part.partition("-")
        out += range(int(a), int(b or a) + 1)
    return list(dict.fromkeys(out))


def move(word, join=True):
    many = numbers(word)
    if many is None:
        return move_one(word, join)
    good, bad = [], []
    for k, n in enumerate(many, 1):
        print(f"\n━━━ 第 {k}/{len(many)} 部：{n} 号 ━━━")
        try:
            good += move_one(str(n), join)
        except NoRoom as e:
            bad.append(f"{n} 号起没做：{e}")
            break
        except (Stop, vj.JobError) as e:
            print("❌", e)
            bad.append(f"{n} 号：{str(e).splitlines()[0]}")
    print(f"\n━━━ 全部结束：成功 {len(good)} 部 ━━━")
    for b in bad:
        print("  没成功：", b)
    return good


def move_one(word, join=True):
    top, t0 = pick(word), time.time()
    found = groups(top["path"])
    if not found:
        raise Stop("这个文件夹里没有视频")
    saved = []
    for d, files in found:
        rel = d[len(top["path"]):].strip("/")
        name = " ".join([top["server_filename"], *rel.split("/")]).strip()
        dest = OUT / f"{name}.mp4" if join else OUT / name
        print(f"\n▶ {name}：{len(files)} 个视频，{sum(f['size'] for f in files) / 1e6:.0f} MB")
        if join and dest.exists():
            print("  Drive 里已经有了，跳过")
            saved.append(dest)
            continue
        left, need = room(), sum(f["size"] for f in files) * 1.3
        if left is not None and left < need:
            raise NoRoom(f"Drive 只剩约 {left / 1e9:.1f} GB，这部大约要 {need / 1e9:.1f} GB，请先腾地方")
        folder = WORK / name
        print("  先下载到云端临时电脑，拼好才会出现在 Drive。断线了就重新运行 ① ②，做好的不用重做")
        download(files, folder)
        clips = vj.list_clips(folder)
        clips = [c for c in clips if c.name in {f["server_filename"] for f in files}]
        gap = vj.gap_warning(clips)
        if join:
            print(f"  顺序：{clips[0].name} → {clips[-1].name}" + (f"\n  ⚠ {gap}" if gap else ""))
            draft, cache = WORK / f"{name}.mp4", OUT / "未完成（断线续做用）" / name
            print(f"  拼好了，全长 {vj.hms(vj.merge(clips, draft, cache))}，正在存进 Drive")
            to_drive(draft, dest)
            draft.unlink()
            shutil.rmtree(cache, ignore_errors=True)
        else:
            for c in clips:
                to_drive(c, dest / c.name)
        shutil.rmtree(folder)
        saved.append(dest)
    print(f"\n✅ 完成，用时 {(time.time() - t0) / 60:.1f} 分钟。在 Drive 的「百度搬来」文件夹：")
    for s in saved:
        print("  ", s.name)
    return saved
