#!/usr/bin/env python3
"""Diary server: the tablet sends the pen strokes of a new message, the orchestrator
(wired to voice-connector and personal-system MCP servers) reads them and answers,
every Q&A + page screenshot is archived in the local backlog, and the reply goes
back as calligraphy pen strokes + exchange metadata for the tablet's side dashboard.

  diaryd.py [tablet-ip]      listen on port 5910 for that tablet (and localhost).
                             Without the argument the address is read from
                             ~/.config/rmdiary/tablet (the tablet's Tailscale IP).

Wire format, one JSON object per line:
  tablet -> Mac   {"strokes": [[x, y, ...], ...], "endless": true,
                   "page": 0, "pages_total": 1,
                   "page_strokes": [{"c": u16, "r": 2, "n": 0, "p": [x, y, ...]}, ...]}
  Mac -> tablet   {"clear": bool, "speed": px_per_s, "bottom": int, "reply_top": int,
                   "exchange": {"id": str, "seq": int, "ts": "HH:MM",
                                "title": str, "q_text": str, "a_text": str},
                   "strokes": [{"c": [r, g, b], "w": px, "n": nib, "p": [x, y, ...]}, ...]}
"""
import json
import os
import random
import re
import socketserver
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import backlog as backlog_mod  # noqa: E402
import ink  # noqa: E402
import orchestrator  # noqa: E402

PORT = int(os.environ.get("DIARY_PORT", "5910"))
PAGE_W, PAGE_H = 954, 1696
LEFT, RIGHT, TOP, BOTTOM = 75, 65, 100, 75
# The tablet's ruled paper (see RULE0, RULE_GAP, MARGIN_X in the app): handwriting sits on the rules.
RULE0, RULE_GAP, RULED_LEFT = 170, 68, 125
BAR_H = 88
DEBUG = os.environ.get("DIARY_DEBUG")
HOME = os.path.expanduser(os.environ.get("DIARY_HOME", "~/.config/rmdiary"))
# Size of the handwriting: pixels per font unit (a lower-case letter is about 9 units tall).
SCALE = float(os.environ.get("DIARY_SCALE", "2.15"))
# The hand: "cursive" is round and joined-up, "scripts" is finer and more formal.
FACE = os.environ.get("DIARY_FACE", "cursive")
INK_W = 4  # width of the written line, the same as the user's pen
# The quill: half-width of the nib in pixels (0 writes with a round pen) and how far the hand leans.
NIB = int(os.environ.get("DIARY_NIB", "4"))
SLANT = float(os.environ.get("DIARY_SLANT", "0.3"))


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def compose(answer_text, svg_text, message_bottom, rng, endless=True, fade_mode=False):
    """Turn orchestrator text + optional SVG into tablet calligraphy strokes."""
    svg = (svg_text or "").strip() or None
    if not svg:
        m = re.search(r"<svg.*?</svg>", answer_text, re.S)
        if m:
            svg = m.group(0)
            answer_text = answer_text[:m.start()] + answer_text[m.end():]
    text = re.sub(r"```\w*", "", answer_text or "").strip()

    art, art_size = [], (0, 0)
    if svg:
        try:
            art, art_size = ink.svg_to_strokes(svg)
        except Exception as e:
            log("svg failed:", e)

    left = LEFT if fade_mode else (RULED_LEFT if endless else LEFT)
    width = PAGE_W - left - RIGHT

    def layout(top, scale):
        strokes, y = [], top
        reply_top = top
        if text and fade_mode:
            lines, y = ink.write_text(
                text, left, top, width,
                scale=scale, line_gap=31.0,
                rng=rng, wobble=0.55, face=FACE, slant=SLANT,
            )
            strokes += [{"c": [0, 0, 0], "w": INK_W, "n": NIB, "p": s} for s in lines]
        elif text and endless:
            # Put the first baseline on the next rule under the message, one line per rule.
            base = RULE0 + (max(0, top + 20 * scale - RULE0) // RULE_GAP + 1) * RULE_GAP
            reply_top = int(base - 31 * scale)
            lines, y = ink.write_text(
                text, left, base - 31 * scale, width,
                scale=scale, line_gap=RULE_GAP / scale,
                rng=rng, wobble=0.6, face=FACE, slant=SLANT,
            )
            strokes += [{"c": [0, 0, 0], "w": INK_W, "n": NIB, "p": s} for s in lines]
        elif text:
            lines, y = ink.write_text(text, left, top, width, scale=scale, rng=rng, face=FACE)
            strokes += [{"c": [0, 0, 0], "w": INK_W, "p": s} for s in lines]
        if art:
            k = min(560 / art_size[0], 440 / art_size[1])
            ox, oy = left + (width - art_size[0] * k) / 2, y + 30
            for s in art:
                strokes.append({
                    "c": list(s["c"]),
                    "w": max(3, min(8, round(s["w"] * k * 0.7))),
                    "p": [(ox + x * k, oy + py * k) for x, py in s["p"]],
                })
            y = oy + art_size[1] * k + 20
        return strokes, y, reply_top

    start = 92 if fade_mode else (message_bottom + (14 if endless else 70))
    strokes, bottom, reply_top = layout(start, SCALE)
    clear = False
    if bottom > PAGE_H - BOTTOM and not endless and not fade_mode:
        clear = True
        strokes, bottom, reply_top = layout(TOP, SCALE)

    # Subtle separator tick under the reply (marks end of exchange / "write below here" cue in Fade mode)
    if (endless or fade_mode) and (text or art):
        sep_y = int(bottom + 28) if fade_mode else (int(RULE0 + ((bottom + 18 - RULE0) // RULE_GAP + 1) * RULE_GAP) - (RULE_GAP // 2))
        strokes.append({
            "c": [150, 155, 170],
            "w": 2,
            "n": 0,
            "p": [(left, sep_y), (left + 110, sep_y)],
        })
        bottom = max(bottom, sep_y + 12)

    out = []
    for s in strokes:
        flat = []
        for x, y in s["p"]:
            flat += [
                int(round(max(0, min(PAGE_W - 1, x)))),
                int(round(max(0, y if (endless or fade_mode) else min(PAGE_H - 1, y)))),
            ]
        out.append({"c": s["c"], "w": s["w"], "n": s.get("n", 0), "p": flat})
    hold = 4 + 0.3 * len(text.split()) + (5 if art else 0)
    return {
        "clear": clear,
        "speed": 1850,
        "hold": hold,
        "reply_top": int(reply_top),
        "bottom": int(bottom),
        "strokes": out,
    }, text, (svg or "")


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        peer = self.client_address[0]
        if peer not in self.server.allowed:
            log("refused", peer)
            return
        log("tablet connected")
        self.wfile.write(b'{"hello":2}\n')
        self.wfile.flush()
        rng = random.Random()
        fallback_page_strokes = {}
        try:
            for raw in self.rfile:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                strokes = [list(zip(s[0::2], s[1::2])) for s in msg.get("strokes", []) if len(s) >= 2]
                if not strokes:
                    continue
                t = time.time()
                page_idx = max(0, int(msg.get("page", 0)))
                pages_total = max(page_idx + 1, int(msg.get("pages_total", page_idx + 1)))
                msg_top = min(y for s in strokes for _, y in s)
                bottom = msg.get("at") or max(y for s in strokes for _, y in s)
                fade_mode = bool(msg.get("fade", False))
                endless = bool(msg.get("endless", not fade_mode))

                # Crisp 1:1 PNG for Apple Vision OCR, multimodal orchestrator, and backlog archive
                png = ink.strokes_png(strokes, scale=1.0, pad=28)
                if DEBUG:
                    with open(os.path.join(HOME, "last-message.png"), "wb") as f:
                        f.write(png)

                try:
                    ans = self.server.mind.ask(png, page_index=page_idx)
                except Exception as e:
                    log("orchestrator failed:", e)
                    ans = {
                        "title": "Connection hiccup",
                        "question_text": "",
                        "ocr_text": "",
                        "answer_text": "The ink stumbled reaching the orchestrator. Give it a moment and write again.",
                        "svg": "",
                        "model": "error",
                        "session_id": "",
                    }

                reply, clean_text, clean_svg = compose(
                    ans.get("answer_text", ""),
                    ans.get("svg", ""),
                    bottom,
                    rng,
                    endless=endless,
                    fade_mode=fade_mode,
                )
                latency = time.time() - t

                # Prior strokes on this page (sent by tablet v2, or tracked per-session for v1 clients)
                prior_strokes = [] if fade_mode else msg.get("page_strokes")
                if not fade_mode and not isinstance(prior_strokes, list):
                    prior_strokes = fallback_page_strokes.get(page_idx, [])

                q_text = ans.get("question_text") or ans.get("ocr_text") or ""
                title = ans.get("title") or (q_text[:40] if q_text else f"Note on page {page_idx + 1}")

                rec = self.server.backlog.record(
                    page_index=page_idx,
                    page_total=pages_total,
                    title=title,
                    question_text=q_text,
                    ocr_text=ans.get("ocr_text", ""),
                    answer_text=clean_text,
                    svg=clean_svg,
                    question_png=png,
                    prior_page_strokes=prior_strokes,
                    question_strokes=strokes,
                    reply_strokes=reply["strokes"],
                    msg_top_y=msg_top,
                    reply_bottom_y=reply["bottom"],
                    page_w=PAGE_W,
                    page_h=PAGE_H,
                    bar_h=BAR_H,
                    mode="fade" if fade_mode else "scroll",
                    model=ans.get("model", ""),
                    session_id=ans.get("session_id", ""),
                    latency_s=latency,
                )

                # Update fallback stroke tracker in case a v1 client doesn't send page_strokes
                if not fade_mode:
                    updated_prior = list(prior_strokes)
                    for qs in strokes:
                        flat = []
                        for x, y in qs:
                            flat.extend([int(round(x)), int(round(y))])
                        updated_prior.append({"c": 0, "r": 2, "n": 0, "p": flat})
                    updated_prior.extend(reply["strokes"])
                    fallback_page_strokes[page_idx] = updated_prior

                reply["exchange"] = {
                    "id": rec["id"],
                    "seq": rec["seq"],
                    "mode": rec["mode"],
                    "ts": rec["time_short"],
                    "title": ink.to_ascii(rec["title"])[:48],
                    "q_text": ink.to_ascii(rec["question_text"])[:160],
                    "a_text": ink.to_ascii(rec["answer_text"])[:220],
                }

                log(
                    f"replied #{rec['seq']} in {latency:.1f}s ({len(reply['strokes'])} strokes, "
                    f"shot={rec['page_screenshot_png']})"
                    + (f": {clean_text!r}" if DEBUG else "")
                )
                self.wfile.write((json.dumps(reply, separators=(",", ":")) + "\n").encode())
                self.wfile.flush()
        except OSError:
            pass
        finally:
            log("tablet disconnected")


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, handler_class, *, home_dir=HOME, backlog=None, mind=None):
        super().__init__(server_address, handler_class)
        self.backlog = backlog or backlog_mod.BacklogStore()
        self.mind = mind or orchestrator.OrchestratorMind(home_dir=home_dir, backlog=self.backlog)


def main():
    os.makedirs(HOME, exist_ok=True)
    tablet = sys.argv[1] if len(sys.argv) > 1 else ""
    if not tablet:
        try:
            with open(os.path.join(HOME, "tablet")) as f:
                tablet = f.read().strip()
        except OSError:
            pass
    if not tablet:
        log("no tablet address: pass it as an argument or put it in ~/.config/rmdiary/tablet")
    srv = Server(("0.0.0.0", PORT), Handler, home_dir=HOME)
    srv.allowed = {"127.0.0.1", tablet} - {""}
    threading.Thread(target=srv.mind.warm_up, daemon=True).start()
    log(f"diary server on port {PORT} for {tablet} (backlog: {srv.backlog.root})")
    try:
        srv.serve_forever()
    finally:
        srv.mind.stop()


if __name__ == "__main__":
    main()
