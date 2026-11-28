#!/usr/bin/env python3
"""Inbox: each new Gmail message becomes one PDF in the Inbox folder of the
reMarkable cloud, and the tablet picks it up when it syncs.

  inbox.py                     fetch new mail, render it and upload it
  inbox.py --out DIR           fetch and render into DIR, upload nothing
  inbox.py --eml FILE.eml ...  render saved messages into --out (default .)

It runs as a Railway cron service (see Dockerfile). Settings are environment
variables:
  RMINBOX_ACCOUNT   Gmail address
  RMINBOX_PASSWORD  its app password (Gmail is read with BODY.PEEK: nothing is marked read)
  RMAPI_CODE        one-time code from my.remarkable.com/device/browser/connect,
                    used once to sign rmapi in; the token is kept in $RMINBOX_DATA
  RMINBOX_QUERY     Gmail search for which messages to bring (default below)
  RMINBOX_DATA      where state lives, a volume on Railway (default ~/.config/rminbox)

Each message is sent once: its Gmail id goes into $RMINBOX_DATA/sent after the
upload, and rmapi refuses to replace a document that already exists.
"""
import argparse
import base64
import email
import email.policy
import html as htmllib
import imaplib
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("RMINBOX_DATA") or os.path.expanduser("~/.config/rminbox")
QUERY = os.environ.get("RMINBOX_QUERY", "category:primary newer_than:2d")
FOLDER = os.environ.get("RMINBOX_FOLDER", "/Inbox")
RMAPI = os.environ.get("RMAPI", "rmapi")

# Invisible characters that newsletters stuff into their preview text.
JUNK = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u034f\u00ad"), None)

# ------------------------------------------------------------------ body text


def tidy(s):
    return re.sub(r"[ \t\r\f\v\u00a0]+", " ", s.translate(JUNK)).strip()


URL = r"(?:https?://|www\.)[^\s<>\"]+"


def domain(url):
    return urlparse(url if "//" in url else "//" + url).netloc


def delink(s):
    """Long links are noise on paper. "Label <url>" keeps the label; a bare url becomes its domain."""
    s = re.sub(r"(?<=\S)[ \t]*<(?:" + URL + r"|mailto:[^\s>]+)>", "", s)
    s = re.sub(r"<(" + URL + r")>", lambda m: domain(m[1]), s)
    # A bare url's trailing punctuation belongs to the sentence.
    return re.sub(URL, lambda m: domain(m[0].rstrip(".,;:!?)]")) + m[0][len(m[0].rstrip(".,;:!?)]")):], s)


def plain_blocks(text):
    """Plain text -> blocks. Hard-wrapped lines are joined; short lines keep their breaks."""
    text = text.translate(JUNK).replace("\r\n", "\n")
    blocks, sig = [], None
    if "\n-- \n" in text:
        text, sig = text.split("\n-- \n", 1)
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        if lines[i].startswith(">") or re.match(r"^On .+wrote:$|^\S.*<\S+@\S+> wrote:$", lines[i].strip()):
            head = "" if lines[i].startswith(">") else lines[i].strip() + "\n"
            i += not head == ""
            quote = []
            while i < len(lines) and (lines[i].startswith(">") or not lines[i].strip()):
                quote.append(re.sub(r"^>+ ?", "", lines[i]))
                i += 1
            q = head + join_wrapped("\n".join(quote).strip())
            if q.strip():
                blocks.append({"kind": "quote", "text": q.strip()})
            continue
        para = []
        while i < len(lines) and lines[i].strip() and not lines[i].startswith(">"):
            para.append(lines[i].rstrip())
            i += 1
        # A paragraph can open with a line of prose and go on as a list.
        run = []
        for ln in para + [None]:
            item = ln is not None and re.match(r"^\s*([-*•]|\d+[.)])\s+(.*)", ln)
            if (ln is None or item) and run:
                blocks.append({"kind": "p", "text": join_wrapped("\n".join(run))})
                run = []
            if item:
                blocks.append({"kind": "li", "text": tidy(item[2])})
            elif ln is not None:
                if blocks and blocks[-1]["kind"] == "li" and not run and ln.startswith((" ", "\t")):
                    blocks[-1]["text"] += " " + tidy(ln)  # an item's wrapped continuation
                else:
                    run.append(ln)
        i += 1
    if sig and sig.strip():
        blocks.append({"kind": "sig", "text": sig.strip()})
    return blocks


def join_wrapped(text):
    """Join a line to the next when it ran to the wrap width; keep deliberate short lines."""
    out, prev = [], 0
    for ln in text.split("\n"):
        ln = tidy(ln)
        if out and ln and prev >= 55:
            out[-1] += " " + ln
        else:
            out.append(ln)
        prev = len(ln)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


# ----------------------------------------------------------------- one message


def describe(raw, mailbox="Inbox"):
    """RFC 822 bytes -> header fields plus the body: the email's own HTML, or plain-text blocks."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, addr = parseaddr(str(msg.get("From", "")))
    to = [n or a for n, a in getaddresses([str(v) for v in msg.get_all("To", []) + msg.get_all("Cc", [])])]
    # Only worth a line when it went to more people than me.
    to = ", ".join(to) if 1 < len(to) <= 6 else ""
    try:
        when = parsedate_to_datetime(msg["Date"]).astimezone()
    except (TypeError, ValueError):
        when = datetime.now().astimezone()
    data = {
        "subject": tidy(str(msg.get("Subject", ""))) or "(no subject)",
        "from_name": tidy(name) or addr,
        "from_addr": addr if name else "",
        "to": to,
        "date": when.strftime("%a %-d %b %Y · %H:%M"),
        "mailbox": mailbox,
        # Inline images (with a Content-ID) are part of the body, not attachments.
        "attachments": [p.get_filename() for p in msg.iter_attachments()
                        if p.get_filename() and not p.get("Content-ID")],
    }
    html = msg.get_body(preferencelist=("html",))
    if html is not None:
        data["html"] = inline_images(msg, html.get_content())
        return data
    plain = msg.get_body(preferencelist=("plain",))
    # Links go before lines are joined: a long link makes a short line look wrapped.
    blocks = plain_blocks(delink(plain.get_content())) if plain is not None else []
    data["blocks"] = blocks or [{"kind": "p", "text": "(no text)"}]
    return data


def inline_images(msg, html):
    """Point cid: references at the attached images themselves, as data URLs."""
    cids = {}
    for part in msg.walk():
        cid = part.get("Content-ID")
        if cid and part.get_content_maintype() == "image":
            b64 = base64.b64encode(part.get_payload(decode=True) or b"").decode()
            cids[cid.strip("<> ")] = f"data:{part.get_content_type()};base64,{b64}"
    return re.sub(r"cid:([^\"'\s)>]+)", lambda m: cids.get(unquote(m[1]), m[0]), html)


# ------------------------------------------------------------------ the page

# The Paper Pro's screen, so a page opens at 100%.
PAGE_W, PAGE_H = 179.7, 239.6  # mm
MM = 96 / 25.4  # CSS px per mm

FONTS = Path(HERE, "fonts")
CSS = """
@font-face { font-family: "RM Literata"; src: url("%(f)s/Literata7pt-Regular.ttf"); }
@font-face { font-family: "RM Literata"; font-style: italic; src: url("%(f)s/Literata7pt-Italic.ttf"); }
@font-face { font-family: "RM Literata"; font-weight: 600; src: url("%(f)s/Literata7pt-SemiBold.ttf"); }
@font-face { font-family: "RM Literata"; font-weight: 600; font-style: italic; src: url("%(f)s/Literata7pt-SemiBoldItalic.ttf"); }
@font-face { font-family: "RM Literata Display"; font-weight: 600; src: url("%(f)s/Literata-SemiBold.ttf"); }
@font-face { font-family: "RM Plex Mono"; src: url("%(f)s/IBMPlexMono-Regular.ttf"); }

/* The header and footer sit inside the email's own page: shield them from its styles. */
#rm-head, #rm-head *, #rm-foot, #rm-foot * { all: revert; box-sizing: border-box; }
/* Unhinted outlines: hinting snaps Literata's capitals to uneven spacing. */
#rm-head, #rm-foot, #rm-text { text-rendering: geometricPrecision; }
#rm-head { display: block; margin: 0 0 6mm; padding: 0 0 3mm; border-bottom: 0.4pt solid #0f0f0f;
  font: 9.4pt/1.4 "RM Literata", serif; color: #0f0f0f; text-align: left; background: #fff; }
#rm-head .rm-mast, #rm-foot { font: 6.4pt/1.6 "RM Plex Mono", monospace; letter-spacing: 0.06em; color: #5f5f5f; }
#rm-head .rm-mast { display: flex; justify-content: space-between; text-transform: uppercase; margin: 0 0 7mm; }
#rm-head h1 { font: 600 15.5pt/1.15 "RM Literata Display", serif; letter-spacing: -0.01em;
  margin: 0 0 3mm; width: 92%%; color: #0f0f0f; }
#rm-head .rm-from i { font-style: italic; margin-right: 0.6em; }
#rm-head .rm-from span, #rm-head .rm-to { font: 6.4pt "RM Plex Mono", monospace; color: #5f5f5f; letter-spacing: 0.06em; }
#rm-foot { display: block; margin: 6mm 0 0; padding: 1mm 0 0; border-top: 0.3pt solid #5f5f5f; text-align: left; background: #fff; }
#rm-foot div { color: #0f0f0f; }

/* Plain-text mail, set in Literata. */
#rm-text { font: 9.4pt/1.45 "RM Literata", serif; color: #0f0f0f; }
#rm-text p { margin: 0 0 0.75em; }
#rm-text h3 { font: 600 9.4pt/1.45 "RM Literata", serif; margin: 1.5em 0 0.8em; }
#rm-text ul { margin: 0 0 0.75em; padding-left: 1.1em; list-style: "–  "; }
#rm-text blockquote { margin: 1.2em 0; padding: 0.4mm 0 0.4mm 3.2mm; border-left: 0.5pt solid #5f5f5f;
  color: #5f5f5f; font-size: 8.4pt; }
#rm-text .rm-sig { margin-top: 1.4em; color: #5f5f5f; font-size: 8.4pt; }
#rm-text pre { font: 7pt "RM Plex Mono", monospace; white-space: pre-wrap; }

/* Email layouts assume a screen: keep pictures inside the page. */
img { max-width: 100%% !important; height: auto !important; }
"""


def header_html(d):
    e = htmllib.escape
    to = f'<div class="rm-to">to {e(d["to"])}</div>' if d["to"] else ""
    return (f'<header id="rm-head"><div class="rm-mast"><span>{e(d["date"])}</span><span>{e(d["mailbox"])}</span></div>'
            f'<h1>{e(d["subject"])}</h1>'
            f'<div class="rm-from"><i>{e(d["from_name"])}</i><span>{e(d["from_addr"])}</span></div>{to}</header>')


def footer_html(d):
    n = len(d["attachments"])
    if not n:
        return ""
    names = "".join(f"<div>{htmllib.escape(a)}</div>" for a in d["attachments"])
    return f'<footer id="rm-foot">{n} ATTACHMENT{"S" if n > 1 else ""}{names}</footer>'


def text_html(blocks):
    out = []
    for b in blocks:
        t = htmllib.escape(b.get("text", "")).replace("\n", "<br>")
        out.append({"p": f"<p>{t}</p>", "h": f"<h3>{t}</h3>", "quote": f"<blockquote>{t}</blockquote>",
                    "sig": f'<div class="rm-sig">{t}</div>', "pre": f"<pre>{t}</pre>"}.get(b["kind"], ""))
        if b["kind"] == "li":
            out.append(f"<ul><li>{t}</li></ul>")
    return "".join(out).replace("</ul><ul>", "")


def page_html(d):
    """One HTML page: my header, then the email as its sender laid it out (or the plain text set in Literata)."""
    style = "<style>" + CSS % {"f": FONTS.as_uri()} + "</style>"
    head, foot = header_html(d), footer_html(d)
    if "blocks" in d:
        return (f'<!doctype html><meta charset="utf-8">{style}'
                f'<body style="margin:0">{head}<main id="rm-text">{text_html(d["blocks"])}</main>{foot}</body>')
    doc = re.sub(r'\sloading=["\']?lazy["\']?', "", d["html"], flags=re.I)  # print every picture
    # A link whose text is its own long address shows just the domain.
    doc = re.sub(r"(<a\b[^>]*>)\s*(" + URL + r")\s*(</a>)", lambda m: m[1] + domain(htmllib.unescape(m[2])) + m[3],
                 doc, flags=re.I)
    if re.search(r"<body[^>]*>", doc, re.I):
        doc = re.sub(r"<body[^>]*>", lambda m: m[0] + head, doc, count=1, flags=re.I)
    else:
        doc = head + doc
    # The meta goes first so it beats the email's own charset; the style goes last so it wins ties.
    return '<meta charset="utf-8">' + doc + foot + style


def render(data, pdf):
    from playwright.sync_api import TimeoutError as Timeout, sync_playwright

    plain = "blocks" in data
    side, top, bottom = (19, 17, 17) if plain else (10, 12, 14)
    width = (PAGE_W - 2 * side) * MM
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        page_file = Path(tmp, "mail.html")
        page_file.write_text(page_html(data), encoding="utf-8")
        browser = pw.chromium.launch()
        # The email's own scripts never run.
        page = browser.new_page(java_script_enabled=False, viewport={"width": int(width), "height": 100})
        try:
            page.goto(page_file.as_uri(), wait_until="networkidle", timeout=30000)
        except Timeout:
            pass  # print with whatever pictures arrived
        # A layout wider than the page is scaled down to fit rather than cut off.
        scale = max(0.4, min(1.0, width / page.evaluate("document.documentElement.scrollWidth")))
        pages = page.evaluate("document.documentElement.scrollHeight") * scale / ((PAGE_H - top - bottom) * MM)
        numbers = ('<div style="width:100%;text-align:center;font:6pt monospace;color:#5f5f5f">'
                   '<span class="pageNumber"></span> / <span class="totalPages"></span></div>')
        page.pdf(path=pdf, width=f"{PAGE_W}mm", height=f"{PAGE_H}mm", scale=scale, print_background=True,
                 margin={"top": f"{top}mm", "bottom": f"{bottom}mm", "left": f"{side}mm", "right": f"{side}mm"},
                 display_header_footer=pages > 1.02, header_template="<span></span>", footer_template=numbers)
        browser.close()


def doc_name(data):
    """The document's name on the tablet: sender and subject, without characters paths can't hold."""
    name = f"{data['from_name']} — {data['subject']}"
    return re.sub(r"[/\\\x00-\x1f]", " ", name)[:110].strip()


# ----------------------------------------------------------------------- Gmail


def fetch(account, seen):
    """Yield (gmail id, raw message) for messages matching QUERY that weren't sent yet, oldest first."""
    imap = imaplib.IMAP4_SSL("imap.gmail.com")
    imap.login(account, os.environ["RMINBOX_PASSWORD"])
    imap.select("INBOX", readonly=True)
    q = QUERY.replace("\\", "\\\\").replace('"', '\\"')
    _, data = imap.uid("SEARCH", "X-GM-RAW", f'"{q}"')
    uids = data[0].split()
    if uids:
        _, ids = imap.uid("FETCH", b",".join(uids), "(X-GM-MSGID)")
        pending = []
        for line in ids:
            m = re.search(rb"X-GM-MSGID (\d+).*UID (\d+)|UID (\d+).*X-GM-MSGID (\d+)", line)
            if m:
                gid, uid = (m[1], m[2]) if m[1] else (m[4], m[3])
                if gid.decode() not in seen:
                    pending.append((gid.decode(), uid))
        for gid, uid in pending:
            _, parts = imap.uid("FETCH", uid, "(BODY.PEEK[])")
            raw = next(p[1] for p in parts if isinstance(p, tuple))
            yield gid, raw
    imap.logout()


# --------------------------------------------------------------------- upload


def sign_in():
    """Keep rmapi's tokens with the other state; the first run trades $RMAPI_CODE for them."""
    os.environ["RMAPI_CONFIG"] = os.path.join(HOME, "rmapi.conf")
    if os.path.exists(os.environ["RMAPI_CONFIG"]):
        return
    code = os.environ.get("RMAPI_CODE", "").strip()
    if len(code) != 8:
        sys.exit("rmapi isn't signed in: set RMAPI_CODE to a code from my.remarkable.com/device/browser/connect")
    # Without -ni rmapi reads the code from stdin; a refused code would make it ask forever, hence the timeout.
    r = subprocess.run([RMAPI, "ls", "/"], input=code + "\n", capture_output=True, text=True, timeout=60)
    if r.returncode or not os.path.exists(os.environ["RMAPI_CONFIG"]):
        sys.exit(f"rmapi sign-in failed: {r.stderr.strip()[-300:]}")
    print("rmapi signed in; RMAPI_CODE can be removed")


def upload(pdf):
    """Put the PDF in FOLDER. False when a document of that name is already there."""
    r = subprocess.run([RMAPI, "-ni", "put", pdf, FOLDER], capture_output=True, text=True)
    if r.returncode == 0:
        return True
    if "already exists" in (r.stdout + r.stderr):
        return False
    sys.exit(f"rmapi put failed: {r.stderr.strip() or r.stdout.strip()}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", help="write PDFs here and upload nothing")
    ap.add_argument("--eml", nargs="*", help="render these saved messages instead of fetching")
    args = ap.parse_args()

    if args.eml:
        for path in args.eml:
            with open(path, "rb") as f:
                data = describe(f.read())
            pdf = os.path.join(args.out or ".", os.path.splitext(os.path.basename(path))[0] + ".pdf")
            render(data, pdf)
            print(pdf)
        return

    os.makedirs(HOME, exist_ok=True)
    account = os.environ["RMINBOX_ACCOUNT"]
    seen_path = os.path.join(HOME, "sent")
    seen = set(open(seen_path).read().split()) if os.path.exists(seen_path) else set()
    if not args.out:
        sign_in()
        subprocess.run([RMAPI, "-ni", "mkdir", FOLDER], capture_output=True)
    for gid, raw in fetch(account, seen):
        data = describe(raw)
        with tempfile.TemporaryDirectory() as tmp:
            pdf = os.path.join(args.out or tmp, doc_name(data) + ".pdf")
            render(data, pdf)
            if args.out:
                print(pdf)
                continue
            if not upload(pdf):
                # Same sender and subject as an earlier message: tell them apart by the time.
                alt = os.path.join(tmp, f"{doc_name(data)} · {data['date'].split(' · ')[-1]}.pdf")
                os.rename(pdf, alt)
                upload(alt)
            print("sent", doc_name(data))
        with open(seen_path, "a") as f:
            f.write(gid + "\n")


if __name__ == "__main__":
    main()
