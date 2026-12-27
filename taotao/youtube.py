"""YouTube：断点续传、查重、封面、状态同步。直接用 HTTP，这样上传会话能存盘，换一台 Colab 也能接着传。"""
import json
import random
import re
import time
from pathlib import Path

import requests

from . import ItemError, SystemPause

QUOTA = {"quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded", "uploadRateLimitExceeded"}
SLOW = {"rateLimitExceeded", "userRateLimitExceeded", "backendError", "internalError"}


class SessionGone(Exception):
    """上传会话过期了。"""


class Unclear(ItemError):
    """最后一块已经发出去，但不知道 YouTube 收没收到。"""


class ApiError(ItemError):
    def __init__(self, status, reason, message):
        super().__init__(f"YouTube 拒绝了（{status} {reason}）：{message[:300]}")
        self.status, self.reason = status, reason


class YouTube:
    def __init__(self, app, refresh_token, api="https://www.googleapis.com", oauth="https://oauth2.googleapis.com",
                 sleep=time.sleep, chunk=128 << 20):
        self.app, self.refresh, self.api, self.oauth = app, refresh_token, api, oauth
        self.sleep, self.chunk, self.http = sleep, chunk, requests.Session()
        self.access, self.until, self._mine = None, 0, None

    # ---------- 基础 ----------
    def token(self, force=False):
        if force or time.time() > self.until - 120:
            for n in range(6):
                try:
                    r = self.http.post(self.oauth + "/token", timeout=30, data={
                        "client_id": self.app["client_id"], "client_secret": self.app["client_secret"],
                        "refresh_token": self.refresh, "grant_type": "refresh_token"})
                    d = r.json()
                except (requests.RequestException, ValueError):
                    self.sleep(2 ** n)
                    continue
                if "access_token" in d:
                    self.access, self.until = d["access_token"], time.time() + int(d.get("expires_in", 3600))
                    return self.access
                if d.get("error") in ("invalid_grant", "invalid_client", "unauthorized_client"):
                    raise SystemPause("YouTube 登录已失效，请重新运行笔记本，按提示重新授权")
                self.sleep(2 ** n)
            raise SystemPause("连不上 Google 登录服务，稍后再运行")
        return self.access

    @staticmethod
    def problem(r):
        try:
            e = r.json()["error"]
            return (e.get("errors") or [{}])[0].get("reason") or e.get("status") or "", e.get("message", "")
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            return "", r.text[:200]

    def _raise(self, r):
        reason, msg = self.problem(r)
        if reason in QUOTA:
            raise SystemPause(f"YouTube 今天的额度用完了（{reason}），明天再运行会接着做")
        raise ApiError(r.status_code, reason, re.sub(r"<[^>]+>", "", msg))

    def call(self, method, path, **kw):
        """普通请求：网络错误和 5xx 自动重试，401 换新令牌一次。"""
        for n in range(7):
            try:
                r = self.http.request(method, self.api + path, timeout=kw.pop("timeout", 90) if n == 0 else 90,
                                      **{**kw, "headers": {**kw.get("headers", {}),
                                                           "Authorization": "Bearer " + self.token(force=False)}})
            except requests.RequestException:
                self.sleep(min(60, 2 ** n) + random.random())
                continue
            if r.status_code < 300:
                return r
            if r.status_code == 401 and n < 2:
                self.token(force=True)
                continue
            if r.status_code >= 500 or r.status_code == 429 and self.problem(r)[0] not in QUOTA \
                    or self.problem(r)[0] in SLOW:
                self.sleep(min(60, 2 ** n) + random.random())
                continue
            self._raise(r)
        raise SystemPause("YouTube 一直连不上或限流，稍后再运行会接着做")

    def get(self, what, **params):
        return self.call("GET", f"/youtube/v3/{what}", params=params).json()

    # ---------- 频道与查重 ----------
    def channel(self):
        items = self.get("channels", part="snippet,contentDetails", mine="true").get("items")
        if not items:
            raise SystemPause("这个账号没有 YouTube 频道")
        self.uploads = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
        return items[0]["snippet"]["title"]

    def videos(self, ids, part="snippet,status"):
        out = {}
        for n in range(0, len(ids), 50):
            for v in self.get("videos", part=part, id=",".join(ids[n:n + 50]), maxResults=50).get("items", []):
                out[v["id"]] = v
        return out

    def mine(self, fresh=False):
        if fresh or self._mine is None:
            if not hasattr(self, "uploads"):
                self.channel()
            ids, page = [], None
            while True:
                try:
                    d = self.get("playlistItems", part="contentDetails", playlistId=self.uploads, maxResults=50,
                                 **({"pageToken": page} if page else {}))
                except ApiError as e:
                    if e.status == 404:  # 新频道还没有任何视频
                        break
                    raise
                ids += [i["contentDetails"]["videoId"] for i in d.get("items", [])]
                page = d.get("nextPageToken")
                if not page:
                    break
            self._mine = self.videos(ids) if ids else {}
        return self._mine

    def find(self, marker, fresh=False):
        """频道里有没有带这个标记、而且没有失败的视频。"""
        for vid, v in self.mine(fresh).items():
            if marker in v["snippet"].get("tags", []) and \
                    v.get("status", {}).get("uploadStatus") not in ("failed", "rejected", "deleted"):
                return vid
        return None

    # ---------- 断点续传 ----------
    def start(self, path, body):
        size = Path(path).stat().st_size
        r = self.call("POST", "/upload/youtube/v3/videos",
                      params={"uploadType": "resumable", "part": "snippet,status"},
                      data=json.dumps(body, ensure_ascii=False).encode(),
                      headers={"Content-Type": "application/json; charset=UTF-8",
                               "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/mp4"})
        return r.headers["Location"]

    def _put(self, uri, data, span):
        return self.http.put(uri, data=data, timeout=900, allow_redirects=False,
                             headers={"Authorization": "Bearer " + self.token(), "Content-Range": span})

    def send(self, path, uri, before_last=lambda: None, progress=lambda done, size: None):
        """从 YouTube 已收到的位置继续传，返回视频信息。"""
        size, at, fails, denied = Path(path).stat().st_size, None, 0, 0
        with open(path, "rb") as f:
            while True:
                try:
                    if at is None:  # 先问 YouTube 收到哪里了；如果其实已经传完，会直接返回视频
                        r = self._put(uri, b"", f"bytes */{size}")
                    else:
                        f.seek(at)
                        data = f.read(self.chunk)
                        if at + len(data) >= size:
                            before_last()
                        r = self._put(uri, data, f"bytes {at}-{at + len(data) - 1}/{size}")
                except requests.RequestException:
                    r = None
                if r is not None and r.status_code in (200, 201):
                    progress(size, size)
                    return r.json()
                if r is not None and r.status_code == 308:
                    m = re.search(r"-(\d+)$", r.headers.get("Range", ""))
                    new = int(m[1]) + 1 if m else 0
                    fails = 0 if at is None or new > at else fails + 1
                    at = new
                    progress(at, size)
                elif r is not None and r.status_code in (404, 410):
                    raise SessionGone
                elif r is not None and r.status_code == 401 and denied < 2:
                    denied += 1
                    self.token(force=True)
                    continue
                elif r is not None and r.status_code < 500 and r.status_code != 429:
                    self._raise(r)
                else:
                    fails, at = fails + 1, None
                if fails > 10:
                    raise SystemPause("上传时网络一直失败，进度已保存，稍后再运行会接着传")
                if fails:
                    self.sleep(min(60, 2 ** fails) + random.random())

    # ---------- 封面 ----------
    def thumbnail(self, video_id, path):
        r = self.call("POST", "/upload/youtube/v3/thumbnails/set", params={"videoId": video_id, "uploadType": "media"},
                      data=Path(path).read_bytes(), headers={"Content-Type": "image/jpeg"})
        items = r.json().get("items") or []
        if not items:
            raise ItemError("YouTube 没有确认封面设置成功")
        return items[0]

    # ---------- 市场调查（每次搜索占用每天的搜索额度） ----------
    def search(self, q, n=15):
        found = self.get("search", part="snippet", q=q, type="video", maxResults=n, order="relevance").get("items", [])
        ids = [i["id"]["videoId"] for i in found if i.get("id", {}).get("videoId")]
        return [{"id": i, "title": v["snippet"]["title"], "channel": v["snippet"]["channelTitle"],
                 "views": int(v.get("statistics", {}).get("viewCount", 0)), "date": v["snippet"]["publishedAt"][:10]}
                for i, v in self.videos(ids, "snippet,statistics").items()] if ids else []
