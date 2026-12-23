#!/usr/bin/env python3
"""Fix, or stop, pages that load fonts or code from outside companies.
Rule: netsec/SOP-app-site-security-gate.md, Part 2, check 25. Canonical copy: netsec/tools/fix_outside.py.

  python3 fix_outside.py <public folder> [--skip FOLDER_NAME ...]

1. Google Fonts and shared code (cdnjs, jsDelivr, unpkg) in .html and .css files are copied into
   <public folder>/outside/ and the links are changed to the copies.
2. Then everything is searched again. Anything left (a failed download, a link inside a script,
   a code module, a wrong fingerprint) stops the publish: exit 1, the live site stays as it is.
3. Fixes are listed in outside/report.json and in the build log. In a Netlify build only the published
   copy changes, so run this once on the source folder too. Then the report is not made again.
All or nothing: no page is written unless every link could be fixed."""
import base64, hashlib, html, json, os, pathlib, re, sys, time, urllib.request
from urllib.parse import urljoin, urlparse
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
FONT = {"fonts.googleapis.com"}; FILES = {"fonts.gstatic.com"}
CODE = {"cdnjs.cloudflare.com", "cdn.jsdelivr.net", "unpkg.com"}
KNOWN = FONT | FILES | CODE
BANNED = re.compile(r"fonts\.googleapis\.com|fonts\.gstatic\.com|cdnjs\.cloudflare\.com|cdn\.jsdelivr\.net|unpkg\.com|logo\.clearbit\.com", re.I)
MAX = 8_000_000
class Stop(Exception): pass
def host(u): return (urlparse(u).hostname or "").lower()
cache = {}
def get(u):
    if u.startswith("//"): u = "https:" + u
    if u.startswith("http://"): u = "https://" + u[7:]
    if u in cache: return cache[u]
    if host(u) not in KNOWN: raise Stop(f"{u} is not on the list of companies this tool may copy from")
    err = None
    for i in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": UA}), timeout=25) as r:
                b = r.read(MAX + 1)
                if len(b) > MAX: raise Stop(f"{u} is too big to copy")
                if not b: raise OSError("empty answer")
                if host(r.geturl()) not in KNOWN: raise Stop(f"{u} moved to {host(r.geturl())}")
                cache[u] = (b, r.geturl(), (r.headers.get("Content-Type") or "").lower(), r.headers.get("x-jsd-version") or ""); return cache[u]
        except Stop: raise
        except Exception as e: err = e; time.sleep(1.5 * (i + 1))
    raise Stop(f"could not download {u} ({err})")
new, fixes = {}, []
def save(b, url, ext):
    stem = re.sub(r"[^a-z0-9.]+", "-", pathlib.PurePosixPath(urlparse(url).path).stem.lower()).strip("-.")[:40] or "file"
    n = f"{stem}-{hashlib.sha256(b).hexdigest()[:10]}{ext}"; new[n] = b; return "/outside/" + n
def css_text(t, base, depth=0):
    """Copy every outside file that a style sheet uses. base = its own address, or None for our own css."""
    if depth > 3: raise Stop("style sheets are nested too deep")
    def imp(m):
        u = m[1] or m[2]; full = urljoin(base, u) if base else ("https:" + u if u.startswith("//") else u)
        return f'@import url("{sheet(full, depth + 1)}")' if host(full) in KNOWN else m[0]
    t = re.sub(r"@import\s+(?:url\(\s*['\"]?([^'\")]+)['\"]?\s*\)|['\"]([^'\"]+)['\"])", imp, t)
    def url(m):
        u = m[2].strip()
        if u.startswith(("data:", "#", "/outside/")): return m[0]
        full, _, frag = (urljoin(base, u) if base else ("https:" + u if u.startswith("//") else u)).partition("#")
        if host(full) not in KNOWN:
            if base: raise Stop(f"{base} uses a file from {host(full)}")
            return m[0]
        b, final, ct, _ = get(full)
        if "html" in ct: raise Stop(f"{full} answered with a web page, not a file")
        ext = re.search(r"\.[a-z0-9]{2,5}$", urlparse(final).path.lower())
        if not ext or ext[0] not in (".woff2", ".woff", ".ttf", ".otf", ".eot", ".svg", ".png", ".gif", ".jpg", ".jpeg", ".webp", ".cur"): raise Stop(f"{full} is not a font or a picture")
        return f"url({m[1]}{save(b, final, ext[0])}{'#' + frag if frag else ''}{m[1]})"
    return re.sub(r"url\(\s*(['\"]?)([^'\")]+)\1\s*\)", url, t)
def sheet(u, depth=0, sri=None):
    b, final, ct, _ = get(u)
    if "css" not in ct: raise Stop(f"{u} did not answer with a style sheet")
    fingerprint(b, sri, u)
    return save(css_text(b.decode("utf8"), final, depth).encode(), final if host(u) not in FONT else "https://x/fonts.css", ".css")
def fingerprint(b, sri, u):
    if not sri: return
    best = [s for a in ("sha512", "sha384", "sha256") for s in sri.split() if s.startswith(a + "-")]
    if not best: raise Stop(f"{u} has a fingerprint this tool cannot read")
    alg = best[0].split("-")[0]; have = f"{alg}-{base64.b64encode(hashlib.new(alg, b).digest()).decode()}"
    if have not in [s.split("?")[0] for s in best if s.startswith(alg)]: raise Stop(f"{u} does not match its fingerprint, do not trust it")
def script(u, sri):
    b, final, ct, v = get(u); t = b.decode("utf8", "replace")
    if "javascript" not in ct and "ecmascript" not in ct: raise Stop(f"{u} did not answer with a script")
    if re.search(r"(?:^|[;}\n])\s*(?:import\s*[\w{*\"']|export\s*[{*]|export\s+(?:default|const|function|class)\b)", t): raise Stop(f"{u} is a code module that can load more files")
    if BANNED.search(t): raise Stop(f"{u} itself loads from an outside company")
    fingerprint(b, sri, u); return save(b, final, ".js"), final, v
ATTR = r"""\b%s\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))"""
def attr(tag, name):
    m = re.search(r"(?<![\w-])" + ATTR[2:] % name, tag, re.I); return html.unescape(next(g for g in m.groups() if g is not None)) if m else None
def swap(tag, name, val): return re.sub(r"(?<![\w-])" + ATTR[2:] % name, lambda m: f'{name}="{val}"', tag, count=1, flags=re.I)
def drop(tag, *names):
    for n in names: tag = re.sub(r"\s+" + ATTR[2:] % n, "", tag, flags=re.I)
    return tag
def page(t, where):
    keep = []
    def hide(m): keep.append(m[0]); return f"\0{len(keep) - 1}\0"
    def link(m):
        tag = m[0]; u = attr(tag, "href") or ""; rel = (attr(tag, "rel") or "").lower().split(); h = host(u)
        if h not in KNOWN: return tag
        if {"preconnect", "dns-prefetch"} & set(rel): return ""
        if "preload" in rel and "stylesheet" not in rel and (attr(tag, "as") or "").lower() != "style": raise Stop(f"{where}: preload of {u}")
        if not {"stylesheet", "preload"} & set(rel): raise Stop(f"{where}: link to {u} is not a style sheet")
        new_u = sheet(u, sri=attr(tag, "integrity")); fixes.append({"page": where, "was": u, "now": new_u})
        return drop(swap(tag, "href", new_u), "integrity", "crossorigin")
    def scr(m):
        tag = m[1]; u = attr(tag, "src") or ""
        if host(u) not in KNOWN: return hide(m)
        if (attr(tag, "type") or "").lower() == "module": raise Stop(f"{where}: {u} is loaded as a module")
        new_u, final, v = script(u, attr(tag, "integrity")); fixes.append({"page": where, "was": u, "now": new_u, "version": v or final, "note": "code from another company, check it"})
        keep.append(drop(swap(tag, "src", new_u), "integrity", "crossorigin") + m[2]); return f"\0{len(keep) - 1}\0"
    def sty(m):
        c = css_text(m[2], None)
        if c != m[2]: fixes.append({"page": where, "was": "font or style link inside a style block", "now": "/outside/"})
        keep.append(m[1] + c + m[3]); return f"\0{len(keep) - 1}\0"
    t = re.sub(r"<!--.*?-->", hide, t, flags=re.S)
    t = re.sub(r"(<script\b[^>]*>)(.*?</script\s*>)", scr, t, flags=re.S | re.I)
    t = re.sub(r"(<style\b[^>]*>)(.*?)(</style\s*>)", sty, t, flags=re.S | re.I)
    t = re.sub(r"<link\b[^>]*>", link, t, flags=re.I)
    while "\0" in t: t = re.sub("\0(\\d+)\0", lambda m: keep[int(m[1])], t)
    return t
def main(a):
    skip = {"node_modules", ".git", ".netlify"}
    while "--skip" in a: i = a.index("--skip"); skip.add(a[i + 1]); del a[i:i + 2]
    root = pathlib.Path(a[0]).resolve(); me = pathlib.Path(__file__).resolve()
    files = [f for f in root.rglob("*") if f.is_file() and f.suffix.lower() in (".html", ".htm", ".css", ".js", ".mjs") and not f.name.startswith("._") and not skip & set(f.relative_to(root).parts[:-1])]
    if not files: raise Stop(f"no pages found in {root}")
    out = {}; bad = []
    for f in files:
        with open(f, encoding="utf8", newline="") as fh: t = fh.read()
        if not BANNED.search(t): continue
        rel = str(f.relative_to(root)); s = f.suffix.lower()
        try:
            n = page(t, rel) if s in (".html", ".htm") else css_text(t, None) if s == ".css" else t
            if s == ".css" and n != t: fixes.append({"page": rel, "was": "font or style link in a css file", "now": "/outside/"})
            left = BANNED.search(n)
            if left: raise Stop(f"{left[0]} is still there after the fix (line {n[:left.start()].count(chr(10)) + 1}); a person must look at it")
            out[f] = n
        except Stop as e: bad.append(f"{rel}: {e}")
    if bad: raise Stop("\n  ".join(["these could not be fixed:"] + bad))
    if out:
        d = root / "outside"; d.mkdir(exist_ok=True)
        for n, b in new.items(): (d / n).write_bytes(b)
        for f, t in out.items():
            with open(f, "w", encoding="utf8", newline="") as fh: fh.write(t)
        if os.environ.get("NETLIFY"): (d / "report.json").write_text(json.dumps({"fixed_at_publish": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()), "to_do": "run fix_outside.py on the source folder", "fixes": fixes}, indent=1))
        print(f"OUTSIDE CHECK: fixed {len(fixes)} link(s) in {len(out)} file(s), {len(new)} file(s) copied to /outside/"); [print("  ", x["page"], ":", x["was"], "->", x["now"], x.get("version", "")) for x in fixes]
    else: print(f"OUTSIDE CHECK: clean, {len(files)} files read")
    if os.environ.get("NETLIFY") and root in me.parents: me.unlink()  # do not publish this tool itself
if __name__ == "__main__":
    if len(sys.argv) < 2: sys.exit(__doc__)
    try: main(sys.argv[1:])
    except Stop as e: print("OUTSIDE CHECK: PUBLISH STOPPED,", e, file=sys.stderr); sys.exit(1)
