#!/usr/bin/env python3
"""Automated unit, TCP round-trip, backlog screenshot, and privacy hygiene tests
for the upgraded Diary Mac server and repository."""
import http.server
import json
import os
import re
import socket
import socketserver
import struct
import tempfile
import threading
import unittest
import urllib.request

import backlog
import diaryd
import ink
import orchestrator


def png_dimensions(png_bytes):
    assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n", "invalid PNG signature"
    w, h, bit_depth, color_type = struct.unpack(">IIBB", png_bytes[16:26])
    return w, h, bit_depth, color_type


class DiaryUpgradeTests(unittest.TestCase):
    def test_no_claude_p_anywhere_in_diary_code(self):
        """Enforce voice-connector's hard rule: never invoke `claude -p`."""
        mac_dir = os.path.dirname(os.path.abspath(__file__))
        for name in ("diaryd.py", "orchestrator.py", "backlog.py", "ink.py"):
            with open(os.path.join(mac_dir, name), encoding="utf-8") as f:
                src = f.read()
            self.assertNotIn('"--input-format", "stream-json"', src)
            self.assertNotIn("find_claude", src)
            self.assertIsNone(re.search(r'\[\s*[^]]*claude[^]]*,\s*"-p"', src))

    def test_render_page_png_dimensions_and_ruled_colours(self):
        q_strokes, _ = ink.write_text("Hello Diary", 130, 145, 700, scale=2.2, face="cursive")
        flat_q = [{"c": 0, "r": 2, "n": 0, "p": [int(v) for pt in s for v in pt]} for s in q_strokes]
        reply, _, _ = diaryd.compose(
            "Greetings from the orchestrator.",
            '<svg viewBox="0 0 400 300"><circle cx="200" cy="150" r="80" stroke="blue" fill="none"/></svg>',
            260,
            None,
            endless=True,
        )
        png = ink.render_page_png(flat_q + reply["strokes"], page_w=954, page_h=1696, bar_h=88, page_label="1/2", exchanges_count=3)
        w, h, depth, ctype = png_dimensions(png)
        self.assertEqual((w, h, depth, ctype), (954, 1696, 8, 2))
        self.assertGreater(len(png), 15_000)

    def test_backlog_records_all_artifacts_and_scrolled_full_page(self):
        with tempfile.TemporaryDirectory() as td:
            store = backlog.BacklogStore(root=td)
            q_strokes, _ = ink.write_text("Show me tomorrow's schedule", 130, 1750, 700, scale=2.2, face="cursive")
            q_png = ink.strokes_png(q_strokes, scale=1.0)
            reply, clean_text, _ = diaryd.compose("You have two meetings after 10am.", "", 1860, None, endless=True)
            row = store.record(
                page_index=1,
                page_total=2,
                title="Tomorrow schedule",
                question_text="Show me tomorrow's schedule",
                ocr_text="Show me tomorrow's schedule",
                answer_text=clean_text,
                svg="",
                question_png=q_png,
                prior_page_strokes=[{"c": 0, "r": 2, "n": 0, "p": [130, 200, 400, 210]}],
                question_strokes=q_strokes,
                reply_strokes=reply["strokes"],
                msg_top_y=1750,
                reply_bottom_y=reply["bottom"],
                model="gpt-6.2-sol",
                session_id="sess-123",
                latency_s=3.4,
            )
            self.assertEqual(row["seq"], 1)
            self.assertEqual(row["page"], 2)
            self.assertTrue(os.path.exists(os.path.join(td, row["question_png"])))
            self.assertTrue(os.path.exists(os.path.join(td, row["page_screenshot_png"])))
            self.assertTrue(os.path.exists(os.path.join(td, row["full_page_png"])))
            self.assertTrue(os.path.exists(os.path.join(td, row["exchange_json"])))
            self.assertTrue(os.path.exists(os.path.join(td, "BACKLOG.md")))
            self.assertTrue(os.path.exists(os.path.join(td, "index.html")))

            with open(os.path.join(td, row["page_screenshot_png"]), "rb") as f1:
                vw, vh, _, _ = png_dimensions(f1.read())
            with open(os.path.join(td, row["full_page_png"]), "rb") as f2:
                fw, fh, _, _ = png_dimensions(f2.read())
            self.assertEqual((vw, vh), (954, 1696))
            self.assertEqual(fw, 954)
            self.assertGreater(fh, 1696)

            loaded = store.load_entries()
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["title"], "Tomorrow schedule")
            self.assertEqual(loaded[0]["mode"], "scroll")

    def test_fade_mode_write_under_answer_stacks_cleanly_in_backlog(self):
        with tempfile.TemporaryDirectory() as td:
            store = backlog.BacklogStore(root=td)
            # Simulate writing a follow-up question at y=620 underneath a previous AI answer
            q_strokes, _ = ink.write_text("And what about Friday?", 90, 620, 740, scale=2.2, face="cursive")
            q_png = ink.strokes_png(q_strokes, scale=1.0)
            reply, clean_text, _ = diaryd.compose(
                "Friday is wide open until 3pm.",
                "",
                80,
                None,
                endless=False,
                fade_mode=True,
            )
            # On the tablet, fade-mode reply starts near the top (y ~ 92)
            first_reply_y = reply["strokes"][0]["p"][1]
            self.assertLess(first_reply_y, 220)
            # And uses broad-nib calligraphy
            self.assertEqual(reply["strokes"][0]["n"], diaryd.NIB)

            row = store.record(
                page_index=0,
                page_total=1,
                title="Friday schedule",
                question_text="And what about Friday?",
                ocr_text="And what about Friday?",
                answer_text=clean_text,
                svg="",
                question_png=q_png,
                prior_page_strokes=[],
                question_strokes=q_strokes,
                reply_strokes=reply["strokes"],
                msg_top_y=620,
                reply_bottom_y=reply["bottom"],
                mode="fade",
                model="gpt-6.2-sol",
                session_id="sess-456",
                latency_s=2.1,
            )
            self.assertEqual(row["mode"], "fade")
            with open(os.path.join(td, row["page_screenshot_png"]), "rb") as f:
                vw, vh, _, _ = png_dimensions(f.read())
            self.assertEqual((vw, vh), (954, 1696))

    def test_loopback_mcp_gateway_attaches_auth_headers_and_hides_wrong_tokens(self):
        received = {}

        class FakeUpstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode()
                received["path"] = self.path
                received["host"] = self.headers.get("Host")
                received["login"] = self.headers.get("Tailscale-User-Login")
                received["body"] = body
                out = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "mcp-abc")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        up = socketserver.TCPServer(("127.0.0.1", 0), FakeUpstream)
        up_port = up.server_address[1]
        t = threading.Thread(target=up.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                vc_cfg = os.path.join(td, "vc.json")
                with open(vc_cfg, "w") as f:
                    json.dump({
                        "mcpPort": up_port,
                        "allowedHosts": ["example-box.example.ts.net"],
                        "tailscaleUsers": ["alice@example.com"],
                    }, f)
                cfg = orchestrator.OrchestratorConfig()
                cfg.vc_cfg_path = vc_cfg
                cfg.ps_cfg_path = os.path.join(td, "missing.json")
                gw = orchestrator.LoopbackMcpGateway(cfg)
                gw.start()
                try:
                    # Wrong token -> 404
                    bad_req = urllib.request.Request(f"http://127.0.0.1:{gw.port}/wrong/vc", data=b"{}", method="POST")
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(bad_req, timeout=3)
                    self.assertEqual(ctx.exception.code, 404)

                    # Valid token -> forwards Host + Tailscale-User-Login
                    urls = gw.mcp_urls()
                    self.assertIn("voice_connector", urls)
                    req = urllib.request.Request(
                        urls["voice_connector"],
                        data=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        self.assertEqual(resp.status, 200)
                        self.assertEqual(resp.headers.get("Mcp-Session-Id"), "mcp-abc")
                    self.assertEqual(received["host"], "example-box.example.ts.net")
                    self.assertEqual(received["login"], "alice@example.com")
                finally:
                    gw.stop()
        finally:
            up.shutdown()
            up.server_close()

    def test_diaryd_tcp_roundtrip_populates_exchange_and_backlog(self):
        with tempfile.TemporaryDirectory() as td:
            bdir = os.path.join(td, "backlog")
            hdir = os.path.join(td, "home")
            store = backlog.BacklogStore(root=bdir)
            mind = orchestrator.OrchestratorMind(
                home_dir=hdir,
                backlog=store,
                runner=lambda **kw: {
                    "title": "Agent status check",
                    "question_text": "Any sessions waiting on me?",
                    "answer_text": "All six sessions are running cleanly; nothing needs your approval.",
                    "svg": "",
                },
            )
            srv = diaryd.Server(("127.0.0.1", 0), diaryd.Handler, home_dir=hdir, backlog=store, mind=mind)
            srv.allowed = {"127.0.0.1"}
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                q_strokes, _ = ink.write_text("Any sessions waiting on me?", 130, 150, 700, scale=2.2, face="cursive")
                msg = {
                    "strokes": [[int(v) for pt in s for v in pt] for s in q_strokes],
                    "endless": True,
                    "page": 0,
                    "pages_total": 1,
                    "page_strokes": [],
                }
                with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
                    f = sock.makefile("rw")
                    hello = json.loads(f.readline())
                    self.assertIn("hello", hello)
                    f.write(json.dumps(msg) + "\n")
                    f.flush()
                    reply = json.loads(f.readline())

                self.assertIn("exchange", reply)
                self.assertEqual(reply["exchange"]["seq"], 1)
                self.assertEqual(reply["exchange"]["title"], "Agent status check")
                self.assertIn("nothing needs your approval", reply["exchange"]["a_text"])
                self.assertGreater(len(reply["strokes"]), 20)
                self.assertEqual(len(store.load_entries()), 1)
            finally:
                srv.shutdown()
                srv.server_close()
                mind.stop()

    def test_public_fork_contains_no_private_identifiers(self):
        """Ensure no personal paths, tailnet domains, or private IPs leak into committed files."""
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        forbidden = [
            "/Users/" + "shmu",
            "tailaaef65",
            "seans-mac-studio",
            "100.66.41.3",
            "100.120.22.54",
            "zecoolioguy",
            "shmul.dev",
            "shmul.org",
        ]
        skip_dirs = {".git", "target", "build", "__pycache__"}
        for root, dirs, files in os.walk(repo_root):
            dirs[:] = [d for d in dirs if d not in skip_dirs]
            for fn in files:
                if fn == "test_diary.py":
                    continue
                path = os.path.join(root, fn)
                try:
                    with open(path, encoding="utf-8") as f:
                        content = f.read()
                except (UnicodeDecodeError, OSError):
                    continue
                for needle in forbidden:
                    self.assertNotIn(needle, content, f"Private identifier {needle!r} leaked in {path}")


if __name__ == "__main__":
    unittest.main()
