"""BL channel configuration; shared pipeline, separate credentials and state."""
import json
import re
import shutil
from pathlib import Path

from . import colab, pipeline, cover, SystemPause, ItemError

BOX = Path("/content/drive/MyDrive/BL上传")
ROOT = "/我的资源/BL"
LIBRARY = ROOT + "/海外短剧更新汇总"
CHANNEL = "BL Romance Theatre"


def folders(b):
    """Register selected titles and the explicitly named overseas library."""
    direct = [i for i in b.ls(ROOT) if i["isdir"] and i["path"].rstrip("/") != LIBRARY]
    library = [i for i in b.ls(LIBRARY) if i["isdir"]]
    seen = set()
    out = []
    for group in (direct, library):
        for i in sorted(group, key=lambda i: b.vj.natural_key(i["server_filename"])):
            if i["fs_id"] not in seen:
                seen.add(i["fs_id"])
                out.append(i)
    print(f"BL 素材：精选 {len(direct)} 部，总库 {len(library)} 个目录", flush=True)
    return out


def configure():
    import baidu_to_drive as b
    b.START = ROOT
    b.folders = lambda: folders(b)
    colab.BOX = BOX
    colab.CHANNEL_LABEL = CHANNEL
    colab.WORK_DIR = "/content/搬运中/bl"
    # Never reuse the other channel's OAuth token.
    original_youtube = colab.youtube
    def checked_youtube():
        BOX.mkdir(parents=True, exist_ok=True)
        key = BOX / "client_secret.json"
        shared = BOX.parent / "YouTube上传" / "client_secret.json"
        if not key.exists() and shared.is_file():
            shutil.copyfile(shared, key)
        yt = original_youtube()
        items = yt.get("channels", part="snippet", mine="true").get("items", [])
        if len(items) != 1 or items[0]["snippet"]["title"] != CHANNEL:
            raise SystemPause("YouTube 频道不匹配；请仅删除 BL上传/token.json 后重新选择 BL Romance Theatre")
        pin = BOX / "channel_id.txt"
        actual = items[0]["id"]
        if pin.exists():
            expected = pin.read_text().strip()
        else:
            expected = input("请输入 BL Romance Theatre 的 Channel ID (UC 开头)：").strip()
        if actual != expected or not expected.startswith("UC"):
            raise SystemPause("Channel ID 不匹配，未上传任何视频")
        if not pin.exists():
            pin.write_text(expected)
        return yt
    colab.youtube = checked_youtube

    Base = pipeline.Pipeline
    class BLPipeline(Base):
        source_root = ROOT

        def package(self, j, row, video):
            super().package(j, row, video)
            name = j["name"]
            synopsis = row.get("剧情简介") or ""
            if not synopsis:
                synopsis = (j.get("research") or {}).get("synopsis", "")
            if re.search(r"[\u3400-\u9fff]", name):
                try:
                    name = colab.ask_ai("Translate this drama title into natural English. Output only the title, no invented plot: " + name).strip().strip('"')
                except Exception as e:
                    raise ItemError("英文标题生成失败；请重试") from e
            if not name or re.search(r"[\u3400-\u9fff]", name):
                raise ItemError("需要有效英文标题")
            description = name + "\n\nSubscribe to BL Romance Theatre for boys' love animated stories."
            if synopsis and synopsis != pipeline.research.U:
                try:
                    en = colab.ask_ai("Translate the following synopsis into English faithfully. Do not invent details. Output only the translation: " + synopsis).strip()
                    if en and not re.search(r"[\u3400-\u9fff]", en):
                        description = name + "\n\n" + en + "\n\nSubscribe to BL Romance Theatre."
                except Exception:
                    pass
            title = (name[:85] + " | BL Drama")[:100]
            self.store.update(j, title=title, description=description, tags=["BL Drama", "Boys Love", "BL Animation", "BL Romance", "taotao-" + j["key"]])
            poster = self.store.box / j["poster_path"]
            out = self.store.box / j["thumb"]
            cover.make(poster, name, {}, out)
        def upload(self, j, path):
            # Preserve resumable uploader; override metadata language only.
            start = self.yt.start
            def english_start(p, body):
                body["snippet"]["defaultLanguage"] = "en"
                return start(p, body)
            self.yt.start = english_start
            try:
                return super().upload(j, path)
            finally:
                self.yt.start = start
    pipeline.Pipeline = BLPipeline


def start(which="ALL", premium=False):
    configure()
    colab.start(which, premium)


def dashboard():
    import baidu_to_drive as b
    from .sources import BaiduSource
    from .store import Store, RunLock
    import uuid
    colab.BOX = BOX
    colab.mount()
    b.START = ROOT
    b.folders = lambda: folders(b)
    store = Store(BOX)
    lock = RunLock(store, uuid.uuid4().hex)
    acquired = False
    try:
        lock.acquire()
        acquired = True
        b.login()
        store.reload()
        store.register(BaiduSource(b).titles())
        store.sync_rights()
        store.save()
    except (SystemPause, ItemError, b.Stop) as e:
        print(f"素材清单未刷新：{e}；显示已有记录。", flush=True)
    finally:
        if acquired:
            lock.release()
    colab.dashboard()
