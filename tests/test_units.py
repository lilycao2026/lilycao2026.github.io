import json
from datetime import date

import numpy as np
import pytest
from PIL import Image

import video_joiner as vj
from taotao import ItemError, SystemPause, cover, episodes, meta, research
from taotao.store import RunLock, Store


def F(*names, size=100, d=""):
    return [{"name": n, "size": size + (0 if size != 100 else i), "dir": d} for i, n in enumerate(names)]


def order(files, folder="剧"):
    r = episodes.arrange(files, folder)
    return [f["name"] for f in r["files"]], r


@pytest.mark.parametrize("names", [
    ["1.mp4", "2.mp4", "3.mp4", "10.mp4"] + [f"{i}.mp4" for i in range(4, 10)],
    [f"第{i}集.mp4" for i in (10, 9, 8, 7, 6, 5, 4, 3, 2, 1)],
    [f"第{c}集.mp4" for c in "一二三四五六七八九十"],
    [f"EP{i:02d} 1080p.mp4" for i in range(10, 0, -1)],
    [f"184.搬空王府（10集）-{i}.mp4" for i in range(10, 0, -1)],
    [f"王府4K_{i:03d}.mp4" for i in range(10, 0, -1)],
])
def test_order(names):
    got, r = order(F(*names))
    assert r["last"] == 10 and r["episodes"] == 10 and len(got) == 10
    assert vj.natural_key(got[0]) == min(map(vj.natural_key, names)) and got[-1] in (names[3], names[0], names[9])


def test_order_ranges_finale_parts():
    assert order(F("11-20.mp4", "1-10.mp4", "21-30.mp4"))[0] == ["1-10.mp4", "11-20.mp4", "21-30.mp4"]
    got, r = order(F("2.mp4", "大结局.mp4", "1.mp4", "预告.mp4"))
    assert got == ["1.mp4", "2.mp4", "大结局.mp4"] and r["finished"] and r["last"] == 3
    assert order(F("第2集上.mp4", "第2集下.mp4", "第1集.mp4"))[0] == ["第1集.mp4", "第2集上.mp4", "第2集下.mp4"]


def test_problems_are_refused():
    with pytest.raises(ItemError, match="缺集：3"):
        order(F("1.mp4", "2.mp4", "4.mp4"))
    with pytest.raises(ItemError, match="缺集：1"):
        order(F("2.mp4", "3.mp4"))
    with pytest.raises(ItemError, match="共缺 170 集"):
        order(F("1.mp4", "2.mp4", "3.mp4"), "184.搬空王府成女首富（173集）")
    with pytest.raises(ItemError, match="不同的文件"):
        order(F("1.mp4", "2.mp4", "2(1).mp4"))
    # 真实例子：手机导出的乱码文件名，绝不能随便排
    with pytest.raises(ItemError, match="看不出集数"):
        order(F("21dfab578h9e368d677b02e22b52b04a.mp4", "dfbffb23ande9016d36a4f87668eb41e.mp4", "4355a4a18td6b5fdadfc1a37fb952cb5.mp4"))


def test_duplicate_and_groups():
    got, r = order(F("1.mp4", "2.mp4", "2(1).mp4", size=7))
    assert got == ["1.mp4", "2.mp4"] and r["notes"]
    assert order(F("3.mp4", "4.mp4", d="51-100") + F("1.mp4", "2.mp4", d="1-50"))[0] == ["1.mp4", "2.mp4", "3.mp4", "4.mp4"]
    got, r = order(F("1.mp4", "2.mp4", size=5, d="720") + F("1.mp4", "2.mp4", size=9, d="1080"))
    assert {f["dir"] for f in r["files"]} == {"1080"}


def test_finished_only_when_stated():
    assert not order(F("1.mp4", "2.mp4"), "剧（2集）")[1]["finished"]
    assert order(F("1.mp4", "2.mp4"), "剧（全2集）")[1]["finished"]
    assert not order(F("1.mp4", "2.mp4"), "剧 更新至2集")[1]["finished"]


@pytest.mark.parametrize("raw,name", [
    ("184.搬空王府成女首富（173集）", "搬空王府成女首富"), ("045、重生之我是大佬【全80集】", "重生之我是大佬"),
    ("1980重生归来", "1980重生归来"), ("12-《萌宝来袭》完结", "萌宝来袭"), ("007 逆袭（一）", "逆袭（一）"), ("9.团宠小奶包 全集 1080P", "团宠小奶包")])
def test_clean_name(raw, name):
    assert meta.clean_name(raw) == name


def test_title_and_description():
    info = {"last": 173, "finished": False}
    tags = meta.genres("搬空王府成女首富")
    t = meta.title("搬空王府成女首富", info, tags)
    assert t.startswith("搬空王府成女首富【第1-173集】") and "全集" not in t and len(t) <= 100
    assert "全集完結" in meta.title("重生", {"last": 9, "finished": True}, [])
    assert len(meta.title("很长" * 80, info, tags)) <= 100
    d = meta.description("重生归来", info, ["重生"], "", "某公司", True)
    assert "《重生歸來》" in d and "某公司" in d and "#漫劇" in d and "經授權" in d
    assert "經授權" not in meta.description("重生归来", info, [])
    assert len(meta.description("剧", info, [], "长" * 4000).encode()) <= 5000
    assert meta.clean_synopsis("剧情简介：她重生回到十八岁，决定改写自己的命运，带全家致富。\n加微信看更多资源") == "她重生回到十八岁，决定改写自己的命运，带全家致富。"
    assert len(",".join(meta.video_tags("名" * 300, tags, "taotao-1"))) < 500


def test_premium_never_lies():
    info = {"last": 9, "finished": False}
    good = lambda p: "重生歸來：她逆襲成首富"
    assert meta.premium_title("重生归来", info, [], "", [], good) is None  # 没有可靠简介就不改写
    assert meta.premium_title("重生归来", info, [], "x" * 30, [], good) == "重生歸來：她逆襲成首富"
    assert meta.premium_title("重生归来", info, [], "x" * 30, [], lambda p: "重生歸來【全集完結】") is None
    assert meta.premium_title("重生归来", info, [], "x" * 30, [], lambda p: "完全不同的劇名") is None

    def down(p):
        raise RuntimeError
    assert meta.premium_title("重生归来", info, [], "x" * 30, [], down) is None


def test_kids():
    assert meta.made_for_kids("幼儿启蒙儿歌", "")[0] is None
    assert meta.made_for_kids("总裁的萌宝", "")[0] is False
    assert meta.made_for_kids("某某", "")[0] is None
    assert meta.made_for_kids("总裁", "", "是")[0] is True


def test_rights():
    row = dict.fromkeys(["视频授权", "海报授权", "授权证明", "到期日"], "") | {"视频授权": "已确认"}
    assert not Store.allowed(None)[0] and not Store.allowed(row)[0]
    row["海报授权"] = "已确认"
    assert "证明" in Store.allowed(row)[1]
    row["授权证明"] = "合同A"
    assert Store.allowed(row)[0]
    row["到期日"] = "2026/1/2"
    assert not Store.allowed(row, date(2026, 1, 3))[0] and Store.allowed(row, date(2026, 1, 2))[0]
    row["到期日"] = "明年"
    assert not Store.allowed(row)[0]


def T(*names):
    return [{"id": f"id{n}", "name": n, "path": "/" + n} for n in names]


def test_queue(tmp_path):
    s = Store(tmp_path)
    s.register(T("001.甲", "2.乙", "10、丙", "没编号", "2.乙二"))
    assert list(s.jobs) == ["001", "002", "010", "X001", "002-2"]
    keys = lambda t: [j["key"] for j in s.select(t)]
    assert keys("001-010") == ["001", "002", "002-2", "010"] and keys("010，1") == ["010", "001"]
    assert len(keys("all")) == 5 and keys("RETRY") == []
    with pytest.raises(ItemError):
        s.select("abc")
    # 改名后还是同一个任务；清单变化不影响旧编号
    new = T("001.甲", "2.乙", "3.丁")
    new[0]["name"] = "001.甲（改名）"
    s.register(new)
    s2 = Store(tmp_path)
    assert s2.jobs["001"]["folder"] == "001.甲（改名）" and "003" in s2.jobs and s2.jobs["010"]["missing"]


def test_broken_queue_file_recovers_or_stops(tmp_path):
    s = Store(tmp_path)
    s.register(T("001.甲"))
    s.save()
    s.file.write_text("{坏")
    assert "001" in Store(tmp_path).jobs  # 用备份
    s.file.write_text("{坏")
    s.file.with_suffix(".bak").write_text("{坏")
    with pytest.raises(SystemPause):  # 绝不能当成空队列重新上传
        Store(tmp_path)


def test_rights_file_survives_excel(tmp_path):
    s = Store(tmp_path)
    s.register(T("001.甲", "002.乙"))
    s.sync_rights()
    text = s.rights_file.read_text(encoding="utf-8-sig").replace("001,", "1,", 1).replace("未确认,未确认", "已确认,已确认", 1)
    s.rights_file.write_bytes(text.encode("gb18030"))
    assert s.rights()["001"]["视频授权"] == "已确认"
    s.register(T("001.甲", "002.乙", "003.丙"))
    assert s.sync_rights()["001"]["视频授权"] == "已确认" and len(s.rights()) == 3


def test_lock(tmp_path):
    s = Store(tmp_path)
    a = RunLock(s, "A")
    assert a.acquire()
    b = RunLock(s, "B", sleep=lambda n: None)
    assert not b.acquire(wait=False)
    with pytest.raises(SystemPause):
        b.acquire()
    a.release()
    assert b.acquire(wait=False)
    b.release()
    a.f.write_text(json.dumps({"owner": "A", "time": 0}))  # 断线很久
    c = RunLock(s, "C")
    assert c.acquire(wait=False)
    c.release()


def test_baike_must_match():
    class R:
        def __init__(self, d): self.d = d
        def json(self): return self.d
    ok = {"title": "重生归来", "desc": "2026年漫剧", "abstract": "讲述女主角重生之后带领全家人一起逆袭致富的故事。", "card": [{"name": "首播时间", "value": ["2026年3月"]}]}
    got = research.baike("重生归来", lambda *a, **k: R(ok))
    assert got["release_date"] == "2026年3月" and "重生" in got["synopsis"]
    assert research.baike("重生归来", lambda *a, **k: R({**ok, "desc": "网络小说"})) is None
    assert research.baike("重生归来", lambda *a, **k: R({**ok, "title": "别的"})) is None

    def down(*a, **k):
        raise OSError
    r = research.investigate("重生归来", ["重生"], None, {}, get=down)
    assert r["synopsis"] == r["release_date"] == r["domestic_heat"] == "Unknown" and r["errors"]


def pic(path, size):
    rng = np.random.default_rng(1)
    im = Image.fromarray(rng.integers(0, 255, (size[1] // 20, size[0] // 20, 3), np.uint8)).resize(size, Image.NEAREST)
    im = Image.fromarray((np.array(im) * .8 + rng.integers(0, 50, (size[1], size[0], 1))).astype(np.uint8))
    im.save(path)
    return path


@pytest.mark.parametrize("size", [(1920, 1080), (1080, 1920), (900, 1200), (1000, 1000)])
@pytest.mark.parametrize("name", ["重生", "搬空王府成女首富", "被全家流放后我靠着随身空间带着三个奶娃娃逆袭成为天下第一首富"])
def test_cover(tmp_path, size, name):
    out = cover.make(pic(tmp_path / "p.png", size), name, {"last": 173, "finished": False}, tmp_path / "c.jpg")
    assert Image.open(out).size == (1280, 720) and out.stat().st_size <= 2_000_000


def test_poster_choice(tmp_path):
    import cv2
    qr = cv2.QRCodeEncoder.create().encode("https://example.com/join-our-group-now")
    cv2.imwrite(str(tmp_path / "海报a.png"), cv2.copyMakeBorder(cv2.resize(qr, (700, 700), interpolation=0), 80, 80, 80, 80, 0, value=255))
    good = pic(tmp_path / "b.png", (900, 1200))
    assert cover.pick_poster([tmp_path / "海报a.png", good]) == good
    names = [i["name"] for i in cover.pick_file([{"name": n, "size": 99999} for n in ("扫码进群.jpg", "x.jpg", "封面.jpg")])]
    assert names == ["封面.jpg", "x.jpg"]


def test_merge_kinds(clips, tmp_path):
    vj._GPU = None
    cases = [(["a", "a"], 4, (360, 640)), (["a", "fps", "a"], 6, (360, 640)), (["a", "mute", "a"], 6, (360, 640)),
             (["a", "a", "big"], 6, (720, 1280))]  # 有一集更清晰时，成品不能降低分辨率
    for n, (names, secs, size) in enumerate(cases):
        out = tmp_path / f"{n}.mp4"
        assert abs(vj.merge([clips[c] for c in names], out, tmp_path / f"cache{n}") - secs) < .5
        i = vj.probe(out)
        assert (i["w"], i["h"]) == size and i["a"] is not None


def test_merge_keeps_proportions(clips, tmp_path):
    out = tmp_path / "s.mp4"
    vj.reencode([vj.probe(clips["sar"]), vj.probe(clips["a"])], out, tmp_path)
    r = vj.run(["ffmpeg", "-v", "info", "-ss", "0.5", "-i", str(out), "-t", "1", "-vf", "cropdetect=24:2:0", "-f", "null", "-"])
    w, h = map(int, __import__("re").findall(r"crop=(\d+):(\d+)", r.stderr)[-1])
    assert abs(w / h - 720 / 640) < .05  # SAR 2:1 的画面应还原成 720×640，而不是被压扁


def test_transcode_cache_resumes(clips, tmp_path, capsys):
    cache = tmp_path / "cache"
    vj.reencode([vj.probe(clips["fps"]), vj.probe(clips["a"])], tmp_path / "1.mp4", tmp_path, cache)
    capsys.readouterr()
    vj.reencode([vj.probe(clips["fps"]), vj.probe(clips["a"])], tmp_path / "2.mp4", tmp_path, cache)
    assert capsys.readouterr().out.count("上次做好的") == 2


def test_gpu_failure_falls_back(clips, tmp_path):
    vj._GPU = True  # 假装有 GPU，这台机器实际没有
    try:
        vj.reencode([vj.probe(clips["a"]), vj.probe(clips["fps"])], tmp_path / "g.mp4", tmp_path)
    finally:
        vj._GPU = None
    assert (tmp_path / "g.mp4").stat().st_size > 1000


def test_no_sound_is_rejected(clips):
    with pytest.raises(vj.JobError, match="没有声音"):
        vj.check_output(clips["mute"], 2, 1, audio=True)
