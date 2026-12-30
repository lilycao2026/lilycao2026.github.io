"""Colab 入口：连接已有账号，然后运行。已保存过的登录都直接复用。"""
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

import requests

from . import SystemPause
from .store import RunLock, Store

BOX = Path("/content/drive/MyDrive/YouTube上传")
CHANNEL_LABEL = "桃桃漫劇"
WORK_DIR = "/content/搬运中/taotao"
CLIENT_ID = "95459253669-ujbhg5sb9sr7m0upuv2aofpvh49ejrvq.apps.googleusercontent.com"
SCOPE = "https://www.googleapis.com/auth/youtube"
OAUTH = "https://oauth2.googleapis.com/"


def mount():
    from google.colab import drive
    if not os.path.isdir("/content/drive/MyDrive"):
        drive.mount("/content/drive")
    BOX.mkdir(parents=True, exist_ok=True)


def fonts():
    if not Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Black.ttc").exists():
        print("安装中文字体…", flush=True)
        subprocess.run("apt-get -qq update; apt-get -qq install -y fonts-noto-cjk fonts-noto-cjk-extra", shell=True,
                       capture_output=True)


def youtube():
    """复用 Drive 里已有的 client_secret.json 和 token.json；只有真的失效才要求重新授权。"""
    from .youtube import YouTube
    key, tok = BOX / "client_secret.json", BOX / "token.json"
    app = {}
    if key.exists():
        raw = json.loads(key.read_text())
        app = raw.get("installed") or raw.get("web") or raw
    if not app.get("client_secret"):
        from getpass import getpass
        print("Drive 里没有 client_secret.json，只需输入这一次 Client Secret：")
        app = {"client_id": CLIENT_ID, "client_secret": getpass("Client Secret: ").strip()}
        key.write_text(json.dumps({"installed": app}))
    app = {k: app[k] for k in ("client_id", "client_secret")}
    old = json.loads(tok.read_text()) if tok.exists() else {}
    if old.get("refresh_token"):
        yt = YouTube(app, old["refresh_token"])
        try:
            yt.token()
            return yt
        except SystemPause as e:
            if "失效" not in str(e):
                raise
            print("YouTube 授权已过期，需要重新授权一次。")
    d = requests.post(OAUTH + "device/code", data={"client_id": app["client_id"], "scope": SCOPE}, timeout=30).json()
    if "device_code" not in d:
        raise SystemPause(f"YouTube 授权没有开始：{d.get('error_description') or d.get('error')}")
    print(f"\n打开 {d.get('verification_url') or d.get('verification_uri')}\n输入代码：{d['user_code']}\n选「{CHANNEL_LABEL}」频道并同意，这里会自动继续。")
    end, wait = time.time() + d["expires_in"], d.get("interval", 5)
    while time.time() < end:
        time.sleep(wait)
        t = requests.post(OAUTH + "token", timeout=30, data={
            **app, "device_code": d["device_code"], "grant_type": "urn:ietf:params:oauth:grant-type:device_code"}).json()
        if "refresh_token" in t:
            tmp = tok.with_name("token.json.new")
            tmp.write_text(json.dumps(t))
            os.replace(tmp, tok)
            return YouTube(app, t["refresh_token"])
        if t.get("error") == "slow_down":
            wait += 5
        elif t.get("error") != "authorization_pending":
            raise SystemPause(f"YouTube 授权失败：{t.get('error_description') or t.get('error')}")
    raise SystemPause("授权码过期了，请重新运行")


def drive_api():
    from google.colab import auth
    from googleapiclient.discovery import build
    from .gdrive import Drive
    auth.authenticate_user()
    return Drive(build("drive", "v3", cache_discovery=False))


def ask_ai(prompt):
    from google.colab import ai  # Colab 自带，不用 API Key，不额外收费
    return ai.generate_text(prompt)


def start(which="ALL", premium=False):
    import baidu_to_drive as b
    from .pipeline import Pipeline
    from .sources import BaiduSource
    lock = None
    acquired = False
    try:
        mount()
        growth = which.strip().upper() == 'GROWTH'
        if not growth:
            fonts()
        store = Store(BOX)
        owner_file = Path("/content/.taotao-owner")  # 同一台 Colab 重新点运行，不用等锁过期
        if not owner_file.exists():
            owner_file.write_text(uuid.uuid4().hex)
        lock = RunLock(store, owner_file.read_text())
        lock.acquire()
        acquired = True
        store.reload()
        drive = drive_api()
        used, total = drive.quota()
        print(f"Google Drive：已用 {used / 1e9:.1f} GB" + (f" / {total / 1e9:.0f} GB" if total else ""))
        yt = youtube()
        channel = yt.channel()
        if channel != CHANNEL_LABEL:
            raise SystemPause(f"YouTube 频道不匹配：{channel}，预期 {CHANNEL_LABEL}；未上传任何视频")
        print("YouTube 频道：", channel)
        if not growth:
            try:
                b.login()
            except b.Stop as e:
                raise SystemPause(str(e)) from None
        p = Pipeline(store, BaiduSource(b), yt, drive, WORK_DIR, premium, ask_ai if premium else None)
        p.channel = channel
        out = p.run(which)
        if out["rights"]:
            print(f"\n有 {len(out['rights'])} 部还没登记授权，不会下载或上传。拿到授权后，在管理页用「批量登记授权」一次登记，"
                  "或直接改 Drive 里的 06_授权资料/授权清单.csv")
        return out
    except SystemPause as e:
        print("\n⏸", e)
    finally:
        if acquired:
            lock.release()
        try:
            from google.colab import drive as d
            print("正在把结果同步到 Google Drive…")
            d.flush_and_unmount()
            d.mount("/content/drive")
        except Exception as e:
            print("Drive 同步没有确认完成，请先别关页面：", type(e).__name__)


def dashboard(root="/我的资源/桃桃"):
    import baidu_to_drive as b
    from .dashboard import Dashboard
    from .sources import BaiduSource
    from . import ItemError
    mount()
    b.START = root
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
    Dashboard(BOX).show()
