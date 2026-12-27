"""素材来源。百度网盘（只读，永不删除）和本地文件夹（自有素材、测试）用同一套接口。"""
import hashlib
import json
import shutil
from pathlib import Path

import video_joiner as vj
from . import ItemError, SystemPause

IMG = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


def fingerprint(files):
    """素材没变就是同一个值；用来确认百度上的原片还在、还是那一份。"""
    return hashlib.sha256(json.dumps([[f["name"], f["size"]] for f in files], ensure_ascii=False).encode()).hexdigest()


def _sort(files):
    kind = {"videos": [], "images": [], "texts": []}
    for f in files:
        ext = Path(f["name"]).suffix.lower()
        k = "videos" if ext in vj.VIDEO_EXT else "images" if ext in IMG else "texts" if ext == ".txt" else None
        if k:
            kind[k].append(f)
    return kind


class LocalSource:
    def __init__(self, root):
        self.root = Path(root)

    def titles(self):
        dirs = sorted((d for d in self.root.iterdir() if d.is_dir()), key=lambda d: vj.natural_key(d.name))
        return [{"id": f"local:{d.name}", "name": d.name, "path": str(d)} for d in dirs]

    def scan(self, job):
        top = Path(job["path"])
        if not top.is_dir():
            raise ItemError("素材文件夹不见了")
        return _sort([{"name": f.name, "size": f.stat().st_size, "dir": str(f.parent.relative_to(top)), "id": str(f)}
                      for f in sorted(top.rglob("*")) if f.is_file() and not f.name.startswith(".")])

    def fetch(self, files, folder, **_):
        folder.mkdir(parents=True, exist_ok=True)
        for f in files:
            dest = folder / f["name"]
            if not (dest.exists() and dest.stat().st_size == f["size"]):
                shutil.copyfile(f["id"], dest)


class BaiduSource:
    def __init__(self, b):
        self.b = b

    def _do(self, fn, *a):
        try:
            return fn(*a)
        except self.b.Offline as e:
            raise SystemPause(str(e)) from None
        except self.b.Stop as e:
            raise ItemError(str(e)) from None

    def titles(self):
        return [{"id": f"baidu:{i['fs_id']}", "name": i["server_filename"], "path": i["path"]}
                for i in self._do(self.b.folders)]

    def scan(self, job):
        def walk(d, rel="", depth=0):
            out = []
            for i in self.b.ls(d):
                if i["isdir"]:
                    if depth < 5:
                        out += walk(i["path"], f"{rel}/{i['server_filename']}".strip("/"), depth + 1)
                else:
                    out.append({"name": i["server_filename"], "size": i["size"], "dir": rel, "id": i["fs_id"],
                                "server_filename": i["server_filename"], "fs_id": i["fs_id"]})
            return out
        return _sort(self._do(walk, job["path"]))

    def fetch(self, files, folder, **k):
        """k 可以带 show / stop，见 baidu_to_drive.download。"""
        folder.mkdir(parents=True, exist_ok=True)
        self._do(lambda: self.b.download(files, folder, **k))
