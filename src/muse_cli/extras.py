"""Fork additions on top of the gateway client: login, image, video, listen, serve, mcp.

Everything here talks to muse.ai through the same Noise gateway as the upstream commands (no browser automation),
and prints JSON like they do. `serve` exposes an OpenAI-compatible endpoint, `mcp` a stdio MCP server.
"""
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__
from . import cli as C

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif")
VIDEO_EXT = (".mp4", ".mov", ".webm", ".m4v")
MEDIA_PROMPT = {
    "image": "Create an image: {p}\nReply with the image itself.",
    "video": "Create a short video: {p}\nReply with the video itself.",
}
PLATFORMS = ("tiktok", "instagram", "threads", "facebook", "youtube", "x", "reddit", "pinterest", "behance", "web", "news")
METRICS = ("views", "likes", "comments", "shares", "saves", "followers")

LISTEN_BRIEF = """Social listening task.
Topic: {query}
Market: {market}. Platforms: {platforms}. Period: the last {days} days.
Look at public content only: no new logins, no CAPTCHA, no private groups or DMs.
Find up to {limit} recent posts, videos, threads or comments about this topic that show what people say and make
(formats, hooks, slang, aesthetics, products, sentiment). Aim for at least 3 per platform.
Where to look (public pages that open without logging in): TikTok search and hashtag pages (tiktok.com/search?q=..., tiktok.com/tag/...),
sorted by recent; Instagram public reels and profiles; Facebook public pages, reels and public groups; Threads search.
When the exact topic shows nothing on a platform, widen it (Vietnamese and English terms, hashtags, slang, the product category)
before you report that platform in not_covered. Market first: posts by local accounts or in the local language; a global post
may be listed when it is clearly being copied in this market (say so in "trend").
Reply with ONE json code block and nothing else, shaped like this:
{{"findings": [{{"url": "https://...", "platform": "tiktok|instagram|threads|facebook|youtube|x|reddit|pinterest|behance|web|news",
  "title": "", "excerpt": "caption or comment as seen, quoted", "author": "@account", "published_at": "YYYY-MM-DD",
  "metrics": {{"views": 0, "likes": 0, "comments": 0, "shares": 0}}, "trend": "short name of the trend",
  "sentiment": "positive|neutral|negative|mixed"}}],
 "summary": "3-5 sentences: what is rising, how people talk about it",
 "not_covered": ["platforms or angles you could not check, and why"]}}
Only list content you actually opened. Leave out every number you did not see. Never invent a URL."""
NOTES = "\nTeam feedback on earlier findings (follow it):\n{notes}"


# ---------------------------------------------------------------- listen
def _json_candidates(text):
    for m in re.finditer(r"\x60\x60\x60(?:json)?\s*(\{.*?\})\s*\x60\x60\x60", text, re.S):
        yield m.group(1)
    a, b = text.find("{"), text.rfind("}")
    if 0 <= a < b:
        yield text[a:b + 1]


def _num(v):
    try:
        n = float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return int(n) if n >= 0 and n == int(n) else (n if n >= 0 else None)


def parse_listen(text):
    """The agent's JSON answer, cleaned: http(s) URLs only, one row per URL, metrics only as numbers. None if absent."""
    for raw in _json_candidates(text or ""):
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(d, dict) or not isinstance(d.get("findings"), list):
            continue
        rows, seen = [], set()
        for f in d["findings"]:
            if not isinstance(f, dict):
                continue
            url = str(f.get("url") or "").strip()
            if not re.match(r"^https?://[^\s/]+\.[^\s]+$", url) or url in seen:
                continue
            seen.add(url)
            row = {"url": url}
            plat = str(f.get("platform") or "").lower()
            if plat in PLATFORMS:
                row["platform"] = plat
            for k, n in (("title", 300), ("excerpt", 2000), ("author", 120), ("published_at", 60), ("trend", 120), ("sentiment", 20)):
                if isinstance(f.get(k), str) and f[k].strip():
                    row[k] = f[k].strip()[:n]
            m = {k: _num(v) for k, v in (f.get("metrics") or {}).items() if k in METRICS} if isinstance(f.get("metrics"), dict) else {}
            m = {k: v for k, v in m.items() if v is not None}
            if m:
                row["metrics"] = m
            rows.append(row)
        nc = d.get("not_covered")
        return {"findings": rows, "summary": str(d.get("summary") or "")[:3000],
                "not_covered": [str(x)[:300] for x in nc] if isinstance(nc, list) else []}
    return None


def _answer(ev, baseline):
    """A finished assistant message in the listening chat that carries the JSON answer."""
    if ev.get("event_name") != "message.assistant" or (ev.get("seq") or 0) <= baseline:
        return False
    p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
    return bool(p.get("status")) and parse_listen(p.get("display_text") or p.get("content") or "") is not None


def listen(query, platforms=("tiktok", "instagram", "threads", "facebook"), days=7, limit=10, market="Vietnam",
           thread=None, wait=600, notes=None):
    cfg = C.load_config()
    gw = C.connect(cfg)
    try:
        if not thread:
            thread = C.start_session(gw, f"Listening: {query}"[:80]).get("session_id")
        brief = LISTEN_BRIEF.format(query=query, market=market, platforms=", ".join(platforms), days=days, limit=limit)
        if notes and notes.strip():
            brief += NOTES.format(notes=notes.strip()[:2000])
        res = C.send_message(gw, cfg, brief, thread, wait, accept=_answer)
        out = {"query": query, "thread": thread, "platforms": list(platforms), "days": days}
        if res.get("reply"):
            return dict(out, ok=True, **parse_listen(res["reply"]["text"]))
        # no parseable answer in time: hand back what the agent last said, so the caller can read or retry
        h = gw.call_json("chat.history", body={"limit": 5, "session_id": thread}) if thread else {}
        last = [C.fmt_event(e) for e in h.get("chat_events", []) if e.get("event_name") == "message.assistant"]
        return dict(out, ok=False, findings=[], error=f"no JSON answer within {wait}s; the agent may still be working: "
                    f"`muse-cli history --thread {thread}`", reply_text=(last[-1]["text"][:4000] if last else ""))
    finally:
        gw.close()


# ---------------------------------------------------------------- image / video
def generate(kind, prompt, output=None, wait=300, thread=None):
    """Ask the agent for one image or video and save it at `output`; extra files it made are listed, not kept."""
    cfg = C.load_config()
    gw = C.connect(cfg)
    tmp = tempfile.mkdtemp(prefix="muse-")
    try:
        res = C.send_message(gw, cfg, MEDIA_PROMPT[kind].format(p=prompt), thread, wait, download=tmp)
        exts = IMAGE_EXT if kind == "image" else VIDEO_EXT
        files = [d["file"] for d in res.get("downloads", []) if d.get("file") and not d.get("error")
                 and d["file"].lower().endswith(exts)]
        reply = (res.get("reply") or {}).get("text", "")
        if not files:
            return {"ok": False, "type": kind, "reply": reply,
                    "error": res.get("download_error") or res.get("note") or f"the agent sent no {kind} file",
                    **({"download_note": res["download_note"]} if res.get("download_note") else {})}
        src = files[-1]
        ext = os.path.splitext(src)[1]
        # an output without an extension takes the file's own (.png, .jpg, .mp4, ...)
        dest = os.path.abspath(output + ext if output and not os.path.splitext(output)[1] else output or f"muse_{int(time.time())}{ext}")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(src, dest)
        return {"ok": True, "type": kind, "path": dest, "bytes": os.path.getsize(dest), "reply": reply,
                "other_files": len(files) - 1}
    finally:
        gw.close()
        shutil.rmtree(tmp, ignore_errors=True)


def ask(prompt, wait=120, thread=None):
    cfg = C.load_config()
    gw = C.connect(cfg)
    try:
        res = C.send_message(gw, cfg, prompt, thread, wait)
        return {"ok": bool(res.get("reply")), "reply": (res.get("reply") or {}).get("text", ""), **({"note": res["note"]} if res.get("note") else {})}
    finally:
        gw.close()


def status():
    gw = C.connect(C.load_config())
    try:
        return {"ok": True, "vm_id": gw.vm_id, "sessions": len(gw.call_json("sessions.list").get("sessions", [])),
                "unread": gw.call_json("chat.unread_count")}
    finally:
        gw.close()


# ---------------------------------------------------------------- login (optional Playwright)
def cmd_login(args):
    """Open a browser window, wait for the muse.ai login, save its cookies (Windows/Linux without Firefox)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        sys.exit("login needs Playwright: pip install playwright && playwright install chromium "
                 "(or log in with Firefox and run `muse-cli auth export`)")
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(channel="chrome", headless=False)
        except Exception:
            browser = p.chromium.launch(headless=False)
        ctx = browser.new_context()
        page = ctx.new_page()
        page.goto("https://muse.ai/")
        print("log in at muse.ai in the window that opened (5 minutes)...", file=sys.stderr)
        cookies = []
        for _ in range(300):
            if page.is_closed():
                break
            cookies = ctx.cookies(["https://muse.ai"])
            if any(c["name"] == "hatch_sess" and c["value"] for c in cookies):
                time.sleep(2)
                cookies = ctx.cookies(["https://muse.ai"])
                break
            time.sleep(1)
        browser.close()
    if not any(c["name"] == "hatch_sess" and c["value"] for c in cookies):
        sys.exit("no muse.ai login seen; the saved cookies were kept")
    os.makedirs(C.CONFIG_DIR, exist_ok=True)
    fd = os.open(C.COOKIES_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write("; ".join(f"{c['name']}={c['value']}" for c in cookies if c["value"]) + "\n")
    C._drop_tokens()
    print(f"saved {len(cookies)} muse.ai cookies to {C.COOKIES_FILE}", file=sys.stderr)


# ---------------------------------------------------------------- OpenAI-compatible bridge
def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(_text(p.get("text") if isinstance(p, dict) and p.get("type") == "text" else p.get("content") if isinstance(p, dict) else p) for p in content)
    return "" if content is None else str(content)


class Bridge(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, data, code=200):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/v1/models", "/models"):
            return self._json({"object": "list", "data": [{"id": "muse-ai", "object": "model", "created": 0, "owned_by": "muse.ai"}]})
        if path in ("/", "/health"):
            return self._json({"ok": True, "service": "muse-cli bridge", "version": __version__})
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            return self._json({"error": "invalid JSON"}, 400)
        path = self.path.split("?")[0]
        try:
            if path in ("/v1/chat/completions", "/chat/completions"):
                prompt = next((_text(m.get("content")) for m in reversed(req.get("messages") or []) if m.get("role") == "user"), "")
                if not prompt:
                    return self._json({"error": "no user message"}, 400)
                r = ask(prompt, int(req.get("timeout") or 120))
                if not r["ok"]:
                    return self._json({"error": r.get("note", "no reply")}, 504)
                return self._json({"id": f"chatcmpl-muse-{uuid.uuid4().hex[:12]}", "object": "chat.completion", "created": int(time.time()),
                                   "model": "muse-ai", "choices": [{"index": 0, "message": {"role": "assistant", "content": r["reply"]}, "finish_reason": "stop"}]})
            if path == "/api/ask":
                r = ask(_text(req.get("prompt")), int(req.get("timeout") or 120))
            elif path in ("/api/generate-image", "/api/generate-video"):
                kind = "image" if path.endswith("image") else "video"
                r = generate(kind, _text(req.get("prompt")), req.get("output_path") or req.get("out_path"), int(req.get("timeout") or 300))
            elif path == "/api/listen":
                r = listen(_text(req.get("query")), tuple(req.get("platforms") or ("tiktok", "instagram", "threads", "facebook")),
                           int(req.get("days") or 7), int(req.get("limit") or 10), wait=int(req.get("timeout") or 600))
            else:
                return self._json({"error": "not found"}, 404)
            self._json(r, 200 if r.get("ok") else 502)
        except C.AuthError as e:
            self._json({"error": f"auth error: {e}"}, 401)
        except (C.GatewayError, TimeoutError) as e:
            self._json({"error": str(e)}, 502)


def cmd_serve(args):
    srv = ThreadingHTTPServer((args.host, args.port), Bridge)
    print(f"muse-cli bridge on http://{args.host}:{args.port}/v1 (model muse-ai); Ctrl+C stops it", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.server_close()


# ---------------------------------------------------------------- MCP (stdio, JSON-RPC 2.0)
_S = lambda props, req=(): {"type": "object", "properties": props, "required": list(req)}
MCP_TOOLS = [
    {"name": "muse_status", "description": "Check the muse.ai login and VM.", "inputSchema": _S({})},
    {"name": "muse_ask", "description": "Ask the muse.ai personal agent and get its reply.",
     "inputSchema": _S({"prompt": {"type": "string"}, "timeout": {"type": "number"}}, ["prompt"])},
    {"name": "muse_generate_image", "description": "Generate an image with muse.ai and save it as a file.",
     "inputSchema": _S({"prompt": {"type": "string"}, "output_path": {"type": "string"}, "timeout": {"type": "number"}}, ["prompt"])},
    {"name": "muse_generate_video", "description": "Generate a short video with muse.ai and save it as a file.",
     "inputSchema": _S({"prompt": {"type": "string"}, "output_path": {"type": "string"}, "timeout": {"type": "number"}}, ["prompt"])},
    {"name": "muse_listen", "description": "Social listening: the muse.ai agent reads recent public posts on a topic and returns findings (url, platform, excerpt, metrics seen, trend, sentiment) as JSON. Takes minutes.",
     "inputSchema": _S({"query": {"type": "string"}, "platforms": {"type": "array", "items": {"type": "string", "enum": list(PLATFORMS)}},
                        "days": {"type": "number"}, "limit": {"type": "number"}, "timeout": {"type": "number"},
                        "notes": {"type": "string", "description": "what fit or did not fit before; passed to the agent"}}, ["query"])},
]


def mcp_call(name, a):
    if name == "muse_status":
        return status()
    if name == "muse_ask":
        return ask(a["prompt"], int(a.get("timeout") or 120))
    if name in ("muse_generate_image", "muse_generate_video"):
        return generate(name.rsplit("_", 1)[1], a["prompt"], a.get("output_path"), int(a.get("timeout") or 300))
    if name == "muse_listen":
        return listen(a["query"], tuple(a.get("platforms") or ("tiktok", "instagram", "threads", "facebook")),
                      int(a.get("days") or 7), int(a.get("limit") or 10), wait=int(a.get("timeout") or 600), notes=a.get("notes"))
    raise KeyError(name)


def mcp_handle(msg):
    """One JSON-RPC message in, the response out (None for notifications)."""
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return None
    if method == "initialize":
        res = {"protocolVersion": params.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
               "serverInfo": {"name": "muse-cli", "version": __version__}}
    elif method == "ping":
        res = {}
    elif method == "tools/list":
        res = {"tools": MCP_TOOLS}
    elif method == "tools/call":
        try:
            data, err = mcp_call(params.get("name"), params.get("arguments") or {}), False
        except KeyError as e:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"unknown tool or argument {e}"}}
        except Exception as e:  # auth, gateway, timeout: a tool error the model can read
            data, err = {"error": f"{type(e).__name__}: {e}"}, True
        res = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}], "isError": err or data.get("ok") is False}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": res}


def cmd_mcp(_args):
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            resp = mcp_handle(json.loads(line))
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


# ---------------------------------------------------------------- argparse
def register(sub):
    sub.add_parser("login", help="log in through a browser window and save the cookies (needs Playwright)").set_defaults(fn=cmd_login)
    for kind in ("image", "video"):
        p = sub.add_parser(kind, help=f"generate a{'n' if kind == 'image' else ''} {kind} and save it")
        p.add_argument("prompt", nargs="+"); p.add_argument("-o", "--output", default=None)
        p.add_argument("--thread", default=None); p.add_argument("--wait", type=int, default=300)
        p.set_defaults(fn=lambda a, k=kind: C.out(generate(k, " ".join(a.prompt), a.output, a.wait, a.thread)))
    p = sub.add_parser("ask", help="ask the agent and print only its reply (JSON)")
    p.add_argument("prompt", nargs="+"); p.add_argument("--wait", type=int, default=120); p.add_argument("--thread", default=None)
    p.set_defaults(fn=lambda a: C.out(ask(" ".join(a.prompt), a.wait, a.thread)))
    p = sub.add_parser("listen", help="social listening: recent public posts on a topic, as JSON findings")
    p.add_argument("query", nargs="+")
    p.add_argument("--platforms", default="tiktok,instagram,threads,facebook", help=f"comma list of {', '.join(PLATFORMS)}")
    p.add_argument("--days", type=int, default=7); p.add_argument("--limit", type=int, default=10)
    p.add_argument("--market", default="Vietnam"); p.add_argument("--thread", default=None, help="reuse a side chat (default: a new one)")
    p.add_argument("--wait", type=int, default=600)
    p.add_argument("--notes", default=None, help="feedback from earlier runs, passed to the agent (what fit, what to avoid)")
    p.set_defaults(fn=lambda a: C.out(listen(" ".join(a.query), tuple(x.strip() for x in a.platforms.split(",") if x.strip() in PLATFORMS),
                                             a.days, a.limit, a.market, a.thread, a.wait, a.notes)))
    p = sub.add_parser("serve", help="OpenAI-compatible bridge (/v1/chat/completions) plus /api/ask, /api/generate-image|video, /api/listen")
    p.add_argument("--host", default="127.0.0.1"); p.add_argument("--port", type=int, default=int(os.environ.get("MUSE_PORT", 8766)))
    p.set_defaults(fn=cmd_serve)
    sub.add_parser("mcp", help="MCP server over stdio (muse_status, muse_ask, muse_generate_image|video, muse_listen)").set_defaults(fn=cmd_mcp)
