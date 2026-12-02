"""Ollama 流量镜像代理 / 日志 tap。

用途：把 WorkBuddy（或任何 OpenAI/Ollama 客户端）的 11434 流量截下来看清楚
「每一步到底发了什么、模型回了什么、卡在哪」。

链路：
    WorkBuddy  ──►  本代理 (11934)  ──►  Ollama (11434)
                        │ 记录全部请求/响应/SSE 增量到日志

特点：
- 纯标准库，不需要任何 pip 包。
- 支持流式 SSE：逐条拆出 content / tool_calls / error，方便定位「卡死时卡在哪一步」。
- 不改动任何请求/响应内容，纯转发。

启动：
    python ollama_tap.py
（监听 11934，转发到 127.0.0.1:11434）

使用：
1. 启动本脚本（常驻）。
2. 在 WorkBuddy 的 custom-local 模型设置里，把 Ollama 地址从
   http://127.0.0.1:11434  改成  http://127.0.0.1:11934
3. 正常用 WorkBuddy，日志落盘到同目录 ollama_tap.log
4. 卡死时看日志：最后一条 SSE、是否 502/400、est_chars 是否超过 num_ctx。

停止监控：把 WorkBuddy 端点改回 11434，关掉本脚本即可。
"""

import datetime
import http.server
import json
import os
import socketserver
import threading
import urllib.error
import urllib.request

UPSTREAM = "http://127.0.0.1:11434"
LISTEN = ("0.0.0.0", 11934)
HERE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(HERE, "ollama_tap.log")

_log_lock = threading.Lock()


def log(*parts):
    ts = datetime.datetime.now().isoformat(timespec="seconds")
    line = "[%s] %s" % (ts, " ".join(str(p) for p in parts))
    with _log_lock:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def _summarize(body: bytes):
    try:
        reqj = json.loads(body) if body else {}
    except Exception:
        return {"parse": "failed"}
    msgs = reqj.get("messages", [])
    total_chars = sum(len(m.get("content") or "") for m in msgs)
    out = {
        "model": reqj.get("model"),
        "stream": reqj.get("stream"),
        "n_messages": len(msgs),
        "est_chars": total_chars,
        "tools": len(reqj.get("tools") or []),
        "max_tokens": reqj.get("max_tokens"),
        "options": reqj.get("options"),
    }
    if msgs:
        out["last_role"] = msgs[-1].get("role")
    return out


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _forward(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        ts = datetime.datetime.now().isoformat(timespec="seconds")

        log(">>>", self.command, self.path)
        log("    REQ", json.dumps(_summarize(body), ensure_ascii=False))
        if len(body) < 4000:
            log("    BODY", body.decode("utf-8", "replace")[:4000])

        url = UPSTREAM + self.path
        headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower() not in ("host", "content-length", "transfer-encoding", "connection")
        }
        req = urllib.request.Request(url, data=body or None, headers=headers, method=self.command)
        try:
            resp = urllib.request.urlopen(req, timeout=3600)
            status = resp.status
            rheaders = resp.headers
            self.send_response(status)
            for k, v in rheaders.items():
                if k.lower() in ("transfer-encoding", "connection"):
                    continue
                self.send_header(k, v)
            self.end_headers()

            ctype = rheaders.get("Content-Type", "")
            is_sse = "text/event-stream" in ctype
            buf = b""
            while True:
                chunk = resp.read(8192)
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except Exception:
                    log("    client disconnected")
                    return
                if is_sse:
                    buf += chunk
                    while b"\n\n" in buf:
                        blk, buf = buf.split(b"\n\n", 1)
                        for line in blk.split(b"\n"):
                            if not line.startswith(b"data:"):
                                continue
                            d = line[5:].strip()
                            if d == b"[DONE]":
                                continue
                            try:
                                dj = json.loads(d)
                            except Exception:
                                continue
                            ch = dj.get("choices", [{}])[0]
                            msg = ch.get("message", {})
                            delta = ch.get("delta", {})
                            piece = delta or msg
                            txt = piece.get("content") or ""
                            tc = piece.get("tool_calls")
                            if txt:
                                log("    SSE content:", txt[:240])
                            if tc:
                                log("    SSE tool_calls:", json.dumps(tc, ensure_ascii=False)[:240])
                            if dj.get("error"):
                                log("    SSE ERROR:", json.dumps(dj["error"], ensure_ascii=False)[:300])
            log("<<<", status, "(stream done)")
        except urllib.error.HTTPError as e:
            payload = e.read()
            self.send_response(e.code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            log("<<< HTTP", e.code, payload.decode("utf-8", "replace")[:400])
        except Exception as exc:  # noqa: BLE001
            try:
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
            except Exception:
                pass
            log("<<< PROXY ERROR", repr(exc))

    def do_GET(self):
        self._forward()

    def do_POST(self):
        self._forward()

    def do_PUT(self):
        self._forward()

    def do_DELETE(self):
        self._forward()

    def log_message(self, *args):
        pass  # 静默，避免和我们的日志混在一起


if __name__ == "__main__":
    socketserver.ThreadingTCPServer.allow_reuse_address = True
    httpd = socketserver.ThreadingTCPServer(LISTEN, Handler)
    print("Ollama tap listening on %s -> %s" % (LISTEN, UPSTREAM))
    print("日志写入:", LOG)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
