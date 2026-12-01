#!/usr/bin/env python3
"""Try the Diary without the tablet: writes a message in the handwriting font,
sends it to the local Diary orchestrator server, and saves a full-resolution
954x1696 ruled page screenshot with the reply.

  test_client.py "What sessions are running?" [out.png] [host] [port]
"""
import json
import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ink  # noqa: E402


def main():
    text = sys.argv[1] if len(sys.argv) > 1 else "What sessions are running right now?"
    out = sys.argv[2] if len(sys.argv) > 2 else "page.png"
    host = sys.argv[3] if len(sys.argv) > 3 else "127.0.0.1"
    port = int(sys.argv[4]) if len(sys.argv) > 4 else int(os.environ.get("DIARY_PORT", "5910"))

    mine, _ = ink.write_text(text, 130, 145, 750, scale=2.25, face="cursive")
    msg = {
        "strokes": [[int(round(v)) for p in s for v in p] for s in mine],
        "endless": True,
        "page": 0,
        "pages_total": 1,
        "page_strokes": [],
    }
    with socket.create_connection((host, port), timeout=150) as sock:
        f = sock.makefile("rw")
        f.readline()  # greeting
        t = time.time()
        f.write(json.dumps(msg) + "\n")
        f.flush()
        reply = json.loads(f.readline())

    ex = reply.get("exchange") or {}
    print(
        f"{time.time() - t:.1f}s | #{ex.get('seq')} {ex.get('title')!r} | "
        f"Q={ex.get('q_text')!r} | A={ex.get('a_text')!r} | "
        f"{len(reply['strokes'])} strokes, bottom={reply['bottom']}"
    )
    page_strokes = [{"c": 0, "r": 2, "n": 0, "p": s} for s in msg["strokes"]] + reply["strokes"]
    png = ink.render_page_png(
        page_strokes,
        page_w=954,
        page_h=1696,
        scroll_y=0,
        bar_h=88,
        page_label="1/1",
        exchanges_count=int(ex.get("seq") or 1),
    )
    with open(out, "wb") as fp:
        fp.write(png)
    print(f"wrote {out} ({len(png)} bytes)")


if __name__ == "__main__":
    main()
