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


def configure():
    if getattr(colab, '_bl_configured', False):
        return
    import baidu_to_drive as b
    b.START = ROOT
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
        items = yt.get("channels", part="snippet,contentDetails", mine="true").get("items", [])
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
        yt.uploads = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        yt.channel = lambda: CHANNEL
        return yt
    colab.youtube = checked_youtube

    Base = pipeline.Pipeline
    class BLPipeline(Base):
        source_root = ROOT

        def look_ahead(self):
            # BL uses complete MP4s; avoid unbounded background thread waits.
            # Foreground processing retains normal download, QC and upload.
            return None

        def package(self, j, row, video):
            super().package(j, row, video)
            name = j["name"]
            synopsis = row.get("剧情简介") or ""
            if not synopsis:
                synopsis = (j.get("research") or {}).get("synopsis", "")
            # Known selected titles do not depend on a live AI service.
            known = {
                "Alpha的秘密Beta伴侣": "The Alpha's Secret Beta Mate",
                "冰球队长雇我陪他吃饭": "The Hockey Captain Hired Me as His Dinner Date",
                "我的网恋前任是黑手党老大": "Help! My Online Ex Is a Mafia Boss",
                "拳击冠军前任的秘密合约": "Secret Contract with My Boxing Champion Ex",
                "睡在我旁边的那个直男": "The Straight Guy Sleeping Next to Me",
                "他失聪后，他才说我爱你": "He Only Said I Love You After Losing His Hearing",
                "亿万继承人的保镖男友": "The Billionaire Heir's Bodyguard Boyfriend",
            }
            source_name = name
            name = next((v for k, v in known.items() if k in source_name), "")
            if not name:
                if not re.search(r"[\u3400-\u9fff]", source_name):
                    name = source_name
                else:
                    for attempt in range(2):
                        try:
                            candidate = colab.ask_ai("Translate this drama title into natural English. Output only the title, no invented plot: " + source_name).strip().strip('"')
                            if candidate and not re.search(r"[\u3400-\u9fff]", candidate):
                                name = candidate
                                break
                        except Exception as exc:
                            print(f"英文标题尝试 {attempt + 1}/2 失败: {type(exc).__name__}", flush=True)
            if not name:
                raise ItemError("待补英文标题；已归档成品保留，请重试")
            print("英文标题: " + name, flush=True)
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
    colab._bl_configured = True


def start(which="ALL", premium=False):
    configure()
    colab.start(which, premium)


def dashboard():
    colab.BOX = BOX
    colab.dashboard(ROOT)
