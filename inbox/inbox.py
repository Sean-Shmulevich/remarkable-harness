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
import email
import email.policy
import imaplib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("RMINBOX_DATA") or os.path.expanduser("~/.config/rminbox")
QUERY = os.environ.get("RMINBOX_QUERY", "category:primary newer_than:2d")
FOLDER = os.environ.get("RMINBOX_FOLDER", "/Inbox")
TYPST = os.environ.get("TYPST", "typst")
RMAPI = os.environ.get("RMAPI", "rmapi")

# Invisible characters that newsletters stuff into their preview text.
JUNK = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u034f\u00ad"), None)

# ------------------------------------------------------------------ body text


def tidy(s):
    return re.sub(r"[ \t\r\f\v\u00a0]+", " ", s.translate(JUNK)).strip()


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


class HTMLBlocks(HTMLParser):
    """HTML mail -> blocks: paragraphs, headings, list items and quotes; layout tables flattened."""

    BLOCK = {"p", "div", "tr", "table", "section", "article", "header", "footer", "center",
             "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "pre", "ul", "ol", "hr", "td"}
    SKIP = {"style", "script", "head", "title", "noscript", "template"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks, self.buf, self.kind = [], [], "p"
        self.skip = self.quote = self.pre = 0
        self.href = None
        self.hidden = []  # one flag per open element that hides its content

    def flush(self):
        text = "".join(self.buf)
        self.buf = []
        if self.pre:
            text = text.strip("\n")
        else:
            text = "\n".join(tidy(x) for x in text.split("\n")).strip()
            text = re.sub(r"\n{2,}", "\n", text)
        if not text:
            return
        kind = "quote" if self.quote else self.kind
        last = self.blocks[-1] if self.blocks else None
        if last and last["kind"] == kind == "quote":
            last["text"] += "\n\n" + text
        elif not (last and last["text"] == text):
            self.blocks.append({"kind": kind, "text": text})

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        style = (a.get("style") or "").replace(" ", "").lower()
        hide = "display:none" in style or "max-height:0" in style or tag in self.SKIP
        if tag not in ("br", "img", "hr", "meta", "link", "input"):
            self.hidden.append(hide)
        if hide:
            self.skip += 1
            return
        if self.skip:
            return
        if tag == "br":
            self.buf.append("\n")
        elif tag == "a":
            self.href = a.get("href")
            self.link_start = len(self.buf)
        elif tag in self.BLOCK:
            self.flush()
            self.kind = {"li": "li", "pre": "pre"}.get(tag, "h" if re.match(r"h\d", tag) else "p")
            if tag == "blockquote" or "gmail_quote" in (a.get("class") or ""):
                self.quote += 1
                self.hidden[-1] = "quote"
            if tag == "pre":
                self.pre += 1

    def handle_endtag(self, tag):
        if tag in ("br", "img", "hr", "meta", "link", "input"):
            return
        flag = self.hidden.pop() if self.hidden else False
        if flag is True:
            self.skip -= 1
            return
        if self.skip:
            return
        if tag == "a":
            text = "".join(self.buf[self.link_start:]).strip()
            if re.match(r"^(https?://|www\.)\S+$", text):
                # A bare URL is noise on paper; keep only where it points.
                self.buf[self.link_start:] = [urlparse(text if "//" in text else "//" + text).netloc]
            self.href = None
        elif tag in self.BLOCK:
            self.flush()
            if flag == "quote":
                self.quote -= 1
            if tag == "pre":
                self.pre -= 1
            self.kind = "p"

    def handle_data(self, data):
        if not self.skip:
            self.buf.append(data if self.pre else data.replace("\n", " "))

    def close(self):
        super().close()
        self.flush()
        return self.blocks


# ----------------------------------------------------------------- one message


def describe(raw, mailbox="Inbox"):
    """RFC 822 bytes -> the data mail.typ lays out."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, addr = parseaddr(str(msg.get("From", "")))
    to = [n or a for n, a in getaddresses([str(v) for v in msg.get_all("To", []) + msg.get_all("Cc", [])])]
    # Only worth a line when it went to more people than me.
    to = ", ".join(to) if 1 < len(to) <= 6 else ""
    try:
        when = parsedate_to_datetime(msg["Date"]).astimezone()
    except (TypeError, ValueError):
        when = datetime.now().astimezone()
    html = msg.get_body(preferencelist=("html",))
    plain = msg.get_body(preferencelist=("plain",))
    if html is not None and (plain is None or len(plain.get_content().strip()) < 40):
        p = HTMLBlocks()
        p.feed(html.get_content())
        blocks = p.close()
    else:
        blocks = plain_blocks(plain.get_content()) if plain is not None else []
    attachments = [p.get_filename() for p in msg.iter_attachments() if p.get_filename()]
    subject = tidy(str(msg.get("Subject", ""))) or "(no subject)"
    # HTML mail often repeats the subject as its first heading.
    if blocks and blocks[0]["text"].casefold() == re.sub(r"^((re|fwd?):\s*)+", "", subject, flags=re.I).casefold():
        blocks.pop(0)
    # Consecutive items make one list.
    grouped = []
    for b in blocks:
        if b["kind"] == "li":
            if not (grouped and grouped[-1]["kind"] == "list"):
                grouped.append({"kind": "list", "items": []})
            grouped[-1]["items"].append(b["text"])
        else:
            grouped.append(b)
    blocks = grouped
    sample = subject + " ".join(b.get("text", "") for b in blocks[:6])
    cyr = len(re.findall(r"[\u0400-\u04ff]", sample))
    return {
        "subject": subject,
        "from_name": tidy(name) or addr,
        "from_addr": addr if name else "",
        "to": to,
        "date": when.strftime("%a %-d %b %Y · %H:%M"),
        "when": when.isoformat(),
        "mailbox": mailbox,
        "lang": "ru" if cyr > len(sample) / 8 else "en",
        "blocks": blocks or [{"kind": "p", "text": "(no text)"}],
        "attachments": attachments,
    }


def render(data, pdf):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "mail.json")
        with open(path, "w") as f:
            json.dump(data, f)
        subprocess.run([TYPST, "compile", "--root", "/", "--font-path", os.path.join(HERE, "fonts"),
                        "--ignore-system-fonts", "--input", "data=" + path,
                        os.path.join(HERE, "mail.typ"), pdf], check=True)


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
