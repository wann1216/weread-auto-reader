#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地图书 -> HTML 转换器（微信读书风格）。

支持 txt / epub / mobi / azw3 / pdf / docx。除 PDF 外全部使用 Python 标准库；
PDF 优先用随应用打包的纯 Python pypdf，缺失时回退系统 pdftotext。

生成的 HTML 刻意模拟微信读书阅读页的 DOM：
  - .readerChapterContent 容器（auto_reader.js 靠它识别正文）
  - 「上一页 / 下一页」叶子按钮（auto_reader.js 的 clickPageTurn 靠它翻页）
  - .wr_reader_float_corner_bookmark 书签角标（toggleBookmark 靠它加书签）
  - body.wr_whiteTheme 由 setLook() 切换，CSS 保证浅色纯黑字
这样现有注入脚本的翻页/书签/外观/左右键逻辑无需改动即可复用。

排版：不做"一段一页"，而是用 JS 按真实渲染高度累积分页（measure -> paginate），
一页塞到版心高度为止，接近微信读书的阅读密度。
"""
import os
import re
import sys
import html
import json
import zipfile
import struct
import xml.etree.ElementTree as ET

# ============ 通用工具 ============

def _decode(data):
    """文本编码探测：utf-8 -> utf-8-sig -> gb18030 -> gbk -> big5 -> latin1。"""
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "big5", "latin-1"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _clean_text(s):
    """规整换行，保留段落边界。"""
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = s.replace("\u3000", "  ")          # 全角空格 -> 普通空格
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    s = "".join(ch for ch in s if ch == "\n" or ch >= " " or ch == "\t")
    return s.strip()


CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
HEAD_RE = re.compile(
    r"^\s*(第[0-9零一二三四五六七八九十百千两０-９]+[章节回卷部篇集]"
    r"|(序章|楔子|尾声|后记|前言|序言|引子|番外|终章|尾章))")


def _is_heading(line):
    if HEAD_RE.match(line) and len(line) <= 40:
        return True
    if len(line) <= 30 and re.match(r"^(Chapter|CHAPTER|Part|PART)\b", line):
        return True
    return False


def text_to_blocks(text):
    """纯文本 -> 块列表 [(kind, text)]。

    关键：中文小说绝大多数是「一行一段」（每行一个自然段，靠软换行排版），
    所以按行切段，而不是空行切段 —— 空行切段会把整本书并成一大段。
    """
    lines = _clean_text(text).split("\n")
    blocks = []
    for raw in lines:
        ln = raw.strip()
        if not ln:
            continue
        blocks.append(("h2" if _is_heading(ln) else "p", ln))
    return blocks


# ============ 各格式解析（统一输出块列表） ============

def parse_txt(path):
    with open(path, "rb") as f:
        data = f.read()
    return text_to_blocks(_decode(data))


def _norm_inline(t):
    """去标签 + 反转义 + 把连续空白压成一个空格。

    注意：不要删中文之间的空格。早期为了"看起来干净"加过一条规则
    （匹配两个汉字之间的空白并删除），结果把「第一章 起风了」压成
    「第一章起风了」、人名间的分隔也没了 —— 原书里的空格是有意义的
    排版，必须保留。
    """
    t = re.sub(r"(?i)<[^>]+>", "", t)
    t = html.unescape(t)
    t = re.sub(r"[ \t\u00a0\u3000]+", " ", t)
    return t.strip()


def _html_blocks(markup):
    """极简 XHTML -> 块列表：保留 <h1..h3>/<p>/<div>/<br> 的段落边界。"""
    s = markup
    s = re.sub(r"(?is)<!--.*?-->", "", s)
    s = re.sub(r"(?is)<(script|style|head)\b.*?</\1>", "", s)

    # 先把标题抽成占位符（保留层级）。
    # 注意不要用 \x00 做标记：_clean_text 会过滤掉不可打印字符，
    # 占位符会退化成 "H0" 这种字面量混进正文（实测过的 bug）。
    # 用一段几乎不可能出现在书里的可见标记。
    heads = {}

    def _mk(m):
        key = "\u00a7\u00a7WRH%d\u00a7\u00a7" % len(heads)
        heads[key] = (m.group(1).lower(), m.group(2))
        return "\n\n" + key + "\n\n"

    s = re.sub(r"(?is)<h([1-3])\b[^>]*>(.*?)</h\1>", _mk, s)

    # 段落级标签前后都断行
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</?(p|div|li|tr|blockquote|section|article|h[4-6])\b[^>]*>", "\n\n", s)
    s = re.sub(r"(?i)<[^>]+>", "", s)

    blocks = []
    for ln in _clean_text(s).split("\n"):
        t = ln.strip()
        if not t:
            continue
        hit = None
        for key in heads:
            if key in t:
                hit = key
                break
        if hit:
            tag, inner = heads[hit]
            inner_t = _norm_inline(inner)
            if inner_t:
                blocks.append(("h2" if tag in ("1", "2") else "p", inner_t))
            rest = _norm_inline(t.replace(hit, ""))
            if rest:
                blocks.append(("p", rest))
            continue
        blocks.append(("p", _norm_inline(t)))
    return [(k, v) for k, v in blocks if v]


def parse_epub(path):
    """zipfile + ElementTree 解析 OPF spine，按阅读顺序拼接正文块。"""
    blocks = []
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        container = None
        if "META-INF/container.xml" in names:
            try:
                root = ET.fromstring(z.read("META-INF/container.xml"))
                for e in root.iter():
                    if e.tag.endswith("rootfile"):
                        container = e.get("full-path")
                        break
            except Exception:
                pass
        opf = container or next((n for n in names if n.lower().endswith(".opf")), None)
        if not opf:
            raise ValueError("epub 缺少 OPF 文件")
        base = os.path.dirname(opf)
        root = ET.fromstring(z.read(opf))
        manifest = {}
        for e in root.iter():
            if e.tag.endswith("item"):
                iid, href = e.get("id"), e.get("href")
                if iid and href and href.lower().endswith((".html", ".xhtml", ".htm")):
                    manifest[iid] = href
        if not manifest:
            for e in root.iter():
                if e.tag.endswith("item"):
                    iid, href = e.get("id"), e.get("href")
                    mt = e.get("media-type") or ""
                    if iid and href and "html" in mt:
                        manifest[iid] = href
        spine = []
        for e in root.iter():
            if e.tag.endswith("itemref"):
                iid = e.get("idref")
                if iid in manifest:
                    spine.append(manifest[iid])
        if not spine:
            spine = sorted(n for n in names
                           if n.lower().endswith((".html", ".xhtml", ".htm")))
        from urllib.parse import unquote
        for href in spine:
            cands = [href,
                     os.path.join(base, href).replace("\\", "/"),
                     unquote(os.path.join(base, href)).replace("\\", "/")]
            member = next((c for c in cands if c in names), None)
            if not member:
                continue
            try:
                markup = _decode(z.read(member))
            except Exception:
                continue
            blocks.extend(_html_blocks(markup))
    return blocks


NS_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def parse_docx(path):
    """docx = zip + word/document.xml，标准库即可。"""
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml")
    root = ET.fromstring(xml)
    blocks = []
    for p in root.iter(NS_W + "p"):
        kind = "p"
        ppr = p.find(NS_W + "pPr")
        if ppr is not None:
            st = ppr.find(NS_W + "pStyle")
            if st is not None:
                val = (st.get(NS_W + "val") or "").lower()
                if val.startswith("heading") or val == "title":
                    kind = "h2"
        buf = []
        for node in p.iter():
            if node.tag == NS_W + "t":
                if node.text:
                    buf.append(node.text)
            elif node.tag == NS_W + "br":
                buf.append("\n")
            elif node.tag == NS_W + "tab":
                buf.append(" ")
        line = _norm_inline("".join(buf))
        if line:
            blocks.append((kind, line))
    return blocks


def parse_pdf(path):
    """优先纯 Python pypdf；否则用系统 pdftotext。"""
    joined = ""
    try:
        from pypdf import PdfReader
        reader = PdfReader(path)
        for page in reader.pages:
            try:
                joined += (page.extract_text() or "") + "\n"
            except Exception:
                continue
        if joined.strip():
            return text_to_blocks(joined)
    except Exception:
        pass
    import subprocess
    try:
        out = subprocess.run(["pdftotext", "-layout", path, "-"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=180)
        txt = out.stdout.decode("utf-8", errors="replace")
        if txt.strip():
            return text_to_blocks(txt)
    except Exception:
        pass
    raise ValueError("PDF 解析失败（无 pypdf 也无 pdftotext，或为扫描版）")


# ---------- mobi / azw3（纯标准库：PalmDOC + HUFF/CDIC） ----------

def _palm_records(data):
    """解析 Palm 数据库头，返回 record 列表。

    记录信息表紧跟 78 字节头，每项 8 字节：offset(4) + attributes(4)。
    所以第 i 项的 offset 在 78 + i*8 处 —— 早期版本这里多加了 8，
    导致 recs[0] 恒为空、mobi 全部解析失败。
    """
    if len(data) < 78:
        raise ValueError("mobi 文件过小")
    num = struct.unpack_from(">H", data, 76)[0]
    recs, off = [], 78
    for i in range(num):
        if off + 4 > len(data):
            break
        pos, = struct.unpack_from(">I", data, off)
        off += 8
        nxt = len(data)
        if i + 1 < num and off + 4 <= len(data):
            nxt, = struct.unpack_from(">I", data, off)
        if pos >= len(data):
            continue
        recs.append(data[pos:min(nxt, len(data))])
    return recs


def _palmodoc_decompress(raw):
    """PalmDOC：0x00=空格，1-8=回退复制，0x09-0x7f 字面量，
    0x80-0xbf=字面量后跟一字节，0xc0-0xff=两字节 LZ77 引用。"""
    out = bytearray()
    i, n = 0, len(raw)
    while i < n:
        c = raw[i]; i += 1
        if c == 0:
            out.append(0x20)
        elif 1 <= c <= 8:
            if len(out) >= c:
                out.append(out[-c])
        elif c <= 0x7F:
            out.append(c)
        elif c <= 0xBF:
            if i < n:
                out.append(raw[i]); i += 1
        else:
            if i < n:
                v = (c << 8) | raw[i]; i += 1
                dist = (v >> 3) & 0x7FF
                length = (v & 0x7) + 3
                start = len(out) - dist
                if start < 0:
                    start = 0
                for k in range(length):
                    if start + k < len(out):
                        out.append(out[start + k])
                    else:
                        break
    return bytes(out)


def parse_mobi(path):
    """纯 Python 解 mobi/azw3：PalmDOC 直接解，HUFF 走 CDIC 码表。"""
    with open(path, "rb") as f:
        data = f.read()
    recs = _palm_records(data)
    if not recs:
        raise ValueError("mobi 无 record")
    header = recs[0]
    comp, = struct.unpack_from(">H", header, 0)
    text_len, = struct.unpack_from(">I", header, 4)
    rec_count, = struct.unpack_from(">H", header, 8)

    mobi_off = None
    if len(header) > 20 and header[16:20] == b"MOBI":
        mobi_off = 16
    else:
        idx = header.find(b"MOBI", 0, 400)
        if idx > 0:
            mobi_off = idx

    codec = 1252
    first_content = last_content = 0
    if mobi_off is not None:
        try:
            codec, = struct.unpack_from(">I", header, mobi_off + 12)
        except Exception:
            pass
        # 正文 record 区间：mobi 头 +0xB0 / +0xB2（最可靠的界定方式）
        try:
            first_content, = struct.unpack_from(">H", header, mobi_off + 0xB0)
            last_content, = struct.unpack_from(">H", header, mobi_off + 0xB2)
        except Exception:
            pass

    # 文本 record 范围：优先用 first/last content，其次 PalmDOC 的 record count，
    # 再次就全部剩余 record（宁可多读一点也不要漏掉正文）。
    total = len(recs)
    if first_content and last_content and first_content < total:
        lo = first_content
        hi = min(last_content + 1, total)
    elif rec_count and rec_count < total:
        lo, hi = 1, 1 + rec_count
    else:
        lo, hi = 1, total
    body_recs = recs[lo:hi]
    if comp == 17480:
        # HUFF/CDIC 是 Kindle 早期用字典压缩的格式，码表结构复杂且各书不同。
        # 纯标准库实现无法保证正确解出（我手写的解码器只在自造样本上跑过，
        # 没有真实 HUFF 文件可验证）。这里宁可直接报错，也不要吐一堆乱码
        # 让用户以为书坏了 —— 给一条明确的转换建议。
        raise ValueError(
            "这本 mobi 用了 HUFF/CDIC 字典压缩，暂时无法解析。"
            "请用 Calibre 转成 epub 后再导入："
            "ebook-convert book.mobi book.epub（或图形界面「转换书籍」）。"
            "azw3/txt 的 mobi 一般用 PalmDOC 压缩，可直接导入。")
    if comp == 2:
        # 每个 record 独立解压再拼接（跨 record 的 LZ 引用不成立）
        raw = b"".join(_palmodoc_decompress(r) for r in body_recs)
    else:
        raw = b"".join(body_recs)

    if text_len and 0 < text_len <= len(raw):
        raw = raw[:text_len]

    enc = {65001: "utf-8", 1252: "cp1252", 936: "gbk", 950: "big5",
           65002: "utf-16-le"}.get(codec)
    txt = _decode(raw) if not enc else raw.decode(enc, errors="replace")

    txt = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", txt)
    txt = re.sub(r"(?i)<br\s*/?>", "\n", txt)
    txt = re.sub(r"(?i)</?(p|div|h[1-6])\b[^>]*>", "\n\n", txt)
    txt = re.sub(r"(?i)<[^>]+>", "", txt)
    txt = html.unescape(txt)
    return text_to_blocks(txt)


PARSERS = {
    ".txt": parse_txt,
    ".text": parse_txt,
    ".epub": parse_epub,
    ".mobi": parse_mobi,
    ".azw3": parse_mobi,
    ".azw": parse_mobi,
    ".pdf": parse_pdf,
    ".docx": parse_docx,
}


def convert(path, title=None):
    """解析任意支持的图书，返回 (书名, 块列表)。

    统一把底层异常（BadZipFile / struct.error / KeyError 等）翻译成
    ValueError，让上层 UI 只需处理一种错误，并把原因显示给用户，
    而不是弹一个 "BadZipFile" 这种看不懂的东西。
    """
    ext = os.path.splitext(path)[1].lower()
    fn = PARSERS.get(ext)
    if not fn:
        raise ValueError("不支持的格式: " + (ext or "(无扩展名)"))
    try:
        blocks = fn(path)
    except ValueError:
        raise                      # 已经有可读提示的，原样抛出
    except zipfile.BadZipFile:
        raise ValueError("文件已损坏，或不是有效的 %s 文件" % ext.lstrip(".").upper())
    except struct.error as e:
        raise ValueError("文件结构不完整（%s），可能下载未完成或已损坏" % e)
    except (KeyError, IndexError) as e:
        raise ValueError("文件缺少必要的内部结构（%s）" % e)
    except OSError as e:
        raise ValueError("无法读取文件：%s" % e)
    if not blocks:
        raise ValueError("未提取到正文（可能是扫描版、加密文件或不支持的压缩格式）")
    return title or os.path.splitext(os.path.basename(path))[0], blocks


# ============ 生成微信读书风格 HTML ============

PAGE_CSS = r"""
* { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
html, body { margin:0; padding:0; height:100%; overflow:hidden; }
body {
  /* 中文字体栈：优先思源宋体（沙箱内实测存在 Noto Serif CJK SC），
     再退到国标小标宋/宋体，最后才是系统默认。少写"Songti SC"（macOS 专用，
     在 Linux 上不存在，会让 WebKit 直接回退到无衬线体）。 */
  font-family:"Noto Serif CJK SC","Source Han Serif SC","Source Han Serif CN",
    "GB_XBS_GB18030","CESI宋体-GB18030","SimSun","STSong",serif;
  background:#FFFFFF; color:#000000;
  -webkit-font-smoothing:antialiased;
}
/* ---- 浅色主题（对应站点 body.wr_whiteTheme）---- */
body.wr_whiteTheme { background:#FFFFFF !important; color:#000000 !important; }
body.wr_whiteTheme * { color:#000000 !important; -webkit-text-fill-color:#000000 !important; }
/* ---- 深色主题 ---- */
body:not(.wr_whiteTheme) { background:#1C1C1E; color:#C9C9CC; }
body:not(.wr_whiteTheme) * { color:#C9C9CC !important; -webkit-text-fill-color:#C9C9CC !important; }
body:not(.wr_whiteTheme) .wrTopBar,
body:not(.wr_whiteTheme) .wrPager { background:#232326 !important; border-color:#313135 !important; }
body:not(.wr_whiteTheme) .wrBtn { background:#2C2C30 !important; border-color:#3A3A40 !important; }

/* ---- 顶栏（细 34px，与 app 顶栏呼应）---- */
.wrTopBar {
  position:fixed; left:0; right:0; top:0; height:34px; z-index:30;
  display:flex; align-items:center; padding:0 16px; gap:10px;
  background:#FFFFFF; border-bottom:1px solid #ECECEC;
  font-size:12px; color:#8A8A8A;
  font-family:-apple-system,"Noto Sans CJK SC",sans-serif;
  transition:opacity .22s;
}
.wrTopBar .wrTitle {
  flex:1; text-align:center; color:#3A3A3A; font-size:13px; font-weight:600;
  white-space:nowrap; overflow:hidden; text-overflow:ellipsis;
}
.wrTopBar .wrChip {
  font-size:11px; color:#9A9A9A; padding:2px 8px; border-radius:10px;
  background:#F4F4F4; white-space:nowrap;
}
/* 返回微信读书：本地书页面的固定出口。放在最左侧，形状与翻页按钮一致，
   一眼能看出是"按钮"而不是装饰文字。 */
.wrTopBar .wrBack {
  font-size:12px; color:#3A3A3A; padding:3px 10px; border-radius:8px;
  border:1px solid #E2E2E2; background:#FBFBFB; cursor:pointer;
  font-family:-apple-system,"Noto Sans CJK SC",sans-serif; white-space:nowrap;
  transition:background .15s,border-color .15s;
}
.wrTopBar .wrBack:hover { background:#F0F0F0; border-color:#CFCFCF; }
body:not(.wr_whiteTheme) .wrTopBar .wrBack {
  background:#2C2C30 !important; border-color:#3A3A40 !important;
}

/* ---- 版心 ---- */
.readerChapterContent_container {
  position:fixed; left:0; right:0; top:34px; bottom:64px; overflow:hidden;
}
.readerChapterContent {
  width:100%; height:100%; padding:0; margin:0; overflow:hidden;
}
#preRenderContainer {
  max-width:720px; margin:0 auto; padding:34px 48px 20px;
  font-size:19px; line-height:1.92; letter-spacing:.2px;
  height:100%; overflow:hidden;
  font-family:inherit;
}
#preRenderContainer p { margin:0 0 .92em 0; text-indent:2em; text-align:justify; }
#preRenderContainer p.wrH2 {
  text-indent:0; font-size:21px; font-weight:700; margin:1.1em 0 .9em 0;
  letter-spacing:.5px;
}
#preRenderContainer p.wrH2:first-child { margin-top:0; }

/* 测量用离屏容器：与版心同宽同字体，用于精确算高度 */
#wrMeasure {
  position:absolute; left:-99999px; top:0; visibility:hidden;
  width:720px; padding:0 48px; font-size:19px; line-height:1.92;
  letter-spacing:.2px;
}
#wrMeasure p { margin:0 0 .92em 0; text-indent:2em; text-align:justify; }
#wrMeasure p.wrH2 { text-indent:0; font-size:21px; font-weight:700;
  margin:1.1em 0 .9em 0; letter-spacing:.5px; }

/* ---- 右侧浮动条 ---- */
.wrFloat {
  position:fixed; right:16px; top:50%; transform:translateY(-50%);
  display:flex; flex-direction:column; gap:10px; z-index:25;
  transition:opacity .22s;
}
.wr_reader_float_corner_bookmark {
  width:38px; height:38px; border-radius:10px; border:1px solid #E2E2E2;
  background:#FBFBFB; display:flex; align-items:center; justify-content:center;
  font-size:17px; cursor:pointer; opacity:.5;
  transition:opacity .2s,background .2s;
  user-select:none;
}
.wr_reader_float_corner_bookmark:hover { opacity:1; background:#F0F0F0; }
.wr_reader_float_corner_bookmark.on {
  opacity:1; background:#FFECEC; border-color:#F0B4B4;
}
body:not(.wr_whiteTheme) .wr_reader_float_corner_bookmark {
  background:#2C2C30; border-color:#3A3A40;
}
body:not(.wr_whiteTheme) .wr_reader_float_corner_bookmark.on {
  background:#4A2626; border-color:#7A3A3A;
}

/* ---- 底栏翻页 ---- */
.wrPager {
  position:fixed; left:0; right:0; bottom:0; height:64px; z-index:20;
  display:flex; align-items:center; justify-content:center; gap:24px;
  border-top:1px solid #ECECEC; background:#FCFCFC;
  transition:opacity .22s;
}
.wrBtn {
  min-width:92px; height:36px; border-radius:9px; border:1px solid #DEDEDE;
  background:#FFFFFF; color:#3A3A3A; font-size:13.5px; cursor:pointer;
  font-family:-apple-system,"Noto Sans CJK SC",sans-serif;
  transition:background .15s;
}
.wrBtn:hover { background:#F2F2F2; }
.wrBtn:disabled { opacity:.32; cursor:default; }
.wrPager .wrMeta {
  font-size:12px; color:#9A9A9A; min-width:110px; text-align:center;
  font-family:-apple-system,sans-serif; font-variant-numeric:tabular-nums;
}
.wrProgress {
  position:fixed; left:0; bottom:63px; height:2px; background:#E85A5A;
  opacity:.5; z-index:21; transition:width .25s;
}

/* ---- 纯阅读模式：隐藏顶栏/翻页条/浮动条，鼠标移入底部才露出 ---- */
/* 注意不能直接给 .wrTopBar 设 opacity:0 —— 父级透明度会把子元素一起乘成
   0，返回按钮就永远看不见了。改成只把顶栏的背景和文字藏掉，
   "返回微信读书"单独常驻（它是纯阅读模式下的唯一出口）。 */
body.pure_mode .wrTopBar {
  background:transparent; border-color:transparent; pointer-events:none;
}
body.pure_mode .wrTopBar .wrTitle,
body.pure_mode .wrTopBar .wrChip { opacity:0; }
body.pure_mode .wrTopBar .wrBack {
  /* 0.32 实测在浅背景上几乎看不见，而它是纯阅读模式下的唯一出口，
     淡但要能一眼发现：0.62 + 悬停全亮。 */
  opacity:.62; pointer-events:auto;
  transition:opacity .2s,background .15s;
}
body.pure_mode .wrTopBar .wrBack:hover { opacity:1; }
body.pure_mode .wrPager { opacity:0; pointer-events:none; }
body.pure_mode .wrFloat { opacity:0; }
body.pure_mode .wrPager:hover { opacity:1; pointer-events:auto; }
body.pure_mode .readerChapterContent_container { top:0; }
"""

PAGE_JS = r"""
(function(){
  var TITLE_KEY = '%TITLEKEY%';
  var blocks = window.__LOCAL_BLOCKS__ || [];
  var pages = [];
  var page = 0;
  var MARK_KEY = '__wr_local_mark_' + TITLE_KEY;
  var PAGE_KEY = '__wr_local_page_' + TITLE_KEY;

  function el(id){ return document.getElementById(id); }

  function marks(){
    try { return JSON.parse(localStorage.getItem(MARK_KEY) || '[]'); }
    catch(e){ return []; }
  }
  function isMarked(){ return marks().indexOf(page) >= 0; }
  function setMark(on){
    try {
      var a = marks();
      var i = a.indexOf(page);
      if (on && i < 0) a.push(page);
      if (!on && i >= 0) a.splice(i, 1);
      localStorage.setItem(MARK_KEY, JSON.stringify(a));
    } catch(e){}
  }

  // 分页：离屏测量每块真实高度，累加到版心高度就换页
  // ---- 惰性分页 ----
  // 关键性能点：不能一次性把整本书塞进测量容器再逐个量高度。
  // 那样每 append 一个 <p> 都会让 WebKit 重排整棵子树，
  // 72000 段的书会退化成 O(n^2)，实测直接卡死（60s 出不来）。
  // 改成：复用同一个测量元素、每次只量一段；并且只按需算到当前页为止。
  var LH = 0;          // 版心可用高度（渲染后惰性获取）

  function boxHeight(){
    var box = el('preRenderContainer');
    if(!box) return 620;
    var bs = window.getComputedStyle(box);
    var padT = parseFloat(bs.paddingTop) || 0;
    var padB = parseFloat(bs.paddingBottom) || 0;
    var h = (box.clientHeight || 0) - padT - padB;
    return h < 120 ? 620 : h;
  }

  // 用单个复用元素量一段的高度（含 margin）
  function blockHeight(b, meas){
    var p = meas.firstChild;
    if(!p){ p = document.createElement('p'); meas.appendChild(p); }
    p.className = (b[0] === 'h2') ? 'wrH2' : '';
    p.textContent = b[1];
    var h = p.offsetHeight || 0;
    var mb = parseFloat(window.getComputedStyle(p).marginBottom) || 0;
    return h + mb;
  }

  // 从 start 开始算一页：返回该页的结束下标
  function pageEnd(start, meas){
    var H = LH, acc = 0, i = start;
    while(i < blocks.length){
      var total = blockHeight(blocks[i], meas);
      if(acc > 0 && acc + total > H) break;
      acc += total;
      i++;
    }
    // 至少放一段，避免超长段落造成空页/死循环
    return i > start ? i : Math.min(start + 1, blocks.length);
  }

  // 按需扩展 pages，直到"下一页的起点"已知（或到书末）
  function ensurePage(idx){
    var meas = el('wrMeasure');
    if(!meas) return;
    if(!LH) LH = boxHeight();
    var cursor = pages.length ? pages[pages.length - 1][1] : 0;
    while(pages.length <= idx && cursor < blocks.length){
      var end = pageEnd(cursor, meas);
      pages.push([cursor, end]);
      cursor = end;
    }
  }

  function totalKnown(){ return pages.length && pages[pages.length - 1][1] >= blocks.length; }

  function render(){
    var box = el('preRenderContainer');
    if(!box) return;

    // 惰性分页：先保证当前页已算出（跨页前进时按需扩展）
    ensurePage(page);
    if(!pages.length){ pages = [[0, 0]]; }
    if(page > pages.length - 1) page = pages.length - 1;
    if(page < 0) page = 0;

    var range = pages[page] || [0, 0];
    box.innerHTML = '';
    var frag = document.createDocumentFragment();
    for(var i = range[0]; i < range[1]; i++){
      var b = blocks[i];
      var p = document.createElement('p');
      if(b[0] === 'h2') p.className = 'wrH2';
      p.textContent = b[1];
      frag.appendChild(p);
    }
    box.appendChild(frag);
    box.scrollTop = 0;

    var known = totalKnown();
    var meta = el('wrMeta');
    if(meta){
      // 页数按需计算：还没算到书末时显示 "12 / 12+"，避免一次性算完整本
      meta.textContent = known
        ? (page + 1) + ' / ' + pages.length
        : (page + 1) + ' / ' + pages.length + '+';
    }
    var bar = el('wrProgress');
    if(bar){
      var pct = known
        ? (pages.length > 1 ? (page + 1) / pages.length * 100 : 100)
        : Math.min(99, range[1] / Math.max(blocks.length, 1) * 100);
      bar.style.width = pct.toFixed(2) + '%';
    }
    var pv = el('wrPrev'), nx = el('wrNext');
    if(pv) pv.disabled = (page <= 0);
    // 下一页是否可用也是惰性的：当前位置之后的段还没算，就认为还有
    if(nx) nx.disabled = (known && page >= pages.length - 1);

    var bm = document.querySelector('.wr_reader_float_corner_bookmark');
    if(bm){
      var on = isMarked();
      if(on) bm.classList.add('on'); else bm.classList.remove('on');
      bm.setAttribute('title', on ? '删除书签' : '添加书签');
      bm.textContent = on ? '★' : '☆';
    }
    try { localStorage.setItem(PAGE_KEY, String(page)); } catch(e){}
  }

  function next(){
    ensurePage(page + 1);
    if(page < pages.length - 1){ page++; render(); return true; }
    return false;
  }
  function prev(){
    if(page > 0){ page--; render(); return true; }
    return false;
  }

  window.__LOCAL_BOOK__ = {
    next: next,
    prev: prev,
    goPage: function(n){
      if(typeof n === 'number' && n > 0) ensurePage(n);
      page = Math.max(0, Math.min(pages.length - 1, n));
      render();
    },
    totalPages: function(){
      // 全量统计（宿主/测试用）：把剩余部分算完
      while(!totalKnown()) ensurePage(pages.length);
      return pages.length;
    },
    currentPage: function(){ return page + 1; },
    toggleBookmark: function(){
      var on = isMarked();
      setMark(!on);
      render();
      return on ? '已删除书签' : '已添加书签';
    },
    status: function(){
      return { page: page + 1, total: pages.length, known: totalKnown(),
               blocks: blocks.length };
    },
    rebuild: function(){ pages = []; LH = 0; render(); }
  };

  function bind(){
    var nx = el('wrNext'), pv = el('wrPrev');
    if(nx) nx.addEventListener('click', function(e){ e.preventDefault(); next(); });
    if(pv) pv.addEventListener('click', function(e){ e.preventDefault(); prev(); });

    // 返回微信读书：告诉宿主换页（宿主会清掉"本地书"状态再加载首页）。
    // 纯 JS 自己 location.href 跳转也行，但宿主那边 _local_book 还留着，
    // 首页加载完会误判成"本地书"又去自动翻页，所以优先走宿主通道。
    function backHome(e){
      if(e) e.preventDefault();
      try {
        if(window.webkit && window.webkit.messageHandlers &&
           window.webkit.messageHandlers.wrback){
          window.webkit.messageHandlers.wrback.postMessage('home');
          return;
        }
      } catch(err){}
      location.href = 'https://weread.qq.com/';   // 非 flatpak 环境兜底
    }
    var bk = el('wrBack');
    if(bk) bk.addEventListener('click', backHome);

    var bm = document.querySelector('.wr_reader_float_corner_bookmark');
    if(bm) bm.addEventListener('click', function(e){
      e.preventDefault();
      window.__LOCAL_BOOK__.toggleBookmark();
    });
    document.addEventListener('keydown', function(e){
      if(e.key === 'ArrowRight') next();
      else if(e.key === 'ArrowLeft') prev();
      // Esc = 退出本地书回微信读书（和大多数阅读器一致）
      else if(e.key === 'Escape') backHome();
    }, true);
  }

  function boot(){
    var saved = 0;
    try {
      saved = parseInt(localStorage.getItem(PAGE_KEY) || '0', 10) || 0;
    } catch(e){ saved = 0; }
    page = saved > 0 ? saved : 0;

    // 首次渲染：只算到当前页（可能因为恢复页码要往前算若干页）
    LH = boxHeight();
    ensurePage(page);
    // 恢复的页码可能超出（版心变化导致页数减少），夹回有效范围
    if(page > pages.length - 1) page = pages.length - 1;
    if(page < 0) page = 0;
    render();
    bind();

    // 字体渲染完成后行高可能变，重新量一次（只重算当前页附近）
    setTimeout(function(){
      var h = boxHeight();
      if(Math.abs(h - LH) > 2){
        LH = h;
        pages = [];
        ensurePage(page);
        if(page > pages.length - 1) page = pages.length - 1;
        render();
      }
    }, 260);
  }

  if(document.readyState === 'complete' || document.readyState === 'interactive') boot();
  else document.addEventListener('DOMContentLoaded', boot);

  var rz = null;
  window.addEventListener('resize', function(){
    if(rz) clearTimeout(rz);
    rz = setTimeout(function(){
      // 版心变化：保留"读到全书的百分之几"这个相对位置
      var ratio = blocks.length ? (pages[page] ? pages[page][0] : 0) / blocks.length : 0;
      LH = boxHeight();
      pages = [];
      // 依据比例估算新区间，逐页算到那个位置
      var target = Math.floor(ratio * blocks.length);
      var guard = 0;
      while(pages.length === 0 || pages[pages.length - 1][1] <= target){
        ensurePage(pages.length);
        if(totalKnown() || guard++ > 5000) break;
      }
      page = Math.max(0, pages.length - 1);
      render();
    }, 220);
  });
})();
"""


def build_html(title, blocks, out_path):
    key = re.sub(r"[^A-Za-z0-9]", "_", title)[:40] or "book"
    js = PAGE_JS.replace("%TITLEKEY%", key)
    payload = "window.__LOCAL_BLOCKS__=" + json.dumps(
        blocks, ensure_ascii=False, separators=(",", ":")) + ";"
    safe_title = html.escape(title)

    doc = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%s</title><style>%s</style></head>
<body class="wr_whiteTheme">
<div class="wrTopBar">
  <span class="wrBack" id="wrBack">← 微信读书</span>
  <span class="wrTitle">%s</span>
  <span class="wrChip">本地书</span>
</div>

<div class="readerChapterContent_container">
  <div class="readerChapterContent"><div id="preRenderContainer"></div></div>
</div>
<div id="wrMeasure"></div>

<div class="wrFloat">
  <div class="wr_reader_float_corner_bookmark" title="添加书签" aria-label="书签">☆</div>
</div>

<div class="wrProgress" id="wrProgress" style="width:0"></div>
<div class="wrPager">
  <button class="wrBtn" id="wrPrev">上一页</button>
  <span class="wrMeta" id="wrMeta">1 / 1</span>
  <button class="wrBtn" id="wrNext">下一页</button>
</div>

<script>%s</script>
<script>%s</script>
</body></html>""" % (safe_title, PAGE_CSS, safe_title, payload, js)

    with open(out_path, "w", encoding="utf-8") as f:
        f.write(doc)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("用法: book_convert.py <输入文件> <输出HTML> [书名]")
        sys.exit(2)
    src, dst = sys.argv[1], sys.argv[2]
    name = sys.argv[3] if len(sys.argv) > 3 else None
    t, bs = convert(src, name)
    build_html(t, bs, dst)
    print("OK %s -> %s (%d 块)" % (t, dst, len(bs)))
