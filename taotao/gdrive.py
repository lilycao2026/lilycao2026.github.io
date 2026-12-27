"""Google Drive 配额和清理。只碰流水线自己做出来的文件，其他文件一概不动。"""
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path

from . import ItemError, SystemPause
from .sources import fingerprint

CLEAN, STOP, TARGET, KEEP_DAYS = 80, 90, 70, 7


class Drive:
    """service=None 时没有 Drive API（测试）；quota 可以直接传函数。"""

    def __init__(self, service=None, quota=None):
        self.service, self._quota = service, quota

    def quota(self):
        """返回 (已用, 总量)；无限空间时总量是 None。读不到就停，不猜。"""
        if self._quota:
            return self._quota()
        try:
            q = self.service.about().get(fields="storageQuota").execute(num_retries=4)["storageQuota"]
            return int(q["usage"]), int(q["limit"]) if q.get("limit") else None
        except Exception as e:
            raise SystemPause(f"读不到 Google Drive 的真实空间（{type(e).__name__}），为避免写满先暂停") from None

    def percent(self, extra=0):
        used, total = self.quota()
        return 0 if not total else (used + extra) * 100 / total

    def purge(self, path):
        """真正释放空间。普通删除只是进回收站，仍然占配额，所以能用 API 时按文件 ID 永久删除。"""
        path, size = Path(path), 0
        files = [path] if path.is_file() else [f for f in path.rglob("*") if f.is_file()] if path.exists() else []
        for f in files:
            size += f.stat().st_size
            fid = None
            if self.service:
                try:
                    fid = os.getxattr(str(f), "user.drive.id").decode()
                except (OSError, AttributeError):
                    pass
            if fid and not fid.startswith("local"):
                try:
                    self.service.files().delete(fileId=fid).execute(num_retries=3)
                    continue
                except Exception:
                    pass
            f.unlink(missing_ok=True)
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        return size


def recoverable(job, source, yt):
    """百度原片还在而且没变，并且 YouTube 上那份处理完好，才算有恢复途径。"""
    if not job.get("video_id") or not job.get("fingerprint"):
        return False
    v = yt.videos([job["video_id"]]).get(job["video_id"])
    if not v or v["status"].get("uploadStatus") != "processed":
        return False
    try:
        have = {(f["name"], f["size"]) for f in source.scan(job)["videos"]}
    except ItemError:
        return False
    return all((n, s) in have for n, s in job.get("source_files", [])) and bool(job.get("source_files")) \
        and fingerprint([{"name": n, "size": s} for n, s in job["source_files"]]) == job["fingerprint"]


def cleanable(job, now=None):
    if job.get("keep") or not job.get("video_path"):
        return False
    if job["status"] == "cleared":
        return True
    if job["status"] == "public" and job.get("public_since"):
        t = datetime.fromisoformat(job["public_since"].replace("Z", "+00:00"))
        return ((now or datetime.now(timezone.utc)) - t).total_seconds() >= KEEP_DAYS * 86400
    return False


def cleanup(store, drive, source, yt, now=None):
    """≥80% 才清理，清到 70% 为止。返回释放的字节数。"""
    used, total = drive.quota()
    if not total or used * 100 / total < CLEAN:
        return 0
    freed, enough = 0, lambda: (used - freed) * 100 / total <= TARGET
    for d in store.dir["work"].iterdir():  # 已上传作品的转码缓存
        j = store.jobs.get(d.name)
        if d.is_dir() and j and j.get("video_id"):
            freed += drive.purge(d)
    for j in sorted(store.jobs.values(), key=lambda j: j.get("uploaded_at", "")):
        if enough():
            break
        p = store.box / j["video_path"] if j.get("video_path") else None
        if not cleanable(j, now) or not p.is_file() or not recoverable(j, source, yt):
            continue
        n = drive.purge(p)
        freed += n
        store.update(j, video_path=None, cleaned_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     note=f"Drive 成品已清理 {n / 1e6:.0f} MB（百度原片和 YouTube 都已核实还在）")
    if freed:
        print(f"  Drive 清理了 {freed / 1e9:.2f} GB")
    return freed


def ensure_room(store, drive, source, yt, need=0):
    """下载新任务前检查真实账户配额。"""
    cleanup(store, drive, source, yt)
    p = drive.percent(need)
    if p >= STOP:
        raise SystemPause(f"Google Drive 放下这一部会用到 {p:.0f}%（上限 {STOP}%），已暂停新下载。"
                          "请在管理页把看过的作品标记「版权已核对」、清理 Drive 或扩容，再点 Start 会接着做")
