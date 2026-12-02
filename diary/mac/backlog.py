"""Persistent backlog for Diary exchanges: stores every Question & Answer pair
alongside cropped handwriting PNGs and full-page screenshots, plus an HTML/Markdown viewer.

Stored outside the git repository by default (~/Library/Application Support/rmdiary/backlog
on macOS, or ~/.local/share/rmdiary/backlog on Linux; override with DIARY_BACKLOG_DIR).
"""
import datetime
import html
import json
import os
import re
import sys
import threading

import ink


def default_backlog_dir():
    env = os.environ.get("DIARY_BACKLOG_DIR")
    if env:
        return os.path.expanduser(env)
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/rmdiary/backlog")
    return os.path.expanduser("~/.local/share/rmdiary/backlog")


def _slug(s, max_len=36):
    s = re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
    return (s[:max_len].rstrip("-") or "exchange")


def _write_private(path, data):
    tmp = f"{path}.tmp.{os.getpid()}"
    mode = "wb" if isinstance(data, (bytes, bytearray)) else "w"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, mode, encoding=None if mode == "wb" else "utf-8") as f:
        f.write(data)
    os.replace(tmp, path)


class BacklogStore:
    def __init__(self, root=None):
        self.root = os.path.abspath(root or default_backlog_dir())
        self.jsonl_path = os.path.join(self.root, "backlog.jsonl")
        self._lock = threading.Lock()
        os.makedirs(self.root, mode=0o700, exist_ok=True)

    def load_entries(self):
        if not os.path.exists(self.jsonl_path):
            return []
        entries = []
        try:
            with open(self.jsonl_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entries.append(json.loads(line))
                    except ValueError:
                        continue
        except OSError:
            return []
        return entries

    def recent_exchanges(self, limit=8):
        entries = self.load_entries()
        return entries[-limit:] if limit > 0 else entries

    def record(
        self,
        *,
        page_index,
        page_total,
        title,
        question_text,
        ocr_text,
        answer_text,
        svg,
        question_png,
        prior_page_strokes,
        question_strokes,
        reply_strokes,
        msg_top_y,
        reply_bottom_y,
        page_w=954,
        page_h=1696,
        bar_h=88,
        mode="scroll",
        model="",
        session_id="",
        latency_s=0.0,
        now=None,
    ):
        """Persist one complete Q&A exchange with question-ink.png, page-screenshot.png,
        optional page-full.png, exchange.json, backlog.jsonl row, and refreshed viewers."""
        dt = now or datetime.datetime.now().astimezone()
        day = dt.strftime("%Y-%m-%d")
        hms = dt.strftime("%H%M%S")
        ts_iso = dt.isoformat(timespec="seconds")
        ts_short = dt.strftime("%H:%M")

        with self._lock:
            existing = self.load_entries()
            seq = len(existing) + 1
            turn_on_page = sum(1 for e in existing if e.get("page") == page_index + 1) + 1
            entry_id = f"{dt.strftime('%Y%m%d')}-{hms}-{seq:04d}"
            slug = _slug(title or question_text)
            rel_dir = os.path.join("entries", day, f"{seq:04d}-{hms}-{slug}")
            abs_dir = os.path.join(self.root, rel_dir)
            os.makedirs(abs_dir, mode=0o700, exist_ok=True)

            is_fade = (mode == "fade")
            floor_y = page_h - bar_h

            if is_fade:
                # In Fade mode, the user may have written underneath a prior AI answer while the new
                # AI answer writes at the top of a clean slate. Stack Question -> Answer cleanly for the archive.
                q_ys = [y for qs in (question_strokes or []) for _, y in qs] or [100]
                q_min, q_max = min(q_ys), max(q_ys)
                q_dy = 100 - int(round(q_min))
                combined_strokes = []
                for qs in (question_strokes or []):
                    flat = []
                    for x, y in qs:
                        flat.extend([int(round(x)), int(round(y)) + q_dy])
                    if flat:
                        combined_strokes.append({"c": 0, "r": 2, "n": 0, "p": flat})

                r_ys = [
                    int(rs["p"][i])
                    for rs in (reply_strokes or [])
                    if rs.get("p")
                    for i in range(1, len(rs["p"]), 2)
                ]
                r_min = min(r_ys) if r_ys else 100
                r_dy = (int(round(q_max)) + q_dy + 56) - r_min
                for rs in (reply_strokes or []):
                    pts = list(rs.get("p") or [])
                    shifted = [pts[i] + (r_dy if i % 2 == 1 else 0) for i in range(len(pts))]
                    s_copy = dict(rs)
                    s_copy["p"] = shifted
                    combined_strokes.append(s_copy)
                view_scroll = 0
                effective_bottom = (max(r_ys) + r_dy) if r_ys else (int(round(q_max)) + q_dy)
            else:
                # Combine full page strokes (prior + new question + new reply)
                combined_strokes = list(prior_page_strokes or [])
                for qs in (question_strokes or []):
                    flat = []
                    for x, y in qs:
                        flat.extend([int(round(x)), int(round(y))])
                    if flat:
                        combined_strokes.append({"c": 0, "r": 2, "n": 0, "p": flat})
                for rs in (reply_strokes or []):
                    combined_strokes.append(rs)

                span = max(0, int(reply_bottom_y) - int(msg_top_y))
                if int(reply_bottom_y) <= floor_y - 30:
                    view_scroll = 0
                elif span <= floor_y - 110:
                    view_scroll = max(0, int(msg_top_y) - 60)
                else:
                    view_scroll = max(0, int(reply_bottom_y) - (floor_y - 60))
                effective_bottom = int(reply_bottom_y)

            page_label = "Fade" if is_fade else f"{page_index + 1}/{max(page_total, page_index + 1)}"
            viewport_png = ink.render_page_png(
                combined_strokes,
                page_w=page_w,
                page_h=page_h,
                scroll_y=view_scroll,
                bar_h=bar_h,
                page_label=page_label,
                exchanges_count=seq,
                ruled=not is_fade,
                mode="fade" if is_fade else "scroll",
            )

            q_rel = os.path.join(rel_dir, "question-ink.png")
            shot_rel = os.path.join(rel_dir, "page-screenshot.png")
            json_rel = os.path.join(rel_dir, "exchange.json")
            _write_private(os.path.join(self.root, q_rel), question_png)
            _write_private(os.path.join(self.root, shot_rel), viewport_png)

            max_y = max([effective_bottom] + [
                int(s["p"][i])
                for s in combined_strokes
                if s.get("p") and not isinstance(s["p"][0], (list, tuple))
                for i in range(1, len(s["p"]), 2)
            ])
            full_rel = ""
            if max_y > floor_y or view_scroll > 0:
                full_h = max(page_h, max_y + 120)
                full_png = ink.render_page_png(
                    combined_strokes,
                    page_w=page_w,
                    page_h=full_h,
                    scroll_y=0,
                    bar_h=0,
                    ruled=not is_fade,
                    mode="fade" if is_fade else "scroll",
                )
                full_rel = os.path.join(rel_dir, "page-full.png")
                _write_private(os.path.join(self.root, full_rel), full_png)

            row = {
                "id": entry_id,
                "seq": seq,
                "mode": "fade" if is_fade else "scroll",
                "timestamp": ts_iso,
                "time_short": ts_short,
                "date": day,
                "page": page_index + 1,
                "turn_on_page": turn_on_page,
                "title": (title or "").strip() or (question_text or "Untitled exchange")[:48],
                "question_text": (question_text or "").strip(),
                "ocr_text": (ocr_text or "").strip(),
                "answer_text": (answer_text or "").strip(),
                "has_svg": bool(svg and svg.strip()),
                "svg": svg or "",
                "msg_top_y": int(msg_top_y),
                "reply_bottom_y": int(reply_bottom_y),
                "viewport_scroll_y": int(view_scroll),
                "model": model,
                "orchestrator_session_id": session_id,
                "latency_s": round(float(latency_s), 2),
                "question_png": q_rel,
                "page_screenshot_png": shot_rel,
                "full_page_png": full_rel,
                "exchange_json": json_rel,
            }

            detail = dict(row)
            detail["question_strokes"] = question_strokes
            detail["reply_strokes"] = reply_strokes
            _write_private(os.path.join(self.root, json_rel), json.dumps(detail, indent=2) + "\n")

            fd = os.open(self.jsonl_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")

            all_entries = existing + [row]
            self._write_viewers(all_entries)
            return row

    def _write_viewers(self, entries):
        # 1. Markdown index (BACKLOG.md)
        md_lines = [
            "# reMarkable Diary Backlog",
            "",
            f"Total exchanges: **{len(entries)}**",
            "",
        ]
        for e in reversed(entries):
            md_lines += [
                f"## #{e['seq']} — {e['title']} (`Page {e['page']}` · {e['timestamp']})",
                "",
                f"- **Question:** {e['question_text'] or '_(handwriting / sketch)_'}",
                f"- **Answer:** {e['answer_text']}",
                f"- **Page screenshot:** [{os.path.basename(e['page_screenshot_png'])}]({e['page_screenshot_png']})"
                + (f" · [Full scrolled page]({e['full_page_png']})" if e.get("full_page_png") else "")
                + f" · [Handwriting crop]({e['question_png']})",
                "",
                f"![Page screenshot #{e['seq']}]({e['page_screenshot_png']})",
                "",
                "---",
                "",
            ]
        _write_private(os.path.join(self.root, "BACKLOG.md"), "\n".join(md_lines))

        # 2. Self-contained HTML viewer (index.html)
        cards = []
        for e in reversed(entries):
            esc = html.escape
            full_link = (
                f'<a href="{esc(e["full_page_png"])}" target="_blank">Full page</a> · '
                if e.get("full_page_png") else ""
            )
            search_blob = esc(f"{e['title']} {e['question_text']} {e['answer_text']} page {e['page']} {e['date']}".lower())
            cards.append(f"""
      <article class="card" data-q="{search_blob}">
        <div class="shot">
          <a href="{esc(e['page_screenshot_png'])}" target="_blank">
            <img src="{esc(e['page_screenshot_png'])}" alt="Diary page screenshot #{e['seq']}" loading="lazy" />
          </a>
        </div>
        <div class="meta">
          <div class="head">
            <span class="badge">#{e['seq']} · Page {e['page']}</span>
            <time>{esc(e['timestamp'])}</time>
          </div>
          <h2>{esc(e['title'])}</h2>
          <div class="qa q"><strong>Q:</strong> {esc(e['question_text'] or '(sketch / handwriting)')}</div>
          <div class="qa a"><strong>A:</strong> {esc(e['answer_text'])}</div>
          <div class="links">
            <a href="{esc(e['page_screenshot_png'])}" target="_blank">Page screenshot</a> ·
            {full_link}<a href="{esc(e['question_png'])}" target="_blank">Question ink</a> ·
            <a href="{esc(e['exchange_json'])}" target="_blank">JSON</a>
            {f' · <span>{esc(e["model"])} ({e["latency_s"]}s)</span>' if e.get("model") else ''}
          </div>
        </div>
      </article>""")

        html_doc = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>reMarkable Diary Backlog ({len(entries)})</title>
  <style>
    :root {{ color-scheme: light dark; --bg: #f6f4ef; --fg: #181818; --card: #ffffff; --muted: #666; --rule: #cfd7e6; --accent: #2b4c7e; }}
    @media (prefers-color-scheme: dark) {{
      :root {{ --bg: #121316; --fg: #eceae4; --card: #1b1d22; --muted: #9aa0aa; --rule: #2d323c; --accent: #7aa2f7; }}
    }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: var(--bg); color: var(--fg); margin: 0; padding: 24px; }}
    header {{ max-width: 1120px; margin: 0 auto 24px; display: flex; flex-wrap: wrap; gap: 16px; align-items: center; justify-content: space-between; }}
    h1 {{ font-size: 1.5rem; margin: 0; }}
    input[type="search"] {{ padding: 10px 14px; border-radius: 8px; border: 1px solid var(--rule); background: var(--card); color: var(--fg); min-width: 280px; font-size: 0.95rem; }}
    main {{ max-width: 1120px; margin: 0 auto; display: flex; flex-direction: column; gap: 18px; }}
    .card {{ display: grid; grid-template-columns: 220px 1fr; gap: 20px; background: var(--card); border: 1px solid var(--rule); border-radius: 12px; padding: 16px; }}
    @media (max-width: 680px) {{ .card {{ grid-template-columns: 1fr; }} }}
    .shot img {{ width: 100%; border-radius: 6px; border: 1px solid var(--rule); display: block; background: #fff; }}
    .head {{ display: flex; justify-content: space-between; gap: 8px; color: var(--muted); font-size: 0.85rem; margin-bottom: 6px; }}
    .badge {{ font-weight: 600; color: var(--accent); }}
    h2 {{ margin: 0 0 12px; font-size: 1.15rem; }}
    .qa {{ margin-bottom: 10px; line-height: 1.45; white-space: pre-wrap; }}
    .links {{ margin-top: 12px; font-size: 0.85rem; color: var(--muted); }}
    a {{ color: var(--accent); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
  </style>
</head>
<body>
  <header>
    <h1>reMarkable Diary Backlog ({len(entries)})</h1>
    <input id="q" type="search" placeholder="Filter questions & answers..." oninput="
      const v = this.value.toLowerCase().trim();
      for (const el of document.querySelectorAll('.card')) {{
        el.style.display = (!v || el.dataset.q.includes(v)) ? '' : 'none';
      }}
    " />
  </header>
  <main>{"".join(cards) if cards else '<p>No exchanges recorded yet.</p>'}</main>
</body>
</html>
"""
        _write_private(os.path.join(self.root, "index.html"), html_doc)
