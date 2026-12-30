"""总流程：清单 → 授权 → 下载 → 拼接 → 质检 → 标题/简介/封面 → Private 上传 → 设封面 → 归档 → 下一部。"""
import hashlib
import json
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import video_joiner as vj
from . import ItemError, SystemPause, cover, episodes, gdrive, meta, research, subscribe, store as st
from .sources import fingerprint
from .youtube import SessionGone, Unclear

STAGES = [1, 3, 10, 30]
MAX_ATTEMPTS = 3
AHEAD = 2  # 后台提前准备几部：一部拼接，一部下载
KNOWN_FIRST = 10  # 开工前至少有几部查过热度；够了就直接开始下载
RESEARCH_PER_RUN = 60  # 搜索次数；YouTube 每天默认 100 次


class Ahead:
    """在后台先下载并拼好下一部。不碰任务队列和 Drive；失败了也没关系，轮到那一部时会正常再做一次。
    需要全部重新转码的不在后台做，留给正式流程（那边断线可以续）。"""

    def __init__(self, source, job, box, cpu, before=None):
        """before：排在前面的那一份。等它下完才开始下，等它拼完才开始拼。"""
        self.key, self.loud, self.stop = job["key"], threading.Event(), threading.Event()
        self.before, self.downloaded = before, threading.Event()
        self.verified = {}
        self.result = None  # 拼好了才有：(素材指纹, 秒数)
        self.thread = threading.Thread(target=self._run, args=(source, dict(job), box, cpu), daemon=True)
        self.thread.start()

    def _run(self, source, job, box, cpu):
        vj._here.show = self.loud.is_set
        try:
            while self.before and not self.before.downloaded.wait(.2):
                if self.stop.is_set():
                    return
            files = episodes.arrange(source.scan(job)["videos"], job["folder"])["files"]
            dirs = places(files, box)
            total = sum(f["size"] for f in files)
            # Leave room for the foreground job and avoid speculative disk exhaustion.
            if shutil.disk_usage(box.parent).free < total * 3 + (2 << 30):
                return
            for d, folder in dirs.items():
                if self.stop.is_set():
                    return
                source.fetch([f for f in files if f.get("dir", "") == d], folder, show=self.loud.is_set, stop=self.stop)
            self.downloaded.set()
            while self.before and self.before.thread.is_alive():
                if self.stop.wait(.2):
                    return
            self.before = None
            while not cpu.acquire(timeout=.2):  # 等前一部拼完，不抢 CPU
                if self.stop.is_set():
                    return
            try:
                clips, verified = [dirs[f.get("dir", "")] / f["name"] for f in files], self.verified
                if self.stop.is_set() or Pipeline.broken(clips, verified):
                    return
                seconds = vj.merge(clips, box / f"{job['key']}.mp4", verified=verified, quick_only=True)
                self.result = fingerprint(files), seconds
            finally:
                cpu.release()
        except Exception as e:
            if not self.stop.is_set():
                print(f"  后台准备 {self.key} 未完成：{type(e).__name__}: {e}", flush=True)
        finally:
            self.downloaded.set()  # 失败了也要放行后面的

    def finish(self):
        """轮到这一部了：开始显示进度，等它做完。"""
        if self.thread.is_alive():
            print("  这一部已经在后台做，接着做…", flush=True)
        self.loud.set()
        deadline = time.monotonic() + 1800
        while self.thread.is_alive():
            self.thread.join(timeout=30)
            if self.thread.is_alive():
                print(f"  后台 {self.key} 仍在处理…", flush=True)
            if time.monotonic() >= deadline and self.thread.is_alive():
                self.stop.set()
                raise SystemPause("后台任务等待超过30分钟，已请求停止；请重新运行")


def stop_all(aheads):
    """停掉全部后台任务。只在主线程没有跑 ffmpeg 时调用，所以可以放心结束所有 ffmpeg。"""
    if not aheads:
        return
    for a in aheads:
        a.stop.set()
    vj.halt(True)
    try:
        for a in aheads:
            a.thread.join(timeout=90)
            if a.thread.is_alive():
                raise SystemPause("后台任务未能安全停止，请重启运行环境，避免同时写入")
    finally:
        vj.halt(False)


def places(files, box):
    """百度上的每个子文件夹 → 本机的一个文件夹。"""
    return {d: box / f"src{n}" for n, d in enumerate(dict.fromkeys(f.get("dir", "") for f in files))}


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        while b := f.read(8 << 20):
            h.update(b)
    return h.hexdigest()


class Pipeline:
    subscription_brand = 'taotao'
    def __init__(self, store, source, yt, drive, work, premium=False, ask=None):
        self.store, self.source, self.yt, self.drive = store, source, yt, drive
        self.work, self.premium, self.ask = Path(work), premium, ask
        self.searches, self.rivals = RESEARCH_PER_RUN, {}
        self._scan_cache = {}
        self._ahead_verified = {}
        self.work.mkdir(parents=True, exist_ok=True)
        self.aheads, self.queue, self.cpu = [], [], threading.Lock()
        self.known = {}

    # ---------- 准备 ----------
    def prepare(self):
        self.store.apply_commands()
        titles = self.source.titles()
        self.store.register(titles)
        self.store.sync_rights()
        self.legacy()
        self.recover()
        self.sync_youtube()
        self.gate()
        missing = sum(bool(j.get("missing")) for j in self.store.jobs.values())
        print(f"当前百度素材 {len(titles)} 部；历史已移走 {missing} 部（保留记录）", flush=True)

    def legacy(self):
        """以前用 upload.ipynb 传过的（已上传.json）按编号认领，不再重传。"""
        f = self.store.box / "已上传.json"
        try:
            old = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        except ValueError:
            old = {}
        for name, vid in old.items():
            m = re.match(r"0*(\d+)(?=[_.\s\-]|$)", name)
            j = self.store.jobs.get(f"{int(m[1]):03d}") if m else None
            if j and not j.get("video_id") and vid not in j.get("old_video_ids", []):
                self.store.update(j, "review", f"以前已经传过（{name.split('|')[0]}），不再重传", video_id=vid,
                                  legacy=True, uploaded_at=st.now(),
                                  studio=f"https://studio.youtube.com/video/{vid}/edit")

    def recover(self):
        """上次断线停在半路的，改回可以接着做的状态。"""
        for j in self.store.jobs.values():
            if j["status"] in ("downloading", "merging", "ready", "uploading") and not j.get("video_id"):
                j["status"] = "queued"
            elif j.get("video_id") and j["status"] not in (*st.UPLOADED, "failed"):
                j["status"] = "review"
        self.store.save()

    def gate(self):
        rows = self.store.rights()
        for k, j in self.store.jobs.items():
            if j["status"] in ("queued", "rights"):
                ok, why = self.store.allowed(rows.get(k))
                j["status"], j["rights"] = ("queued" if ok else "rights"), why
            elif j.get("status") != "duplicate":
                j["rights"] = self.store.allowed(rows.get(k))[1]
            j["name"] = meta.clean_name(j["folder"])
        self.store.save()

    def sync_youtube(self):
        """以 YouTube 实际状态为准：公开了、被拒了、被删了都更新到队列。"""
        have = {j["video_id"]: j for j in self.store.jobs.values() if j.get("video_id")}
        if not have:
            return
        got = self.yt.videos(list(have))
        for vid, j in have.items():
            v = got.get(vid)
            if not v:
                if not j.get("gone"):
                    self.store.update(j, "failed", "YouTube 上找不到这个视频", gone=True,
                                      error="YouTube 上找不到这个视频（可能已删除）。按 Retry 会重新上传")
                continue
            s = v["status"]
            j["yt_status"], j["privacy"] = s.get("uploadStatus"), s.get("privacyStatus")
            if s.get("uploadStatus") in ("failed", "rejected"):
                why = s.get("rejectionReason") or s.get("failureReason") or "未知"
                if j["status"] != "failed":
                    self.store.update(j, "failed", f"YouTube 处理失败：{why}", error=f"YouTube：{s['uploadStatus']} / {why}")
            elif s.get("privacyStatus") == "public" and j["status"] in ("review", "cleared"):
                self.move(j, "public")
                self.store.update(j, "public", "已公开", public_since=v["snippet"].get("publishedAt") or st.now())
        self.store.save()

    # ---------- 归档 ----------
    def move(self, j, where):
        """在 Drive 里挪到对应文件夹；标记永久保留的一律放 04。"""
        if not j.get("video_path"):
            return
        old = self.store.box / j["video_path"]
        new = self.store.dir["keep" if j.get("keep") else where] / old.name
        if old.is_file() and old != new:
            os.replace(old, new)
            j["video_path"] = str(new.relative_to(self.store.box))

    def tidy(self):
        for j in self.store.jobs.values():
            if j.get("video_path"):
                self.move(j, {"review": "review", "claim": "review", "cleared": "review", "public": "public"}
                          .get(j["status"], "ready"))
        self.store.save()

    # ---------- 提前做下一部 ----------
    def look_ahead(self):
        """这一部下载完了：趁拼接和上传，后台依次准备后面几部。
        下载始终只有一处，拼接也只有一处，所以最多是：这部上传、下一部拼接、再下一部下载。"""
        rows = self.store.rights()
        for j in self.queue:
            if len(self.aheads) >= AHEAD:
                return
            if j["key"] in [a.key for a in self.aheads]:
                continue
            if j["status"] == "queued" and not j.get("video_id") and not j.get("paused") and not j.get("archived") \
                    and not self.local(j) and self.store.allowed(rows.get(j["key"]))[0]:
                print(f"  同时在后台准备下一部：{j['key']} {j['name']}", flush=True)
                self.aheads.append(Ahead(self.source, j, self.work / j["key"], self.cpu,
                                         self.aheads[-1] if self.aheads else None))

    def settle(self, key):
        """轮到 key 了：后台正好在做它，就等它做完，返回 (指纹, 秒数)，后面几部继续；
        没有做成就把后台全停掉，由正式流程来做，保证同一时间只有一处在下载。"""
        if self.aheads and self.aheads[0].key == key:
            first = self.aheads[0]
            try:
                first.finish()
            except BaseException:  # 用户按了停止
                self.drop()
                raise
            self._ahead_verified = first.verified
            if first.result:
                self.aheads.pop(0)
                return first.result
        self.drop()
        return None

    def drop(self):
        old, self.aheads = self.aheads, []
        stop_all(old)

    def make_space(self, key, need):
        """失败的剧会留着原片方便重试；本机硬盘不够时，从最早失败的开始删（百度原片不动）。"""
        own = sum(f.stat().st_size for f in (self.work / key).rglob("*") if f.is_file())
        old = sorted((d for d in self.work.iterdir() if d.is_dir() and d.name != key
                      and self.store.jobs.get(d.name, {}).get("status") == "failed"), key=lambda d: d.stat().st_mtime)
        for d in old:
            if shutil.disk_usage(self.work).free + own >= need:
                break
            print(f"  云端硬盘不够，删掉 {d.name} 上次失败留下的临时文件")
            shutil.rmtree(d, ignore_errors=True)
        if shutil.disk_usage(self.work).free + own < need:
            raise SystemPause("本机硬盘空间不足，保留现有素材，暂停处理")

    # ---------- 单部 ----------
    def one(self, j):
        key, rows = j["key"], self.store.rights()
        row = rows.get(key)
        ok, why = self.store.allowed(row)
        if not ok:
            if j.get("video_id"):
                raise ItemError(f"已上传，但授权有问题：{why}")
            self.store.update(j, "rights", why, rights=why)
            return "rights"
        if not j.get("video_id"):
            self.adopt(j, fresh=False)
        local = None
        if not j.get("video_id"):
            local = self.produce(j)
            self.package(j, row, local)
            ok, why = self.store.allowed(self.store.rights().get(key))  # 上传前再查一次
            if not ok:
                self.store.update(j, "rights", why, rights=why)
                return "rights"
            self.look_ahead()
            started = time.monotonic()
            self.upload(j, local)
            print(f"  YouTube 上传阶段耗时 {time.monotonic() - started:.1f}s", flush=True)
        elif not j.get("thumb") and not j.get("legacy"):
            self.package(j, row, self.local(j))
        self.thumbnail(j)
        self.verify(j)
        if j["status"] not in ("claim", "cleared", "public"):
            j["status"] = "review"
        self.move(j, "public" if j["status"] == "public" else "review")
        self.store.update(j, note="完成，等你在 Studio 核对版权后公开", error=None, attempts=0)
        if key == "028" and j.get("yt_status") != "processed":
            print("  YouTube 尚未完成处理，保留 028 缓存及本地成片，待 Studio 确认后清理")
        else:
            self.drive.purge(self.store.dir["work"] / key)
            shutil.rmtree(self.work / key, ignore_errors=True)
        return "done"

    def adopt(self, j, fresh):
        vid = self.yt.find("taotao-" + j["key"], fresh)
        if vid and vid not in j.get("old_video_ids", []):
            print("  频道里已经有这一部，直接认领，不重传")
            self.store.update(j, "review", "在频道里找到已上传的视频，直接认领", video_id=vid, session=None,
                              studio=f"https://studio.youtube.com/video/{vid}/edit", uploaded_at=st.now())
            return True
        return False

    def local(self, j):
        p = self.store.box / j["video_path"] if j.get("video_path") else None
        return p if p and p.is_file() and p.stat().st_size == j.get("size") else None

    def scan(self, j):
        found = self.source.scan(j)
        self._scan_cache[j["key"]] = found
        plan = episodes.arrange(found["videos"], j["folder"])
        row = self.store.rights().get(j["key"], {})
        v = row.get("完结", "").lower()
        if v in st.YES or v in st.NO:
            plan["finished"] = v in st.YES
        files = plan["files"]
        self.store.update(j, episodes=plan["episodes"], last=plan["last"], declared=plan["declared"],
                          finished=plan["finished"], notes=plan["notes"],
                          source_files=[[f["name"], f["size"]] for f in files])
        return found, files

    def produce(self, j):
        """得到质检过的完整 MP4，并在 Drive 02_待上传 存一份。"""
        done = self.local(j)
        local_out = self.work / j["key"] / f"{j['key']}.mp4"
        if (done or j.get("local_only")) and local_out.is_file() and local_out.stat().st_size == j.get("size") \
                and j.get("md5") == md5(local_out):
            print("  本机成品完整，优先使用本机文件")
            self.scan(j)
            return local_out
        if done and j.get("md5") == md5(done):
            print("  成品已经做好，直接用")
            self.scan(j)
            return done
        found, files = self.scan(j)
        total, print_ = sum(f["size"] for f in files), fingerprint(files)
        print(f"  {len(files)} 个视频，{total / 1e6:.0f} MB" + "".join(f"\n  ⚠ {n}" for n in j["notes"]))
        print("  检查 Google Drive 配额…", flush=True)
        gdrive.ensure_room(self.store, self.drive, self.source, self.yt, int(total * 1.05))
        print("  配额检查完成，准备下载", flush=True)
        self.store.update(j, "downloading", "开始下载")
        box, clips = self.work / j["key"], []
        dirs = places(files, box)
        out = box / f"{j['key']}.mp4"
        self._ahead_verified = {}
        print("  检查后台预下载…", flush=True)
        ahead = self.settle(j["key"])
        if ahead and ahead[0] == print_ and out.is_file():
            print("  后台已经下载并拼好")
            self.store.update(j, "merging", "后台已经拼好")
            self.look_ahead()
            return self.finished(j, out, ahead[1], print_, dirs)
        self.drop()
        print("  检查本机临时空间…", flush=True)
        self.make_space(j["key"], total * 3)
        print("  开始获取百度下载地址及下载", flush=True)
        verified = self._ahead_verified
        self._ahead_verified = {}
        download_seconds = check_seconds = 0.0
        for attempt in (1, 2):
            started = time.monotonic()
            for d, folder in dirs.items():
                self.source.fetch([f for f in files if f.get("dir", "") == d], folder)
            clips = [dirs[f.get("dir", "")] / f["name"] for f in files]
            download_seconds += time.monotonic() - started
            started = time.monotonic()
            bad = self.broken(clips, verified)
            check_seconds += time.monotonic() - started
            if not bad:
                break
            for c in bad:
                c.unlink(missing_ok=True)
            if attempt == 2:
                raise ItemError("文件损坏，重新下载后仍然损坏：" + "、".join(c.name for c in bad[:5]))
            print(f"  {len(bad)} 个文件损坏，重新下载")
        print(f"  耗时：下载 {download_seconds:.1f}s，素材质检 {check_seconds:.1f}s", flush=True)
        self.store.update(j, "merging", "开始拼接")
        started = time.monotonic()
        try:
            with self.cpu:
                self.look_ahead()
                seconds = vj.merge(clips, out, self.store.dir["work"] / j["key"], verified=verified)
        except vj.DeferredJoin:
            raise
        except vj.JobError as e:
            raise ItemError(str(e)) from None
        print(f"  拼接及成品质检耗时 {time.monotonic() - started:.1f}s", flush=True)
        return self.finished(j, out, seconds, print_, dirs)

    def finished(self, j, out, seconds, print_, dirs):
        """拼好的成品：检查上限，存 Drive，记进队列，删掉本机原片。"""
        if os.getenv('TAOTAO_BURN_SUBSCRIBE', '0') == '1' and not j.get('session') and not j.get('last_sent') and not j.get('kids'):
            print('  正在添加视频内订阅提醒（GPU，最多10分钟）', flush=True)
            seconds += subscribe.append(out, self.subscription_brand)
        info = vj.probe(out)
        if seconds > vj.YT_MAX_SECONDS or out.stat().st_size > vj.YT_MAX_BYTES:
            raise ItemError(f"超过 YouTube 上限（12 小时 / 256 GB）：{vj.hms(seconds)}")
        dest = self.store.dir["ready"] / f"{j['key']}.mp4"
        started = time.monotonic()
        local_only = j["key"] == "028" and not j.get("keep")
        digest = md5(out) if local_only else self.copy(out, dest)
        elapsed = max(.001, time.monotonic() - started)
        print("  028 本地成片直接上传，不复制到 Drive" if local_only else f"  Drive 归档 {elapsed:.1f}s，{out.stat().st_size / 1e6 / elapsed:.1f} MB/s", flush=True)
        if digest != j.get("md5"):
            j["session"] = None  # 文件变了，旧的上传进度不能接着用
        self.store.update(j, "ready", f"拼好了，全长 {vj.hms(seconds)}", md5=digest, size=out.stat().st_size,
                          seconds=round(seconds), width=info["w"], height=info["h"], fingerprint=print_,
                          video_path=None if local_only else str(dest.relative_to(self.store.box)), local_only=local_only)
        for folder in dirs.values():
            shutil.rmtree(folder, ignore_errors=True)
        return out

    @staticmethod
    def broken(clips, verified=None):
        verified = {} if verified is None else verified
        def identity(c):
            st = c.stat()
            return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        def ok(c):
            try:
                before = identity(c)
                old = verified.get(c)
                if old is not None and old[0] == before:
                    return old
                info = vj.probe(c)
                vj.check_complete(info)
                return (before, info) if before == identity(c) else None
            except (vj.JobError, OSError):
                return None
        with ThreadPoolExecutor(vj.WORKERS) as ex:
            results = list(ex.map(ok, clips))
        bad = []
        for c, entry in zip(clips, results):
            if entry is None:
                verified.pop(c, None)
                bad.append(c)
            else:
                verified[c] = entry
        return bad

    @staticmethod
    def copy(src, dest):
        """存到 Drive，顺便算出 md5（不用再读一遍）。"""
        h = hashlib.md5()
        tmp = dest.with_name(dest.name + ".复制中")
        try:
            with open(src, "rb") as i, open(tmp, "wb") as o:
                while b := i.read(8 << 20):
                    h.update(b)
                    o.write(b)
        except OSError as e:
            tmp.unlink(missing_ok=True)
            raise SystemPause(f"存到 Drive 失败，可能空间不够：{e.strerror}") from None
        if tmp.stat().st_size != src.stat().st_size:
            raise SystemPause("存到 Drive 时不完整，可能空间不够")
        os.replace(tmp, dest)
        return h.hexdigest()

    # ---------- 资料 ----------
    def research(self, j, row, synopsis=""):
        old = j.get("research")
        if old and not old.get("errors"):
            return old
        r = research.investigate(j["name"], meta.genres(j["name"], synopsis), self.yt, self.rivals, row,
                                 j.get("episodes"), bool(j.get("finished")), max_search=min(2, self.searches), known=self.known)
        self.searches = 0 if r.pop("quota_out", False) else self.searches - r["searches"]
        self.store.update(j, research=r)
        return r

    def package(self, j, row, video):
        found = self._scan_cache.pop(j["key"], None)
        if found is None:
            found = self.source.scan(j)
        folder = self.work / j["key"] / "资料"
        text = meta.clean_synopsis(row.get("剧情简介"))
        origin = "授權清單" if text else ""
        if not text:
            notes = [f for f in found["texts"] if re.search(r"简介|剧情|介绍|簡介", f["name"]) and f["size"] < 50_000]
            if notes:
                self.source.fetch(notes[:1], folder)
                raw = (folder / notes[0]["name"]).read_bytes()
                try:
                    text = meta.clean_synopsis(raw.decode("utf-8-sig"))
                except UnicodeDecodeError:
                    text = meta.clean_synopsis(raw.decode("gb18030", "replace"))
                origin = "素材自帶簡介" if text else ""
        r = self.research(j, row, text)
        if not text and r["synopsis"] != research.U:
            text, origin = r["synopsis"], "百度百科"
        tags = meta.genres(j["name"], text)
        title = self.premium and meta.premium_title(j["name"], j, tags, text, r["rival_titles"], self.ask)
        kids, why = meta.made_for_kids(j["name"], text, row.get("面向儿童"))
        self.store.update(j, title=title or meta.title(j["name"], j, tags), title_mode="精品" if title else "快速",
                          description=meta.description(j["name"], j, tags, text, row["版权方"], authorized=True),
                          tags=meta.video_tags(j["name"], tags, "taotao-" + j["key"]), synopsis_from=origin or "无（基础简介）",
                          kids=kids, kids_reason=why)
        self.make_cover(j, found["images"], video, folder)
        print(f"  标题：{j['title']}\n  封面：{j['poster']}")

    def make_cover(self, j, images, video, folder):
        files, poster, origin = cover.pick_file(images), None, ""
        got = []
        for n, f in enumerate(files):
            try:
                self.source.fetch([f], folder / f"img{n}")
                got.append(folder / f"img{n}" / f["name"])
            except ItemError:
                continue
        poster = cover.pick_poster(got)
        if poster:
            origin = f"原始海报：{poster.name}"
            safe = re.sub(r'[^\w\- .（）()]', "_", j["folder"])[:140]
            archive = self.store.box / "08_原始海报" / (j["key"] + "_" + safe)
            archive.mkdir(parents=True, exist_ok=True)
            for n, original in enumerate(got):
                shutil.copy2(original, archive / (f"{n+1:02d}_" + original.name))
        else:
            if not video:
                raise ItemError("没有海报，成品也不在，做不了封面")
            poster = folder / "画面.jpg"
            poster.parent.mkdir(parents=True, exist_ok=True)
            origin = f"视频画面：{vj.hms(cover.best_frame(video, poster))}"
        where = self.store.dir["log"] / "封面"
        out = cover.make(poster, j["name"], j, where / f"{j['key']}.jpg")
        keep = where / f"{j['key']}_原图.jpg"
        cover.load(poster).save(keep, quality=90)
        self.store.update(j, thumb=str(out.relative_to(self.store.box)), poster=origin,
                          poster_path=str(keep.relative_to(self.store.box)), thumb_set=False)

    # ---------- 上传 ----------
    def subscribe_description(self, description, kids=False):
        if self.subscription_brand not in ("taotao", "bl") or kids is not False:
            return description
        if not getattr(self, "_subscription_channel", None):
            items = self.yt.get("channels", part="id", mine="true").get("items", [])
            if len(items) != 1:
                return description
            self._subscription_channel = items[0]["id"]
        link = "https://www.youtube.com/channel/" + self._subscription_channel + "?sub_confirmation=1"
        messages = {"taotao": "喜歡追劇？免費訂閱桃桃漫劇，下次更新不怕找不到！",
                    "bl": "Love BL dramas? Subscribe for more romance stories and never miss a new release!"}
        legacy = "Subscribe to BL Romance Theatre for more Boys Love dramas and romance stories."
        for message in (*messages.values(), legacy):
            description = description.replace(message + "\n" + link + "\n\n", "")
        if link in description:
            return description
        prefix = messages[self.subscription_brand] + "\n" + link + "\n\n"
        return prefix + description if len((prefix + description).encode()) <= meta.DESC_MAX_BYTES else description

    def sync_series(self):
        """Explicit maintenance: public, authorized, non-kids videos only; no video encoding."""
        if self.subscription_brand != "taotao":
            return
        rows = self.store.rights()
        jobs = [j for j in self.store.jobs.values() if j.get("video_id")
                and self.store.allowed(rows.get(j["key"]))[0]]
        videos = self.yt.videos(list(dict.fromkeys(j["video_id"] for j in jobs)))
        groups = {}
        eligible = {}
        for j in jobs:
            v = videos.get(j["video_id"], {})
            status = v.get("status", {})
            if status.get("privacyStatus") not in ("public", "private") or status.get("uploadStatus") != "processed" or status.get("madeForKids") is not False:
                continue
            eligible[j["video_id"]] = v
            if status.get("privacyStatus") != "public":
                continue
            m = re.fullmatch(r"(.+?)\s*第\s*([0-9一二三四五六七八九十兩]+)\s*季", meta.trad(j["name"]))
            if m:
                raw = m[2]
                digits = dict(zip("一二三四五六七八九", range(1, 10)))
                digits["兩"] = 2
                if raw.isdigit():
                    n = int(raw)
                elif "十" in raw and raw.count("十") == 1:
                    a, b = raw.split("十")
                    n = (digits.get(a, 1) * 10 + digits.get(b, 0))
                else:
                    n = digits.get(raw, 0)
                if n:
                    groups.setdefault(m[1].strip(), {}).setdefault(n, []).append(j["video_id"])
        def pages(resource, **params):
            while True:
                d = self.yt.get(resource, maxResults=50, **params)
                yield from d.get("items", [])
                if not d.get("nextPageToken"):
                    break
                params["pageToken"] = d["nextPageToken"]
        playlists = list(pages("playlists", part="snippet,status", mine="true")) if any(len(g) >= 2 for g in groups.values()) else []
        links = {}
        for name, seasons in sorted(groups.items()):
            if len(seasons) < 2 or any(len(set(ids)) != 1 for ids in seasons.values()):
                continue
            ids = [seasons[n][0] for n in sorted(seasons)]
            title = name + "｜全系列追劇"
            marker = "桃桃漫劇自動系列：" + name
            matches = [p for p in playlists if p["snippet"].get("description") == marker]
            if len(matches) > 1:
                continue
            if matches:
                pid = matches[0]["id"]
                if matches[0].get("status", {}).get("privacyStatus") != "public":
                    continue
            else:
                pid = self.yt.call("POST", "/youtube/v3/playlists", params={"part": "snippet,status"},
                    json={"snippet": {"title": title, "description": marker}, "status": {"privacyStatus": "public"}}).json()["id"]
            existing = list(pages("playlistItems", part="snippet", playlistId=pid))
            for pos, vid in enumerate(ids):
                found = next((p for p in existing if p["snippet"]["resourceId"].get("videoId") == vid), None)
                snippet = {"playlistId": pid, "resourceId": {"kind": "youtube#video", "videoId": vid}, "position": pos}
                if not found:
                    self.yt.call("POST", "/youtube/v3/playlistItems", params={"part": "snippet"}, json={"snippet": snippet})
                elif found["snippet"].get("position") != pos:
                    self.yt.call("PUT", "/youtube/v3/playlistItems", params={"part": "snippet"}, json={"id": found["id"], "snippet": snippet})
                lines = ["完整系列：https://www.youtube.com/playlist?list=" + pid]
                if pos:
                    lines.append("上一季：https://www.youtube.com/watch?v=" + ids[pos-1])
                if pos+1 < len(ids):
                    lines.append("下一季：https://www.youtube.com/watch?v=" + ids[pos+1])
                links[vid] = "\n".join(lines)
        changed = 0
        for vid, v in eligible.items():
            sn = v["snippet"]
            old = sn.get("description", "")
            desc = re.sub(r"\n\n【桃桃追劇導航】\n.*?\n【導航結束】", "", old, flags=re.S)
            desc = self.subscribe_description(desc, False)
            if vid in links:
                desc += "\n\n【桃桃追劇導航】\n" + links[vid] + "\n【導航結束】"
            if desc == old or len(desc.encode()) > meta.DESC_MAX_BYTES:
                continue
            body = {k: sn[k] for k in ("title", "categoryId", "tags", "defaultLanguage", "defaultAudioLanguage") if k in sn}
            body["description"] = desc
            self.yt.call("PUT", "/youtube/v3/videos", params={"part": "snippet"}, json={"id": vid, "snippet": body})
            changed += 1
        print(f"追劇導航同步完成：符合條件 {len(eligible)} 部，更新 {changed} 部；未更改影片公開狀態。")

    def upload(self, j, path):
        status = {"privacyStatus": "private"}
        if j["kids"] is not None:
            status["selfDeclaredMadeForKids"] = j["kids"]
        description = j["description"]
        if not j.get("session"):
            description = self.subscribe_description(description, j.get("kids"))
        body = {"snippet": {"title": j["title"], "description": description, "tags": j["tags"],
                            "categoryId": "1", "defaultLanguage": "zh-TW"},
                "status": status}
        shown = [-1]

        def progress(done, size):
            if done * 20 // size != shown[0]:
                shown[0] = done * 20 // size
                print(f"\r  上传 {done * 100 // size}%", end="", flush=True)
        for _ in range(2):
            if not j.get("session"):
                # 开新会话之前，一定先看频道里是不是已经有了
                if self.adopt(j, fresh=True):
                    return
                if j.get("last_sent"):
                    j["unclear"] = True
                    raise Unclear("上次上传的结果不明：最后一段已发出，但频道里没找到。请打开 Studio 看一眼，确认没有再按 Retry")
                self.store.update(j, "uploading", "开始上传", session=self.yt.start(path, body), last_sent=False)
            else:
                self.store.update(j, "uploading", "接着上次的进度上传")
            try:
                v = self.yt.send(path, j["session"], lambda: self.store.update(j, last_sent=True), progress)
            except SessionGone:
                self.store.update(j, session=None, note="上传会话过期")
                continue
            print()
            if not v.get("id"):
                raise Unclear("YouTube 没有返回 Video ID")
            self.store.update(j, "review", f"上传成功 {v['id']}", video_id=v["id"], session=None, last_sent=False,
                              studio=f"https://studio.youtube.com/video/{v['id']}/edit", uploaded_at=st.now())
            return
        raise ItemError("上传会话连续过期，请 Retry")

    def thumbnail(self, j):
        if j.get("thumb_set") or not j.get("thumb") or j.get("legacy"):
            return
        got = self.yt.thumbnail(j["video_id"], self.store.box / j["thumb"])
        self.store.update(j, note="封面已设置", thumb_set=True,
                          thumb_url=(got.get("maxres") or got.get("high") or got.get("default") or {}).get("url"))

    def verify(self, j):
        """重新向 YouTube 查一次，确认视频真的在、而且是 Private。"""
        v = self.yt.videos([j["video_id"]]).get(j["video_id"])
        if not v:
            raise ItemError(f"上传后查不到视频 {j['video_id']}，请到 Studio 核实")
        j["privacy"], j["yt_status"] = v["status"].get("privacyStatus"), v["status"].get("uploadStatus")
        j["verified_at"] = st.now()

    # ---------- 整批 ----------
    def todo(self, jobs):
        def need(j):
            if j.get("missing") or j.get("paused") or j.get("archived") or j["status"] in ("duplicate", "claim", "cleared", "public"):
                return False
            if j["status"] == "review":
                return not j.get("legacy") and not (j.get("thumb_set") and j.get("verified_at"))
            return not j.get("missing")
        return [j for j in jobs if need(j)]

    def rank(self, jobs):
        """先接着做半成品，再按调查结果排；同分按编号。"""
        # 独立转存到「我的资源」的剧优先，按原文件夹编号自然排序。
        # 汇总目录内的旧剧仍沿用原有续传及热度排序。
        def standalone(j):
            p = Path(j.get("path") or "")
            return p.parent == Path(getattr(self, "source_root", "/我的资源/桃桃"))
        direct = sorted((j for j in jobs if standalone(j)),
                        key=lambda j: vj.natural_key(j["folder"]))
        jobs = [j for j in jobs if not standalone(j)]
        if direct:
            print(f"优先处理根目录独立剧 {len(direct)} 部，按文件夹编号顺序。", flush=True)
        if not jobs:
            return direct
        rows = self.store.rights()
        # 其余的轮到时再查（package 里），不让下载干等
        queued = [j for j in jobs if j["status"] == "queued"]
        short = KNOWN_FIRST - sum(bool(j.get("research")) for j in queued)
        new = [j for j in queued if not j.get("research")][:max(0, min(short, self.searches))]
        if new:
            print(f"先查 {len(new)} 部的简介和热度，决定先做哪部…", flush=True)
            self.known = research.baike_many([j["name"] for j in new])
        for n, j in enumerate(new, 1):
            if self.searches <= 0:
                break
            self.research(j, rows.get(j["key"], {}))
            print(f"\r  已查 {n}/{len(new)}", end="", flush=True)
        if new:
            print()
        return direct + sorted(jobs, key=lambda j: (not (j.get("session") or j.get("video_path") or j.get("video_id")),
                                           -research.score(j), j["key"]))

    def stage(self):
        """ALL 模式按 1→3→10→30→全部 放量；进度存在队列里，断线后接着数。"""
        done, s = sum(1 for j in self.store.jobs.values() if j.get("verified_at")), 0
        for n, size in enumerate(STAGES, 1):
            s += size
            if done < s:
                return n, size
        return len(STAGES) + 1, None

    def run(self, text):
        """返回 {done, failed, rights, paused}。"""
        out = {"done": [], "failed": [], "rights": [], "paused": None}
        self.store.data["pause"] = None
        try:
            if text.strip().upper() == "GROWTH":
                self.sync_series()
                self.store.save()
                return out
            self.prepare()
            whole = text.strip().upper() in ("ALL", "全部")
            retry = text.strip().upper() in ("RETRY", "重试")
            jobs = self.store.select(text)
            jobs = [j for j in jobs if not j.get("missing")]
            print(f"当前选中 {len(jobs)} 部；已有上传记录 {sum(bool(j.get('video_id')) for j in jobs)} 部", flush=True)
            if whole or retry:
                if any(j['key'] == '028' for j in jobs):
                    print('  跳过 028（暂缓处理；可单独指定 028 恢复）', flush=True)
                jobs = [j for j in jobs if j['key'] != '028']
            if whole:
                print("新版：根目录独立剧优先（按编号）", flush=True)
                direct = [j for j in jobs if not j.get("missing") and Path(j.get("path") or "").parent == Path(getattr(self, "source_root", "/我的资源/桃桃"))]
                for j in sorted(direct, key=lambda j: vj.natural_key(j["folder"])):
                    print(f"  独立剧 {j['key']} {j['folder']} | {j['status']} | {j.get('rights', '')}", flush=True)
                print(f"独立剧共 {len(direct)} 部", flush=True)
            for j in jobs:  # 指明要做的一定重试；ALL 模式每部最多自动试 3 次
                if j["status"] == "failed" and not j.get("gone") and not j.get("unclear") \
                        and j.get("yt_status") not in ("failed", "rejected") \
                        and (not whole or j.get("attempts", 0) < MAX_ATTEMPTS):
                    j["status"] = "review" if j.get("video_id") else "queued"
                    if not whole:
                        j["attempts"] = 0
            self.gate()
            out["rights"] = [j["key"] for j in jobs if j["status"] == "rights"]
            jobs = [j for j in self.todo(jobs) if j["status"] not in ("rights", "failed")]
            if whole:
                jobs = self.rank(jobs)
            print(f"本次要做 {len(jobs)} 部；等授权 {len(out['rights'])} 部" + ("（重试失败的）" if retry else ""))
            number, _ = self.stage()
            misses = 0
            for n, j in enumerate(jobs, 1):
                if self.store.apply_commands():
                    raise SystemPause("你在管理页按了「全部暂停」")
                if j.get("paused") or j.get("archived"):
                    continue
                if whole:
                    now, size = self.stage()
                    if now != number:
                        print(f"\n✅ 第 {number} 批通过，自动进入第 {now} 批" + (f"（{size} 部）" if size else "（全部剩余）"))
                        number, misses = now, 0
                    self.store.data["stage"] = {"now": now, "size": size, "failed": misses}
                self.queue = jobs[n:]
                print(f"\n━━━ {n}/{len(jobs)}　{j['key']} {j['name']} ━━━", flush=True)
                try:
                    out["rights" if self.one(j) == "rights" else "done"].append(j["key"])
                except vj.DeferredJoin as e:
                    print(f'  ⏭ 暂缓 {j["key"]}：{e}', flush=True)
                    self.store.update(j, 'failed', f'暂缓拼接：{e}', error=str(e)[:800], attempts=MAX_ATTEMPTS)
                    out['failed'].append(j['key'])
                    continue
                except (ItemError, vj.JobError, OSError) as e:
                    if isinstance(e, OSError) and e.errno in (28, 122):
                        raise SystemPause("磁盘或 Drive 写满了") from None
                    print("  ❌", e)
                    misses += 1
                    self.store.update(j, "failed", f"失败：{e}", error=str(e)[:800], attempts=j.get("attempts", 0) + 1)
                    out["failed"].append(j["key"])
                    # Keep downloaded source files for retry; broken() removes invalid clips.
                    # Successful jobs still clean their working directories.
                    size = self.stage()[1]
                    if whole and misses > max(2, (size or 60) // 3):
                        raise SystemPause(f"这一批失败太多（{misses} 部），先停下。请看错误原因，修好后再点 Start") from None
            self.tidy()
        except SystemPause as e:
            out["paused"] = str(e)
            self.store.data["pause"] = {"reason": str(e), "time": st.now()}
            print("\n⏸ 已暂停，进度已保存：", e)
        finally:
            self.queue = []
            self.drop()
        self.recover()
        try:
            self.store.data["quota"] = dict(zip(("used", "total"), self.drive.quota()))
        except SystemPause:
            pass
        self.store.data["last_run"] = {"time": st.now(), "select": text, "channel": getattr(self, "channel", None),
                                       **{k: out[k] for k in ("done", "failed", "rights")}}
        self.store.save()
        print(f"\n━━━ 本次结束：成功 {len(out['done'])}，失败 {len(out['failed'])}，等授权 {len(out['rights'])} ━━━")
        for k in out["failed"]:
            print(f"  {k}：{self.store.jobs[k].get('error')}")
        return out
