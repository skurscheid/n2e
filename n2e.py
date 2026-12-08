#!/usr/bin/env python3
"""n2e.py — webpage or newsletter email -> e-ink EPUB -> PocketBook.

  python n2e.py url https://www.wheresyoured.at/some-post/
  python n2e.py mail --criteria '(FROM "ed@wheresyoured.at" SINCE 01-Dec-2026)'
  python n2e.py mail --watch 900 --to /sync/dropbox --email-to you@pbsync.com

env: IMAP_HOST IMAP_PORT IMAP_USER IMAP_PASS  SMTP_HOST SMTP_PORT SMTP_USER SMTP_PASS PB_ADDRESS
deps: trafilatura lxml requests pillow
"""
import argparse, base64, hashlib, imaplib, io, json, os, re, shutil, smtplib, ssl, sys, time
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import urljoin

import requests, trafilatura
from lxml import html as LH

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
S = requests.Session()
S.headers.update(UA)

JUNK = re.compile(
    r"^(unsubscribe|manage (your )?(subscription|preferences|emails?)|update your (email )?preferences|"
    r"view (this )?(email|post|newsletter) in (your )?browser|read (it |this )?(online|on the web)|"
    r"share (this )?(post|email|newsletter)|leave a comment|listen to (this|the) (post|article)|"
    r"upgrade|become a (paid|founding) subscriber|you('| a)re a (free|paid) subscriber)", re.I)

CSS = """
html,body{margin:0;padding:0}
body{font-family:serif;line-height:1.5;text-align:left;hyphens:auto;-webkit-hyphens:auto}
p{margin:0 0 .7em;orphans:2;widows:2;text-indent:0}
h1{font-size:1.5em;line-height:1.25;margin:.2em 0 .7em;page-break-after:avoid}
h2,h3,h4{page-break-after:avoid;margin:1.1em 0 .4em;line-height:1.3}
img{max-width:100%!important;height:auto!important;page-break-inside:avoid}
figure{margin:1em 0}figcaption{font-size:.85em;color:#444}
blockquote{margin:1em 0;border-left:2px solid #999;padding-left:.8em;font-style:italic}
pre,code{font-family:monospace;font-size:.85em;white-space:pre-wrap;word-wrap:break-word}
table{width:100%;border-collapse:collapse}td,th{border:1px solid #bbb;padding:.3em}
hr{border:0;border-top:1px solid #bbb;margin:1.2em 0}
a{color:#000;text-decoration:none}sup{font-size:.7em}
"""

CONTAINER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------- extraction -------------------------------------------------------

def extract(html_text, url=None):
    md = trafilatura.extract_metadata(html_text, default_url=url)
    body = trafilatura.extract(html_text, url=url, output_format="html",
                               include_images=True, include_formatting=True,
                               include_links=True, favor_recall=True, deduplicate=True)
    if not body:
        raise SystemExit("extraction produced nothing")
    title = (md.title if md else None) or "Untitled"
    author = (md.author or md.sitename) if md else ""
    return title.strip(), (author or "").strip(), body


def tune(body_html, base_url):
    """Strip newsletter chrome, absolutise links, drop tracking pixels."""
    root = LH.fragment_fromstring(body_html, create_parent="div")

    for el in root.xpath(".//*[@style or @class or @width or @height or @align or @bgcolor "
                         "or @valign or @border or @cellpadding or @cellspacing or @dir]"):
        for a in ("style", "class", "width", "height", "align", "bgcolor", "valign",
                  "border", "cellpadding", "cellspacing", "dir"):
            el.attrib.pop(a, None)

    for img in root.xpath(".//img"):
        src = img.get("src") or ""
        ss = img.get("srcset") or ""
        if not src and ss:
            parts = [p.strip().split()[0] for p in ss.split(",") if p.strip()]
            src = parts[-1] if parts else ""
        if not src:
            img.drop_tree()
            continue
        img.set("src", urljoin(base_url, src) if base_url else src)
        for a in ("srcset", "sizes", "loading", "decoding"):
            img.attrib.pop(a, None)

    for a in root.xpath(".//a[@href]"):
        a.set("href", urljoin(base_url, a.get("href")))

    for el in root.xpath(".//p|.//div|.//span|.//td|.//a"):
        if el.getparent() is None:
            continue
        t = " ".join(el.text_content().split())
        if t and len(t) < 140 and JUNK.match(t) and not el.xpath(".//img"):
            el.drop_tree()

    return LH.tostring(root, encoding="unicode", method="xml")


# ---------- images -----------------------------------------------------------

def sniff(d):
    if d[:3] == b"\xff\xd8\xff":
        return "jpg", "image/jpeg"
    if d[:8] == b"\x89PNG\r\n\x1a\n":
        return "png", "image/png"
    if d[:6] in (b"GIF87a", b"GIF89a"):
        return "gif", "image/gif"
    return None, None


def shrink(data, max_w=1000):
    """Re-encode to JPEG capped at max_w (e-ink screens are ~758px wide)."""
    try:
        from PIL import Image
    except ImportError:
        ext, media = sniff(data)
        return ext, media, data
    try:
        im = Image.open(io.BytesIO(data))
        if im.width > max_w:
            im = im.resize((max_w, round(im.height * max_w / im.width)), Image.LANCZOS)
        im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85, optimize=True)
        return "jpg", "image/jpeg", buf.getvalue()
    except Exception:
        ext, media = sniff(data)
        return ext, media, data


# ---------- epub writer (no ebooklib) ----------------------------------------

def write_epub_file(path, title, author, body_xhtml, images, source_url=None, lang="en"):
    """Deterministic EPUB 3 writer. images = [(filename, media_type, bytes), ...]"""
    import uuid, zipfile
    from datetime import datetime, timezone
    from xml.sax.saxutils import escape

    path = Path(path).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)

    t, a = escape(title or "Untitled"), escape(author or "unknown")
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    src_tag = f"    <dc:source>{escape(source_url)}</dc:source>\n" if source_url else ""
    manifest_imgs = "".join(
        f'    <item id="img{i}" href="images/{n}" media-type="{m}"/>\n'
        for i, (n, m, _) in enumerate(images))

    opf = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="pub-id" xml:lang="{lang}">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="pub-id">urn:uuid:{uuid.uuid4()}</dc:identifier>
    <dc:title>{t}</dc:title>
    <dc:language>{lang}</dc:language>
    <dc:creator>{a}</dc:creator>
{src_tag}    <meta property="dcterms:modified">{modified}</meta>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="text" href="text.xhtml" media-type="application/xhtml+xml"/>
    <item id="css" href="style.css" media-type="text/css"/>
{manifest_imgs}  </manifest>
  <spine>
    <itemref idref="text"/>
  </spine>
</package>
"""

    nav = f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="{lang}">
<head><title>{t}</title></head>
<body><nav epub:type="toc"><h1>{t}</h1><ol><li><a href="text.xhtml">{t}</a></li></ol></nav></body>
</html>
"""

    chapter = f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="{lang}">
<head><title>{t}</title>
<link rel="stylesheet" type="text/css" href="style.css"/></head>
<body>{body_xhtml}</body>
</html>
"""

    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        mi = zipfile.ZipInfo("mimetype")          # must be entry #1, stored
        mi.compress_type = zipfile.ZIP_STORED
        z.writestr(mi, "application/epub+zip")
        z.writestr("META-INF/container.xml", CONTAINER_XML)
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/nav.xhtml", nav)
        z.writestr("OEBPS/text.xhtml", chapter)
        z.writestr("OEBPS/style.css", CSS)
        for name, _media, data in images:
            z.writestr(f"OEBPS/images/{name}", data)

    if path.stat().st_size == 0:
        raise RuntimeError(f"empty EPUB written: {path}")
    return path


def build_epub(title, author, body_html, out, source_url=None):
    root = LH.fragment_fromstring(body_html, create_parent="div")

    images, seen = [], set()
    for img in list(root.xpath(".//img")):
        src = img.get("src", "")
        if src.startswith("data:"):
            data = base64.b64decode(src.split(",", 1)[1])
        elif src.startswith(("http://", "https://")):
            try:
                data = S.get(src, headers={"Referer": source_url or src}, timeout=40).content
            except Exception as e:
                log("  img skipped:", src, e)
                img.drop_tree()
                continue
        else:
            img.drop_tree()
            continue

        ext, media, data = shrink(data)
        if not ext or not data:
            img.drop_tree()
            continue
        name = hashlib.sha1(src.encode()).hexdigest()[:12] + "." + ext
        img.set("src", "images/" + name)
        if name not in seen:
            seen.add(name)
            images.append((name, media, data))

    body_xhtml = LH.tostring(root, encoding="unicode", method="xml")
    return write_epub_file(out, title, author, body_xhtml, images, source_url)


# ---------- sources ----------------------------------------------------------

def from_url(url, outdir):
    r = S.get(url, timeout=45)
    r.raise_for_status()
    title, author, body = extract(r.text, url=url)
    return to_epub(title, author, body, url, outdir)


def imap_connect():
    host, port = os.environ["IMAP_HOST"], int(os.environ.get("IMAP_PORT", "993"))
    ctx = ssl._create_unverified_context()   # Bridge serves a self-signed cert
    M = imaplib.IMAP4_SSL(host, port, ssl_context=ctx) if port == 993 \
        else imaplib.IMAP4(host, port)
    if port != 993:
        M.starttls(ctx)
    M.login(os.environ["IMAP_USER"], os.environ["IMAP_PASS"])
    return M


def mail_batches(criteria, mailbox="INBOX", state="state/seen.json", limit=3):
    M = imap_connect()
    try:
        M.select(mailbox, readonly=True)
        _, data = M.uid("search", None, criteria)
        uids = data[0].split()[-limit:]
        seen = set(json.loads(Path(state).read_text())) if Path(state).exists() else set()
        for uid in uids:
            if uid.decode() in seen:
                continue
            _, parts = M.uid("fetch", uid, "(RFC822)")
            msg = message_from_bytes(parts[0][1])
            html = None
            for p in msg.walk():
                if p.get_content_type() == "text/html":
                    html = p.get_payload(decode=True).decode(
                        p.get_content_charset() or "utf-8", "replace")
                    break
            if not html:
                continue
            subj = str(make_header(decode_header(msg.get("Subject", "")))) or "Newsletter"
            yield subj, html
            seen.add(uid.decode())      # only after the consumer succeeded
    finally:
        try:
            M.logout()
        except Exception:
            pass
        uids_done = locals().get("seen", set())
        Path(state).parent.mkdir(parents=True, exist_ok=True)
        Path(state).write_text(json.dumps(sorted(uids_done)))


def from_mail(subj, html, outdir):
    title, author, body = extract(html)
    title = subj if title in ("", "Untitled") else title
    return to_epub(title, author, body, None, outdir)


def to_epub(title, author, body, url, outdir):
    outdir = Path(outdir).expanduser().resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-")[:60] or "newsletter"
    out = outdir / f"{stem}.epub"
    build_epub(title, author, tune(body, url), out, url)
    shutil.copy2(out, outdir / "latest.epub")     # stable name for --serve / sync
    log(f"  -> {out}  ({out.stat().st_size // 1024} KB)")
    return out


# ---------- delivery ---------------------------------------------------------

def deliver(path, to_dir=None, email_to=None):
    if to_dir:
        d = Path(to_dir).expanduser().resolve()
        d.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, d / path.name)
        log("  copied to", d)

    if email_to:
        host = os.environ.get("SMTP_HOST", "127.0.0.1")
        port = int(os.environ.get("SMTP_PORT", "1025"))
        ctx = ssl._create_unverified_context()
        s = smtplib.SMTP_SSL(host, port, context=ctx) if port == 465 \
            else smtplib.SMTP(host, port)
        if port != 465:
            s.ehlo()
            s.starttls(context=ctx)
            s.ehlo()
        s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        m = EmailMessage()
        m["From"] = os.environ["SMTP_USER"]
        m["To"] = email_to
        m["Subject"] = path.stem
        m.set_content("Sent by n2e.")
        m.add_attachment(path.read_bytes(), maintype="application",
                         subtype="epub+zip", filename=path.name)
        s.send_message(m)
        s.quit()
        log("  emailed to", email_to)


def serve(directory, port):
    import functools, http.server
    h = functools.partial(http.server.SimpleHTTPRequestHandler,
                          directory=str(Path(directory).resolve()))
    log(f"serving {directory} on http://0.0.0.0:{port}/latest.epub")
    http.server.ThreadingHTTPServer(("0.0.0.0", port), h).serve_forever()


# ---------- optional: Ghost magic-link login ---------------------------------

def ghost_login(site, email, out="state/cookies.json"):
    """Best effort: request a magic link, harvest it from the inbox, keep cookies.
    Only needed for archive posts — the emailed issue already has full text."""
    s = requests.Session()
    s.headers.update(UA)
    s.post(f"{site}/members/api/send-magic-link/",
           json={"email": email, "emailType": "signin", "labels": []}, timeout=30)
    for _ in range(30):
        for _subj, html in mail_batches('(FROM "ghost" TEXT "sign in")', limit=1):
            m = re.search(r'https?://[^"\'<>\s]*magiclink[^"\'<>\s]*', html)
            if m:
                s.get(m.group(0).replace("&amp;", "&"), allow_redirects=True, timeout=30)
                Path(out).parent.mkdir(parents=True, exist_ok=True)
                Path(out).write_text(json.dumps(s.cookies.get_dict()))
                return s.cookies.get_dict()
        time.sleep(10)
    raise SystemExit("no magic link arrived")


# ---------- cli --------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    u = sub.add_parser("url")
    u.add_argument("url")

    m = sub.add_parser("mail")
    m.add_argument("--mailbox", default="INBOX")
    m.add_argument("--criteria", default="(UNSEEN)")
    m.add_argument("--state", default="state/seen.json")
    m.add_argument("--limit", type=int, default=3)
    m.add_argument("--watch", type=int, default=0, help="poll every N seconds")

    for sp in (u, m):
        sp.add_argument("--out", default="out")
        sp.add_argument("--to", help="dir to copy EPUBs into (Dropbox/Cloud sync folder)")
        sp.add_argument("--email-to", default=os.environ.get("PB_ADDRESS"),
                        help="Send-to-PocketBook address xyz@pbsync.com")
        sp.add_argument("--serve", type=int, help="also serve --out on this port")

    a = ap.parse_args()

    def once():
        files = []
        if a.cmd == "url":
            files.append(from_url(a.url, a.out))
        else:
            for subj, html in mail_batches(a.criteria, a.mailbox, a.state, a.limit):
                files.append(from_mail(subj, html, a.out))
        for f in files:
            deliver(f, a.to, a.email_to)
        return files

    if a.cmd == "mail" and a.watch:
        while True:
            try:
                once()
            except Exception as e:
                log("cycle failed:", e)
            time.sleep(a.watch)
    else:
        once()

    if a.serve:
        serve(a.out, a.serve)


if __name__ == "__main__":
    main()

