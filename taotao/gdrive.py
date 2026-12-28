"""Google Drive 配额和清理。只碰流水线自己做出来的文件，其他文件一概不动。"""
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

from . import ItemError, SystemPause
from .sources import fingerprint

CLEAN, STOP, TARGET, KEEP_DAYS = 80, 90, 70, 7


class Drive:
    """service=None 时没有 Drive API（测试）；quota 可以直接传函数。"""

    def __init__(self, service=None, quota=None):
        self.service, self._quota = service, quota
        self._cached = None
        self._cached_at = 0
        self._reserved = 0

    def quota(self, force=False):
        """Reuse a recent successful reading; never guess when no fresh reading exists."""
        if self._quota:
            return self._quota()
        if not force and self._cached is not None and time.monotonic() - self._cached_at < 300:
            return (self._cached[0] + self._reserved, self._cached[1])
        for attempt, delay in enumerate((0, 10, 30, 60)):
            if delay:
                print(f"  Google Drive 容量查询限流，等待 {delay} 秒后重试（{attempt}/3）", flush=True)
                time.sleep(delay)
            try:
                q = self.service.about().get(fields="storageQuota").execute(num_retries=0)["storageQuota"]
                self._cached = (int(q["usage"]), int(q["limit"]) if q.get("limit") else None)
                self._cached_at = time.monotonic()
                self._reserved = 0
                return self._cached
            except Exception as e:
                status = getattr(getattr(e, "resp", None), "status", None)
                detail = str(e)
                retryable = status in (429, 500, 502, 503, 504) or (
                    status == 403 and any(x in detail for x in ("rateLimitExceeded", "userRateLimitExceeded")))
                if not retryable or attempt == 3:
                    raise SystemPause(f"Google Drive storageQuota 查询失败（HTTP {status or '未知'}，{type(e).__name__}），为避免写满先暂停") from None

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
        if size:
            self._cached = None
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


def expendable(job):
    """还没核对版权、但已经完整传到 YouTube 的。只有放不下新的一部时才动（频道主人 2026-12-27 同意永久删除）。
    永久保留、版权有争议、百度原片不见了、封面没设好或没核实过的都不动。"""
    return bool(job.get("video_path") and job.get("video_id") and job.get("verified_at") and job.get("thumb_set")
                and not job.get("keep") and not job.get("missing") and job["status"] in ("review", "public"))


def cleanup(store, drive, source, yt, now=None, need=0):
    """≥80% 才清理，清到 70% 为止；还是放不下 need 时，再清已经传好的，够用就停。返回释放的字节数。"""
    used, total = drive.quota()
    tight = lambda level: (used + need - freed) * 100 / total >= level
    freed = 0
    if not total or used * 100 / total < CLEAN and not tight(STOP):
        return 0
    enough = lambda: (used + need - freed) * 100 / total <= TARGET
    for d in store.dir["work"].iterdir():  # 已上传作品的转码缓存
        j = store.jobs.get(d.name)
        if d.is_dir() and j and j.get("video_id"):
            freed += drive.purge(d)
    oldest = sorted(store.jobs.values(), key=lambda j: j.get("uploaded_at", ""))
    squeeze = tight(STOP)  # 真的放不下新的一部，才允许动第二类

    def drop(j):
        p = store.box / j["video_path"]
        if not p.is_file() or not recoverable(j, source, yt):
            return 0
        n = drive.purge(p)
        store.update(j, video_path=None, cleaned_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                     note=f"Drive 成品已清理 {n / 1e6:.0f} MB（百度原片和 YouTube 都已核实还在）")
        return n
    for j in oldest:
        if enough():
            break
        if cleanable(j, now):
            freed += drop(j)
    for j in oldest if squeeze else []:
        if not tight(CLEAN):
            break
        if expendable(j):
            freed += drop(j)
    if freed:
        print(f"  Drive 清理了 {freed / 1e9:.2f} GB")
    return freed


def ensure_room(store, drive, source, yt, need=0):
    """下载新任务前检查真实账户配额。"""
    freed = cleanup(store, drive, source, yt, need=need)
    p = drive.percent(need)
    if p >= STOP and not freed and isinstance(drive, Drive):
        drive.quota(force=True)
        p = drive.percent(need)
    for _ in range(6 if freed else 0):  # 刚删完，Google 的用量数字可能要过一会儿才更新
        if p < STOP:
            break
        time.sleep(5)
        if isinstance(drive, Drive):
            drive.quota(force=True)
        p = drive.percent(need)
    if p >= STOP:
        raise SystemPause(f"Google Drive 放下这一部会用到 {p:.0f}%（上限 {STOP}%），已暂停新下载。"
                          "已经传好的成品都清理过了，请清理 Drive 里的其他文件或扩容，再点 Start 会接着做")
    if isinstance(drive, Drive):
        drive._reserved += max(0, need)


