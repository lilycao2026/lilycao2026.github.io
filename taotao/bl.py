"""BL channel configuration; shared pipeline, separate credentials and state."""
import json
import re
import shutil
from pathlib import Path

from . import colab, pipeline, cover, meta, SystemPause, ItemError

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
        subscription_brand = 'bl'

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
            # Private staging: never block on external translation.
            if not name and not re.search(r"[\u3400-\u9fff]", source_name):
                name = source_name
            if not name:
                name = "TEST - " + j["key"] + " | " + source_name
                print("待人工优化英文标题，继续 Private 上传", flush=True)
            print("英文标题: " + name, flush=True)
            ai = bool(re.search(r"(?<![A-Za-z])AI(?![A-Za-z])", j.get("folder", ""), re.I))
            label = "AI BL Drama" if ai else "BL Drama"
            complete = j.get("finished") is True
            pending = name.startswith("TEST - ")
            suffix = " | " + ("Full " if complete else "") + label
            if pending:
                title = name
            elif re.search(r"[\u3400-\u9fff]", source_name):
                prefix = j["key"] + " | "
                original = re.sub(r"[<>]", "", source_name)
                english = re.sub(r"[<>]", "", name)
                # Reserve room for both languages within YouTube\'s title limit.
                budget = 100 - len(prefix) - 3
                original = original[:min(45, budget // 2)]
                title = prefix + english[:budget - len(original)] + " | " + original
            else:
                title = name if len(name + suffix) > 100 else name + suffix
            title = re.sub(r"[<>]", "", title)[:100]
            blocks = [title, "Original title: " + source_name]
            synopsis = meta.clean_synopsis(synopsis)
            if synopsis:
                blocks.append(synopsis)
            if complete:
                blocks.append("Enjoy the complete story in one video.")
            blocks.append(("#AIBL " if ai else "") + "#BLDrama #BoysLove")
            if pending:
                blocks.append("Private staging; review English title and synopsis before publication.")
            description = re.sub(r"[<>]", "", "\n\n".join(blocks))
            tags = ["taotao-" + j["key"], "BL Drama", "Boys Love", "BL Romance"]
            if ai:
                tags += ["AI BL", "AI BL Drama"]
            for pattern, tag in [(r"黑手党|mafia", "Mafia Romance"), (r"alpha|omega", "Omegaverse"),
                                 (r"总裁|亿万|CEO|billionaire", "CEO Romance"), (r"前任|重逢|\bex\b", "Second Chance Romance")]:
                if re.search(pattern, source_name + " " + name, re.I):
                    tags.append(tag)
            self.store.update(j, title=title, description=description, tags=tags)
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
