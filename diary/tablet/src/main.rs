//! Diary: dual-mode e-ink notebook & enchanted fade slate — powered by the orchestrator.
//!
//! Two modes, toggled anytime from the `Mode` button in the bottom bar:
//! 1. `Scroll` mode: persistent multi-page ruled notebook (`pages.json`). Your
//!    questions and the AI's quill answers stay on ruled pages forever, with
//!    finger-drag scrolling, `< 1/N >/+` page controls, and two-tap `Wipe`.
//! 2. `Fade` mode: clean unruled slate with disappear-and-write-over flow:
//!    - Write your question and pause: your handwriting dissolves into the paper,
//!      and the AI's calligraphy answer writes itself at the top and stays up.
//!    - To ask the next question, either tap `Clear` (single-tap dissolve) OR
//!      simply start writing underneath the AI's answer — when you pause, both
//!      dissolve and the new answer writes itself cleanly at the top.
//!
//! Both modes share the `Q&A (N)` Side Dashboard (`580px` slide-over drawer)
//! listing every past Question & Answer pair, and every turn in both modes is
//! archived with full-page PNG screenshots on the Mac.

mod font;
mod qtfb;

use std::collections::VecDeque;
use std::io::{self, BufRead, BufReader, Write};
use std::process::{ChildStdin, Command, Stdio};
use std::sync::mpsc::{channel, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use font::Psf2Font;
use qtfb::QtfbClient;

const PW: i32 = 954;
const PH: i32 = 1696;
const PORT: &str = "5910";
const TAILSCALE_STANDALONE: &str = "/home/root/tailscale/tailscale";
const TAILSCALE_SOCK: &str = "/home/root/.tailscale/tailscaled.sock";
const TAILSCALE_VELLUM: &str = "/home/root/.vellum/bin/tailscale";
const HOST_PATH: &str = "/home/root/.config/diary/host";
const FONT: &[u8] = include_bytes!("../fonts/spleen-16x32.psfu");
const FONT_BIG: &[u8] = include_bytes!("../fonts/spleen-32x64.psfu");
const PAGES_PATH: &str = "/home/root/.local/share/diary/pages.json";
const MAX_SAVED_FADE_STROKES: usize = 30;

const WHITE: u16 = 0xffff;
const BLACK: u16 = 0x0000;
const DARK_SLATE: u16 = 0x3186;
const GRAY: u16 = 0x8410;
const LIGHT_GRAY: u16 = 0xd69a;
const SOFT_BG: u16 = 0xf7be;
const RULE_C: u16 = 0xa5db; // soft blue-grey rule
const MARGIN_C: u16 = 0xdaeb; // faded red margin

/// Radius of the user's pen line, in pixels.
const PEN_R: i32 = 2;

/// Bottom bar height (placed at the bottom so AppLoad's top close bar never overlaps it).
const BAR_H: i32 = 88;
const FLOOR_Y: i32 = PH - BAR_H;

/// Shared left buttons in both modes (0..214 = Q&A sidebar, 214..374 = Mode switch):
const INDEX_BTN: (i32, i32) = (0, 214);
const MODE_BTN: (i32, i32) = (214, 374);

/// Scroll-mode bar buttons across 374..954:
const S_PREV_BTN: (i32, i32) = (374, 464);
const S_PAGE_BTN: (i32, i32) = (464, 608);
const S_NEXT_BTN: (i32, i32) = (608, 708);
const S_WIPE_BTN: (i32, i32) = (708, PW);

/// Fade-mode bar buttons across 374..954:
const F_HINT_AREA: (i32, i32) = (374, 724);
const F_CLEAR_BTN: (i32, i32) = (724, PW);

/// Side Dashboard ("Q&A History Drawer") geometry:
const DRAWER_W: i32 = 580;
const DRAWER_HDR_H: i32 = 90;
const CARD_H: i32 = 188;

/// Finger movement threshold before scrolling starts, so palm rest is ignored.
const SCROLL_START: i32 = 42;

/// Ruled paper layout (shared with `diaryd.py` and `ink.py`).
const RULE0: i32 = 170;
const RULE_GAP: i32 = 68;
const MARGIN_X: i32 = 105;

// ---------------------------------------------------------------- drawing

#[derive(Clone, Copy)]
struct Dirty {
    x0: i32,
    y0: i32,
    x1: i32,
    y1: i32,
}

impl Dirty {
    fn new() -> Self {
        Dirty { x0: PW, y0: PH, x1: -1, y1: -1 }
    }
    fn add(&mut self, x: i32, y: i32, r: i32) {
        self.x0 = self.x0.min(x - r).max(0);
        self.y0 = self.y0.min(y - r).max(0);
        self.x1 = self.x1.max(x + r).min(PW - 1);
        self.y1 = self.y1.max(y + r).min(PH - 1);
    }
    fn flush(&mut self, c: &QtfbClient) {
        if self.x1 >= self.x0 && self.y1 >= self.y0 {
            let _ = c.update_partial(self.x0, self.y0, self.x1 - self.x0 + 1, self.y1 - self.y0 + 1);
        }
        *self = Dirty::new();
    }
}

fn put(fb: &mut [u8], x: i32, y: i32, c: u16) {
    if x >= 0 && y >= 0 && x < PW && y < PH {
        let o = ((y * PW + x) * 2) as usize;
        fb[o..o + 2].copy_from_slice(&c.to_le_bytes());
    }
}

#[derive(Clone, Copy)]
struct Tip {
    r: i32,
    nib: i32,
    color: u16,
}

impl Tip {
    fn thin(self) -> Tip {
        Tip { r: (self.r - 1).max(1), nib: self.nib * 3 / 5, color: self.color }
    }
}

/// Draws one dab of ink; `keep < 256` leaves deterministic blotchy gaps for `dissolve`.
fn touch_keep(fb: &mut [u8], x: i32, y: i32, t: Tip, keep: i32, salt: i32, d: &mut Dirty) {
    let reach = t.r.max(t.nib) + 1;
    if y + reach < 0 || y - reach >= FLOOR_Y {
        return;
    }
    let mut ink = |px: i32, py: i32| {
        if py >= 0 && py < FLOOR_Y {
            if keep >= 256 {
                put(fb, px, py, t.color);
            } else {
                let hash = ((px / 3) * 7919 + (py / 3) * 104729 + (px / 3) * (py / 3) * 31 + salt * 977) & 0xff;
                if hash < keep {
                    put(fb, px, py, t.color);
                }
            }
        }
    };
    if t.nib > 0 {
        for k in -t.nib..=t.nib {
            let (px, py) = (x + k * 77 / 100, y - k * 64 / 100);
            ink(px, py);
            ink(px + 1, py);
            ink(px, py + 1);
        }
    } else {
        for dy in -t.r..=t.r {
            for dx in -t.r..=t.r {
                if dx * dx + dy * dy <= t.r * t.r + t.r / 2 {
                    ink(x + dx, y + dy);
                }
            }
        }
    }
    d.add(x, y.min(FLOOR_Y - 1 - reach), reach);
}

fn touch(fb: &mut [u8], x: i32, y: i32, t: Tip, d: &mut Dirty) {
    touch_keep(fb, x, y, t, 256, 0, d);
}

fn draw_line_keep(fb: &mut [u8], a: (i32, i32), b: (i32, i32), t: Tip, keep: i32, salt: i32, d: &mut Dirty) {
    let n = (b.0 - a.0).abs().max((b.1 - a.1).abs()).max(1);
    for k in 0..=n {
        touch_keep(fb, a.0 + (b.0 - a.0) * k / n, a.1 + (b.1 - a.1) * k / n, t, keep, salt, d);
    }
}

fn draw_line(fb: &mut [u8], a: (i32, i32), b: (i32, i32), t: Tip, d: &mut Dirty) {
    draw_line_keep(fb, a, b, t, 256, 0, d);
}

fn dot(fb: &mut [u8], x: i32, y: i32, r: i32, c: u16, d: &mut Dirty) {
    touch(fb, x, y, Tip { r, nib: 0, color: c }, d);
}

fn line(fb: &mut [u8], a: (i32, i32), b: (i32, i32), r: i32, c: u16, d: &mut Dirty) {
    draw_line(fb, a, b, Tip { r, nib: 0, color: c }, d);
}

fn fill(fb: &mut [u8], x: i32, y: i32, w: i32, h: i32, c: u16) {
    for yy in y.max(0)..(y + h).min(PH) {
        for xx in x.max(0)..(x + w).min(PW) {
            put(fb, xx, yy, c);
        }
    }
}

fn text_clipped(fb: &mut [u8], f: &Psf2Font, x: i32, y: i32, max_x: i32, min_y: i32, max_y: i32, s: &str, c: u16) {
    let bpr = f.bytes_per_row();
    let mut cx = x;
    for ch in s.chars() {
        if cx + (f.width as i32) > max_x {
            break;
        }
        let code = if (ch as u32) >= 32 && (ch as u32) < 127 { ch } else { '?' };
        let g = f.glyph(code);
        for gy in 0..f.height {
            let py = y + gy as i32;
            if py < min_y || py >= max_y {
                continue;
            }
            for gx in 0..f.width {
                if g[gy * bpr + gx / 8] & (0x80 >> (gx % 8)) != 0 {
                    put(fb, cx + gx as i32, py, c);
                }
            }
        }
        cx += f.width as i32;
    }
}

fn text(fb: &mut [u8], f: &Psf2Font, x: i32, y: i32, s: &str, c: u16) {
    text_clipped(fb, f, x, y, PW, 0, PH, s, c);
}

fn text_width(f: &Psf2Font, s: &str) -> i32 {
    (s.chars().count() * f.width) as i32
}

fn wrap_lines(s: &str, max_chars: usize, max_lines: usize) -> Vec<String> {
    let clean: String = s
        .chars()
        .map(|c| if c == '\n' || c == '\r' || c == '\t' { ' ' } else if (c as u32) >= 32 && (c as u32) < 127 { c } else { '?' })
        .collect();
    let mut out: Vec<String> = Vec::new();
    let mut cur = String::new();
    let words: Vec<&str> = clean.split_whitespace().collect();
    for (idx, w) in words.iter().enumerate() {
        let sep = if cur.is_empty() { 0 } else { 1 };
        if cur.len() + sep + w.len() <= max_chars {
            if sep > 0 {
                cur.push(' ');
            }
            cur.push_str(w);
        } else {
            if out.len() + 1 >= max_lines {
                let rem = max_chars.saturating_sub(cur.len() + 4);
                if rem > 0 && cur.is_empty() {
                    cur.push_str(&w[..w.len().min(max_chars.saturating_sub(3))]);
                }
                if cur.len() + 3 <= max_chars {
                    cur.push_str("...");
                } else {
                    cur.truncate(max_chars.saturating_sub(3));
                    cur.push_str("...");
                }
                out.push(cur);
                return out;
            }
            if !cur.is_empty() {
                out.push(cur);
                cur = String::new();
            }
            if w.len() > max_chars {
                cur.push_str(&w[..max_chars.saturating_sub(1)]);
            } else {
                cur.push_str(w);
            }
        }
        if idx + 1 == words.len() && !cur.is_empty() && out.len() < max_lines {
            out.push(cur);
            cur = String::new();
        }
    }
    if out.is_empty() {
        out.push(String::new());
    }
    out
}

/// Paints paper over a screen rectangle (ruled in Scroll mode, bare white in Fade mode).
fn paper(fb: &mut [u8], scroll: i32, ruled: bool, x: i32, y: i32, w: i32, h: i32) {
    if !ruled {
        fill(fb, x, y, w, h.min(FLOOR_Y - y.max(0)), WHITE);
        return;
    }
    for yy in y.max(0)..(y + h).min(FLOOR_Y) {
        let py = yy + scroll;
        let rule = py >= RULE0 && (py - RULE0) % RULE_GAP < 2;
        for xx in x.max(0)..(x + w).min(PW) {
            let c = if (MARGIN_X..MARGIN_X + 2).contains(&xx) {
                MARGIN_C
            } else if rule {
                RULE_C
            } else {
                WHITE
            };
            put(fb, xx, yy, c);
        }
    }
}

fn status(client: &mut QtfbClient, f: &Psf2Font, ruled: bool, scroll: i32, s: &str) {
    let y = FLOOR_Y - 48;
    let fb = client.framebuffer();
    paper(fb, scroll, ruled, 0, y, PW, f.height as i32 + 4);
    if !s.is_empty() {
        text(fb, f, (PW - text_width(f, s)).max(16) / 2, y, s, DARK_SLATE);
    }
    let _ = client.update_partial(0, y, PW, f.height as i32 + 4);
}

/// Ink soaking into bare paper in Fade mode: strokes break up into thinning blotches.
fn dissolve(client: &mut QtfbClient, strokes: &[Stroke], scroll: i32, ruled: bool, passes: i32) {
    let mut area = Dirty::new();
    for s in strokes {
        for p in &s.pts {
            let sy = p.1 - scroll;
            if sy >= -16 && sy < FLOOR_Y + 16 {
                area.add(p.0, sy.clamp(0, FLOOR_Y - 1), s.r.max(s.nib) + 3);
            }
        }
    }
    if area.x1 < area.x0 {
        return;
    }
    let (x, y, w, h) = (area.x0, area.y0, area.x1 - area.x0 + 1, area.y1 - area.y0 + 1);
    for pass in 1..=passes {
        let fb = client.framebuffer();
        paper(fb, scroll, ruled, x, y, w, h);
        if pass < passes {
            let keep = 256 - 256 * pass / passes;
            let mut d = Dirty::new();
            for s in strokes {
                let tip = if pass * 2 > passes { s.tip().thin() } else { s.tip() };
                if s.pts.len() == 1 {
                    touch_keep(fb, s.pts[0].0, s.pts[0].1 - scroll, tip, keep, pass, &mut d);
                }
                for seg in s.pts.windows(2) {
                    draw_line_keep(fb, (seg[0].0, seg[0].1 - scroll), (seg[1].0, seg[1].1 - scroll), tip, keep, pass, &mut d);
                }
            }
        }
        let _ = client.update_partial(x, y, w, h);
        std::thread::sleep(Duration::from_millis(115));
    }
}

fn fade_wipe(client: &mut QtfbClient) {
    let to = (PW * FLOOR_Y * 2) as usize;
    for _ in 0..2 {
        let fb = client.framebuffer();
        for px in fb[..to].chunks_exact_mut(2) {
            let v = u16::from_le_bytes([px[0], px[1]]);
            if v != WHITE {
                let (r, g, b) = ((v >> 11) & 31, (v >> 5) & 63, v & 31);
                let (r, g, b) = (r + (31 - r + 1) / 2, g + (63 - g + 1) / 2, b + (31 - b + 1) / 2);
                px.copy_from_slice(&((r << 11) | (g << 5) | b).to_le_bytes());
            }
        }
        let _ = client.update_all();
        std::thread::sleep(Duration::from_millis(140));
    }
}

// ---------------------------------------------------------------- the pen

enum PenEv {
    Down(i32, i32),
    Move(i32, i32),
    Up,
}

#[repr(C)]
#[derive(Default, Debug, Clone, Copy)]
struct InputAbsInfo {
    value: i32,
    minimum: i32,
    maximum: i32,
    fuzz: i32,
    flat: i32,
    resolution: i32,
}

#[cfg(target_os = "linux")]
fn eviocgabs(fd: i32, code: u32) -> Option<InputAbsInfo> {
    let mut info = InputAbsInfo::default();
    let req: libc::c_long = (0x80184540u64 + code as u64) as libc::c_long;
    let rc = unsafe { libc::syscall(libc::SYS_ioctl, fd as libc::c_long, req, &mut info as *mut InputAbsInfo as libc::c_long) };
    if rc == 0 && info.maximum > 0 { Some(info) } else { None }
}

#[cfg(not(target_os = "linux"))]
fn eviocgabs(_fd: i32, _code: u32) -> Option<InputAbsInfo> {
    None
}

fn probe_inputs() {
    if let Ok(rd) = std::fs::read_dir("/sys/class/input") {
        let mut entries: Vec<_> = rd.flatten().collect();
        entries.sort_by_key(|e| e.file_name());
        for e in entries {
            let name = e.file_name().to_string_lossy().to_string();
            if !name.starts_with("event") {
                continue;
            }
            let dev = std::fs::read_to_string(e.path().join("device/name")).unwrap_or_default();
            let path = format!("/dev/input/{name}\0");
            let fd = unsafe { libc::open(path.as_ptr() as *const libc::c_char, libc::O_RDONLY | libc::O_NONBLOCK) };
            if fd >= 0 {
                let ax = eviocgabs(fd, 0x00);
                let ay = eviocgabs(fd, 0x01);
                let mx = eviocgabs(fd, 0x35);
                let my = eviocgabs(fd, 0x36);
                println!("{name}: {:?} abs_x={ax:?} abs_y={ay:?} mt_x={mx:?} mt_y={my:?}", dev.trim());
                unsafe { libc::close(fd) };
            }
        }
    }
}

struct Pen {
    fd: i32,
    max: (i32, i32),
    raw: (i32, i32),
    touching: bool,
    was_touching: bool,
    last: (i32, i32),
}

const PEN_MAX_DEFAULT: (i32, i32) = (6760, 11960);

impl Pen {
    fn open() -> Option<Pen> {
        for e in std::fs::read_dir("/sys/class/input").ok()?.flatten() {
            let name = e.file_name().to_string_lossy().to_string();
            if !name.starts_with("event") {
                continue;
            }
            let dev = std::fs::read_to_string(e.path().join("device/name")).unwrap_or_default();
            if !dev.to_lowercase().contains("marker") {
                continue;
            }
            let path = format!("/dev/input/{name}\0");
            let fd = unsafe { libc::open(path.as_ptr() as *const libc::c_char, libc::O_RDONLY | libc::O_NONBLOCK) };
            if fd >= 0 {
                let mx = eviocgabs(fd, 0x00).map(|i| i.maximum).unwrap_or(PEN_MAX_DEFAULT.0);
                let my = eviocgabs(fd, 0x01).map(|i| i.maximum).unwrap_or(PEN_MAX_DEFAULT.1);
                eprintln!("diary: opened {name} ({}) max=({mx}, {my})", dev.trim());
                return Some(Pen { fd, max: (mx, my), raw: (0, 0), touching: false, was_touching: false, last: (-1, -1) });
            }
        }
        None
    }

    fn read(&mut self) -> Vec<PenEv> {
        let mut out = Vec::new();
        let mut buf = [0u8; 24 * 64];
        loop {
            let n = unsafe { libc::read(self.fd, buf.as_mut_ptr() as *mut libc::c_void, buf.len()) };
            if n < 24 {
                return out;
            }
            for ev in buf[..n as usize].chunks_exact(24) {
                let kind = u16::from_le_bytes([ev[16], ev[17]]);
                let code = u16::from_le_bytes([ev[18], ev[19]]);
                let value = i32::from_le_bytes([ev[20], ev[21], ev[22], ev[23]]);
                match (kind, code) {
                    (3, 0) => self.raw.0 = value,
                    (3, 1) => self.raw.1 = value,
                    (1, 0x14a) => self.touching = value != 0,
                    (0, 0) => {
                        let p = (
                            (self.raw.0 as i64 * (PW - 1) as i64 / self.max.0 as i64) as i32,
                            (self.raw.1 as i64 * (PH - 1) as i64 / self.max.1 as i64) as i32,
                        );
                        match (self.was_touching, self.touching) {
                            (false, true) => out.push(PenEv::Down(p.0, p.1)),
                            (true, true) if p != self.last => out.push(PenEv::Move(p.0, p.1)),
                            (true, false) => out.push(PenEv::Up),
                            _ => {}
                        }
                        self.last = p;
                        self.was_touching = self.touching;
                    }
                    _ => {}
                }
            }
        }
    }
}

// ---------------------------------------------------------------- pages & exchanges

#[derive(Clone)]
struct Stroke {
    color: u16,
    r: i32,
    nib: i32,
    pts: Vec<(i32, i32)>,
}

impl Stroke {
    fn tip(&self) -> Tip {
        Tip { r: self.r, nib: self.nib, color: self.color }
    }
    fn from_saved_json(s: &serde_json::Value) -> Stroke {
        let flat: Vec<i32> = s["p"]
            .as_array()
            .map(|a| a.iter().map(|x| x.as_i64().unwrap_or(0) as i32).collect())
            .unwrap_or_default();
        Stroke {
            color: s["c"].as_u64().unwrap_or(0) as u16,
            r: s["r"].as_i64().unwrap_or(2) as i32,
            nib: s["n"].as_i64().unwrap_or(0) as i32,
            pts: flat.chunks_exact(2).map(|p| (p[0], p[1])).collect(),
        }
    }
    fn to_json(&self) -> serde_json::Value {
        let flat: Vec<i32> = self.pts.iter().flat_map(|p| [p.0, p.1]).collect();
        serde_json::json!({ "c": self.color, "r": self.r, "n": self.nib, "p": flat })
    }
}

#[derive(Clone, Default)]
struct Exchange {
    id: String,
    seq: i32,
    ts: String,
    title: String,
    q_text: String,
    a_text: String,
    top_y: i32,
    reply_y: i32,
    bottom_y: i32,
}

impl Exchange {
    fn from_json(v: &serde_json::Value) -> Exchange {
        Exchange {
            id: v["id"].as_str().unwrap_or("").to_string(),
            seq: v["seq"].as_i64().unwrap_or(0) as i32,
            ts: v["ts"].as_str().unwrap_or("").to_string(),
            title: v["title"].as_str().unwrap_or("Note").to_string(),
            q_text: v["q_text"].as_str().unwrap_or("").to_string(),
            a_text: v["a_text"].as_str().unwrap_or("").to_string(),
            top_y: v["top_y"].as_i64().unwrap_or(0) as i32,
            reply_y: v["reply_y"].as_i64().unwrap_or(0) as i32,
            bottom_y: v["bottom_y"].as_i64().unwrap_or(0) as i32,
        }
    }

    fn to_json(&self) -> serde_json::Value {
        serde_json::json!({
            "id": self.id,
            "seq": self.seq,
            "ts": self.ts,
            "title": self.title,
            "q_text": self.q_text,
            "a_text": self.a_text,
            "top_y": self.top_y,
            "reply_y": self.reply_y,
            "bottom_y": self.bottom_y,
        })
    }
}

#[derive(Clone, Default)]
struct FadeExchange {
    meta: Exchange,
    answer_strokes: Vec<Stroke>,
}

impl FadeExchange {
    fn from_json(v: &serde_json::Value) -> FadeExchange {
        let answer_strokes = v["answer_strokes"]
            .as_array()
            .map(|a| a.iter().map(Stroke::from_saved_json).collect())
            .unwrap_or_default();
        FadeExchange {
            meta: Exchange::from_json(&v["meta"]),
            answer_strokes,
        }
    }

    fn to_json(&self, keep_strokes: bool) -> serde_json::Value {
        let strokes: Vec<serde_json::Value> = if keep_strokes {
            self.answer_strokes.iter().map(|s| s.to_json()).collect()
        } else {
            Vec::new()
        };
        serde_json::json!({
            "meta": self.meta.to_json(),
            "answer_strokes": strokes,
        })
    }
}

#[derive(Default)]
struct Page {
    scroll: i32,
    strokes: Vec<Stroke>,
    exchanges: Vec<Exchange>,
}

impl Page {
    fn bottom(&self) -> i32 {
        let s_max = self.strokes.iter().flat_map(|s| s.pts.iter().map(|p| p.1)).max().unwrap_or(0);
        let e_max = self.exchanges.iter().map(|e| e.bottom_y).max().unwrap_or(0);
        s_max.max(e_max)
    }
    fn max_scroll(&self) -> i32 {
        (self.bottom() - PH / 3).max(0)
    }
}

#[derive(Clone)]
enum NavTarget {
    ScrollPage { page_idx: usize, top_y: i32 },
    FadeEntry { fade_idx: usize },
}

#[derive(Clone)]
struct NavItem {
    target: NavTarget,
    seq: i32,
    badge_loc: String,
    ts: String,
    title: String,
    q_text: String,
    a_text: String,
}

struct Book {
    pages: Vec<Page>,
    cur: usize,
    fade_mode: bool,
    fade_exchanges: Vec<FadeExchange>,
    /// Current AI answer strokes visible on the Fade slate.
    fade_slate: Vec<Stroke>,
    fade_scroll: i32,
    fade_caption: String,
    /// Ephemeral user strokes currently being written in Fade mode (dissolved on send/clear).
    user_fade_ink: Vec<Stroke>,
}

impl Book {
    fn load() -> Book {
        let mut book = Book {
            pages: Vec::new(),
            cur: 0,
            fade_mode: false,
            fade_exchanges: Vec::new(),
            fade_slate: Vec::new(),
            fade_scroll: 0,
            fade_caption: String::new(),
            user_fade_ink: Vec::new(),
        };
        let v: serde_json::Value = std::fs::read(PAGES_PATH)
            .ok()
            .and_then(|b| serde_json::from_slice(&b).ok())
            .unwrap_or_default();
        for p in v["pages"].as_array().map(|a| a.as_slice()).unwrap_or(&[]) {
            let mut page = Page {
                scroll: p["scroll"].as_i64().unwrap_or(0) as i32,
                strokes: p["strokes"].as_array().map(|a| a.iter().map(Stroke::from_saved_json).collect()).unwrap_or_default(),
                exchanges: p["exchanges"].as_array().map(|a| a.iter().map(Exchange::from_json).collect()).unwrap_or_default(),
            };
            if page.scroll < 0 {
                page.scroll = 0;
            }
            book.pages.push(page);
        }
        if book.pages.is_empty() {
            book.pages.push(Page::default());
        }
        book.cur = (v["current"].as_u64().unwrap_or(0) as usize).min(book.pages.len() - 1);
        book.fade_mode = v["fade_mode"].as_bool().unwrap_or(false);
        book.fade_exchanges = v["fade_exchanges"]
            .as_array()
            .map(|a| a.iter().map(FadeExchange::from_json).collect())
            .unwrap_or_default();
        book.fade_slate = v["fade_slate"]
            .as_array()
            .map(|a| a.iter().map(Stroke::from_saved_json).collect())
            .unwrap_or_default();
        book.fade_scroll = v["fade_scroll"].as_i64().unwrap_or(0).max(0) as i32;
        book.fade_caption = v["fade_caption"].as_str().unwrap_or("").to_string();
        book
    }

    fn save(&self) {
        let pages: Vec<serde_json::Value> = self
            .pages
            .iter()
            .map(|p| {
                let strokes: Vec<serde_json::Value> = p.strokes.iter().map(|s| s.to_json()).collect();
                let exchanges: Vec<serde_json::Value> = p.exchanges.iter().map(|e| e.to_json()).collect();
                serde_json::json!({ "scroll": p.scroll, "strokes": strokes, "exchanges": exchanges })
            })
            .collect();
        let keep_from = self.fade_exchanges.len().saturating_sub(MAX_SAVED_FADE_STROKES);
        let fade_ex: Vec<serde_json::Value> = self
            .fade_exchanges
            .iter()
            .enumerate()
            .map(|(i, fe)| fe.to_json(i >= keep_from))
            .collect();
        let fade_slate: Vec<serde_json::Value> = self.fade_slate.iter().map(|s| s.to_json()).collect();
        let doc = serde_json::json!({
            "current": self.cur,
            "vanish": false,
            "fade_mode": self.fade_mode,
            "pages": pages,
            "fade_exchanges": fade_ex,
            "fade_slate": fade_slate,
            "fade_scroll": self.fade_scroll,
            "fade_caption": self.fade_caption,
        })
        .to_string();
        let tmp = format!("{PAGES_PATH}.tmp");
        if let Some(dir) = std::path::Path::new(PAGES_PATH).parent() {
            let _ = std::fs::create_dir_all(dir);
        }
        if std::fs::write(&tmp, doc).is_ok() {
            let _ = std::fs::rename(&tmp, PAGES_PATH);
        }
    }

    fn page(&mut self) -> &mut Page {
        &mut self.pages[self.cur]
    }

    fn scroll(&self) -> i32 {
        if self.fade_mode { self.fade_scroll } else { self.pages[self.cur].scroll }
    }

    fn set_scroll(&mut self, s: i32) {
        if self.fade_mode {
            self.fade_scroll = s.max(0);
        } else {
            self.pages[self.cur].scroll = s.max(0);
        }
    }

    fn max_scroll(&self) -> i32 {
        if self.fade_mode {
            let b1 = self.fade_slate.iter().flat_map(|s| s.pts.iter().map(|p| p.1)).max().unwrap_or(0);
            let b2 = self.user_fade_ink.iter().flat_map(|s| s.pts.iter().map(|p| p.1)).max().unwrap_or(0);
            (b1.max(b2) - PH / 3).max(0)
        } else {
            self.pages[self.cur].max_scroll()
        }
    }

    /// Collect all past Q&A pairs across BOTH Scroll pages and Fade mode, newest first.
    fn nav_items(&self) -> Vec<NavItem> {
        let mut items = Vec::new();
        for (pi, p) in self.pages.iter().enumerate() {
            if p.exchanges.is_empty() && !p.strokes.is_empty() {
                items.push(NavItem {
                    target: NavTarget::ScrollPage { page_idx: pi, top_y: 0 },
                    seq: 0,
                    badge_loc: format!("P{}", pi + 1),
                    ts: String::new(),
                    title: format!("Page {} ink", pi + 1),
                    q_text: "(Saved handwritten strokes)".to_string(),
                    a_text: "Tap to view this page.".to_string(),
                });
            } else {
                for ex in &p.exchanges {
                    items.push(NavItem {
                        target: NavTarget::ScrollPage { page_idx: pi, top_y: ex.top_y },
                        seq: ex.seq,
                        badge_loc: format!("P{}", pi + 1),
                        ts: ex.ts.clone(),
                        title: ex.title.clone(),
                        q_text: ex.q_text.clone(),
                        a_text: ex.a_text.clone(),
                    });
                }
            }
        }
        for (fi, fe) in self.fade_exchanges.iter().enumerate() {
            let ex = &fe.meta;
            items.push(NavItem {
                target: NavTarget::FadeEntry { fade_idx: fi },
                seq: ex.seq,
                badge_loc: "Fade".to_string(),
                ts: ex.ts.clone(),
                title: ex.title.clone(),
                q_text: ex.q_text.clone(),
                a_text: ex.a_text.clone(),
            });
        }
        items.sort_by(|a, b| b.seq.cmp(&a.seq));
        items
    }

    fn total_exchanges(&self) -> usize {
        self.pages.iter().map(|p| p.exchanges.len()).sum::<usize>() + self.fade_exchanges.len()
    }
}

// ---------------------------------------------------------------- UI rendering

fn draw_stroke(fb: &mut [u8], s: &Stroke, upto: usize, scroll: i32, d: &mut Dirty) {
    let n = upto.min(s.pts.len());
    if n == 0 {
        return;
    }
    let (lo, hi) = s.pts[..n].iter().fold((i32::MAX, i32::MIN), |(lo, hi), p| (lo.min(p.1), hi.max(p.1)));
    if hi - scroll < -8 || lo - scroll > FLOOR_Y + 8 {
        return;
    }
    touch(fb, s.pts[0].0, s.pts[0].1 - scroll, s.tip(), d);
    for w in s.pts[..n].windows(2) {
        draw_line(fb, (w[0].0, w[0].1 - scroll), (w[1].0, w[1].1 - scroll), s.tip(), d);
    }
}

fn draw_margin_stamps(fb: &mut [u8], page: &Page, small: &Psf2Font) {
    let scroll = page.scroll;
    for (idx, ex) in page.exchanges.iter().enumerate() {
        let sy = ex.top_y - scroll;
        if sy >= 8 && sy + (small.height as i32) * 2 < FLOOR_Y {
            let num = if ex.seq > 0 { format!("#{}", ex.seq) } else { format!("#{}", idx + 1) };
            text_clipped(fb, small, 12, sy, MARGIN_X - 4, 0, FLOOR_Y, &num, GRAY);
            if !ex.ts.is_empty() {
                text_clipped(fb, small, 12, sy + 30, MARGIN_X - 4, 0, FLOOR_Y, &ex.ts, LIGHT_GRAY);
            }
        }
    }
}

fn draw_fade_caption(fb: &mut [u8], book: &Book, small: &Psf2Font) {
    if !book.fade_caption.is_empty() && book.fade_scroll < 48 {
        let y = 24 - book.fade_scroll;
        text_clipped(fb, small, 72, y, PW - 40, 0, FLOOR_Y, &book.fade_caption, GRAY);
    }
}

fn draw_scrollbar(fb: &mut [u8], scroll: i32, max_s: i32) {
    if max_s <= 0 {
        return;
    }
    let track_y0 = 16;
    let track_h = FLOOR_Y - 32;
    fill(fb, PW - 7, track_y0, 3, track_h, LIGHT_GRAY);
    let thumb_h = (track_h * FLOOR_Y / (FLOOR_Y + max_s)).clamp(48, track_h);
    let thumb_y = track_y0 + ((track_h - thumb_h) as i64 * scroll.clamp(0, max_s) as i64 / max_s as i64) as i32;
    fill(fb, PW - 9, thumb_y, 6, thumb_h, DARK_SLATE);
}

fn draw_bar(fb: &mut [u8], book: &Book, drawer_open: bool, armed: bool, small: &Psf2Font, big: &Psf2Font) {
    fill(fb, 0, FLOOR_Y, PW, BAR_H, WHITE);
    fill(fb, 0, FLOOR_Y, PW, 3, BLACK);

    let y_big = FLOOR_Y + 3 + (BAR_H - 3 - big.height as i32) / 2;
    let y_small = FLOOR_Y + 3 + (BAR_H - 3 - small.height as i32) / 2;
    let centre_big = |fb: &mut [u8], (x0, x1): (i32, i32), s: &str, c: u16| {
        text(fb, big, (x0 + x1 - text_width(big, s)) / 2, y_big, s, c);
    };

    // 1. Q&A Side Dashboard button (shared across both modes)
    let count = book.total_exchanges();
    if drawer_open {
        fill(fb, INDEX_BTN.0 + 10, FLOOR_Y + 10, INDEX_BTN.1 - INDEX_BTN.0 - 20, BAR_H - 18, BLACK);
        centre_big(fb, INDEX_BTN, "Close", WHITE);
    } else {
        let main_lbl = "Q&A";
        let badge = format!("({})", count);
        let total_w = text_width(big, main_lbl) + 6 + text_width(small, &badge);
        let sx = (INDEX_BTN.0 + INDEX_BTN.1 - total_w).max(16) / 2;
        text(fb, big, sx, y_big, main_lbl, BLACK);
        text(fb, small, sx + text_width(big, main_lbl) + 6, y_small, &badge, DARK_SLATE);
    }

    // 2. Mode toggle button (Scroll <-> Fade)
    fill(fb, MODE_BTN.0, FLOOR_Y + 14, 2, BAR_H - 28, RULE_C);
    if book.fade_mode {
        fill(fb, MODE_BTN.0 + 12, FLOOR_Y + 10, MODE_BTN.1 - MODE_BTN.0 - 24, BAR_H - 18, BLACK);
        let t1 = "MODE";
        let t2 = "Fade";
        text(fb, small, (MODE_BTN.0 + MODE_BTN.1 - text_width(small, t1)) / 2, FLOOR_Y + 13, t1, LIGHT_GRAY);
        text(fb, small, (MODE_BTN.0 + MODE_BTN.1 - text_width(small, t2)) / 2, FLOOR_Y + 45, t2, WHITE);
    } else {
        fill(fb, MODE_BTN.0 + 12, FLOOR_Y + 10, MODE_BTN.1 - MODE_BTN.0 - 24, BAR_H - 18, SOFT_BG);
        let t1 = "MODE";
        let t2 = "Scroll";
        text(fb, small, (MODE_BTN.0 + MODE_BTN.1 - text_width(small, t1)) / 2, FLOOR_Y + 13, t1, GRAY);
        text(fb, small, (MODE_BTN.0 + MODE_BTN.1 - text_width(small, t2)) / 2, FLOOR_Y + 45, t2, BLACK);
    }

    if book.fade_mode {
        // Fade mode right side: calm hint + single-tap Clear button
        fill(fb, MODE_BTN.1, FLOOR_Y + 14, 2, BAR_H - 28, RULE_C);
        fill(fb, F_CLEAR_BTN.0, FLOOR_Y + 14, 2, BAR_H - 28, RULE_C);

        let hint = if !book.fade_slate.is_empty() {
            "Write below or Clear"
        } else {
            "Write anywhere"
        };
        let hx = (F_HINT_AREA.0 + F_HINT_AREA.1 - text_width(small, hint)) / 2;
        text(fb, small, hx, y_small, hint, GRAY);

        let has_ink = !book.fade_slate.is_empty() || !book.user_fade_ink.is_empty();
        centre_big(fb, F_CLEAR_BTN, "Clear", if has_ink { BLACK } else { LIGHT_GRAY });
    } else {
        // Scroll mode right side: < | 1/N | >/+ | Wipe
        for &(x0, _) in &[S_PREV_BTN, S_PAGE_BTN, S_NEXT_BTN, S_WIPE_BTN] {
            fill(fb, x0, FLOOR_Y + 14, 2, BAR_H - 28, RULE_C);
        }
        centre_big(fb, S_PREV_BTN, "<", if book.cur > 0 { BLACK } else { LIGHT_GRAY });

        let pg = format!("{}/{}", book.cur + 1, book.pages.len());
        if pg.len() <= 4 {
            centre_big(fb, S_PAGE_BTN, &pg, BLACK);
        } else {
            text(fb, small, (S_PAGE_BTN.0 + S_PAGE_BTN.1 - text_width(small, &pg)) / 2, y_small, &pg, BLACK);
        }

        let is_last = book.cur + 1 >= book.pages.len();
        let next_lbl = if !is_last { ">" } else { "+" };
        let next_col = if !is_last || !book.pages[book.cur].strokes.is_empty() { BLACK } else { LIGHT_GRAY };
        centre_big(fb, S_NEXT_BTN, next_lbl, next_col);

        let wipe_lbl = if armed { "Sure?" } else { "Wipe" };
        centre_big(fb, S_WIPE_BTN, wipe_lbl, BLACK);
    }
}

fn draw_drawer(fb: &mut [u8], book: &Book, items: &[NavItem], drawer_scroll: i32, small: &Psf2Font, big: &Psf2Font) {
    fill(fb, 0, 0, DRAWER_W, FLOOR_Y, WHITE);
    fill(fb, DRAWER_W - 3, 0, 3, FLOOR_Y, BLACK);
    for yy in 0..FLOOR_Y {
        for xx in DRAWER_W..(DRAWER_W + 8).min(PW) {
            if (xx + yy) % 2 == 0 {
                put(fb, xx, yy, GRAY);
            }
        }
    }

    fill(fb, 0, 0, DRAWER_W - 3, DRAWER_HDR_H, SOFT_BG);
    fill(fb, 0, DRAWER_HDR_H - 2, DRAWER_W - 3, 2, BLACK);
    text(fb, big, 20, 14, "History", BLACK);
    let sub = format!("{} Q&A", items.len());
    text(fb, small, 20 + text_width(big, "History") + 16, 34, &sub, DARK_SLATE);
    text(fb, big, DRAWER_W - 58, 14, "x", DARK_SLATE);

    let list_y0 = DRAWER_HDR_H;
    let list_h = FLOOR_Y - list_y0;

    if items.is_empty() {
        text(fb, small, 36, list_y0 + 80, "No exchanges yet.", BLACK);
        text(fb, small, 36, list_y0 + 130, "Write anywhere on the page", DARK_SLATE);
        text(fb, small, 36, list_y0 + 168, "and pause for an answer.", DARK_SLATE);
        return;
    }

    let cur_scroll = book.scroll();
    for (i, item) in items.iter().enumerate() {
        let cy = list_y0 + (i as i32) * CARD_H - drawer_scroll;
        if cy + CARD_H <= list_y0 || cy >= FLOOR_Y {
            continue;
        }
        let is_here = match item.target {
            NavTarget::ScrollPage { page_idx, top_y } => !book.fade_mode && page_idx == book.cur && (top_y - cur_scroll).abs() < 520,
            NavTarget::FadeEntry { fade_idx } => book.fade_mode && fade_idx + 1 == book.fade_exchanges.len() && book.fade_caption.is_empty() && !book.fade_slate.is_empty(),
        };
        if is_here {
            let bg_y0 = cy.max(list_y0);
            let bg_y1 = (cy + CARD_H - 2).min(FLOOR_Y);
            if bg_y1 > bg_y0 {
                fill(fb, 0, bg_y0, DRAWER_W - 12, bg_y1 - bg_y0, SOFT_BG);
                fill(fb, 0, bg_y0, 7, bg_y1 - bg_y0, BLACK);
            }
        }

        let badge = match (item.seq > 0, item.ts.is_empty()) {
            (true, false) => format!("#{} {} {}  ", item.seq, item.badge_loc, item.ts),
            (true, true) => format!("#{} {}  ", item.seq, item.badge_loc),
            _ => format!("{}  ", item.badge_loc),
        };
        text_clipped(fb, small, 18, cy + 12, DRAWER_W - 16, list_y0, FLOOR_Y, &badge, DARK_SLATE);
        let title_x = 18 + text_width(small, &badge);
        text_clipped(fb, small, title_x, cy + 12, DRAWER_W - 16, list_y0, FLOOR_Y, &item.title, BLACK);

        let q_line = wrap_lines(&format!("Q: {}", if item.q_text.is_empty() { "(handwriting)" } else { &item.q_text }), 33, 1);
        text_clipped(fb, small, 18, cy + 52, DRAWER_W - 16, list_y0, FLOOR_Y, &q_line[0], BLACK);

        let a_lines = wrap_lines(&format!("A: {}", &item.a_text), 33, 2);
        for (li, al) in a_lines.iter().enumerate() {
            text_clipped(fb, small, 18, cy + 92 + (li as i32) * 36, DRAWER_W - 16, list_y0, FLOOR_Y, al, DARK_SLATE);
        }

        let div_y = cy + CARD_H - 2;
        if div_y >= list_y0 && div_y < FLOOR_Y {
            fill(fb, 16, div_y, DRAWER_W - 36, 1, RULE_C);
        }
    }

    let content_h = (items.len() as i32) * CARD_H;
    let max_ds = (content_h - list_h).max(0);
    if max_ds > 0 {
        let thumb_h = (list_h * list_h / content_h).clamp(40, list_h);
        let thumb_y = list_y0 + ((list_h - thumb_h) as i64 * drawer_scroll.clamp(0, max_ds) as i64 / max_ds as i64) as i32;
        fill(fb, DRAWER_W - 9, thumb_y, 5, thumb_h, DARK_SLATE);
    }
}

fn render(
    client: &mut QtfbClient,
    book: &Book,
    hand: &Hand,
    drawer_open: bool,
    drawer_scroll: i32,
    armed: bool,
    small: &Psf2Font,
    big: &Psf2Font,
) {
    let fb = client.framebuffer();
    let scroll = book.scroll();
    let ruled = !book.fade_mode;
    paper(fb, scroll, ruled, 0, 0, PW, FLOOR_Y);

    let mut d = Dirty::new();
    if book.fade_mode {
        draw_fade_caption(fb, book, small);
        for s in &book.fade_slate {
            draw_stroke(fb, s, usize::MAX, scroll, &mut d);
        }
        for s in &book.user_fade_ink {
            draw_stroke(fb, s, usize::MAX, scroll, &mut d);
        }
    } else {
        draw_margin_stamps(fb, &book.pages[book.cur], small);
        for s in &book.pages[book.cur].strokes {
            draw_stroke(fb, s, usize::MAX, scroll, &mut d);
        }
    }
    if let Some(s) = hand.queue.front() {
        draw_stroke(fb, s, hand.next, scroll, &mut d);
    }
    draw_scrollbar(fb, scroll, book.max_scroll());
    if drawer_open {
        let items = book.nav_items();
        draw_drawer(fb, book, &items, drawer_scroll, small, big);
    }
    draw_bar(fb, book, drawer_open, armed, small, big);
    let _ = client.update_all();
}

fn refresh_bar(client: &mut QtfbClient, book: &Book, drawer_open: bool, armed: bool, small: &Psf2Font, big: &Psf2Font) {
    draw_bar(client.framebuffer(), book, drawer_open, armed, small, big);
    let _ = client.update_partial(0, FLOOR_Y, PW, BAR_H);
}

// ---------------------------------------------------------------- the Mac

enum Net {
    Up,
    Down,
    Reply(serde_json::Value),
}

type Out = Arc<Mutex<Option<ChildStdin>>>;

fn host() -> String {
    std::fs::read_to_string(HOST_PATH).unwrap_or_default().trim().to_string()
}

fn network(tx: Sender<Net>, out: Out) {
    loop {
        let host = host();
        if host.is_empty() {
            eprintln!("diary: no Mac address in {HOST_PATH}");
        }
        let child = if std::path::Path::new(TAILSCALE_SOCK).exists() && std::path::Path::new(TAILSCALE_STANDALONE).exists() {
            Command::new(TAILSCALE_STANDALONE)
                .args([&format!("--socket={TAILSCALE_SOCK}"), "nc", &host, PORT])
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .spawn()
        } else {
            Command::new(TAILSCALE_VELLUM)
                .args(["nc", &host, PORT])
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .spawn()
        };
        if let Ok(mut child) = child {
            let mut stdin = child.stdin.take();
            let stdout = child.stdout.take().unwrap();
            for l in BufReader::new(stdout).lines() {
                let Ok(l) = l else { break };
                let Ok(v) = serde_json::from_str::<serde_json::Value>(&l) else { continue };
                if v.get("hello").is_some() {
                    if let Some(w) = stdin.take() {
                        *out.lock().unwrap() = Some(w);
                    }
                    let _ = tx.send(Net::Up);
                } else if tx.send(Net::Reply(v)).is_err() {
                    return;
                }
            }
            *out.lock().unwrap() = None;
            let _ = child.kill();
            let _ = child.wait();
        }
        if tx.send(Net::Down).is_err() {
            return;
        }
        std::thread::sleep(Duration::from_secs(3));
    }
}

fn send_line(out: &Out, line: &str) -> bool {
    let mut g = out.lock().unwrap();
    let Some(w) = g.as_mut() else { return false };
    let ok = w.write_all(line.as_bytes()).and_then(|_| w.write_all(b"\n")).and_then(|_| w.flush()).is_ok();
    if !ok {
        *g = None;
    }
    ok
}

// ---------------------------------------------------------------- replaying a reply

fn parse_strokes(v: &serde_json::Value) -> VecDeque<Stroke> {
    let mut out = VecDeque::new();
    for s in v["strokes"].as_array().map(|a| a.as_slice()).unwrap_or(&[]) {
        let c: Vec<u16> = s["c"].as_array().map(|a| a.iter().map(|x| x.as_u64().unwrap_or(0) as u16).collect()).unwrap_or_default();
        let color = if c.len() == 3 { ((c[0] >> 3) << 11) | ((c[1] >> 2) << 5) | (c[2] >> 3) } else { BLACK };
        let flat: Vec<i32> = s["p"].as_array().map(|a| a.iter().map(|x| x.as_i64().unwrap_or(0) as i32).collect()).unwrap_or_default();
        let pts: Vec<(i32, i32)> = flat.chunks_exact(2).map(|p| (p[0], p[1])).collect();
        if !pts.is_empty() {
            out.push_back(Stroke {
                color,
                r: (s["w"].as_i64().unwrap_or(3) as i32 / 2).clamp(1, 4),
                nib: (s["n"].as_i64().unwrap_or(0) as i32).clamp(0, 12),
                pts,
            });
        }
    }
    out
}

struct Hand {
    queue: VecDeque<Stroke>,
    next: usize,
    budget: f32,
    speed: f32,
}

impl Hand {
    fn idle(&self) -> bool {
        self.queue.is_empty()
    }

    fn step(&mut self, dt: f32, fb: &mut [u8], scroll: i32, done: &mut Vec<Stroke>, d: &mut Dirty) -> bool {
        const TRAIL: usize = 14;
        self.budget = (self.budget + self.speed * dt).min(self.speed * 0.1);
        while self.budget > 0.0 {
            let Some(s) = self.queue.front() else { return false };
            let at = |i: usize| (s.pts[i].0, s.pts[i].1 - scroll);
            if self.next >= s.pts.len() {
                for i in self.next.saturating_sub(TRAIL + 1).max(1)..s.pts.len() {
                    draw_line(fb, at(i - 1), at(i), s.tip(), d);
                }
                let from = *s.pts.last().unwrap();
                done.push(self.queue.pop_front().unwrap());
                self.next = 0;
                if let Some(n) = self.queue.front() {
                    let (dx, dy) = ((n.pts[0].0 - from.0) as f32, (n.pts[0].1 - from.1) as f32);
                    self.budget -= 40.0 + (dx * dx + dy * dy).sqrt() * 0.35;
                }
                continue;
            }
            let b = at(self.next);
            if b.1 > FLOOR_Y - 96 {
                return true;
            }
            let tip = s.tip().thin();
            if self.next == 0 {
                touch(fb, b.0, b.1, tip, d);
                self.next = 1;
                continue;
            }
            let a = at(self.next - 1);
            draw_line(fb, a, b, tip, d);
            if self.next > TRAIL {
                draw_line(fb, at(self.next - TRAIL - 1), at(self.next - TRAIL), s.tip(), d);
            }
            let (dx, dy) = ((b.0 - a.0) as f32, (b.1 - a.1) as f32);
            self.budget -= (dx * dx + dy * dy).sqrt().max(0.5);
            self.next += 1;
        }
        false
    }
}

// ---------------------------------------------------------------- main

fn wait_events(client: &QtfbClient, pen: Option<&Pen>, ms: i32) -> io::Result<qtfb::Drained> {
    let mut fds = [
        libc::pollfd { fd: client.raw_fd(), events: libc::POLLIN, revents: 0 },
        libc::pollfd { fd: pen.map_or(-1, |p| p.fd), events: libc::POLLIN, revents: 0 },
    ];
    unsafe { libc::poll(fds.as_mut_ptr(), 2, ms) };
    client.drain_events()
}

struct Finger {
    id: i32,
    start_x: i32,
    start_y: i32,
    start_scroll: i32,
    in_drawer: bool,
    scrolling: bool,
    drawn: Instant,
}

const DOTS_X: i32 = 130;

fn erase_dots(client: &mut QtfbClient, y: i32, scroll: i32, ruled: bool) {
    if y - 12 >= 0 && y + 12 < FLOOR_Y {
        paper(client.framebuffer(), scroll, ruled, DOTS_X, y - 12, 180, 24);
        let _ = client.update_partial(DOTS_X, y - 12, 180, 24);
    }
}

fn handle_drawer_tap(x: i32, y: i32, book: &mut Book, drawer_scroll: i32) -> bool {
    if x >= DRAWER_W {
        return true;
    }
    if y < DRAWER_HDR_H {
        return x >= DRAWER_W - 110;
    }
    let items = book.nav_items();
    let idx = ((y - DRAWER_HDR_H + drawer_scroll) / CARD_H) as usize;
    if let Some(item) = items.get(idx) {
        match item.target {
            NavTarget::ScrollPage { page_idx, top_y } => {
                book.fade_mode = false;
                book.user_fade_ink.clear();
                book.cur = page_idx.min(book.pages.len().saturating_sub(1));
                let max_s = book.pages[book.cur].max_scroll();
                let want = (top_y - 56).max(0);
                book.page().scroll = want.min(max_s.max(want));
            }
            NavTarget::FadeEntry { fade_idx } => {
                book.fade_mode = true;
                book.user_fade_ink.clear();
                book.fade_scroll = 0;
                if let Some(fe) = book.fade_exchanges.get(fade_idx) {
                    book.fade_slate = fe.answer_strokes.clone();
                    let q_short: String = fe.meta.q_text.chars().take(42).collect();
                    book.fade_caption = if q_short.is_empty() {
                        format!("#{} {}", fe.meta.seq, fe.meta.title)
                    } else {
                        format!("#{} Q: {}", fe.meta.seq, q_short)
                    };
                }
            }
        }
        book.save();
        return true;
    }
    false
}

fn main() -> io::Result<()> {
    if std::env::args().any(|a| a == "--probe") {
        probe_inputs();
        return Ok(());
    }
    let key: i32 = std::env::var("QTFB_KEY")
        .ok()
        .and_then(|k| k.parse().ok())
        .ok_or_else(|| io::Error::new(io::ErrorKind::Other, "QTFB_KEY not set (start from AppLoad)"))?;
    let pause = Duration::from_millis(std::env::var("DIARY_PAUSE_MS").ok().and_then(|v| v.parse().ok()).unwrap_or(2800));
    let small = Psf2Font::parse(FONT).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
    let big = Psf2Font::parse(FONT_BIG).map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e))?;
    let mut client = QtfbClient::connect(key, qtfb::FBFMT_RMPPM_RGB565, PW as usize, PH as usize, 2)?;

    match std::env::var("DIARY_REFRESH").as_deref() {
        Ok("default") => {}
        Ok("fast") => drop(client.set_refresh_mode(qtfb::REFRESH_MODE_FAST)),
        _ => drop(client.set_refresh_mode(qtfb::REFRESH_MODE_UFAST)),
    }
    let mut pen = Pen::open();
    eprintln!("diary: pen read {}", if pen.is_some() { "directly" } else { "through AppLoad" });

    let mut book = Book::load();
    let mut hand = Hand { queue: VecDeque::new(), next: 0, budget: 0.0, speed: 2600.0 };
    let mut drawer_open = false;
    let mut drawer_scroll: i32 = 0;

    render(&mut client, &book, &hand, drawer_open, drawer_scroll, false, &small, &big);

    let out: Out = Arc::default();
    let (tx, rx): (Sender<Net>, Receiver<Net>) = channel();
    {
        let out = out.clone();
        std::thread::spawn(move || network(tx, out));
    }

    let mut said_down = false;
    let mut pending: Vec<Vec<i32>> = Vec::new();
    let mut cur: Option<Vec<i32>> = None;
    let mut last_pen = Instant::now() - Duration::from_secs(10);
    let mut outbox: Option<String> = None;
    let mut pending_fade_meta: Option<Exchange> = None;
    let mut reply_for_fade = false;
    let mut waiting: Option<(Instant, i32)> = None;
    let mut dots = 0;
    let mut msg_top: i32 = 0;
    let mut finger: Option<Finger> = None;
    let mut armed: Option<Instant> = None;
    let mut tick = Instant::now();
    let mut was_writing = false;
    let mut coloured = false;

    loop {
        let d = match wait_events(&client, pen.as_ref(), if hand.idle() { 60 } else { 8 }) {
            Ok(d) => d,
            Err(_) => break,
        };
        let mut dirty = Dirty::new();
        let mut bar_tap: Option<i32> = None;
        let mut drawer_tap: Option<(i32, i32)> = None;

        let mut strokes_in: Vec<PenEv> = pen.as_mut().map(|p| p.read()).unwrap_or_default();
        if pen.is_none() {
            for ev in &d.inputs {
                match ev.input_type {
                    qtfb::INPUT_PEN_PRESS => strokes_in.push(PenEv::Down(ev.x, ev.y)),
                    qtfb::INPUT_PEN_UPDATE => strokes_in.push(PenEv::Move(ev.x, ev.y)),
                    qtfb::INPUT_PEN_RELEASE => strokes_in.push(PenEv::Up),
                    _ => {}
                }
            }
        }

        for ev in strokes_in {
            let scroll = book.scroll();
            last_pen = Instant::now();
            match ev {
                PenEv::Down(x, y) if y >= FLOOR_Y => bar_tap = Some(x),
                PenEv::Down(x, y) if drawer_open => {
                    drawer_tap = Some((x, y));
                }
                PenEv::Down(x, y) => {
                    finger = None;
                    dot(client.framebuffer(), x, y, PEN_R, BLACK, &mut dirty);
                    cur = Some(vec![x, y + scroll]);
                }
                PenEv::Move(x, y) => {
                    if let Some(s) = cur.as_mut() {
                        let n = s.len();
                        let a = (s[n - 2], s[n - 1] - scroll);
                        line(client.framebuffer(), a, (x, y), PEN_R, BLACK, &mut dirty);
                        s.extend([x, y + scroll]);
                    }
                }
                PenEv::Up => {
                    if let Some(s) = cur.take() {
                        let stroke = Stroke {
                            color: BLACK,
                            r: PEN_R,
                            nib: 0,
                            pts: s.chunks_exact(2).map(|p| (p[0], p[1])).collect(),
                        };
                        let was_first_fade_stroke = book.fade_mode && book.user_fade_ink.is_empty();
                        if book.fade_mode {
                            book.user_fade_ink.push(stroke);
                        } else {
                            book.page().strokes.push(stroke);
                        }
                        pending.push(s);
                        if was_first_fade_stroke {
                            // Light up the Clear button as soon as ink touches a blank slate
                            refresh_bar(&mut client, &book, drawer_open, false, &small, &big);
                        }
                    }
                }
            }
        }

        for ev in d.inputs {
            let scroll = book.scroll();
            match ev.input_type {
                qtfb::INPUT_TOUCH_PRESS if ev.y >= FLOOR_Y => bar_tap = Some(ev.x),
                qtfb::INPUT_TOUCH_PRESS => {
                    if finger.is_none() && cur.is_none() && last_pen.elapsed() > Duration::from_millis(650) {
                        let in_drawer = drawer_open && ev.x < DRAWER_W;
                        finger = Some(Finger {
                            id: ev.dev_id,
                            start_x: ev.x,
                            start_y: ev.y,
                            start_scroll: if in_drawer { drawer_scroll } else { scroll },
                            in_drawer,
                            scrolling: false,
                            drawn: Instant::now(),
                        });
                    }
                }
                qtfb::INPUT_TOUCH_UPDATE | qtfb::INPUT_TOUCH_RELEASE => {
                    let Some(f) = finger.as_mut().filter(|f| f.id == ev.dev_id) else { continue };
                    let dy = ev.y - f.start_y;
                    let dx = ev.x - f.start_x;
                    if dy.abs() > SCROLL_START {
                        f.scrolling = true;
                    }
                    let release = ev.input_type == qtfb::INPUT_TOUCH_RELEASE;
                    if f.scrolling && (release || f.drawn.elapsed() > Duration::from_millis(180)) {
                        f.drawn = Instant::now();
                        if f.in_drawer {
                            let list_h = FLOOR_Y - DRAWER_HDR_H;
                            let max_ds = ((book.nav_items().len() as i32) * CARD_H - list_h).max(0);
                            let to = (f.start_scroll - dy).clamp(0, max_ds);
                            if to != drawer_scroll {
                                drawer_scroll = to;
                                render(&mut client, &book, &hand, drawer_open, drawer_scroll, armed.is_some(), &small, &big);
                                dirty = Dirty::new();
                            }
                        } else if !drawer_open {
                            let to = (f.start_scroll - dy).clamp(0, book.max_scroll().max(f.start_scroll));
                            if to != scroll {
                                book.set_scroll(to);
                                render(&mut client, &book, &hand, drawer_open, drawer_scroll, armed.is_some(), &small, &big);
                                dirty = Dirty::new();
                            }
                        }
                    } else if release && !f.scrolling && dx.abs() < SCROLL_START && drawer_open {
                        drawer_tap = Some((ev.x, ev.y));
                    }
                    if release {
                        finger = None;
                    }
                }
                _ => {}
            }
        }

        if let Some((dx, dy)) = drawer_tap {
            if handle_drawer_tap(dx, dy, &mut book, drawer_scroll) {
                drawer_open = false;
                pending.clear();
                armed = None;
                render(&mut client, &book, &hand, drawer_open, drawer_scroll, false, &small, &big);
                dirty = Dirty::new();
            }
        }

        if let Some(x) = bar_tap {
            let busy = outbox.is_some() || !hand.idle() || cur.is_some();
            let within = |r: (i32, i32)| x >= r.0 && x < r.1;
            if within(INDEX_BTN) {
                drawer_open = !drawer_open;
                if drawer_open {
                    drawer_scroll = 0;
                }
                armed = None;
                render(&mut client, &book, &hand, drawer_open, drawer_scroll, false, &small, &big);
                dirty = Dirty::new();
            } else if busy {
                // Keep mode and page stable while a reply is in flight or writing out
            } else if within(MODE_BTN) {
                drawer_open = false;
                pending.clear();
                book.user_fade_ink.clear();
                armed = None;
                book.fade_mode = !book.fade_mode;
                render(&mut client, &book, &hand, false, drawer_scroll, false, &small, &big);
                book.save();
                dirty = Dirty::new();
            } else if book.fade_mode {
                if within(F_CLEAR_BTN) {
                    drawer_open = false;
                    pending.clear();
                    let mut all_slate = book.fade_slate.clone();
                    all_slate.extend(book.user_fade_ink.drain(..));
                    if !all_slate.is_empty() || !book.fade_caption.is_empty() {
                        dissolve(&mut client, &all_slate, book.fade_scroll, false, 5);
                        book.fade_slate.clear();
                        book.fade_scroll = 0;
                        book.fade_caption.clear();
                        render(&mut client, &book, &hand, false, drawer_scroll, false, &small, &big);
                        book.save();
                        dirty = Dirty::new();
                    }
                }
            } else if within(S_WIPE_BTN) {
                if armed.take().is_some() {
                    drawer_open = false;
                    fade_wipe(&mut client);
                    let p = book.page();
                    p.strokes.clear();
                    p.exchanges.clear();
                    p.scroll = 0;
                    pending.clear();
                    render(&mut client, &book, &hand, false, drawer_scroll, false, &small, &big);
                    book.save();
                } else {
                    armed = Some(Instant::now());
                    refresh_bar(&mut client, &book, drawer_open, true, &small, &big);
                }
            } else if within(S_PAGE_BTN) {
                drawer_open = false;
                armed = None;
                let max_s = book.pages[book.cur].max_scroll();
                if max_s > 0 {
                    book.page().scroll = if book.scroll() + 80 >= max_s { 0 } else { max_s };
                    render(&mut client, &book, &hand, false, drawer_scroll, false, &small, &big);
                    book.save();
                }
            } else if within(S_PREV_BTN) || within(S_NEXT_BTN) {
                let before = book.cur;
                if within(S_PREV_BTN) && book.cur > 0 {
                    book.cur -= 1;
                } else if within(S_NEXT_BTN) && book.cur + 1 < book.pages.len() {
                    book.cur += 1;
                } else if within(S_NEXT_BTN) && !book.pages[book.cur].strokes.is_empty() {
                    book.pages.push(Page::default());
                    book.cur += 1;
                }
                if book.cur != before {
                    drawer_open = false;
                    pending.clear();
                    armed = None;
                    render(&mut client, &book, &hand, false, drawer_scroll, false, &small, &big);
                    book.save();
                }
            }
        }

        if armed.is_some_and(|t| t.elapsed() > Duration::from_secs(5)) {
            armed = None;
            refresh_bar(&mut client, &book, drawer_open, false, &small, &big);
        }

        while let Ok(m) = rx.try_recv() {
            match m {
                Net::Up => {
                    if said_down {
                        status(&mut client, &small, !book.fade_mode, book.scroll(), "");
                        said_down = false;
                    }
                    if let Some(line) = &outbox {
                        send_line(&out, line);
                    }
                }
                Net::Down => {
                    if (outbox.is_some() || !pending.is_empty()) && !said_down {
                        status(&mut client, &small, !book.fade_mode, book.scroll(), "The diary can't reach the Mac. Still trying...");
                        said_down = true;
                    }
                }
                Net::Reply(v) => {
                    outbox = None;
                    if let Some((_, y)) = waiting.take() {
                        let scroll = book.scroll();
                        erase_dots(&mut client, y - scroll, scroll, !book.fade_mode);
                    }
                    if drawer_open {
                        drawer_open = false;
                    }
                    hand.queue = parse_strokes(&v);
                    coloured = hand.queue.iter().any(|s| s.color != BLACK && s.color != 0x94d5);
                    hand.next = 0;
                    hand.budget = 0.0;
                    hand.speed = v["speed"].as_f64().unwrap_or(2600.0) as f32;

                    let bottom = v["bottom"].as_i64().unwrap_or(0) as i32;
                    let reply_top = v["reply_top"].as_i64().unwrap_or((msg_top + 60) as i64) as i32;

                    let ex_meta = v.get("exchange").map(|ex| {
                        let next_seq = ex["seq"].as_i64().unwrap_or((book.total_exchanges() + 1) as i64) as i32;
                        Exchange {
                            id: ex["id"].as_str().unwrap_or("").to_string(),
                            seq: next_seq,
                            ts: ex["ts"].as_str().unwrap_or("").to_string(),
                            title: ex["title"].as_str().unwrap_or("Note").to_string(),
                            q_text: ex["q_text"].as_str().unwrap_or("").to_string(),
                            a_text: ex["a_text"].as_str().unwrap_or("").to_string(),
                            top_y: msg_top,
                            reply_y: reply_top,
                            bottom_y: bottom,
                        }
                    });

                    if reply_for_fade {
                        book.fade_slate.clear();
                        book.fade_scroll = 0;
                        book.fade_caption.clear();
                        pending_fade_meta = ex_meta;
                    } else if let Some(ex) = ex_meta {
                        book.page().exchanges.push(ex);
                        let scroll = book.scroll();
                        if bottom - scroll > FLOOR_Y - 60 {
                            let to = (msg_top - 56).max(scroll);
                            if to != scroll {
                                book.page().scroll = to;
                            }
                        }
                    }

                    render(&mut client, &book, &hand, false, drawer_scroll, armed.is_some(), &small, &big);
                    book.save();
                    tick = Instant::now();
                }
            }
        }

        // Send the message once the pen has rested.
        if !pending.is_empty() && cur.is_none() && outbox.is_none() && hand.idle() && !drawer_open && last_pen.elapsed() > pause {
            let ys = || pending.iter().flat_map(|s| s.chunks(2).map(|p| p[1]));
            let bottom = ys().max().unwrap_or(0);
            msg_top = ys().min().unwrap_or(0);
            reply_for_fade = book.fade_mode;

            let line = if book.fade_mode {
                // Dissolve the user's question AND any prior AI answer on screen, making way for the new answer!
                let mut to_dissolve = book.fade_slate.clone();
                to_dissolve.extend(book.user_fade_ink.drain(..));
                dissolve(&mut client, &to_dissolve, book.fade_scroll, false, 6);
                book.fade_slate.clear();
                book.fade_scroll = 0;
                book.fade_caption.clear();
                render(&mut client, &book, &hand, false, drawer_scroll, false, &small, &big);
                dirty = Dirty::new();

                serde_json::json!({
                    "strokes": pending,
                    "fade": true,
                    "endless": false,
                    "at": 80,
                    "page": 0,
                    "pages_total": book.pages.len(),
                })
                .to_string()
            } else {
                let total_strokes = book.pages[book.cur].strokes.len();
                let prior_count = total_strokes.saturating_sub(pending.len());
                let prior_strokes: Vec<serde_json::Value> = book.pages[book.cur].strokes[..prior_count]
                    .iter()
                    .map(|s| s.to_json())
                    .collect();
                serde_json::json!({
                    "strokes": pending,
                    "fade": false,
                    "endless": true,
                    "page": book.cur,
                    "pages_total": book.pages.len(),
                    "page_strokes": prior_strokes,
                })
                .to_string()
            };

            pending.clear();
            if !send_line(&out, &line) && !said_down {
                status(&mut client, &small, !book.fade_mode, book.scroll(), "The diary can't reach the Mac. Still trying...");
                said_down = true;
            }
            outbox = Some(line);
            let dots_y = if book.fade_mode {
                138
            } else {
                let rule = RULE0 + ((bottom + 50 - RULE0).max(0) / RULE_GAP + 1) * RULE_GAP;
                rule - 18
            };
            waiting = Some((Instant::now(), dots_y));
            dots = 0;
            book.save();
        }

        // Three slow dots while the answer is on its way.
        if let Some((since, y)) = waiting {
            if !drawer_open {
                let want = (since.elapsed().as_millis() / 450) as i32;
                if want > dots {
                    dots = want;
                    let k = (dots - 1) % 4;
                    let sy = y - book.scroll();
                    if k == 3 {
                        erase_dots(&mut client, sy, book.scroll(), !book.fade_mode);
                    } else if sy - 12 >= 0 && sy + 12 < FLOOR_Y {
                        dot(client.framebuffer(), DOTS_X + 20 + k * 46, sy, 5, BLACK, &mut dirty);
                    }
                }
            }
        }

        let now = Instant::now();
        if !hand.idle() {
            was_writing = true;
            let dt = now.duration_since(tick).as_secs_f32().min(0.05);
            let scroll = book.scroll();
            let stepped_off = if reply_for_fade {
                hand.step(dt, client.framebuffer(), scroll, &mut book.fade_slate, &mut dirty)
            } else {
                hand.step(dt, client.framebuffer(), scroll, &mut book.page().strokes, &mut dirty)
            };
            if stepped_off {
                let next_scroll = scroll + PH / 2;
                book.set_scroll(next_scroll);
                render(&mut client, &book, &hand, drawer_open, drawer_scroll, armed.is_some(), &small, &big);
                dirty = Dirty::new();
            }
        } else if was_writing {
            was_writing = false;
            if reply_for_fade {
                if let Some(meta) = pending_fade_meta.take() {
                    book.fade_exchanges.push(FadeExchange {
                        meta,
                        answer_strokes: book.fade_slate.clone(),
                    });
                }
            }
            draw_scrollbar(client.framebuffer(), book.scroll(), book.max_scroll());
            let _ = client.update_partial(PW - 12, 0, 12, FLOOR_Y);
            refresh_bar(&mut client, &book, drawer_open, armed.is_some(), &small, &big);
            book.save();
            if coloured {
                let _ = client.request_full_refresh();
            }
        }
        tick = now;
        dirty.flush(&client);
    }
    book.save();
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wrap_lines_truncates_and_wraps_cleanly() {
        let lines = wrap_lines("Q: What sessions are running right now on the Mac Studio?", 26, 2);
        assert_eq!(lines.len(), 2);
        assert!(lines[0].len() <= 26);
        assert!(lines[1].len() <= 26);
        assert!(lines[1].ends_with("..."));
    }

    #[test]
    fn drawer_merges_scroll_and_fade_exchanges_and_recalls_fade_slate() {
        let fade_stroke = Stroke { color: BLACK, r: 2, nib: 4, pts: vec![(90, 110), (260, 115)] };
        let mut book = Book {
            pages: vec![Page {
                scroll: 0,
                strokes: vec![Stroke { color: BLACK, r: 2, nib: 0, pts: vec![(120, 1800), (300, 2400)] }],
                exchanges: vec![Exchange {
                    id: "1".into(),
                    seq: 1,
                    ts: "18:10".into(),
                    title: "Scroll ask".into(),
                    q_text: "Hello".into(),
                    a_text: "Hi on scroll".into(),
                    top_y: 1800,
                    reply_y: 1900,
                    bottom_y: 2400,
                }],
            }],
            cur: 0,
            fade_mode: false,
            fade_exchanges: vec![FadeExchange {
                meta: Exchange {
                    id: "2".into(),
                    seq: 2,
                    ts: "19:05".into(),
                    title: "Fade ask".into(),
                    q_text: "Write over test?".into(),
                    a_text: "Faded and answered".into(),
                    top_y: 420,
                    reply_y: 92,
                    bottom_y: 240,
                },
                answer_strokes: vec![fade_stroke],
            }],
            fade_slate: Vec::new(),
            fade_scroll: 0,
            fade_caption: String::new(),
            user_fade_ink: Vec::new(),
        };

        let nav = book.nav_items();
        assert_eq!(nav.len(), 2);
        assert_eq!(nav[0].seq, 2);
        assert_eq!(nav[0].badge_loc, "Fade");
        assert_eq!(nav[1].seq, 1);
        assert_eq!(nav[1].badge_loc, "P1");

        // Tap card 0 (Fade entry): switches into Fade mode and recalls answer_strokes onto fade_slate
        assert!(handle_drawer_tap(200, DRAWER_HDR_H + 40, &mut book, 0));
        assert!(book.fade_mode);
        assert_eq!(book.fade_slate.len(), 1);
        assert!(book.fade_caption.contains("#2 Q: Write over test?"));

        // Tap card 1 (Scroll page entry): switches back to Scroll mode at top_y - 56
        assert!(handle_drawer_tap(200, DRAWER_HDR_H + CARD_H + 40, &mut book, 0));
        assert!(!book.fade_mode);
        assert_eq!(book.cur, 0);
        assert_eq!(book.scroll(), 1800 - 56);
    }
}
