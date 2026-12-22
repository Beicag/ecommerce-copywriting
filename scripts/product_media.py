"""Optional local assistant for public product pages. Python 3.10+, standard library."""

import argparse
import http.client
import ipaddress
import json
import re
import socket
import ssl
import sys
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

TYPES = {
    "image/png": ("png", b"\x89PNG\r\n\x1a\n"),
    "image/jpeg": ("jpg", b"\xff\xd8\xff"),
    "image/webp": ("webp", b"RIFF"),
}
LIMIT = 12 * 1024 * 1024


def validate(url):
    if (
        not isinstance(url, str)
        or len(url) > 4096
        or re.search(r"[\s\\\x00-\x1f\x7f]", url)
    ):
        raise ValueError("请提供规范的公开链接。")
    p = urlsplit(url)
    h = p.hostname or ""
    if (
        p.scheme != "https"
        or p.port not in (None, 443)
        or p.username is not None
        or not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", h)
        or h.endswith(
            (
                ".internal",
                ".local",
                ".localhost",
                ".lan",
                ".arpa",
                ".test",
                ".invalid",
                ".home",
            )
        )
    ):
        raise ValueError("只接受不含凭据的标准公网 HTTPS 域名。")
    if p.fragment.startswith(("/", "!")):
        raise ValueError("动态路由需要在浏览器中打开。")
    if re.search(
        "token|auth|cookie|signature|session|chatid|userid|phone|ticket|key=|credential",
        unquote(p.query),
        re.I,
    ):
        raise ValueError("请改用不含授权或个人参数的公开链接。")
    return p


def fetch(url, is_image=False):
    p = validate(url)
    h = p.hostname
    ips = [
        ipaddress.ip_address(i[4][0])
        for i in socket.getaddrinfo(h, 443, type=socket.SOCK_STREAM)
    ]
    if not ips:
        raise ValueError("无法解析域名。")
    synth = (ipaddress.ip_network("198.18.0.0/15"), ipaddress.ip_network("2001:2::/48"))
    via_proxy = all(any(ip in group for group in synth) for ip in ips)
    if via_proxy:
        # Desktop proxies can expose only synthetic DNS. Never connect to those addresses directly.
        proxy = urlsplit(urllib.request.getproxies().get("https", ""))
        if (
            proxy.scheme != "http"
            or proxy.hostname not in ("localhost", "127.0.0.1", "::1")
            or not proxy.port
            or proxy.username is not None
            or urllib.request.proxy_bypass(h)
        ):
            raise ValueError("当前网络需使用浏览器核对原图。")
        c = http.client.HTTPSConnection(proxy.hostname, proxy.port, timeout=15)
        c.set_tunnel(h, 443)
    else:
        if any(not ip.is_global or ip.is_multicast or ip.is_reserved for ip in ips):
            raise ValueError("仅允许公网地址。")
        c = http.client.HTTPSConnection(h, timeout=15)
        with socket.create_connection((str(ips[0]), 443), timeout=15) as sock:
            c.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=h)
    try:
        path = quote(
            (p.path or "/") + ("?" + p.query if p.query else ""), safe="/?:%=&+,;~-._"
        )
        c.request(
            "GET",
            path,
            headers={
                "Accept": ",".join(TYPES) if is_image else "text/html",
                "Accept-Language": "zh-CN",
                "User-Agent": "ProductMedia/1.0",
            },
        )
        r = c.getresponse()
        if r.status != 200:
            raise ValueError(f"HTTP {r.status}。不跟随跳转，请在浏览器中核实。")
        mime = r.headers.get_content_type()
        if mime not in (TYPES if is_image else ["text/html"]):
            raise ValueError("响应类型不受支持。")
        cap = LIMIT if is_image else 4 * 1024 * 1024
        data = r.read(cap + 1)
        if not data or len(data) > cap:
            raise ValueError("文件为空或超出大小限制。")
        if not is_image:
            return data.decode(r.headers.get_content_charset() or "utf-8", "replace")
        ext, head = TYPES[mime]
        if not data.startswith(head) or (ext == "webp" and data[8:12] != b"WEBP"):
            raise ValueError("图片格式不匹配。")
        return ext, data
    finally:
        c.close()


class Parser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.candidates = []
        self.title = []
        self.in_title = False
        self.ld = None
        self.source_title = ""

    def add(self, source, val):
        if isinstance(val, list):
            for v in val:
                self.add(source, v)
        elif isinstance(val, dict):
            self.add(source, val.get("url") or val.get("contentUrl"))
        elif isinstance(val, str) and val.strip():
            self.candidates.append((source, val.strip()))

    def product(self, obj):
        if isinstance(obj, list):
            for v in obj:
                self.product(v)
        if not isinstance(obj, dict):
            return
        if "Product" in (
            obj.get("@type")
            if isinstance(obj.get("@type"), list)
            else [obj.get("@type")]
        ):
            self.add("Product.image", obj.get("image"))
        for k in ("@graph", "mainEntity"):
            if k in obj:
                self.product(obj[k])

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "title":
            self.in_title = True
        if tag == "script" and (a.get("type") or "").lower() == "application/ld+json":
            self.ld = []
        if tag == "meta":
            key = (a.get("property") or a.get("name") or "").lower()
            if key in (
                "og:image",
                "og:image:secure_url",
                "twitter:image",
                "twitter:image:src",
            ):
                self.add(key, a.get("content"))
            if key == "og:title":
                self.source_title = a.get("content") or ""
        if tag == "img" and a.get("itemprop") == "image":
            self.add("itemprop", a.get("src") or a.get("data-src"))

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data)
        if self.ld is not None:
            self.ld.append(data)

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag == "script" and self.ld is not None:
            try:
                self.product(json.loads("".join(self.ld)))
            except (ValueError, RecursionError):
                pass
            self.ld = None


def extract(html, base):
    p = Parser()
    p.feed(html)
    p.close()
    title = "".join(p.title).strip() or p.source_title
    if re.search(
        r"登录|频控|访问受限|滑块|安全验证|验证码|captcha|sign in|access denied",
        title,
        re.I,
    ):
        raise ValueError("页面要求登录或验证，停止读取。")
    options = {}
    # A site-wide share card can precede the SKU images in page order.
    priority = {"Product.image": 0, "itemprop": 1}
    for source, path in sorted(p.candidates, key=lambda item: priority.get(item[0], 2)):
        try:
            url = urljoin(base, path)
            validate(url)
        except ValueError:
            continue
        options.setdefault(url, source)
        if len(options) >= 12:
            break
    return {
        "status": "needs_visual_check" if options else "no_candidates",
        "title": title[:160],
        "candidates": [dict(source=src, url=u) for u, src in options.items()],
        "note": "候选需对照当前款式和可见主图。没有匹配项时改用浏览器或上传原图。",
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--page", help="公开详情页，列出候选图，不自动下载")
    mode.add_argument("--image", help="已确认是目标款的公开图片地址")
    ap.add_argument("--output-dir", type=Path, default=Path.cwd())
    args = ap.parse_args()
    if args.page:
        print(
            json.dumps(
                extract(fetch(args.page), args.page), ensure_ascii=False, indent=2
            )
        )
        return
    ext, data = fetch(args.image, True)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    path = args.output_dir / ("original." + ext)
    with path.open("xb") as f:
        f.write(data)
    print(path)


if __name__ == "__main__":
    try:
        main()
    except FileExistsError:
        sys.exit("目标文件已存在，请另选目录。")
    except ValueError as e:
        sys.exit(str(e))
    except (OSError, http.client.HTTPException, LookupError, RecursionError):
        sys.exit("网站、网络或文件读取失败，请核实访问权限或使用本地原图。")
