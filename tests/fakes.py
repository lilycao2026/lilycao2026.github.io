"""模拟的 YouTube 和百度网盘服务器，可以故意断线、丢响应、额度用完。"""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


class Server:
    def __init__(self):
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def go(self):
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                r = outer.handle(self.command, u.path, q, self.headers, body)
                if r is None:  # 模拟断线：不回应直接断开
                    self.close_connection = True
                    self.connection.close()
                    return
                code, head, data = r
                data = data if isinstance(data, bytes) else json.dumps(data).encode()
                self.send_response(code)
                for k, v in head.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            do_GET = do_POST = do_PUT = go
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def err(code, reason):
    return code, {}, {"error": {"code": code, "message": reason, "errors": [{"reason": reason}]}}


class FakeYouTube(Server):
    def __init__(self):
        self.sessions, self.db, self.thumbs, self.inserts, self.faults = {}, {}, {}, 0, []
        self.search_items, self.quota_out, self.bad_login = [], False, False
        super().__init__()

    def handle(self, method, path, q, head, body):
        if path == "/token":
            return (400, {}, {"error": "invalid_grant"}) if self.bad_login else \
                (200, {}, {"access_token": "T", "expires_in": 3600})
        if path == "/upload/youtube/v3/videos":
            if self.quota_out:
                return err(403, "quotaExceeded")
            self.inserts += 1
            sid = str(self.inserts)
            self.sessions[sid] = {"meta": json.loads(body), "data": b"", "size": int(head["X-Upload-Content-Length"])}
            return 200, {"Location": f"{self.url}/session/{sid}"}, {}
        if path.startswith("/session/"):
            s = self.sessions.get(path.split("/")[-1])
            if not s:
                return 404, {}, b""
            fault = self.faults.pop(0) if self.faults and body else None
            if fault == "drop":  # 收到一半断线
                return None
            if fault == "gone":
                self.sessions.clear()
                return None
            m = re.match(r"bytes (\d+)-", head["Content-Range"])
            if m and body:
                assert int(m[1]) == len(s["data"]), "续传位置不对"
                s["data"] += body
            if len(s["data"]) >= s["size"]:
                if "vid" not in s:
                    s["vid"] = f"vid{len(self.db) + 1:08d}"
                    self.db[s["vid"]] = {"id": s["vid"], "snippet": {**s["meta"]["snippet"], "channelTitle": "桃桃漫劇",
                                         "publishedAt": "2026-12-27T00:00:00Z"},
                                         "status": {**s["meta"]["status"], "uploadStatus": "processed"}, "data": s["data"]}
                if fault == "lost":  # 其实传完了，但回应丢了
                    return None
                if fault == "lost+gone":
                    self.sessions.clear()
                    return None
                return 200, {}, self.view(s["vid"])
            return 308, {"Range": f"bytes=0-{len(s['data']) - 1}"} if s["data"] else {}, b""
        if path == "/upload/youtube/v3/thumbnails/set":
            if self.faults and self.faults[0] == "thumb403":
                self.faults.pop(0)
                return err(403, "forbidden")
            self.thumbs[q["videoId"]] = body
            return 200, {}, {"items": [{"high": {"url": "http://x/hq.jpg"}}]}
        what = path.rsplit("/", 1)[-1]
        if what == "channels":
            return 200, {}, {"items": [{"snippet": {"title": "桃桃漫劇"},
                                        "contentDetails": {"relatedPlaylists": {"uploads": "UU"}}}]}
        if what == "playlistItems":
            return 200, {}, {"items": [{"contentDetails": {"videoId": v}} for v in self.db]}
        if what == "videos":
            return 200, {}, {"items": [self.view(v) for v in q["id"].split(",") if v in self.db]}
        if what == "search":
            return 200, {}, {"items": self.search_items}
        return 404, {}, {}

    def view(self, vid):
        return {k: v for k, v in self.db[vid].items() if k != "data"}


class FakeBaidu(Server):
    """按本地文件夹提供和百度一样的接口，支持 Range。"""

    def __init__(self, root):
        self.root, self.ids, self.cuts, self.served, self.expired = Path(root), {}, 0, 0, False
        super().__init__()

    def fid(self, p):
        self.ids.setdefault(str(p), len(self.ids) + 1)
        return self.ids[str(p)]

    def handle(self, method, path, q, head, body):
        if self.expired:
            return 200, {}, {"errno": -6}
        if q.get("method") == "list":
            d = self.root / q["dir"].strip("/")
            items = [{"server_filename": f.name, "path": "/" + str(f.relative_to(self.root)), "isdir": int(f.is_dir()),
                      "size": 0 if f.is_dir() else f.stat().st_size, "fs_id": self.fid(f)} for f in sorted(d.iterdir())]
            return 200, {}, {"errno": 0, "list": items[int(q["start"]):][:1000]}
        if q.get("method") == "filemetas":
            return 200, {}, {"errno": 0, "list": [{"fs_id": i, "dlink": f"{self.url}/file/{i}"} for i in json.loads(q["fsids"])]}
        if path.startswith("/file/"):
            data = Path({v: k for k, v in self.ids.items()}[int(path[6:])]).read_bytes()
            at = int(re.match(r"bytes=(\d+)-", head["Range"])[1])
            self.served += len(data) - at
            if self.cuts:  # 中途断掉
                self.cuts -= 1
                return 206, {}, data[at:at + (len(data) - at) // 2]
            return 206, {}, data[at:]
        return 404, {}, {}
