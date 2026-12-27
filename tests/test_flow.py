"""端到端：模拟百度 → 真的下载、拼接、做封面 → 模拟 YouTube 上传。"""
import csv
import json
import shutil
from datetime import datetime, timedelta, timezone

import pytest
import requests
from PIL import Image

import baidu_to_drive as b
from fakes import FakeBaidu, FakeYouTube
from taotao import gdrive, pipeline as pl, research
from taotao.dashboard import Dashboard
from taotao.sources import BaiduSource
from taotao.store import Store
from taotao.youtube import YouTube
from test_units import pic


class World:
    def __init__(self, tmp, clips, monkeypatch):
        self.tmp, self.clips = tmp, clips
        self.cloud, self.box = tmp / "cloud", tmp / "drive" / "YouTube上传"
        (self.cloud / "我的资源").mkdir(parents=True)
        self.box.mkdir(parents=True)
        self.yt, self.bd = FakeYouTube(), FakeBaidu(self.cloud)
        self.used, self.vm = 10, 0
        monkeypatch.setattr(b, "API", self.bd.url + "/")
        monkeypatch.setattr(b, "TOKEN", "x")
        monkeypatch.setattr(b.time, "sleep", lambda n: None)
        monkeypatch.setattr(research, "BAIKE", "http://127.0.0.1:9/none")

    def drama(self, name, eps=2, poster=True, kinds=("a", "b"), text=None):
        d = self.cloud / "我的资源" / name
        d.mkdir()
        for n in range(1, eps + 1):
            shutil.copy(self.clips[kinds[(n - 1) % len(kinds)]], d / f"{n}.mp4")
        if poster:
            pic(d / "海报.png", (900, 1200))
        if text:
            (d / "简介.txt").write_text(text, encoding="utf-8")
        return d

    def pipe(self, new_vm=False, **k):
        """每次都从磁盘重新读队列；new_vm=True 模拟 Colab 断线后换了一台机器。"""
        if new_vm:
            shutil.rmtree(self.tmp / f"vm{self.vm}", ignore_errors=True)
            self.vm += 1
        yt = YouTube({"client_id": "c", "client_secret": "s"}, "r", api=self.yt.url, oauth=self.yt.url,
                     sleep=lambda n: None, chunk=40_000)
        return pl.Pipeline(Store(self.box), BaiduSource(b), yt, gdrive.Drive(quota=lambda: (self.used, 100)),
                           self.tmp / f"vm{self.vm}", **k)

    def allow(self, which="ALL"):
        p = self.pipe()
        p.prepare()
        r = Dashboard(self.box).act("rights", which, {"视频授权": "已确认", "海报授权": "已确认", "授权证明": "自製測試素材", "版权方": "測試公司"})
        assert "ok" in r, r

    def jobs(self):
        return Store(self.box).jobs


@pytest.fixture
def w(tmp_path, clips, monkeypatch):
    x = World(tmp_path, clips, monkeypatch)
    monkeypatch.setattr(gdrive, "ensure_room", _room(gdrive.ensure_room))
    yield x
    x.yt.close()
    x.bd.close()


def _room(real):
    return lambda s, d, src, yt, need=0: real(s, d, src, yt, 0)  # 测试配额只有 100，不把文件大小算进去


def test_whole_flow(w):
    w.drama("184.搬空王府成女首富（3集）", 3, text="简介：她搬空王府之后带着全家流放，一路经商最终成为天下女首富。\n加微信领资源")
    w.allow()
    out = w.pipe().run("184")
    assert out["done"] == ["184"] and not out["paused"], out
    j = w.jobs()["184"]
    v = w.yt.db[j["video_id"]]
    assert v["status"]["privacyStatus"] == "private" and v["status"]["selfDeclaredMadeForKids"] is False
    assert v["snippet"]["title"].startswith("搬空王府成女首富【第1-3集】")
    assert "天下女首富" in v["snippet"]["description"] and "微信" not in v["snippet"]["description"]
    assert v["data"] == (w.box / j["video_path"]).read_bytes() and j["video_path"].startswith("03_")  # 传上去的就是成品
    thumb = w.yt.thumbs[j["video_id"]]
    assert thumb == (w.box / j["thumb"]).read_bytes() and j["thumb_set"] and "海报.png" in j["poster"]
    assert j["studio"].endswith(f"{j['video_id']}/edit") and abs(j["seconds"] - 7) <= 1
    # 再跑一次：不重传
    assert w.pipe().run("ALL")["done"] == [] and w.yt.inserts == 1
    assert len(list((w.cloud / "我的资源" / "184.搬空王府成女首富（3集）").glob("*.mp4"))) == 3  # 百度原片不动


def test_no_rights_no_download(w):
    w.drama("001.甲")
    out = w.pipe().run("ALL")
    assert out["rights"] == ["001"] and w.bd.served == 0 and w.yt.inserts == 0
    assert w.jobs()["001"]["status"] == "rights"


def test_poster_from_video(w):
    w.drama("001.重生", poster=False)
    w.allow()
    assert w.pipe().run("001")["done"] == ["001"]
    assert "视频画面" in w.jobs()["001"]["poster"]


def test_one_failure_does_not_stop_others_then_retry(w):
    d = w.drama("001.甲", 3)
    (d / "2.mp4").unlink()
    bad = w.drama("002.乙")
    data = (bad / "2.mp4").read_bytes()
    (bad / "2.mp4").write_bytes(data[:len(data) // 2])
    w.drama("003.丙")
    w.allow()
    out = w.pipe().run("001-003")
    assert out["done"] == ["003"] and out["failed"] == ["001", "002"]
    assert "缺集：2" in w.jobs()["001"]["error"] and "损坏" in w.jobs()["002"]["error"]
    shutil.copy(w.clips["a"], d / "2.mp4")
    (bad / "2.mp4").write_bytes(data)
    out = w.pipe().run("RETRY")
    assert out["done"] == ["001", "002"] and w.yt.inserts == 3


def test_download_resumes_after_cut(w):
    w.drama("001.甲")
    w.allow()
    w.bd.cuts = 2
    assert w.pipe().run("001")["done"] == ["001"]


def test_next_drama_downloads_while_this_one_works(w, monkeypatch):
    w.drama("001.甲（2集）")
    w.drama("002.乙（2集）")
    w.drama("003.没授权（2集）")
    w.allow("001-002")
    p, seen, merges, real = w.pipe(), [], [], pl.Pipeline.upload

    def upload(self, j, path):
        if j["key"] == "001":  # 上传第一部时，第二部已经在后台下
            assert self.aheads[0].key == "002"
            self.aheads[0].thread.join()
            seen.append(sorted(f.name for f in (self.work / "002").rglob("*.mp4")))
            merges.append(self.aheads[0].result is not None)
            monkeypatch.setattr(pl.vj, "merge", lambda *a, **k: pytest.fail("后台拼好了，不该再拼一次"))
        return real(self, j, path)
    monkeypatch.setattr(pl.Pipeline, "upload", upload)
    out = p.run("ALL")
    assert out["done"] == ["001", "002"] and seen == [["002.mp4", "1.mp4", "2.mp4"]] and p.aheads == [] and merges == [True]
    assert not (p.work / "003").exists()
    want = sum(f.stat().st_size for d in ("001.甲（2集）", "002.乙（2集）") for f in (w.cloud / "我的资源" / d).iterdir())
    assert w.bd.served <= want  # 没有重复下载


def test_failed_background_download_is_retried(w, monkeypatch):
    w.drama("001.甲（2集）")
    w.drama("002.乙（2集）")
    w.allow()
    real = b.download
    monkeypatch.setattr(b, "download", lambda f, d, **k: (_ for _ in ()).throw(b.Stop("x")) if k else real(f, d))
    assert w.pipe().run("ALL")["done"] == ["001", "002"]


def test_stop_cancels_background_download(w, monkeypatch):
    """按停止后，后台不能继续写文件，否则重新运行时两边会写同一个文件。"""
    w.drama("001.甲（2集）")
    w.drama("002.乙（2集）")
    w.allow()

    def stopped(*a):
        raise KeyboardInterrupt
    monkeypatch.setattr(pl.Pipeline, "upload", stopped)
    p, made, real = w.pipe(), [], pl.Ahead
    monkeypatch.setattr(pl, "Ahead", lambda *a: made.append(real(*a)) or made[-1])
    with pytest.raises(KeyboardInterrupt):
        p.run("ALL")
    assert made and not made[0].thread.is_alive() and made[0].stop.is_set()


def test_pipeline_keeps_three_dramas_moving(w, monkeypatch):
    """第一部上传时，第二部在拼接，第三部已经在下载；同一时间只有一处下载、一处拼接。"""
    import threading
    for n in range(1, 5):
        w.drama(f"00{n}.剧{n}（2集）")
    w.allow()
    busy, most, lock, merging, third = {}, {}, threading.Lock(), threading.Event(), threading.Event()

    def watch(kind, real):
        def f(*a, **k):
            with lock:
                busy[kind] = busy.get(kind, 0) + 1
                most[kind] = max(most.get(kind, 0), busy[kind])
            try:
                if kind == "merge" and a[1].name == "002.mp4":
                    merging.set()
                    assert third.wait(20)  # 第二部还没拼完，第三部就该开始下载
                if kind == "download" and str(a[1]).endswith("003/src0"):
                    assert merging.wait(20)
                    third.set()
                return real(*a, **k)
            finally:
                with lock:
                    busy[kind] -= 1
        return f
    order, up = [], pl.Pipeline.upload
    monkeypatch.setattr(pl.vj, "merge", watch("merge", pl.vj.merge))
    monkeypatch.setattr(b, "download", watch("download", b.download))
    monkeypatch.setattr(pl.Pipeline, "upload", lambda self, j, p: order.append(j["key"]) or up(self, j, p))
    monkeypatch.setattr(pl.Pipeline, "make_cover", lambda self, j, *a: self.store.update(j, poster="x", thumb=None, thumb_set=True))
    out = w.pipe().run("001-004")
    assert out["done"] == order == ["001", "002", "003", "004"], out
    assert third.is_set() and most == {"merge": 1, "download": 1}


def test_ranking_does_not_hold_up_the_download(w, monkeypatch):
    """查过的够多就不再查，直接开工；不够时只补到够用。"""
    p, asked = w.pipe(), []
    monkeypatch.setattr(research, "baike_many", lambda names: {n: None for n in names})
    monkeypatch.setattr(p, "research", lambda j, row: asked.append(j["key"]))
    jobs = [{"key": f"{n:03d}", "name": str(n), "status": "queued"} for n in range(30)]
    for j in jobs[:7]:
        j["research"] = {"youtube_same": 0}
    p.rank(jobs)
    assert asked == ["007", "008", "009"]
    for j in jobs[:12]:
        j["research"] = {"youtube_same": 0}
    asked.clear()
    assert len(p.rank(jobs)) == 30 and asked == []


def test_research_is_parallel_and_survives_errors(w, monkeypatch):
    def baike(name, get=None):
        if name == "坏":
            raise ValueError
        return {"synopsis": "", "release_date": "2026", "url": "u"}
    monkeypatch.setattr(research, "baike", baike)
    got = research.baike_many(["好", "坏"])
    assert got["好"]["url"] == "u" and isinstance(got["坏"], ValueError)
    assert research.investigate("坏", [], None, {}, known=got)["errors"] == ["百度百科：ValueError"]


def test_stop_kills_background_ffmpeg(tmp_path):
    """后台正在拼接时按停止：ffmpeg 马上结束，之后还能正常用。"""
    import threading
    import time
    vj, got = pl.vj, []

    def work():
        try:
            vj.run(["ffmpeg", "-v", "error", "-re", "-f", "lavfi", "-i", "color=d=60", "-f", "null", "-"])
        except vj.JobError as e:
            got.append(str(e))
    t = threading.Thread(target=work)
    t.start()
    while not vj._live:
        time.sleep(.01)
    a, t0 = pl.Ahead.__new__(pl.Ahead), time.monotonic()
    a.stop, a.thread = threading.Event(), t
    pl.stop_all([a])
    assert got == ["已停止"] and time.monotonic() - t0 < 10 and not vj._live
    assert vj.run(["ffmpeg", "-version"]).returncode == 0


def test_slow_conversion_is_left_to_the_foreground(w, monkeypatch):
    w.drama("001.甲（2集）")
    w.drama("002.乙（2集）")
    w.allow()
    calls, real = [], pl.vj.reencode

    def no_quick(*a):
        raise pl.vj.JobError("x")
    monkeypatch.setattr(pl.vj, "quick_merge", no_quick)
    monkeypatch.setattr(pl.vj, "reencode", lambda *a: calls.append(a[3]) or real(*a))
    monkeypatch.setattr(pl.vj, "concat_copy", no_quick)
    assert w.pipe().run("ALL")["done"] == ["001", "002"]
    assert len(calls) == 2 and all(calls)  # 每部只转一次，而且都带断线续做的缓存


def test_old_failures_make_room(w, monkeypatch):
    import os
    from collections import namedtuple
    p = w.pipe()
    for n, (k, status) in enumerate({"001": "failed", "002": "failed", "003": "queued", "004": "failed"}.items()):
        (p.work / k).mkdir()
        (p.work / k / "x").write_bytes(b"1")
        os.utime(p.work / k, (n + 1, n + 1))
        p.store.jobs[k] = {"key": k, "status": status}
    usage = namedtuple("U", "free")
    monkeypatch.setattr(pl.shutil, "disk_usage", lambda d: usage(100 - 40 * len(list(p.work.glob("00[12]")))))
    p.make_space("004", 50)
    assert sorted(d.name for d in p.work.iterdir()) == ["002", "003", "004"]  # 只删最早失败的，够了就停
    with pytest.raises(pl.SystemPause):
        p.make_space("004", 10 ** 6)
    assert sorted(d.name for d in p.work.iterdir()) == ["003", "004"]  # 没失败的和正在做的都不删


def test_download_falls_back_to_fewer_lanes(w, monkeypatch, tmp_path):
    d, seen, real = w.drama("001.甲（3集）", 3, poster=False), [], b.fetch

    def fetch(url, dest, size, http, tries, stop):
        seen.append(tries)
        if tries == 3:
            raise b.Stop("百度返回 403")
        return real(url, dest, size, http, tries, stop)
    monkeypatch.setattr(b, "lanes", b.FAST)
    monkeypatch.setattr(b, "fetch", fetch)
    b.download(b.ls("/我的资源/001.甲（3集）"), tmp_path / "x")
    assert seen == [3] * 3 + [8] * 3 and b.lanes == b.SAFE and len(list((tmp_path / "x").glob("*.mp4"))) == 3


@pytest.mark.parametrize("fault", ["drop", "lost"])
def test_upload_survives_network(w, fault):
    w.drama("001.甲")
    w.allow()
    w.yt.faults = [None, fault] if fault == "drop" else [None] * 50
    if fault == "lost":  # 只在最后一块丢响应
        old = w.yt.handle

        def handle(method, path, q, head, body):
            if path.startswith("/session/") and body and not w.yt.db:
                s = next(iter(w.yt.sessions.values()))
                w.yt.faults = ["lost"] if len(s["data"]) + len(body) >= s["size"] else []
            return old(method, path, q, head, body)
        w.yt.handle = handle
    assert w.pipe().run("001")["done"] == ["001"]
    assert w.yt.inserts == 1 and len(w.yt.db) == 1


class Killed(BaseException):
    """模拟 Colab 被强制断开：任何 except Exception 都接不住。"""


def kill_at(p, name, monkeypatch, after=0):
    real, n = getattr(YouTube, name), [0]

    def f(*a, **k):
        n[0] += 1
        if n[0] > after:
            raise Killed
        return real(*a, **k)
    monkeypatch.setattr(YouTube, name, f)
    with pytest.raises(Killed):
        p.run("001")
    monkeypatch.setattr(YouTube, name, real)


def test_killed_mid_upload_resumes_on_new_machine(w, monkeypatch):
    w.drama("001.甲", poster=False)
    w.allow()
    kill_at(w.pipe(), "_put", monkeypatch, after=3)
    had = len(next(iter(w.yt.sessions.values()))["data"])
    served = w.bd.served
    assert had > 0
    out = w.pipe(new_vm=True).run("ALL")
    assert out["done"] == ["001"] and w.yt.inserts == 1 and len(w.yt.db) == 1  # 接着传，不是重传
    assert w.bd.served == served  # 也没有重新下载任何视频


def test_killed_after_upload_before_thumbnail(w, monkeypatch):
    w.drama("001.甲")
    w.allow()
    kill_at(w.pipe(), "thumbnail", monkeypatch)
    assert len(w.yt.db) == 1 and not w.yt.thumbs
    assert w.pipe(new_vm=True).run("ALL")["done"] == ["001"]
    assert len(w.yt.db) == 1 and len(w.yt.thumbs) == 1


def test_lost_state_still_no_duplicate(w):
    """队列文件整个丢了，也能从频道里认出已经传过的。"""
    w.drama("001.甲")
    w.allow()
    w.pipe().run("001")
    for f in ("任务队列.json", "任务队列.bak"):
        (w.box / "07_任务记录" / f).unlink(missing_ok=True)
    w.pipe(new_vm=True).run("ALL")
    assert w.yt.inserts == 1 and w.jobs()["001"]["video_id"] in w.yt.db


def test_unclear_result_is_not_reuploaded(w):
    w.drama("001.甲")
    w.allow()
    old = w.yt.handle

    def handle(method, path, q, head, body):  # 最后一块之后会话消失，频道里也查不到
        if path.startswith("/session/") and body:
            s = next(iter(w.yt.sessions.values()), None)
            if s and len(s["data"]) + len(body) >= s["size"]:
                w.yt.sessions.clear()
                return None
        return old(method, path, q, head, body)
    w.yt.handle = handle
    assert w.pipe().run("001")["failed"] == ["001"]
    assert "结果不明" in w.jobs()["001"]["error"]
    w.yt.handle = old
    w.pipe().run("ALL")
    w.pipe().run("RETRY")
    assert w.yt.inserts == 1  # 没有人确认之前，绝不重传
    Dashboard(w.box).act("retry", ["001"])
    assert w.pipe().run("001")["done"] == ["001"] and w.yt.inserts == 2


def test_quota_login_and_space_pause(w):
    w.drama("001.甲")
    w.drama("002.乙")
    w.allow()
    w.used = 95
    out = w.pipe().run("ALL")
    assert "Google Drive" in out["paused"] and w.bd.served == 0
    w.used = 10
    w.yt.quota_out = True
    out = w.pipe().run("ALL")
    assert "额度" in out["paused"] and out["failed"] == [] and w.yt.inserts == 0
    w.yt.quota_out, w.yt.bad_login = False, True
    assert "登录已失效" in w.pipe().run("ALL")["paused"]
    w.yt.bad_login, w.bd.expired = False, True
    assert "百度登录失效" in w.pipe().run("ALL")["paused"]
    w.bd.expired = False
    assert sorted(w.pipe().run("ALL")["done"]) == ["001", "002"] and w.yt.inserts == 2


def test_thumbnail_failure_keeps_video(w):
    w.drama("001.甲")
    w.allow()
    w.yt.faults = [None] * 0
    real = w.yt.handle
    w.yt.handle = lambda m, p, q, h, body: (403, {}, {"error": {"errors": [{"reason": "forbidden"}], "message": "no"}}) \
        if "thumbnails" in p else real(m, p, q, h, body)
    assert w.pipe().run("001")["failed"] == ["001"] and w.jobs()["001"]["video_id"]
    w.yt.handle = real
    assert w.pipe().run("RETRY")["done"] == ["001"] and w.yt.inserts == 1 and len(w.yt.thumbs) == 1


def test_legacy_upload_is_adopted(w):
    w.drama("184.搬空王府（2集）")
    w.yt.db["OLDID000001"] = {"id": "OLDID000001", "snippet": {"title": "舊", "publishedAt": "2026-12-26T00:00:00Z"},
                              "status": {"privacyStatus": "private", "uploadStatus": "processed"}}
    (w.box / "已上传.json").write_text(json.dumps({"184_EP001-173.mp4|1434721936": "OLDID000001"}))
    w.allow()
    assert w.pipe().run("ALL")["done"] == [] and w.yt.inserts == 0
    assert w.jobs()["184"]["video_id"] == "OLDID000001"


def test_stages_and_pause(w, monkeypatch):
    monkeypatch.setattr(pl, "STAGES", [1, 2])
    for n in range(1, 6):
        w.drama(f"00{n}.剧{n}", 1, kinds=("a",))
    w.allow()
    Dashboard(w.box).act("pause", ["004"])
    out = w.pipe().run("ALL")
    assert sorted(out["done"]) == ["001", "002", "003", "005"] and w.pipe().stage()[0] == 3
    Dashboard(w.box).act("resume", ["004"])
    assert w.pipe().run("ALL")["done"] == ["004"]


def test_first_stage_stops_when_everything_fails(w):
    for n in range(1, 7):
        (w.drama(f"00{n}.剧{n}", 3, kinds=("a",)) / "2.mp4").unlink()
    w.allow()
    out = w.pipe().run("ALL")
    assert "失败太多" in out["paused"] and len(out["failed"]) == 3


def test_cleanup_rules(w):
    for n in range(1, 6):
        w.drama(f"00{n}.剧{n}", 1, kinds=("a",))
    w.allow()
    w.pipe().run("001-005")
    jobs, dash = w.jobs(), Dashboard(w.box)
    old = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    for k, when in (("001", old), ("002", datetime.now(timezone.utc).isoformat()), ("003", old), ("004", old)):
        v = w.yt.db[jobs[k]["video_id"]]
        v["status"]["privacyStatus"], v["snippet"]["publishedAt"] = "public", when
    dash.act("keep", ["003"])
    shutil.rmtree(w.cloud / "我的资源" / "004.剧4")  # 百度原片没了 -> Drive 是唯一一份
    p = w.pipe()
    p.prepare()
    p.tidy()
    path = lambda k: p.store.jobs[k].get("video_path")
    assert path("001").startswith("05_") and path("003").startswith("04_") and path("005").startswith("03_")
    w.used = 75
    assert gdrive.cleanup(p.store, p.drive, p.source, p.yt) == 0  # 80% 以下不清理
    w.used = 85
    assert gdrive.cleanup(p.store, p.drive, p.source, p.yt) > 0
    assert path("001") is None  # 公开满 7 天且能恢复
    for k in ("002", "003", "004", "005"):  # 近期公开 / 永久保留 / 唯一一份 / 版权未核对
        assert (w.box / path(k)).is_file(), k
    assert p.store.jobs["001"]["video_id"] and w.pipe().run("ALL")["done"] == []


def test_uploaded_copies_are_deleted_only_when_the_next_one_does_not_fit(w):
    for n in range(1, 8):
        w.drama(f"00{n}.剧{n}", 1, kinds=("a",))
    w.allow()
    w.pipe().run("001-007")
    shutil.rmtree(w.cloud / "我的资源" / "004.剧4")  # 百度原片没了
    p = w.pipe()
    p.prepare()
    jobs, size = p.store.jobs, p.store.jobs["001"]["size"]
    jobs["001"]["keep"] = True
    jobs["002"]["status"] = "claim"
    w.yt.db[jobs["003"]["video_id"]]["status"]["uploadStatus"] = "uploaded"  # YouTube 还没处理完
    jobs["005"]["thumb_set"] = False
    left = lambda: [k for k, j in sorted(jobs.items()) if j.get("video_path")]
    clean = lambda need: gdrive.cleanup(p.store, p.drive, p.source, p.yt, need=int(size * need))
    p.drive._quota = lambda: (int(size * 7.5), size * 10)
    assert clean(0) == 0 and clean(1.4) == 0 and len(left()) == 7  # 放得下（89%）就一部都不删
    p.drive._quota = lambda: (int(size * 7.5), size * 10)
    jobs["007"]["uploaded_at"] = "2999"
    clean(1.5)  # 90%：放不下，从最早的删起，低于 80% 就停
    assert left()[:5] == ["001", "002", "003", "004", "005"] and "006" not in left()
    p.drive._quota = lambda: (size * 9, size * 10)
    clean(5)
    assert left() == ["001", "002", "003", "004", "005"]  # 再紧张，这几部也不删
    assert all((w.box / jobs[k]["video_path"]).is_file() for k in left())
    assert jobs["006"]["video_id"] and w.pipe().todo([jobs["006"], jobs["007"]]) == []  # 清理后不会重做


def test_dashboard(w):
    w.drama("001.<img src=x onerror=alert(1)>")
    w.drama("002.乙")
    w.allow("001")
    d = Dashboard(w.box)
    assert "授权证明" in d.act("rights", "002", {"视频授权": "已确认", "海报授权": "已确认"})["error"]
    w.pipe().run("001")
    d.act("copyright", ["001"], {"result": "claim"})
    d.act("note", ["001"], {"text": "聯絡版權方"})
    x = d.detail("001")
    assert x["job"]["status"] == "claim" and x["job"]["note"] == "聯絡版權方" and x["thumb"].startswith("data:image/jpeg")
    text = json.dumps([d.data(), x], ensure_ascii=False)
    assert "session" not in x["job"] and "refresh_token" not in text and w.yt.url + "/session" not in text
    d.act("archive", ["002"])
    assert [j["archived"] for j in d.data()["jobs"]] == [False, True]
    d.act("copyright", ["001"], {"result": "clear"})
    assert w.jobs()["001"]["status"] == "cleared"


def test_csv_is_generated_for_everything(w):
    w.drama("001.甲")
    w.drama("002.乙")
    w.pipe().prepare()
    with open(w.box / "06_授权资料" / "授权清单.csv", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert [r["编号"] for r in rows] == ["001", "002"] and {r["视频授权"] for r in rows} == {"未确认"}


def test_old_baidu_notebook_still_works(w, monkeypatch):
    """baidu.ipynb 用的 move()：下载、拼接、存进 Drive。"""
    w.drama("045.甲", 3)
    out = w.tmp / "百度搬来"
    out.mkdir()
    monkeypatch.setattr(b, "OUT", out)
    monkeypatch.setattr(b, "WORK", w.tmp / "work")
    assert [p.name for p in b.move("45", True)] == ["045.甲.mp4"] and (out / "045.甲.mp4").stat().st_size > 1000
