"""桃桃漫劇 Studio 管理页。在自己的 Colab 里打开，要用自己的 Google 账号登录才看得到；不显示任何登录凭证。"""
import base64
import json
import uuid
from pathlib import Path

from . import SystemPause, store as st

HIDE = {"session", "id", "md5", "fingerprint", "source_files", "last_sent", "thumb", "poster_path"}
ACTIONS = {"retry", "pause", "resume", "keep", "unkeep", "archive", "unarchive", "copyright", "note", "rights", "stop"}


class Dashboard:
    def __init__(self, box, quota=None):
        self.store, self.quota = st.Store(box), quota

    def _load(self):
        try:
            self.store.reload()
        except SystemPause:
            pass  # 正好碰上 Drive 同步，先显示上一次的

    def data(self):
        self._load()
        d, rows = self.store.data, self.store.rights()
        jobs = []
        for k, j in sorted(self.store.jobs.items()):
            jobs.append({"key": k, "name": j.get("name") or j["folder"], "status": j["status"],
                         "label": st.STATUS[j["status"]], "title": j.get("title", ""), "video_id": j.get("video_id"),
                         "studio": j.get("studio"), "error": j.get("error"), "paused": bool(j.get("paused")),
                         "keep": bool(j.get("keep")), "archived": bool(j.get("archived")),
                         "ok": self.store.allowed(rows.get(k))[0]})
        try:
            q = self.quota() if self.quota else None
            q = {"used": q[0], "total": q[1]} if q else d.get("quota")
        except SystemPause:
            q = d.get("quota")
        return {"jobs": jobs, "quota": q, "pause": d.get("pause"), "stage": d.get("stage"), "saved": d.get("saved"),
                "running": st.RunLock(self.store, "dash").holder() is not None, "waiting": len(self.store.pending()),
                "last_run": d.get("last_run"), "labels": st.STATUS}

    def detail(self, key):
        j = self.store.jobs[key]

        def img(rel):
            p = self.store.box / rel if rel else None
            return "data:image/jpeg;base64," + base64.b64encode(p.read_bytes()).decode() if p and p.is_file() else None
        return {"job": {k: v for k, v in j.items() if k not in HIDE}, "label": st.STATUS[j["status"]],
                "thumb": img(j.get("thumb")), "poster": img(j.get("poster_path")),
                "rights": self.store.rights().get(key, {})}

    def act(self, action, which, args=None):
        """which：编号列表，或 001-050 这样的写法。流水线没在跑就立即执行，在跑就排队。"""
        if action not in ACTIONS:
            return {"error": "不认识的操作"}
        self._load()
        args = args or {}
        try:
            if isinstance(which, str):
                which = [j["key"] for j in self.store.select(which)]
        except Exception as e:
            return {"error": str(e)}
        if action != "stop" and not which:
            return {"error": "没有选中任何作品"}
        if action == "rights":
            args = {k: v for k, v in args.items() if str(v).strip()}
            if args.get("视频授权") in st.YES and not args.get("授权证明"):
                return {"error": "请填授权证明（合同编号或授权书文件名）"}
        self.store.send(action, which, **args)
        lock = st.RunLock(self.store, "dash-" + uuid.uuid4().hex)
        if lock.acquire(wait=False):
            try:
                self.store.reload()
                self.store.apply_commands()
            finally:
                lock.release()
            return {"ok": f"已处理 {len(which)} 部" if which else "已处理"}
        return {"ok": f"已送出（{len(which)} 部），流水线做完手上这一部就会执行"}

    def show(self):
        from google.colab import output
        from IPython.display import HTML, JSON, display
        for name in ("data", "detail", "act"):
            output.register_callback("taotao." + name, lambda *a, f=getattr(self, name): JSON({"r": f(*a)}))
        display(HTML(page().replace("桃桃漫劇 Studio", "BL Romance Theatre Studio") if self.store.box.name == "BL上传" else page()))


def page():
    return Path(__file__).with_name("dashboard.html").read_text(encoding="utf-8")
