#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
教务处通知监控 jwc-monitor
------------------------------------------------------------------
纯 Python 标准库，零第三方依赖。抓取教务处的通知列表页，发现新条目后
通过 手机推送 / 邮件 / 桌面通知 提醒你，并可额外生成 RSS 订阅源。

常用命令：
    python monitor.py --probe https://jwc.XXX.edu.cn/tzgg.htm   # 探路：看看页面里有哪些链接
    python monitor.py --debug                                   # 抓一次，打印命中的条目
    python monitor.py                                           # 抓一次，有新的就推送
    python monitor.py --loop 1800                               # 常驻，每 30 分钟抓一次
    python monitor.py --test-notify                             # 测试推送通道是否配通
    python monitor.py --baseline                                # 把当前条目全部记为"已读"，不推送
    python monitor.py --reset                                   # 清空已读记录
"""

import argparse
import base64
import gzip
import hashlib
import hmac
import json
import os
import re
import smtplib
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from html.parser import HTMLParser
from xml.sax.saxutils import escape as xml_escape

try:  # Windows 控制台里中文/特殊字符不至于直接抛异常
    if not sys.stdout.isatty():  # 重定向到文件 / 计划任务 / CI 时统一用 UTF-8
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    else:
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
except Exception:
    pass

TZ = timezone(timedelta(hours=8))  # 北京时间（Python 3.9+ 自带 tzdata 时可换 ZoneInfo）
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
HERE = os.path.dirname(os.path.abspath(__file__))


# ============================================================== 基础工具

def now():
    return datetime.now(TZ)


def log(msg):
    print(f"[{now():%H:%M:%S}] {msg}", flush=True)


def resolve_path(p, default):
    p = p or default
    return p if os.path.isabs(p) else os.path.join(HERE, p)


def load_json(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def save_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def env_resolve(v):
    """配置里写 'env:JWC_BARK_KEY' 或 '${JWC_BARK_KEY}' 就能从环境变量取值，
    方便把密钥放进 GitHub Actions Secrets / 系统环境变量而不是明文写进文件。"""
    if not isinstance(v, str):
        return v
    m = re.fullmatch(r"env:([A-Za-z_][A-Za-z0-9_]*)", v.strip())
    if m:
        return os.environ.get(m.group(1), "")
    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
                  lambda m: os.environ.get(m.group(1), ""), v)


def deep_env(obj):
    if isinstance(obj, dict):
        return {k: deep_env(x) for k, x in obj.items()}
    if isinstance(obj, list):
        return [deep_env(x) for x in obj]
    return env_resolve(obj)


def deep_merge(base, override):
    """把 override 递归合并进 base（override 优先），用于本机私密配置覆盖。"""
    if not isinstance(base, dict) or not isinstance(override, dict):
        return override
    out = dict(base)
    for k, v in override.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path):
    """读配置：config.json 打底，若同目录有 config.local.json 则合并覆盖。

    这样可以把"能公开的模板"提交到 GitHub，把"真实密钥"只留在本机，
    或者反过来——云上用环境变量（env:XXX）注入。
    """
    cfg = load_json(path)
    local = os.path.join(os.path.dirname(os.path.abspath(path)), "config.local.json")
    if os.path.exists(local):
        try:
            cfg = deep_merge(cfg, load_json(local))
            log(f"已合并本机配置 {os.path.basename(local)}")
        except Exception as e:  # noqa: BLE001
            log(f"[!] config.local.json 读取失败，已忽略：{e}")
    return deep_env(cfg)


def _truncate_bytes(s, limit):
    b = s.encode("utf-8")
    if len(b) <= limit:
        return s
    return b[:max(0, limit - 20)].decode("utf-8", "ignore") + "\n……(已截断)"


# ============================================================== 抓取与解码

def http_get(url, timeout=25, retries=2, headers=None):
    hdrs = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "identity",
        "Connection": "close",
    }
    if headers:
        hdrs.update(headers)
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                final_url = resp.geturl()
                ctype = resp.headers.get("Content-Type", "")
                if raw[:2] == b"\x1f\x8b":  # 服务端硬塞 gzip
                    raw = gzip.decompress(raw)
                return decode_bytes(raw, ctype), final_url
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code} {e.reason}"
            if e.code in (403, 404, 410):
                break
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"抓取失败 {url} -> {last}")


def decode_bytes(raw, content_type=""):
    cands = []
    m = re.search(r"charset=['\"]?([\w\-]+)", content_type or "", re.I)
    if m:
        cands.append(m.group(1))
    m = re.search(rb"charset=['\"]?([\w\-]+)", raw[:4096], re.I)
    if m:
        cands.append(m.group(1).decode("ascii", "ignore"))
    cands += ["utf-8", "gb18030"]  # 国内高校站点大量是 GBK/GB2312，gb18030 是超集
    for enc in cands:
        enc = enc.lower().replace("gb2312", "gb18030").replace("gbk", "gb18030")
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


# ============================================================== HTML 解析

class LinkParser(HTMLParser):
    """把页面里所有 <a> 抽出来，保序。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.base = None
        self.links = []      # [(href, text, title_attr)]
        self._href = None
        self._title = None
        self._buf = []

    def _flush(self):
        if self._href is not None:
            self.links.append((self._href, "".join(self._buf), self._title or ""))
        self._href, self._title, self._buf = None, None, []

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if tag == "base" and d.get("href"):
            self.base = d["href"]
        elif tag == "a":
            self._flush()
            self._href = d.get("href") or ""
            self._title = d.get("title")
            self._buf = []

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_data(self, data):
        if self._href is not None:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag == "a":
            self._flush()

    def close(self):
        super().close()
        self._flush()


VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input",
             "link", "meta", "param", "source", "track", "wbr"}
SKIP_TEXT_TAGS = {"script", "style", "noscript"}


class Node:
    """极简 DOM 节点。children 里混放 Node 和 str（文本节点）。"""

    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag, attrs=None, parent=None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children = []
        self.parent = parent

    def text(self):
        out = []
        for c in self.children:
            if isinstance(c, Node):
                if c.tag in SKIP_TEXT_TAGS:
                    continue
                out.append(c.text())
            else:
                out.append(c)
        return "".join(out)

    def iter_nodes(self):
        for c in self.children:
            if isinstance(c, Node):
                yield c
                yield from c.iter_nodes()


class DomParser(HTMLParser):
    """把 HTML 解析成树，用于按 CSS 选择器精确取标题/日期。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#document")
        self.cur = self.root
        self.base = None

    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if tag == "base" and d.get("href"):
            self.base = d["href"]
        node = Node(tag, d, self.cur)
        self.cur.children.append(node)
        if tag not in VOID_TAGS:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        node = Node(tag, dict(attrs), self.cur)
        self.cur.children.append(node)

    def handle_endtag(self, tag):
        node = self.cur
        while node is not self.root and node.tag != tag:
            node = node.parent
        if node is not self.root:
            self.cur = node.parent

    def handle_data(self, data):
        self.cur.children.append(data)


# ============================================================== CSS 选择器

_CSS_COMPOUND = re.compile(
    r"(?P<tag>[A-Za-z][\w-]*)"
    r"|(?P<cls>\.[\w-]+)"
    r"|(?P<id>\#[\w-]+)"
    r"|(?P<attr>\[[^\]]*\])")


class Compound:
    __slots__ = ("tag", "id", "classes", "attrs")

    def __init__(self):
        self.tag = None
        self.id = None
        self.classes = []
        self.attrs = []       # [(name, op, value)]


def _parse_compound(tok):
    c = Compound()
    for m in _CSS_COMPOUND.finditer(tok):
        if m.group("tag"):
            c.tag = m.group("tag").lower()
        elif m.group("cls"):
            c.classes.append(m.group("cls")[1:])
        elif m.group("id"):
            c.id = m.group("id")[1:]
        else:
            body = m.group("attr")[1:-1]
            am = re.match(r"^([\w:-]+)\s*([~^$*|]?=)\s*(.*)$", body)
            if am:
                val = am.group(3).strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                c.attrs.append((am.group(1).lower(), am.group(2), val))
            else:
                c.attrs.append((body.strip().lower(), "exists", ""))
    return c


def _split_ws(s):
    out, buf, depth = [], "", 0
    for ch in s:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        if ch.isspace() and depth == 0:
            if buf:
                out.append(buf)
                buf = ""
        else:
            buf += ch
    if buf:
        out.append(buf)
    return out


def _parse_group(g):
    tokens = _split_ws(g.replace(">", " > "))
    parts, combinator = [], " "
    for t in tokens:
        if t == ">":
            combinator = ">"
            continue
        parts.append((combinator, _parse_compound(t)))
        combinator = " "
    return parts


def _match_compound(node, comp):
    if comp.tag and node.tag != comp.tag:
        return False
    if comp.id and node.attrs.get("id") != comp.id:
        return False
    if comp.classes:
        have = (node.attrs.get("class") or "").split()
        for want in comp.classes:
            if want not in have:
                return False
    for name, op, val in comp.attrs:
        if name not in node.attrs:
            return False
        av = node.attrs[name]
        if op == "=" and av != val:
            return False
        if op == "~=" and val not in av.split():
            return False
        if op == "*=" and val not in av:
            return False
        if op == "^=" and not av.startswith(val):
            return False
        if op == "$=" and not av.endswith(val):
            return False
    return True


def _match_chain(node, parts, idx):
    combinator, comp = parts[idx]
    if not _match_compound(node, comp):
        return False
    if idx == 0:
        return True
    prev_combinator = parts[idx - 1][0]
    if prev_combinator == ">":
        return node.parent is not None and _match_chain(node.parent, parts, idx - 1)
    p = node.parent
    while p is not None:
        if _match_chain(p, parts, idx - 1):
            return True
        p = p.parent
    return False


def css_select(root, selector):
    """支持 tag/.class/#id/[attr]、[attr=v]、[attr*=v] 与后代/子代组合子。"""
    hits = []
    for group in selector.split(","):
        group = group.strip()
        if not group:
            continue
        parts = _parse_group(group)
        if not parts:
            continue
        for node in root.iter_nodes():
            if _match_chain(node, parts, len(parts) - 1):
                hits.append(node)
    return hits


DATE_PATTERNS = [
    # 2026-12-03 / 2026/12/03 / 2026.12.3 / 2026年12月3日
    re.compile(r"(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})"),
    # /2026/1201/  这种 CMS 常见路径
    re.compile(r"/(20\d{2})/(\d{1,2})(\d{2})(?=[/_.\-]|$)"),
    # 20261201 紧跟在开头/分隔符后
    re.compile(r"(?<![\dA-Za-z])(20\d{2})(\d{2})(\d{2})(?![\dA-Za-z])"),
]
# 标题开头的日期，抽出来之后从标题里去掉，避免"2026-12-02 2026-12-02 关于…"
DATE_HEAD = re.compile(
    r"^[\s\[【(（]*"
    r"(?:20\d{2}\s*[-/.年]\s*\d{1,2}\s*[-/.月]\s*\d{1,2}\s*[日]?|20\d{6})"
    r"[\s\]】)）\-—–:：]*")
# 标题结尾的日期，很多 CMS 把日期直接拼在 <a> 里
DATE_TAIL = re.compile(r"[\s\-—|/]*20\d{2}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*\d{1,2}\s*$")
DASH_START = re.compile(r"^[\s\-—–·•>*\[\]()（）:：|,，.]+")


def clean_text(s):
    return re.sub(r"\s+", " ", s or "").strip()


def find_date(*texts):
    for s in texts:
        if not s:
            continue
        for pat in DATE_PATTERNS:
            m = pat.search(s)
            if m:
                y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
                if 2000 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31:
                    return f"{y:04d}-{mo:02d}-{d:02d}"
    return ""


def normalize_url(page_url, href, base=None):
    if not href:
        return ""
    href = href.strip()
    if href.startswith(("javascript:", "mailto:", "tel:", "#")):
        return ""
    if base:
        page_url = urllib.parse.urljoin(page_url, base)
    u = urllib.parse.urljoin(page_url, href)
    u, _ = urllib.parse.urldefrag(u)
    return u


# ============================================================== 单个信源

def fetch_source(src):
    """抓一个列表页（可能多页），返回条目列表。

    两种模式：
    1. 结构化模式（推荐，src 里有 'item' 配置时启用）：
       用 CSS 选择器分别取链接、标题、日期，标题和日期互不污染。
    2. 通用模式：把页面里所有 <a> 抽出来，靠正则过滤。

    分页：src.pages 里可以额外列出别的页地址（列表页第一页通常只放 9~20 条）。
    """
    pages = [src["url"]] + list(src.get("pages") or [])
    all_items, seen_url = [], set()
    for idx, page_url in enumerate(pages):
        try:
            if src.get("render_js"):
                html_text, final_url = fetch_js(page_url)
            else:
                html_text, final_url = http_get(
                    page_url, timeout=src.get("timeout", 25),
                    headers=src.get("headers"))
        except Exception as e:  # noqa: BLE001
            log(f"    抓取失败 {page_url} -> {e}")
            continue
        if src.get("item"):
            items = extract_structured(html_text, final_url, src)
        else:
            items = extract_links(html_text, final_url, src)
        for it in items:
            if it["url"] in seen_url:
                continue
            seen_url.add(it["url"])
            all_items.append(it)
        if idx == 0:
            log(f"    第 1 页抓到 {len(items)} 条")
        else:
            log(f"    附加页 {page_url} 抓到 {len(items)} 条")
    # 日期新的排前面；没日期的排后面
    all_items.sort(key=lambda x: (x.get("date") or "", x.get("title", "")),
                   reverse=True)
    return all_items[:src.get("max_items", 40)]


def extract_structured(html_text, page_url, src):
    """按 CSS 选择器提取：item 容器 → 里面找链接、标题、日期。

    容器的选择器既可以指向 <li> 这种"包含 <a> 的元素"，
    也可以直接指向标题元素本身（此时会向上回溯去找最近的 <a> 和日期）。
    """
    dom = DomParser()
    dom.feed(html_text)
    dom.close()
    base = dom.base

    item_sel = src["item"]
    link_sel = src.get("link", "a")
    title_sel = src.get("title")
    date_sel = src.get("date")

    items, seen_url, seen_title = [], set(), set()
    for node in css_select(dom.root, item_sel):
        # --- 标题 ---
        t = ""
        title_node = None
        if title_sel:
            for tn in css_select(node, title_sel):
                t = clean_text(tn.text())
                if t:
                    title_node = tn
                    break
        if not t:
            t = clean_text(node.text())

        # --- 链接：容器内的 <a>；找不到就向上回溯到最近的 <a> ---
        href = ""
        if node.tag == "a":
            href = node.attrs.get("href", "")
        if not href:
            for ln in css_select(node, link_sel):
                href = ln.attrs.get("href", "")
                if href:
                    break
        if not href:
            anc = node.parent
            while anc is not None:
                if anc.tag == "a" and anc.attrs.get("href"):
                    href = anc.attrs.get("href", "")
                    break
                anc = anc.parent
        u = normalize_url(page_url, href, base)
        if not u:
            continue

        # --- 日期：容器内的日期元素；找不到也向上回溯 ---
        date = ""
        if date_sel:
            for dn in css_select(node, date_sel):
                date = find_date(dn.text())
                if date:
                    break
        if not date:
            anc = title_node.parent if title_node is not None else node.parent
            while anc is not None:
                for dn in css_select(anc, date_sel or ".list_con_time"):
                    date = find_date(dn.text())
                    if date:
                        break
                if date:
                    break
                anc = anc.parent
        if not date:
            date = find_date(u)

        t = DASH_START.sub("", t)
        if not t:
            continue
        it = {"title": t, "url": u, "date": date,
              "source": src.get("name", "")}
        if not keep(it, src):
            continue
        if it["url"] in seen_url:
            continue
        if src.get("dedupe_by_title", True):
            key = re.sub(r"\s+", "", it["title"])
            if key in seen_title:
                continue
            seen_title.add(key)
        seen_url.add(it["url"])
        items.append(it)
        if len(items) >= src.get("max_items", 40):
            break
    return items


def extract_links(html_text, page_url, src):
    """通用模式：把页面里所有 <a> 抽出来。"""
    parser = LinkParser()
    parser.feed(html_text)
    parser.close()

    items, seen_url, seen_title = [], set(), set()
    for href, text, title_attr in parser.links:
        u = normalize_url(page_url, href, parser.base)
        if not u:
            continue
        t = clean_text(text) or clean_text(title_attr)
        t = DASH_START.sub("", t)
        if not t:
            continue
        date = find_date(t, u)
        trimmed = DASH_START.sub("", DATE_HEAD.sub("", t))
        trimmed = DATE_TAIL.sub("", trimmed).strip()
        if len(trimmed) >= 4:  # 标题不能砍成空/只剩一两个字
            t = trimmed
        it = {
            "title": t,
            "url": u,
            "date": date,
            "source": src.get("name", ""),
        }
        if not keep(it, src):
            continue
        if it["url"] in seen_url:
            continue
        if src.get("dedupe_by_title", True):
            key = re.sub(r"\s+", "", it["title"])
            if key in seen_title:
                continue
            seen_title.add(key)
        seen_url.add(it["url"])
        items.append(it)
        if len(items) >= src.get("max_items", 40):
            break
    return items


def keep(it, src):
    t, u = it["title"], it["url"]
    if len(t) < src.get("min_title_len", 6):
        return False
    for pat in src.get("href_include") or []:
        if not re.search(pat, u):
            return False
    for pat in src.get("href_exclude") or []:
        if re.search(pat, u):
            return False
    for pat in src.get("title_include") or []:
        if not re.search(pat, t):
            return False
    for pat in src.get("title_exclude") or []:
        if re.search(pat, t):
            return False
    return True


def fetch_js(url):
    """可选：给纯前端渲染的站点用。需要先 pip install playwright && playwright install chromium"""
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except ImportError as e:
        raise RuntimeError("该源需要 JS 渲染，请先安装 playwright（pip install playwright "
                           "&& playwright install chromium），或改用 changedetection.io") from e
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page(user_agent=UA)
        pg.goto(url, wait_until="networkidle", timeout=45000)
        html_text = pg.content()
        final = pg.url
        b.close()
    return html_text, final


# ============================================================== 消息组装

# 命中这些词的标题会被标成"重要"，在推送里加 ⭐ 前缀。
IMPORTANT_WORDS = ["考试", "选课", "成绩", "评教", "四六级", "四级", "六级",
                   "报名", "重修", "补考", "缓考", "学籍", "毕业", "学位",
                   "转专业", "休学", "复学", "退学", "征订", "教材", "奖学金",
                   "保研", "推免", "实习", "答辩", "缓考", "退费", "报到"]


def is_important(title, cfg=None):
    words = (cfg or {}).get("notify", {}).get("important_words") or IMPORTANT_WORDS
    return any(w in title for w in words)


def build_digest(groups, cfg):
    maxn = int(cfg.get("notify", {}).get("max_items_per_message", 8))
    total = sum(len(v) for _, v in groups)
    lines = [f"共 {total} 条新通知", ""]
    shown = 0
    for name, items in groups:
        if not items:
            continue
        if len(groups) > 1:
            lines.append(f"【{name}】")
        for it in items:
            shown += 1
            if shown > maxn:
                continue
            head = f"{it['date']} " if it.get("date") else ""
            star = "⭐ " if it.get("important") else ""
            lines.append(f"{shown}. {star}{head}{it['title']}")
            lines.append(f"   {it['url']}")
        lines.append("")
    if total > maxn:
        lines.append(f"……还有 {total - maxn} 条，完整列表见 RSS / 网页")
    return "\n".join(lines).strip()


def build_title(groups, cfg):
    total = sum(len(v) for _, v in groups)
    prefix = cfg.get("notify", {}).get("title_prefix", "教务处通知")
    hot = sum(1 for _, items in groups for it in items if it.get("important"))
    tail = f" · {hot} 条重要" if hot else ""
    return f"{prefix} · {total} 条更新{tail}"


# ============================================================== 推送通道

def _post_json(url, obj, timeout=20):
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _post_form(url, fields, timeout=20):
    data = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
                 "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _check(resp, name, ok_codes=(0, 200), err_fields=("code", "errcode", "StatusCode")):
    """检查推送接口返回码。很多接口 HTTP 200 但 body 里 code 是错误码，
    不校验就会把"token 无效"当成推送成功。"""
    if not resp:
        return
    try:
        obj = json.loads(resp)
    except (ValueError, TypeError):
        return  # 不是 JSON（比如纯文本 ok），当作成功
    if not isinstance(obj, dict):
        return
    if obj.get("ok") is True:          # Telegram
        return
    for f in err_fields:
        if f in obj:
            code = obj[f]
            try:
                code = int(code)
            except (TypeError, ValueError):
                return
            if code not in ok_codes:
                msg = obj.get("msg") or obj.get("message") or obj.get("errmsg") \
                    or obj.get("data") or ""
                raise RuntimeError(f"{name} 返回 {f}={code} {msg}".strip())


def push_serverchan(c, title, body):
    key = c["sendkey"]
    url = c.get("api") or f"https://sctapi.ftqq.com/{key}.send"
    resp = _post_form(url, {"title": title, "desp": body})
    _check(resp, "Server酱")
    return "Server酱"


PUSHPLUS_HINTS = {
    903: "token 不正确。回 pushplus.plus →「开发设置」重新复制（注意别带空格）",
    905: "账号未实名，PushPlus 从 2024-08 起必须实名才能发消息。"
         "去 pushplus.plus → 个人中心 → 实名认证（一次性 3.9 元）",
    999: "请求过于频繁，PushPlus 限制：实名后 1 分钟 5 次、相同内容 1 小时 3 条",
}


def push_pushplus(c, title, body):
    resp = _post_json("https://www.pushplus.plus/send", {
        "token": c["token"], "title": title, "content": body, "template": "txt"})
    # 先看有没有已知错误码，好给出能直接照做的提示
    try:
        code = int(json.loads(resp).get("code"))
    except (ValueError, TypeError, AttributeError):
        code = None
    if code is not None and code != 200 and code in PUSHPLUS_HINTS:
        raise RuntimeError(f"PushPlus 返回 {code}：{PUSHPLUS_HINTS[code]}")
    _check(resp, "PushPlus", ok_codes=(200,))
    return "PushPlus"


def push_bark(c, title, body):
    server = (c.get("server") or "https://api.day.app").rstrip("/")
    payload = {"device_key": c["device_key"], "title": title, "body": body,
               "group": c.get("group", "教务处")}
    if c.get("url"):
        payload["url"] = c["url"]
    resp = _post_json(server + "/push", payload)
    _check(resp, "Bark", ok_codes=(200,))
    return "Bark"


def push_telegram(c, title, body):
    text = _truncate_bytes(f"{title}\n\n{body}", 3800)
    resp = _post_json(f"https://api.telegram.org/bot{c['token']}/sendMessage", {
        "chat_id": c["chat_id"], "text": text,
        "disable_web_page_preview": True})
    try:
        obj = json.loads(resp)
        if not obj.get("ok"):
            raise RuntimeError(f"Telegram 返回 {obj.get('description') or obj}")
    except ValueError:
        pass
    return "Telegram"


def push_wecom(c, title, body):
    url = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={c['key']}"
    content = _truncate_bytes(f"{title}\n\n{body}", 1900)
    resp = _post_json(url, {"msgtype": "text", "text": {"content": content}})
    _check(resp, "企业微信", ok_codes=(0,))
    return "企业微信"


def push_dingtalk(c, title, body):
    url = c["webhook"]
    if c.get("secret"):
        ts = str(int(time.time() * 1000))
        sign_raw = f"{ts}\n{c['secret']}".encode("utf-8")
        sign = urllib.parse.quote_plus(base64.b64encode(
            hmac.new(c["secret"].encode("utf-8"), sign_raw, hashlib.sha256).digest()))
        url = f"{url}&timestamp={ts}&sign={sign}"
    content = _truncate_bytes(f"{title}\n\n{body}", 3500)
    resp = _post_json(url, {"msgtype": "text", "text": {"content": content}})
    _check(resp, "钉钉", ok_codes=(0,))
    return "钉钉"


def push_feishu(c, title, body):
    content = _truncate_bytes(f"{title}\n\n{body}", 3500)
    resp = _post_json(c["webhook"], {"msg_type": "text", "content": {"text": content}})
    _check(resp, "飞书", ok_codes=(0,))
    return "飞书"


def _decode_smtp_err(e):
    """smtplib 的报错里常是 GBK 字节，转成人能看的中文。"""
    parts = []
    for arg in getattr(e, "args", ()):
        if isinstance(arg, bytes):
            for enc in ("utf-8", "gb18030"):
                try:
                    parts.append(arg.decode(enc))
                    break
                except UnicodeDecodeError:
                    continue
        else:
            parts.append(str(arg))
    return " ".join(parts).strip()


def push_mail(c, title, body):
    host = c["smtp_host"]
    port = int(c.get("smtp_port", 465))
    user = c["user"]
    pwd = c["password"]
    to = c["to"] if isinstance(c["to"], list) else [c["to"]]

    msg = EmailMessage()
    msg["Subject"] = title
    msg["From"] = formataddr((c.get("from_name", "教务处通知"), user))
    msg["To"] = ", ".join(to)
    msg.set_content(body)

    if "@" not in user or "@" not in to[0]:
        raise RuntimeError("user / to 要填完整邮箱地址，例如 123456@qq.com，不能只填 QQ 号")
    if len(pwd) != 16 and host.endswith("qq.com"):
        raise RuntimeError(f"QQ 邮箱授权码应为 16 位，你填的是 {len(pwd)} 位，"
                           "可能误填了登录密码")

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=25,
                                  context=ssl.create_default_context()) as s:
                s.login(user, pwd)
                s.send_message(msg, to_addrs=to)
        else:
            with smtplib.SMTP(host, port, timeout=25) as s:
                s.starttls(context=ssl.create_default_context())
                s.login(user, pwd)
                s.send_message(msg, to_addrs=to)
    except smtplib.SMTPAuthenticationError as e:
        detail = _decode_smtp_err(e)
        raise RuntimeError(
            f"邮箱认证失败（{detail[:80]}）。常见原因："
            "① password 填成了登录密码而不是 16 位授权码；"
            "② 没在 设置→账号与安全 里开启 IMAP/SMTP 服务；"
            "③ 授权码已被重置") from e
    except smtplib.SMTPServerDisconnected as e:
        # QQ 邮箱在"账号不存在 / 未开启SMTP服务"时常直接掐断连接，不给错误码
        raise RuntimeError(
            "SMTP 服务器拒绝了连接（登录阶段被断开）。请确认："
            "① user 是不是写成了真实存在的完整邮箱地址；"
            "② 该邮箱是否已在 设置→账号与安全 里开启 IMAP/SMTP 服务") from e
    except smtplib.SMTPException as e:
        raise RuntimeError(f"邮件发送失败：{_decode_smtp_err(e)[:120]}") from e
    except (OSError, ssl.SSLError) as e:
        raise RuntimeError(
            f"连不上 {host}:{port}（{type(e).__name__}）。"
            "如果是公司/校园网，可能屏蔽了 465 端口，把 smtp_port 改成 587 再试") from e
    return "邮件"


def push_webhook(c, title, body):
    _post_json(c["url"], {"title": title, "body": body, "source": "jwc-monitor"})
    return "Webhook"


TOAST_PS = r"""
$ErrorActionPreference = 'Stop'
try {
  [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null
  [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType=WindowsRuntime] | Out-Null
  $x = New-Object Windows.Data.Xml.Dom.XmlDocument
  $x.LoadXml("<toast><visual><binding template='ToastGeneric'><text>{0}</text><text>{1}</text></binding></visual></toast>")
  $t = New-Object Windows.UI.Notifications.ToastNotification $x
  $app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
  [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show($t)
  "ok"
} catch { "toast-fail: " + $_.Exception.Message; exit 1 }
"""


class ChannelSkipped(Exception):
    """通道在当前环境下不适用（比如在 Linux 上弹 Windows 通知），跳过不算失败。"""


def push_desktop(c, title, body):
    """Windows 右下角气泡通知（无需安装任何东西）。"""
    if os.name != "nt":
        raise ChannelSkipped("桌面通知只支持 Windows")
    t = xml_escape(title or "")[:60]
    b = xml_escape((body or "").split("\n")[0])[:120]
    script = TOAST_PS.replace("{0}", t.replace('"', "''")).replace("{1}", b.replace('"', "''"))
    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    # PowerShell 输出可能是 GBK，用二进制模式接收再自己解码，避免 UnicodeDecodeError
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                        "-EncodedCommand", enc],
                       capture_output=True, timeout=40,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    out = (r.stdout or b"").decode("utf-8", "replace")
    err = (r.stderr or b"").decode("utf-8", "replace")
    if "ok" not in out:
        raise RuntimeError((out or err or "toast failed").strip()[:200])
    return "桌面通知"


CHANNELS = {
    "serverchan": push_serverchan,
    "pushplus": push_pushplus,
    "bark": push_bark,
    "telegram": push_telegram,
    "wecom": push_wecom,
    "dingtalk": push_dingtalk,
    "feishu": push_feishu,
    "mail": push_mail,
    "webhook": push_webhook,
    "desktop": push_desktop,
}


EXAMPLE_VALUES = {"xxx", "123456:abc-def", "your-token", "test",
                  "https://example.com/hook"}


def looks_like_placeholder(ch):
    """判断通道配置里是不是还留着示例/占位值，没真正填。

    真实密钥/令牌一定是 ASCII 字母数字，所以规则很简单：
    空值、含中文、或命中已知示例串，就是没填。
    """
    for field in ("token", "sendkey", "device_key", "key", "webhook",
                  "url", "user", "password", "chat_id"):
        v = ch.get(field)
        if not isinstance(v, str):
            continue
        s = v.strip()
        if not s:
            return f"{field} 为空"
        if any(ord(c) > 127 for c in s):        # 含中文 = 还是模板文字
            return f"{field} 还是示例文字"
        if s.lower() in EXAMPLE_VALUES:
            return f"{field} 还是示例值"
        if "xxx" in s.lower():
            return f"{field} 还是示例值"
        if "example.com" in s.lower():
            return f"{field} 还是示例地址"
    return ""


def notify(cfg, title, body, items=None):
    """逐个推送，收集成功/失败。"""
    channels = cfg.get("channels") or {}
    ok, errors, skipped = [], [], []
    for name, ch in channels.items():
        if not isinstance(ch, dict) or not ch.get("enabled", True):
            continue
        fn = CHANNELS.get(name)
        if not fn:
            errors.append(f"{name}: 未知通道")
            continue
        if name != "desktop":
            hint = looks_like_placeholder(ch)
            if hint:
                skipped.append(f"{name}（{hint}）")
                log(f"  跳过 {name}：{hint}，请先在 config.json 里填好")
                continue
        try:
            ok.append(fn(ch, title, body))
            log(f"  推送成功 -> {ok[-1]}")
        except ChannelSkipped as e:
            skipped.append(f"{name}（{e}）")
            log(f"  跳过 {name}：{e}")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {type(e).__name__}: {e}")
            log(f"  推送失败 -> {name}: {e}")
    if skipped:
        log("  [!] 有通道没配置好被跳过：" + "，".join(skipped))
    return ok, errors, skipped


# ============================================================== RSS 输出

def write_rss(path, cfg, state, limit=60):
    raw = sorted(state.get("items", []),
                 key=lambda x: (x.get("date") or "", x.get("seen_at") or ""),
                 reverse=True)
    items, got = [], set()
    for it in raw:  # 多分页信源可能重复收录同一条，这里按 URL 去重
        u = it.get("url", "")
        if u in got:
            continue
        got.add(u)
        items.append(it)
        if len(items) >= limit:
            break
    site = (cfg.get("sources") or [{}])[0].get("url", "")
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0"><channel>',
        f"<title>{xml_escape(cfg.get('feed_title', '教务处通知'))}</title>",
        f"<link>{xml_escape(site)}</link>",
        "<description>教务处通知自动抓取</description>",
        "<language>zh-CN</language>",
        f"<lastBuildDate>{now():%a, %d %b %Y %H:%M:%S} +0800</lastBuildDate>",
    ]
    for it in items:
        d = it.get("date") or (it.get("seen_at") or "")[:10]
        pub = f"{d}T08:00:00+08:00" if d else f"{now():%Y-%m-%dT%H:%M:%S}+08:00"
        parts += [
            "<item>",
            f"<title>{xml_escape(it.get('title', ''))}</title>",
            f"<link>{xml_escape(it.get('url', ''))}</link>",
            f"<guid isPermaLink=\"true\">{xml_escape(it.get('url', ''))}</guid>",
            f"<pubDate>{pub}</pubDate>",
            f"<description>{xml_escape(it.get('title', ''))}</description>",
            "</item>",
        ]
    parts += ["</channel></rss>"]
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(parts))
    log(f"  RSS 已写入 {path}（{len(items)} 条）")


# ============================================================== 主流程

def load_state(path):
    if not os.path.exists(path):
        return {"version": 1, "seen": {}, "items": [], "baseline": {}}
    try:
        st = load_json(path)
    except Exception as e:  # noqa: BLE001
        log(f"[!] state 读取失败，重建：{e}")
        return {"version": 1, "seen": {}, "items": [], "baseline": {}}
    st.setdefault("seen", {})
    st.setdefault("items", [])
    st.setdefault("baseline", {})
    return st


def run_once(cfg, opts):
    state_path = resolve_path(cfg.get("state_file"), "state.json")
    state = load_state(state_path)
    seen = state["seen"]
    new_groups, errors, fetched = [], [], 0
    # 同一篇文章常常同时出现在首页和栏目页，跨源按 URL 去重，避免重复推送
    reported = set()

    for src in cfg["sources"]:
        name = src.get("name") or src["url"]
        key = src.get("key") or src["url"]
        try:
            items = fetch_source(src)
            fetched += 1
            log(f"[{name}] 抓到 {len(items)} 条")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {e}")
            log(f"[{name}] 抓取失败: {e}")
            continue

        if opts.debug:
            for it in items[:30]:
                mark = "⭐" if is_important(it["title"], cfg) else " "
                print(f"    {it['date'] or '----------'} {mark} {it['title']}\n"
                      f"        {it['url']}")

        if key not in state["baseline"] and not cfg.get("notify_on_first_run", False):
            for it in items:
                seen[it["url"]] = {"t": now().isoformat(timespec="seconds"),
                                   "title": it["title"], "src": name}
                push_item(state, it)
                reported.add(it["url"])
            state["baseline"][key] = now().isoformat(timespec="seconds")
            log(f"[{name}] 首次运行，已建立基线（{len(items)} 条），本次不推送")
            continue

        fresh = [it for it in items
                 if it["url"] not in seen and it["url"] not in reported]
        if fresh:
            fresh.sort(key=lambda x: (x.get("date") or "", ), reverse=True)
            for it in fresh:
                it["important"] = is_important(it["title"], cfg)
                seen[it["url"]] = {"t": now().isoformat(timespec="seconds"),
                                   "title": it["title"], "src": name}
                push_item(state, it)
                reported.add(it["url"])
            new_groups.append((name, fresh))
            log(f"[{name}] 发现 {len(fresh)} 条新通知")
        else:
            log(f"[{name}] 无更新")

    # 给 state 瘦身
    if len(seen) > 800:
        keep = dict(sorted(seen.items(), key=lambda kv: kv[1].get("t", ""), reverse=True)[:600])
        state["seen"] = keep
    state["items"] = state["items"][-300:]
    state["last_run"] = now().isoformat(timespec="seconds")
    state["last_error"] = errors[0] if errors else ""
    save_json(state_path, state)

    rss_path = cfg.get("rss_out")
    if rss_path:
        write_rss(resolve_path(rss_path, "feed.xml"), cfg, state)

    if not new_groups:
        log("本轮没有新通知")
        return 0 if fetched else 2

    title = build_title(new_groups, cfg)
    body = build_digest(new_groups, cfg)
    print("-" * 60)
    print(title)
    print(body)
    print("-" * 60)

    if opts.no_push:
        log("--no-push：只打印，不推送")
        return 0

    ok, errs, skipped = notify(cfg, title, body)
    if ok:
        # 记下这次是通过哪些通道发出去的，方便事后核对"到底有没有发到手机"
        with open(os.path.join(HERE, "notifications.log"), "a", encoding="utf-8") as f:
            f.write(f"\n{'=' * 60}\n{now():%Y-%m-%d %H:%M:%S}  {title}\n"
                    f"推送通道：{'、'.join(ok)}\n{body}\n")
        return 0
    if errs:
        with open(os.path.join(HERE, "notifications.log"), "a", encoding="utf-8") as f:
            f.write(f"\n{'=' * 60}\n{now():%Y-%m-%d %H:%M:%S}  {title}\n"
                    f"推送失败：{'；'.join(errs)}\n{body}\n")
        log("[!] 所有推送通道都失败了（已记入 notifications.log）")
        return 2
    if skipped:
        log("[!] 通道都还没配好，本次只在本地打印")
        return 2
    log("[!] 没有启用任何推送通道（只在本地打印）。请编辑 config.json 的 channels")
    return 0


def push_item(state, it):
    entry = dict(it)
    entry["seen_at"] = now().isoformat(timespec="seconds")
    state["items"].append(entry)


def probe(url, cfg=None):
    """探路：打印页面里可能的通知条目，帮你定过滤规则。"""
    html_text, page_url = http_get(url)
    print(f"URL: {page_url}  页面长度 {len(html_text)}")

    # 如果配置里有同名 source，直接用它的选择器预览"结构化模式"的结果
    structured = None
    if cfg:
        for s in cfg.get("sources") or []:
            if s.get("url") == url and s.get("item"):
                structured = s
                break
    if structured:
        print(f"\n【结构化模式】item={structured['item']} "
              f"title={structured.get('title')} date={structured.get('date')}")
        try:
            items = extract_structured(html_text, page_url, structured)
            print(f"命中 {len(items)} 条：")
            for it in items[:30]:
                mark = "⭐" if is_important(it["title"], cfg) else " "
                print(f"  {it['date'] or '----------':<12} {mark} {it['title'][:60]}")
                print(f"  {'':<14}{it['url']}")
        except Exception as e:  # noqa: BLE001
            print(f"  结构化提取出错：{e}")

    parser = LinkParser()
    parser.feed(html_text)
    parser.close()
    print(f"\n【通用链接模式】页面里所有链接（不含导航过滤）")
    print(f"{'日期':<12} {'字符':<4} 标题 / 链接")
    print("-" * 100)
    n = 0
    for href, text, ta in parser.links:
        u = normalize_url(page_url, href, parser.base)
        t = clean_text(text) or clean_text(ta)
        t = DASH_START.sub("", t)
        if not u or not t:
            continue
        n += 1
        print(f"{find_date(t, u) or '-':<12} {len(t):<4} {t[:60]}")
        print(f"{'':<17}{u[:110]}")
        if n >= 25:
            break
    print("-" * 100)
    print(f"共解析 {len(parser.links)} 个链接，打印 {n} 个。")
    print("提示：结构化模式用 CSS 选择器（item/title/date）精确取标题和日期，")
    print("      是首选；通用模式靠 href_include / title_exclude / min_title_len 过滤。")


def test_notify(cfg):
    demo = [("学生专区", [
        {"title": "关于 2026-2027 学年第一学期期末考试安排的通知（测试）",
         "url": "https://jwc.cugb.edu.cn/c/2026-12-03/863658.shtml",
         "date": now().strftime("%Y-%m-%d"), "important": True},
        {"title": "关于开展本学期教学检查工作的通知（测试）",
         "url": "https://jwc.cugb.edu.cn/c/2026-12-03/863543.shtml",
         "date": now().strftime("%Y-%m-%d"), "important": False},
    ])]
    title = build_title(demo, cfg)
    body = build_digest(demo, cfg)
    print(title)
    print(body)
    print()
    ok, errs, skipped = notify(cfg, title, body)

    print()
    print("=" * 56)
    if ok:
        print(f"[OK] 已成功推送：{'、'.join(ok)}")
    if errs:
        print(f"[失败] {'；'.join(errs)}")
    if skipped:
        print(f"[未配置] {'；'.join(skipped)}")
    if not ok and not errs and not skipped:
        print("[!] 没启用任何通道，只在本地打印")

    # 除了桌面通知之外，至少还要有一个真正的手机/邮件通道成功，才算"配通了"
    remote = [x for x in ok if x != "桌面通知"]
    if remote:
        print(f"\n手机端已配通（{remote[0]}）—— 去手机上确认一下是否收到。")
        return 0
    if ok:
        print("\n目前只有桌面通知。要推到手机，请配好 mail（QQ 邮箱授权码）"
              "或 pushplus（微信），详见 手机推送设置.md。")
        return 2
    return 2


def main():
    ap = argparse.ArgumentParser(description="教务处通知监控")
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--loop", type=int, default=0, metavar="SECONDS", help="常驻模式，间隔秒数")
    ap.add_argument("--debug", action="store_true", help="打印抓到的条目，便于调过滤规则")
    ap.add_argument("--probe", metavar="URL", help="探路：直接看某个页面里的链接")
    ap.add_argument("--test-notify", action="store_true", help="发一条测试消息")
    ap.add_argument("--no-push", action="store_true", help="只打印不推送")
    ap.add_argument("--reset", action="store_true", help="清空已读记录与基线")
    ap.add_argument("--baseline", action="store_true", help="把当前全部条目记为已读后再退出")
    opts = ap.parse_args()

    cfg_path = resolve_path(opts.config, "config.json")
    cfg = None
    if os.path.exists(cfg_path):
        try:
            cfg = load_config(cfg_path)
        except Exception as e:  # noqa: BLE001
            print(f"[!] 配置文件读取失败（继续，但 probe 不会有结构化预览）：{e}")

    if opts.probe:
        probe(opts.probe, cfg)
        return 0

    if cfg is None:
        print(f"找不到配置文件：{cfg_path}")
        return 1

    if opts.reset:
        sp = resolve_path(cfg.get("state_file"), "state.json")
        if os.path.exists(sp):
            os.remove(sp)
        print(f"已清空 {sp}")
        if not opts.loop:
            return 0

    if opts.test_notify:
        return test_notify(cfg)

    if not cfg.get("sources"):
        print("config.json 里还没有配置 sources（教务处列表页地址）")
        return 1
    for s in cfg["sources"]:
        if "XXX" in s.get("url", "") or "example.com" in s.get("url", ""):
            print(f"[!] 请先把 sources 里的示例地址换成你学校教务处的真实列表页：{s['url']}")
            return 1

    if opts.baseline:
        sp = resolve_path(cfg.get("state_file"), "state.json")
        if os.path.exists(sp):
            os.remove(sp)
        opts.no_push = True
        log("重建基线：当前列表里的通知全部记为已读，不推送")
        return run_once(cfg, opts)

    if opts.loop and opts.loop > 0:
        log(f"常驻模式，每 {opts.loop} 秒抓取一次。Ctrl+C 退出。")
        while True:
            try:
                run_once(cfg, opts)
            except KeyboardInterrupt:
                raise
            except Exception as e:  # noqa: BLE001
                log(f"[!] 本轮异常：{type(e).__name__}: {e}")
            time.sleep(max(60, opts.loop))
    return run_once(cfg, opts)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已退出。")
        sys.exit(130)
