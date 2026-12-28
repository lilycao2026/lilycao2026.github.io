"""永久任务队列、授权清单、控制指令和运行锁。全部放在自己的 Google Drive，断线不丢。"""
import csv
import io
import json
import os
import re
import threading
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

from . import ItemError, SystemPause

DIRS = {"work": "01_处理中", "ready": "02_待上传", "review": "03_版权处理中", "keep": "04_永久保留",
        "public": "05_已公开", "rights": "06_授权资料", "log": "07_任务记录"}
STATUS = {"queued": "待处理", "rights": "待授权", "downloading": "下载中", "merging": "拼接中", "ready": "待上传",
          "uploading": "上传中", "review": "已上传·待版权核对", "claim": "版权处理中", "cleared": "版权已核对",
          "public": "已公开", "failed": "失败", "duplicate": "重复资源"}
UPLOADED = ("review", "claim", "cleared", "public")
YES = {"是", "已确认", "已確認", "yes", "y", "true", "1", "ok"}
NO = {"否", "不是", "no", "n", "false", "0"}
COLUMNS = ["编号", "剧名", "视频授权", "海报授权", "版权方", "授权证明", "到期日", "授权价格", "面向儿童", "完结",
           "剧情简介", "备注"]


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def norm_key(text):
    text = str(text).strip()
    m = re.fullmatch(r"0*(\d+)(-\d+)?", text)  # Excel 会把 001 变成 1
    return f"{int(m[1]):03d}{m[2] or ''}" if m else text


class Store:
    def __init__(self, box):
        self.box = Path(box)
        self.dir = {k: self.box / v for k, v in DIRS.items()}
        for d in self.dir.values():
            d.mkdir(parents=True, exist_ok=True)
        self.file = self.dir["log"] / "任务队列.json"
        self.rights_file = self.dir["rights"] / "授权清单.csv"
        self.commands = self.dir["log"] / "指令"
        self.commands.mkdir(exist_ok=True)
        self.lock = threading.RLock()
        self.reload()

    # ---------- 队列 ----------
    def reload(self):
        self.data = {"jobs": {}, "pause": None, "stage": {}}
        found = False
        for f in (self.file, self.file.with_suffix(".bak")):
            if f.exists():
                found = True
                try:
                    self.data = {**self.data, **json.loads(f.read_text(encoding="utf-8"))}
                    return
                except ValueError:
                    continue
        if found:  # 当成空队列会导致重复上传，所以停下
            raise SystemPause("任务队列文件损坏，请在 Drive 里用「管理版本」恢复 07_任务记录/任务队列.json")

    @property
    def jobs(self):
        return self.data["jobs"]

    def save(self):
        with self.lock:
            if self.file.exists():
                try:
                    old = self.file.read_text(encoding="utf-8")
                    json.loads(old)
                    self.file.with_suffix(".bak").write_text(old, encoding="utf-8")
                except ValueError:
                    pass
            self.data["saved"] = now()
            write_json(self.file, self.data)

    def update(self, job, status=None, note=None, **fields):
        with self.lock:
            if status:
                job["status"] = status
            job.update(fields)
            job["updated"] = now()
            if note:
                job.setdefault("log", []).append(f"{now()} {note}")
                del job["log"][:-30]
            self.save()

    def register(self, titles):
        """把百度上的实际清单并入队列。按 fs_id 认剧，改名不会变成新任务；编号一旦分配永不改变。"""
        by_id = {j["id"]: j for j in self.jobs.values()}
        names = {j["folder"] for j in self.jobs.values()}
        seen = set()
        for t in titles:
            seen.add(t["id"])
            job = by_id.get(t["id"])
            if job:
                job.update(folder=t["name"], path=t["path"], missing=False)
                continue
            m = re.match(r"\s*0*(\d+)(?!\d)", t["name"])
            base = f"{int(m[1]):03d}" if m and int(m[1]) < 5000 else "X001"
            key, n = base, 2
            while key in self.jobs:
                key = f"X{n:03d}" if base[0] == "X" else f"{base}-{n}"
                n += 1
            dup = t["name"] in names
            names.add(t["name"])
            self.jobs[key] = {"key": key, "id": t["id"], "folder": t["name"], "path": t["path"],
                              "status": "duplicate" if dup else "queued", "created": now(), "log": []}
        for j in self.jobs.values():
            j["missing"] = j["id"] not in seen
        self.save()

    def select(self, text):
        """001 / 001-010 / 045,047,027 / ALL / RETRY -> 任务列表"""
        text = re.sub(r"[，、；;\s]+", ",", text.strip().upper()).strip(",").replace("～", "-").replace("~", "-")
        live = {k: j for k, j in self.jobs.items() if j["status"] != "duplicate" and not j.get("archived")}
        if text in ("ALL", "全部"):
            return list(live.values())
        if text in ("RETRY", "重试"):
            return [j for j in live.values() if j["status"] == "failed"]
        out, lack = [], []
        for part in text.split(","):
            m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
            if part in live:
                hit = [live[part]]
            elif not m:
                raise ItemError(f"看不懂「{part}」。可以填 001、001-010、045,047,027、ALL 或 RETRY")
            else:
                a, b = int(m[1]), int(m[2] or m[1])
                if b < a or b - a > 5000:
                    raise ItemError(f"范围不对：{part}")
                hit = [j for n in range(a, b + 1) for k, j in live.items()
                       if re.fullmatch(rf"{n:03d}(-\d+)?", k)]
                if not hit:
                    lack.append(part)
            out += [j for j in hit if j not in out]
        if lack:
            print("⚠ 清单里没有：", "、".join(lack))
        return out

    # ---------- 授权清单 ----------
    def rights(self):
        """读授权清单，返回 {编号: 行}。用 Excel 存过（带 BOM、GBK、001 变 1）也能读。"""
        if not self.rights_file.exists():
            return {}
        raw = self.rights_file.read_bytes()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("gb18030", "replace")
        return {norm_key(r["编号"]): {c: (r.get(c) or "").strip() for c in COLUMNS}
                for r in csv.DictReader(io.StringIO(text)) if (r.get("编号") or "").strip()}

    def write_rights(self, rows):
        out = io.StringIO()
        w = csv.DictWriter(out, COLUMNS, extrasaction="ignore")
        w.writeheader()
        for k in sorted(rows):
            w.writerow({**rows[k], "编号": k})
        tmp = self.rights_file.with_name("授权清单.new")
        tmp.write_text(out.getvalue(), encoding="utf-8-sig")
        if self.rights_file.exists():
            backup = self.dir["rights"] / "历史备份"
            backup.mkdir(exist_ok=True)
            (backup / f"授权清单-{time.time_ns()}.csv").write_bytes(self.rights_file.read_bytes())
        os.replace(tmp, self.rights_file)

    def sync_rights(self):
        rows, added = self.rights(), 0
        for k, j in self.jobs.items():
            if k not in rows:
                rows[k] = {**dict.fromkeys(COLUMNS, ""), "编号": k, "剧名": j["folder"],
                           "视频授权": "未确认", "海报授权": "未确认"}
                added += 1
        if added:
            self.write_rights(rows)
        return rows

    @staticmethod
    def allowed(row, today=None):
        """返回 (能不能发, 原因)。默认不能；必须视频、海报都确认，写明证明，且没过期。"""
        if not row:
            return False, "授权清单里没有这一部"
        lack = [c for c in ("视频授权", "海报授权") if row[c].lower() not in YES]
        if lack:
            return False, "未确认：" + "、".join(lack)
        if not row["授权证明"]:
            return False, "没有填授权证明（合同编号或文件名）"
        if row["到期日"]:
            nums = re.findall(r"\d+", row["到期日"])
            try:
                end = date(*map(int, nums[:3]))
            except (TypeError, ValueError):
                return False, f"到期日看不懂：{row['到期日']}（请写 2027-12-31）"
            if end < (today or date.today()):
                return False, f"授权已于 {end} 到期"
        return True, "已授权"

    # ---------- 管理页发来的指令 ----------
    def send(self, action, keys=(), **args):
        write_json(self.commands / f"{time.time_ns()}-{uuid.uuid4().hex[:6]}.json",
                   {"action": action, "keys": list(keys), "args": args})

    def pending(self):
        out = []
        for f in sorted(self.commands.glob("*.json")):
            try:
                out.append((f, json.loads(f.read_text(encoding="utf-8"))))
            except (ValueError, OSError):
                continue  # Drive 还没同步完，下次再读
        return out

    def apply_commands(self):
        """返回 True 表示有人按了「全部暂停」。"""
        stop = False
        for f, c in self.pending():
            stop |= self._apply(c)
            self.save()
            f.unlink(missing_ok=True)
        return stop

    def _apply(self, c):
        a, args = c["action"], c.get("args", {})
        if a == "stop":
            return True
        if a == "rights":
            rows = self.sync_rights()
            for k in c["keys"]:
                if k in rows:
                    rows[k].update({x: str(v) for x, v in args.items() if x in COLUMNS and x not in ("编号", "剧名")})
                    j = self.jobs.get(k, {})
                    ok, why = self.allowed(rows[k])
                    j["rights"] = why
                    if j.get("status") in ("rights", "queued"):
                        j["status"] = "queued" if ok else "rights"
            self.write_rights(rows)
            return False
        for k in c["keys"]:
            j = self.jobs.get(k)
            if not j:
                continue
            if a == "retry" and j["status"] == "failed":
                j.update(status="review" if j.get("video_id") else "queued", error=None, attempts=0)
                if j.pop("unclear", None):  # 人已去 Studio 看过，确认没有这个视频
                    j.update(session=None, last_sent=False)
                if j.pop("gone", None):
                    j.setdefault("old_video_ids", []).append(j.pop("video_id", None))
                    j.update(status="queued", thumb_set=False, session=None)
            elif a in ("pause", "resume"):
                j["paused"] = a == "pause"
            elif a in ("keep", "unkeep"):
                j["keep"] = a == "keep"
            elif a in ("archive", "unarchive"):
                j["archived"] = a == "archive"
            elif a == "copyright" and j["status"] in UPLOADED:
                if j["status"] != "public" or args.get("result") == "claim":
                    j["status"] = "claim" if args.get("result") == "claim" else "cleared"
                j["copyright_checked"] = now()
            elif a == "note":
                j["note"] = str(args.get("text", ""))[:2000]
            else:
                continue
            j.setdefault("log", []).append(f"{now()} 管理页：{a}")
        return False


class RunLock:
    """防止两个 Colab 同时跑、同一部传两次。断线后 5 分钟没有心跳就自动失效。"""
    STALE = 300

    def __init__(self, store, owner, sleep=time.sleep, beat=60):
        self.f, self.owner, self.sleep, self.beat = store.dir["log"] / "运行中.json", owner, sleep, beat
        self.quit = threading.Event()

    def holder(self):
        try:
            d = json.loads(self.f.read_text(encoding="utf-8"))
            return d["owner"] if time.time() - d["time"] < self.STALE else None
        except (OSError, ValueError, KeyError):
            return None

    def _touch(self):
        write_json(self.f, {"owner": self.owner, "time": time.time()})

    def acquire(self, wait=True):
        if self.holder() not in (None, self.owner):
            if not wait:
                return False
            print("另一个窗口刚刚还在运行（或刚断线），最多等 5 分钟自动接手…", flush=True)
            for _ in range(self.STALE // 15 + 2):
                self.sleep(15)
                if self.holder() in (None, self.owner):
                    break
            else:
                raise SystemPause("另一个窗口正在运行这个流水线，请不要同时开两个")
        self._touch()

        def loop():
            while not self.quit.wait(self.beat):
                try:
                    self._touch()
                except OSError:
                    pass
        threading.Thread(target=loop, daemon=True).start()
        return True

    def release(self):
        self.quit.set()
        if self.holder() == self.owner:
            self.f.unlink(missing_ok=True)
