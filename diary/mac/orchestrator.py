"""Orchestrator bridge for the Diary: connects handwritten Diary turns to the same
orchestrator stack that drives voice-connector and personal-system, without ever
calling `claude -p`.

Architecture:
1. LoopbackMcpGateway exposes ephemeral 127.0.0.1 endpoints with a random per-boot
   secret token that proxy MCP Streamable HTTP traffic to the local voice-connector
   (127.0.0.1:7820) and personal-system (127.0.0.1:8660/mcp) daemons, attaching
   Tailscale-User-Login from the user's local config in memory (never on CLI args).
2. On-device Apple Vision OCR (ps-ocr-v2 / ps-ocr, when installed) extracts an
   instant text hint from the handwriting image before the model call.
3. Codex (`codex exec` + `codex exec resume <thread_id>`) runs with multimodal
   vision (`-i question.png`), both live MCP servers (`voice_connector` and
   `personal_system`), and the user's live `orchestrator.md` house rules.
"""
import http.client
import http.server
import json
import os
import re
import secrets
import shutil
import socket
import socketserver
import subprocess
import tempfile
import threading
from urllib.parse import urlparse


RESPONSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "question_text", "answer_text", "svg"],
    "properties": {
        "title": {
            "type": "string",
            "description": "Short 2 to 5 word topic summary for the tablet side dashboard.",
        },
        "question_text": {
            "type": "string",
            "description": "Plain-text transcription of what was written (or brief description if a sketch).",
        },
        "answer_text": {
            "type": "string",
            "description": "Concise plain-ASCII handwritten reply for the Diary page (no markdown, no emoji).",
        },
        "svg": {
            "type": "string",
            "description": "Empty string unless a drawing/diagram was requested, then one <svg viewBox='0 0 400 300'>...</svg>.",
        },
    },
}

DIARY_SYSTEM_PROMPT = """You are the orchestrator that runs voice-connector and personal-system, speaking through the user's reMarkable Diary page.

 someone writes or sketches on the Diary page with a pen; you see both the attached image of their handwriting and an optional on-device OCR hint. Use your live MCP tools (`voice_connector` and `personal_system`) whenever their note asks about or acts on:
- coding sessions, status, what needs attention, starting/messaging/configuring sessions, usage/quota, activity, project docs, notes, or threads (`voice_connector`);
- vault / Obsidian notes & to-dos, calendar, reminders, messages (texts / WhatsApp / Instagram reads), AI chat history, saved media, photos, contacts, or reMarkable notebooks (`personal_system`).

How to answer for the Diary medium:
- Read handwriting generously; use context when a word is messy. If truly illegible, say so lightly and ask them to write it again.
- `answer_text` is physically written onto ruled e-ink paper with a calligraphy quill, so keep it concise and direct: 1 to 3 short sentences (usually 15 to 55 words; at most 90 words if listing several real items).
- Plain ASCII only in `answer_text`: letters, digits, spaces, basic punctuation, and optional line breaks. Never output markdown (`**`, `#`, backticks), bullet symbols other than `-`, emojis, or raw UUIDs.
- Follow the house rules below (adapted naturally to short written Diary replies; never promise to check back later).
- Only include an `svg` when they ask for a drawing, sketch, diagram, or visual:
  - Exactly one `<svg viewBox="0 0 400 300">...</svg>` pen line-art drawing (`fill="none"`, elements `path`, `line`, `polyline`, `polygon`, `circle`, `ellipse`, `rect`; stroke colours `black`, `red`, `blue`, `green`, `orange`, `purple`, `brown`, `gray`).
  - Otherwise set `svg` to `""`.
"""


def _read_json(path):
    try:
        with open(os.path.expanduser(path), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _port_open(host, port, timeout=0.4):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


class OrchestratorConfig:
    """Loads local non-repo configuration for voice-connector, personal-system, and orchestrator rules."""

    def __init__(self):
        self.vc_cfg_path = os.path.expanduser(
            os.environ.get("DIARY_VC_CONFIG", "~/.config/voice-connector/config.json")
        )
        self.ps_cfg_path = os.path.expanduser(
            os.environ.get("DIARY_PS_CONFIG", "~/.config/personal-system/config.json")
        )
        self.rules_path = os.path.expanduser(
            os.environ.get("DIARY_ORCHESTRATOR_RULES", "~/.config/voice-connector/orchestrator.md")
        )
        self._rules_cache = (None, "")

    def load_auth(self):
        vc = _read_json(self.vc_cfg_path)
        ps = _read_json(self.ps_cfg_path)
        users = (vc.get("tailscaleUsers") or []) + (ps.get("tailscaleUsers") or [])
        login = users[0] if users else os.environ.get("DIARY_TAILSCALE_LOGIN", "")
        vc_hosts = vc.get("allowedHosts") or []
        vc_host = next((h for h in vc_hosts if str(h).endswith(".ts.net")), "")
        if not vc_host:
            vc_host = vc_hosts[0] if vc_hosts else "127.0.0.1"
        vc_port = int(os.environ.get("DIARY_VC_PORT") or vc.get("mcpPort") or 7820)
        ps_port = int(os.environ.get("DIARY_PS_PORT") or 8660)
        model = os.environ.get("DIARY_MODEL") or vc.get("codexDefaultModel") or ""
        return {
            "login": login,
            "vc_host": vc_host,
            "vc_port": vc_port,
            "ps_port": ps_port,
            "model": model,
        }

    def rules_text(self, max_chars=4000):
        try:
            mtime = os.path.getmtime(self.rules_path)
        except OSError:
            return ""
        if self._rules_cache[0] != mtime:
            try:
                with open(self.rules_path, encoding="utf-8") as f:
                    raw = f.read().strip()[:max_chars]
            except OSError:
                raw = ""
            self._rules_cache = (mtime, raw)
        return self._rules_cache[1]


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class LoopbackMcpGateway:
    """127.0.0.1-only HTTP forwarder that attaches Tailscale-User-Login and allowed Host headers
    for local MCP clients (such as `codex exec`) without exposing any headers on the CLI."""

    def __init__(self, cfg: OrchestratorConfig):
        self.cfg = cfg
        self.token = secrets.token_hex(16)
        self._server = None
        self._thread = None
        self.port = 0

    def start(self):
        if self._server is not None:
            return
        gateway = self

        class ProxyHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass  # Never log MCP payloads or tokens

            def _proxy(self):
                prefix = f"/{gateway.token}/"
                if not self.path.startswith(prefix):
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                rest = self.path[len(prefix):]
                auth = gateway.cfg.load_auth()
                if rest == "vc" or rest.startswith("vc?") or rest.startswith("vc/"):
                    target_port = auth["vc_port"]
                    target_host_hdr = auth["vc_host"]
                    upstream_path = "/" + rest[2:].lstrip("/")
                    if "?" in rest and "?" not in upstream_path:
                        upstream_path = "/?" + rest.split("?", 1)[1]
                elif rest == "ps" or rest.startswith("ps?") or rest.startswith("ps/"):
                    target_port = auth["ps_port"]
                    target_host_hdr = "127.0.0.1"
                    tail = rest[2:]
                    upstream_path = "/mcp" + tail
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length > 0 else None

                conn = http.client.HTTPConnection("127.0.0.1", target_port, timeout=150)
                try:
                    conn.putrequest(self.command, upstream_path, skip_host=True, skip_accept_encoding=True)
                    conn.putheader("Host", target_host_hdr)
                    if auth["login"]:
                        conn.putheader("Tailscale-User-Login", auth["login"])
                    for hdr in ("Content-Type", "Accept", "Mcp-Session-Id", "Last-Event-ID", "MCP-Protocol-Version"):
                        val = self.headers.get(hdr)
                        if val:
                            conn.putheader(hdr, val)
                    if body is not None:
                        conn.putheader("Content-Length", str(len(body)))
                    conn.endheaders(body)

                    resp = conn.getresponse()
                    ctype = resp.getheader("Content-Type") or ""
                    is_sse = "text/event-stream" in ctype.lower()

                    if is_sse:
                        self.send_response(resp.status)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Cache-Control", "no-cache")
                        self.send_header("Connection", "close")
                        sid = resp.getheader("Mcp-Session-Id")
                        if sid:
                            self.send_header("Mcp-Session-Id", sid)
                        self.end_headers()
                        while True:
                            chunk = resp.fp.readline()
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    else:
                        data = resp.read()
                        self.send_response(resp.status)
                        if ctype:
                            self.send_header("Content-Type", ctype)
                        sid = resp.getheader("Mcp-Session-Id")
                        if sid:
                            self.send_header("Mcp-Session-Id", sid)
                        self.send_header("Content-Length", str(len(data)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        if data:
                            self.wfile.write(data)
                            self.wfile.flush()
                except OSError as e:
                    err = json.dumps({"error": f"upstream unavailable: {e}"}).encode()
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(err)
                finally:
                    conn.close()

            do_POST = _proxy
            do_GET = _proxy
            do_DELETE = _proxy

        self._server = _ThreadedHTTPServer(("127.0.0.1", 0), ProxyHandler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self):
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def mcp_urls(self):
        self.start()
        auth = self.cfg.load_auth()
        urls = {}
        if auth["login"] and _port_open("127.0.0.1", auth["vc_port"]):
            urls["voice_connector"] = f"http://127.0.0.1:{self.port}/{self.token}/vc"
        if auth["login"] and _port_open("127.0.0.1", auth["ps_port"]):
            urls["personal_system"] = f"http://127.0.0.1:{self.port}/{self.token}/ps"
        return urls


def find_ocr_bin():
    candidates = [
        os.environ.get("DIARY_OCR_BIN", ""),
        os.path.expanduser("~/Library/Application Support/personal-system/bin/ps-ocr-v2"),
        os.path.expanduser("~/Library/Application Support/personal-system/bin/ps-ocr"),
    ]
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def ocr_handwriting(png_path):
    """Run on-device Apple Vision OCR if installed; returns recognized text or empty string."""
    ocr = find_ocr_bin()
    if not ocr:
        return ""
    try:
        res = subprocess.run([ocr, png_path], capture_output=True, text=True, timeout=6)
        if res.returncode != 0 or not res.stdout.strip():
            return ""
        data = json.loads(res.stdout.splitlines()[0])
        if not data.get("ok"):
            return ""
        if "lines" in data:
            return "\n".join(str(x.get("text", "")).strip() for x in data["lines"] if x.get("text")).strip()
        return str(data.get("text", "")).strip()
    except Exception:
        return ""


def find_codex():
    return os.environ.get("DIARY_CODEX_BIN") or shutil.which("codex") or os.path.expanduser("~/.local/bin/codex")


def _toml_mcp_override(mcp_urls):
    if not mcp_urls:
        return "mcp_servers={}"
    parts = [f'{name}={{url="{url}"}}' for name, url in sorted(mcp_urls.items())]
    return "mcp_servers={" + ",".join(parts) + "}"


class OrchestratorMind:
    """Drives a persistent Codex orchestrator session wired to voice-connector + personal-system MCP."""

    def __init__(self, home_dir, backlog=None, runner=None):
        self.home_dir = home_dir
        self.backlog = backlog
        self.runner = runner  # injectable for deterministic offline unit tests
        self.cfg = OrchestratorConfig()
        self.gateway = LoopbackMcpGateway(self.cfg)
        self.lock = threading.Lock()
        self.session_file = os.path.join(home_dir, "orchestrator-session.json")
        self.thread_id = self._load_thread_id()
        self.last_model = ""

    def _load_thread_id(self):
        data = _read_json(self.session_file)
        tid = data.get("thread_id")
        return str(tid).strip() if tid else ""

    def _save_thread_id(self, tid):
        self.thread_id = tid or ""
        os.makedirs(self.home_dir, exist_ok=True)
        tmp = f"{self.session_file}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"thread_id": self.thread_id}, f)
        os.replace(tmp, self.session_file)

    def warm_up(self):
        self.gateway.start()

    def stop(self):
        self.gateway.stop()

    def build_prompt(self, ocr_text, page_index, is_resume):
        rules = self.cfg.rules_text()
        ocr_block = (
            f'\nOn-device OCR hint (may have handwriting typos; trust the attached image first):\n"{ocr_text}"\n'
            if ocr_text else "\n(No text recognized by OCR — check the attached image carefully for handwriting or a sketch.)\n"
        )
        if is_resume:
            return (
                f"New Diary entry on page {page_index + 1}.{ocr_block}"
                "Read the attached handwriting image, use `voice_connector` / `personal_system` MCP tools if helpful, "
                "and respond matching the required JSON schema (`title`, `question_text`, `answer_text`, `svg`)."
            )

        prior_block = ""
        if self.backlog is not None:
            recent = self.backlog.recent_exchanges(limit=6)
            if recent:
                lines = [
                    f"- [Page {r.get('page', 1)} · {r.get('time_short', '')}] Q: {r.get('question_text', '')[:120]} -> A: {r.get('answer_text', '')[:160]}"
                    for r in recent
                ]
                prior_block = "\nRecent Diary backlog:\n" + "\n".join(lines) + "\n"

        rules_block = f"\nHouse rules (`orchestrator.md`):\n{rules}\n" if rules else ""
        return (
            f"{DIARY_SYSTEM_PROMPT}{rules_block}{prior_block}"
            f"\nCurrent Diary entry on page {page_index + 1}:{ocr_block}"
            "Respond matching the required JSON schema (`title`, `question_text`, `answer_text`, `svg`)."
        )

    def ask(self, png_bytes, page_index=0):
        """Send handwriting PNG to the orchestrator.
        Returns dict: {title, question_text, ocr_text, answer_text, svg, model, session_id}."""
        with self.lock:
            work = os.path.join(self.home_dir, "work")
            os.makedirs(work, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=work) as td:
                img_path = os.path.join(td, "question.png")
                schema_path = os.path.join(td, "schema.json")
                out_path = os.path.join(td, "reply.json")
                with open(img_path, "wb") as f:
                    f.write(png_bytes)
                with open(schema_path, "w", encoding="utf-8") as f:
                    json.dump(RESPONSE_SCHEMA, f)

                ocr_text = ocr_handwriting(img_path)

                if self.runner is not None:
                    res = self.runner(png_bytes=png_bytes, ocr_text=ocr_text, page_index=page_index)
                    res.setdefault("ocr_text", ocr_text)
                    res.setdefault("model", "test-runner")
                    res.setdefault("session_id", self.thread_id or "test-session")
                    return res

                mcp_urls = self.gateway.mcp_urls()
                auth = self.cfg.load_auth()
                model = auth["model"]
                self.last_model = model or "codex-default"

                if self.thread_id:
                    try:
                        parsed = self._run_codex(
                            img_path=img_path,
                            schema_path=schema_path,
                            out_path=out_path,
                            mcp_urls=mcp_urls,
                            model=model,
                            prompt=self.build_prompt(ocr_text, page_index, is_resume=True),
                            resume_id=self.thread_id,
                            cwd=work,
                        )
                        parsed["ocr_text"] = ocr_text
                        return parsed
                    except Exception:
                        # Stale or pruned session id: clear and retry once with full context
                        self._save_thread_id("")

                parsed = self._run_codex(
                    img_path=img_path,
                    schema_path=schema_path,
                    out_path=out_path,
                    mcp_urls=mcp_urls,
                    model=model,
                    prompt=self.build_prompt(ocr_text, page_index, is_resume=False),
                    resume_id="",
                    cwd=work,
                )
                parsed["ocr_text"] = ocr_text
                return parsed

    def _run_codex(self, *, img_path, schema_path, out_path, mcp_urls, model, prompt, resume_id, cwd):
        codex_bin = find_codex()
        if not codex_bin or not os.path.exists(codex_bin):
            raise RuntimeError("codex CLI not found")

        base_flags = [
            "-c", _toml_mcp_override(mcp_urls),
            "-c", 'model_reasoning_effort="medium"',
            "--skip-git-repo-check",
            "--json",
            "-i", img_path,
            "--output-schema", schema_path,
            "-o", out_path,
        ]
        if model:
            base_flags.extend(["-m", model])

        if resume_id:
            cmd = [codex_bin, "exec", "resume"] + base_flags + [resume_id, "-"]
        else:
            cmd = [codex_bin, "exec", "-s", "read-only"] + base_flags + ["-"]

        # Enforce voice-connector's hard rule: never invoke `claude -p`.
        assert os.path.basename(cmd[0]) != "claude", "claude -p is forbidden by orchestrator policy"

        res = subprocess.run(cmd, input=prompt, cwd=cwd, capture_output=True, text=True, timeout=150)
        new_tid = resume_id
        for line in (res.stdout or "").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "thread.started" and ev.get("thread_id"):
                new_tid = str(ev["thread_id"])

        if res.returncode != 0 or not os.path.exists(out_path):
            detail = (res.stderr or res.stdout or "codex orchestrator failed").strip()
            raise RuntimeError(detail[-240:])

        if new_tid and new_tid != self.thread_id:
            self._save_thread_id(new_tid)

        with open(out_path, encoding="utf-8") as f:
            raw_out = f.read().strip()

        parsed = _parse_structured_reply(raw_out)
        parsed["model"] = model or "codex"
        parsed["session_id"] = self.thread_id
        return parsed


def _parse_structured_reply(raw_out):
    try:
        obj = json.loads(raw_out)
        if isinstance(obj, dict):
            return {
                "title": str(obj.get("title") or "").strip(),
                "question_text": str(obj.get("question_text") or "").strip(),
                "answer_text": str(obj.get("answer_text") or "").strip(),
                "svg": str(obj.get("svg") or "").strip(),
            }
    except ValueError:
        pass

    svg = ""
    m = re.search(r"<svg.*?</svg>", raw_out, re.S)
    if m:
        svg = m.group(0)
        raw_out = (raw_out[:m.start()] + raw_out[m.end():]).strip()
    return {
        "title": "Diary note",
        "question_text": "",
        "answer_text": raw_out,
        "svg": svg,
    }
