#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
微信读书自动阅读器 — 包豪斯风格
- 内嵌 WebView 打开微信读书，扫码登录
- 设定翻页间隔（默认 20 秒）
- 读完自动跳推荐第一本，间隔不变
"""
import os, sys, json, time, threading, urllib.request, urllib.error

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gtk, WebKit2, GLib, Gdk, Gio, GObject, Pango, PangoCairo

APP_ID = "com.user.wereadautoread"
DATA_DIR = os.path.join(GLib.get_user_data_dir(), "weread-auto")
os.makedirs(DATA_DIR, exist_ok=True)

CONFIG_FILE = os.path.join(DATA_DIR, "settings.json")
# 阅读时长统计（按自然日累计，独立文件，删掉不影响设置）
STATS_FILE = os.path.join(DATA_DIR, "reading_stats.json")

# 本地导入图书：转换后的 HTML 与书架索引都放这里
BOOKS_DIR = os.path.join(DATA_DIR, "books")
BOOKS_INDEX = os.path.join(BOOKS_DIR, "shelf.json")
os.makedirs(BOOKS_DIR, exist_ok=True)

# 统计模块和主程序同目录。放 try 里是因为它坏了也不该让阅读功能起不来。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from reading_stats import ReadingStats, fmt_duration
except Exception as _e:
    print("[STATS] 统计模块加载失败:", _e, flush=True)
    ReadingStats = None

    def fmt_duration(s):
        return "—"


def load_config():
    """读取用户设置（间隔/时间段/开关）。文件缺失或损坏时返回空 dict。"""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_config(cfg):
    """原子写入设置，避免写到一半断电把配置写坏。"""
    try:
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_FILE)
    except Exception as e:
        print("[WARN] 保存设置失败:", e, flush=True)

HOME_URL = "https://weread.qq.com/"
SIDEBAR_W = 248

# ---------- 开机自启（~/.config/autostart 桌面文件） ----------
AUTOSTART_FILE = os.path.join(GLib.get_user_config_dir(), "autostart",
                              "com.user.wereadautoread.autostart.desktop")
AUTOSTART_EXEC = ("/usr/bin/flatpak run --branch=stable --arch=aarch64 "
                  "--command=weread-auto.py com.user.wereadautoread")


def autostart_enabled():
    return os.path.isfile(AUTOSTART_FILE)


def set_autostart(enabled):
    """写/删 autostart 桌面文件，实现开机自动运行。"""
    try:
        os.makedirs(os.path.dirname(AUTOSTART_FILE), exist_ok=True)
        if enabled:
            content = (
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=微信读书自动阅读\n"
                "Comment=开机自动启动微信读书自动阅读\n"
                "Exec=" + AUTOSTART_EXEC + "\n"
                "Terminal=false\n"
                "Hidden=false\n"
                "X-GNOME-Autostart-enabled=true\n"
                "X-UKUI-Autostart-enabled=true\n"
            )
            tmp = AUTOSTART_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(content)
            os.replace(tmp, AUTOSTART_FILE)
        else:
            if os.path.exists(AUTOSTART_FILE):
                os.remove(AUTOSTART_FILE)
        return True
    except Exception as e:
        print("[WARN] 设置开机自启失败:", e, flush=True)
        return False

# ---------- 本地书架索引 ----------
def load_shelf():
    try:
        with open(BOOKS_INDEX, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, list) else []
    except Exception:
        return []


def save_shelf(items):
    try:
        tmp = BOOKS_INDEX + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)
        os.replace(tmp, BOOKS_INDEX)
    except Exception as e:
        print("[BOOK] 保存书架失败:", e, flush=True)


def upgrade_book_html(book):
    """把旧版本生成的图书 HTML 就地升级到当前模板。

    为什么需要：书是导入时一次性烘焙成 HTML 的，模板改动（例如新增
    "返回微信读书"按钮）不会自动进入已有的书。不升级的话，升级程序后
    打开老书仍然没有返回入口，等于问题没解决。

    做法：旧文件里就带着完整的 blocks JSON（window.__LOCAL_BLOCKS__），
    直接抠出来用新模板重写一遍，不需要原始 txt/epub 文件还在。
    返回 True 表示做了升级（或本来就新），False 表示无法升级。
    """
    f = book.get("file")
    if not f or not os.path.isfile(f):
        return False
    try:
        with open(f, "r", encoding="utf-8") as fh:
            doc = fh.read()
        if 'id="wrBack"' in doc:
            return False            # 已是新模板，什么都不用做
        marker = "window.__LOCAL_BLOCKS__="
        i = doc.find(marker)
        if i < 0:
            return False
        start = i + len(marker)
        blocks, _ = json.JSONDecoder().raw_decode(doc, start)
        if not isinstance(blocks, list) or not blocks:
            return False
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import book_convert
        book_convert.build_html(book.get("title") or "未命名", blocks, f)
        print("[BOOK] 已升级旧书模板：%s（%d 块）"
              % (book.get("title", "")[:20], len(blocks)), flush=True)
        return True
    except Exception as e:
        print("[BOOK] 升级旧书失败（不影响阅读）:", e, flush=True)
        return False


def import_book(src_path):
    """把一本书转换成微信读书风格 HTML，加入书架。返回 (书名, 错误信息)。"""
    import hashlib
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import book_convert
        name, blocks = book_convert.convert(src_path)
        key = hashlib.md5((src_path + str(os.path.getmtime(src_path)))
                          .encode("utf-8")).hexdigest()[:12]
        out = os.path.join(BOOKS_DIR, key + ".html")
        book_convert.build_html(name, blocks, out)
        shelf = load_shelf()
        shelf = [b for b in shelf if b.get("key") != key]
        shelf.insert(0, {"key": key, "title": name, "file": out,
                         "source": src_path, "blocks": len(blocks)})
        save_shelf(shelf)
        print("[BOOK] 导入成功 %s (%d 块)" % (name, len(blocks)), flush=True)
        return name, None
    except Exception as e:
        print("[BOOK] 导入失败:", e, flush=True)
        return None, str(e)


# ---------- 包豪斯 CSS ----------
# ---- 判断是否处于「显示桌面」状态 ----
# 后台计时模式要保证窗口不被遮住（被遮住=用户看不见，也怕误以为没在计时），
# 「显示桌面」时尤其要拉到最前。判断依据是根窗口的 _NET_SHOWING_DESKTOP。
#
# 为什么用 ctypes 直调 Xlib，而不是别的办法：
#   * Gdk.property_get 在 PyGObject 里签名不兼容，传参直接 TypeError；
#   * subprocess 调 xprop 每秒 fork 一次，且 flatpak 沙箱里未必有 xprop；
#   * 后台模式下每秒轮询一次，必须无 fork、零外部依赖。
# 只读一个 CARDINAL 属性；任何异常都退化成 None（"读不到"），
# 调用方按「不在显示桌面」处理，绝不影响阅读主流程。
_X11 = {"ready": False}


def _x11():
    """懒加载 Xlib 绑定。装静默错误处理器，BadAtom 之类不会中断进程。"""
    if _X11.get("ready"):
        return _X11
    try:
        import ctypes
        import ctypes.util
        from ctypes import c_int, c_ulong, c_long, c_void_p, POINTER, CFUNCTYPE, byref
        lib = ctypes.CDLL(ctypes.util.find_library("X11"))
        lib.XOpenDisplay.restype = c_void_p
        lib.XDefaultRootWindow.restype = c_ulong
        lib.XDefaultRootWindow.argtypes = [c_void_p]
        lib.XInternAtom.restype = c_ulong
        lib.XInternAtom.argtypes = [c_void_p, ctypes.c_char_p, c_int]
        lib.XGetWindowProperty.restype = c_int
        lib.XGetWindowProperty.argtypes = [
            c_void_p, c_ulong, c_ulong, c_long, c_long,
            c_int, c_ulong, POINTER(c_ulong), POINTER(c_int),
            POINTER(c_ulong), POINTER(c_ulong), POINTER(c_void_p)]
        lib.XFree.argtypes = [c_void_p]
        # X11 默认错误处理器遇到 BadAtom/坏窗口会打印并终止进程；
        # 这里换成空实现，出错只静默返回，不影响自动阅读。
        XERR = CFUNCTYPE(c_int, c_void_p, c_void_p)
        lib.XSetErrorHandler.argtypes = [XERR]
        _X11["err"] = XERR(lambda dpy, ev: 0)   # 必须留住引用，否则被 GC 回收
        lib.XSetErrorHandler(_X11["err"])
        dpy = lib.XOpenDisplay(None)
        if not dpy:
            raise RuntimeError("XOpenDisplay failed")
        _X11.update(lib=lib, dpy=dpy, root=lib.XDefaultRootWindow(dpy),
                    ctypes=ctypes, c_ulong=c_ulong, c_int=c_int,
                    c_void_p=c_void_p, POINTER=POINTER, byref=byref, ready=True)
    except Exception as _e:
        print("[X11] 绑定失败，显示桌面检测不可用:", _e, flush=True)
        _X11["ready"] = False
    return _X11


def showing_desktop():
    """True=正在显示桌面，False=不在，None=读不到（无 WM / 出错）。"""
    ctx = _x11()
    if not ctx.get("ready"):
        return None
    try:
        lib, dpy, root = ctx["lib"], ctx["dpy"], ctx["root"]
        c_ulong, c_int, c_void_p = ctx["c_ulong"], ctx["c_int"], ctx["c_void_p"]
        POINTER, byref, ctypes = ctx["POINTER"], ctx["byref"], ctx["ctypes"]
        # only_if_exists=1：属性不存在时返回 0，不会创建、不会报错
        atom = lib.XInternAtom(dpy, b"_NET_SHOWING_DESKTOP", 1)
        if not atom:
            return None
        t, f, n, b = c_ulong(), c_int(), c_ulong(), c_ulong()
        prop = c_void_p()
        r = lib.XGetWindowProperty(dpy, root, atom, 0, 4, 0, 0,
                                   byref(t), byref(f), byref(n), byref(b),
                                   byref(prop))
        if r != 0 or not prop or n.value == 0:
            return None
        # X11 的 format=32 每个元素仍按 unsigned long 返回（见 XGetWindowProperty 手册）
        val = ctypes.cast(prop, POINTER(c_ulong))[0]
        lib.XFree(prop)
        return bool(val)
    except Exception:
        return None


def app_icon_path():
    """返回应用图标的文件路径，找不到返回 None。

    用**设计好的图标**（橙色书本 + 右上角闹钟，寓意"自动阅读"），
    不是主题里的通用 accessories-text-editor —— 那个是文本编辑器，
    跟微信读书毫无关系。

    查找顺序：
      1. flatpak 内：icons 装在 ../share/icons/hicolor/256x256/apps/
         （相对本脚本 files/bin/ 的上级）
      2. 仓库里：src/icons/weread.png
      3. 找不到返回 None，调用方回退到 set_icon_name("com.user.wereadautoread")
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for rel in (
        "../share/icons/hicolor/256x256/apps/com.user.wereadautoread.png",
        "icons/weread.png",
        "../icons/weread.png",
    ):
        p = os.path.normpath(os.path.join(here, rel))
        if os.path.isfile(p):
            return p
    return None


def window_maximized(win):
    """判断窗口是否处于最大化（_NET_WM_STATE 同时含 VERT+HORZ）。

    不用 Gtk.Window.is_maximized()：它和 Gdk.Window.get_state() 一样
    读的是 GTK 内部缓存，窗口被 unmaximize() 之后仍可能返回旧值。
    _NET_WM_STATE 由 WM 写，含 _NET_WM_STATE_MAXIMIZED_VERT 和
    _NET_WM_STATE_MAXIMIZED_HORZ 两个才算真正最大化。
    """
    ctx = _x11()
    if not ctx.get("ready"):
        return False
    try:
        gw = win.get_window()
        if gw is None:
            return False
        xid = gw.get_xid()
        lib, dpy = ctx["lib"], ctx["dpy"]
        c_ulong, c_int, c_void_p = ctx["c_ulong"], ctx["c_int"], ctx["c_void_p"]
        POINTER, byref, ctypes = ctx["POINTER"], ctx["byref"], ctx["ctypes"]
        a_prop = lib.XInternAtom(dpy, b"_NET_WM_STATE", 1)
        a_vert = lib.XInternAtom(dpy, b"_NET_WM_STATE_MAXIMIZED_VERT", 1)
        a_horz = lib.XInternAtom(dpy, b"_NET_WM_STATE_MAXIMIZED_HORZ", 1)
        if not a_prop:
            return False
        t, f, n, b = c_ulong(), c_int(), c_ulong(), c_ulong()
        prop = c_void_p()
        r = lib.XGetWindowProperty(dpy, xid, a_prop, 0, 64, 0, 0,
                                   byref(t), byref(f), byref(n), byref(b),
                                   byref(prop))
        if r != 0 or not prop or n.value == 0:
            return False
        arr = ctypes.cast(prop, POINTER(c_ulong))
        found_v = found_h = False
        for i in range(n.value):
            a = arr[i]
            if a == a_vert:
                found_v = True
            elif a == a_horz:
                found_h = True
        lib.XFree(prop)
        return bool(found_v and found_h)
    except Exception:
        return False


def window_fullscreen(win):
    """判断窗口是否全屏（_NET_WM_STATE_FULLSCREEN）。

    **全屏 ≠ 最大化**：
      最大化 = 占满工作区（标题栏还在）
      全屏   = F11 那种，无标题栏、占满整个屏幕
    后台计时退出时必须区分这两者，否则全屏的窗口只会被 resize 成
    「一块很大的普通窗口」，看着就像"没恢复全屏"。
    """
    ctx = _x11()
    if not ctx.get("ready"):
        return False
    try:
        gw = win.get_window()
        if gw is None:
            return False
        xid = gw.get_xid()
        lib, dpy = ctx["lib"], ctx["dpy"]
        c_ulong, c_int, c_void_p = ctx["c_ulong"], ctx["c_int"], ctx["c_void_p"]
        POINTER, byref, ctypes = ctx["POINTER"], ctx["byref"], ctx["ctypes"]
        a_prop = lib.XInternAtom(dpy, b"_NET_WM_STATE", 1)
        a_full = lib.XInternAtom(dpy, b"_NET_WM_STATE_FULLSCREEN", 1)
        if not a_prop or not a_full:
            return False
        t, f, n, b = c_ulong(), c_int(), c_ulong(), c_ulong()
        prop = c_void_p()
        r = lib.XGetWindowProperty(dpy, xid, a_prop, 0, 64, 0, 0,
                                   byref(t), byref(f), byref(n), byref(b),
                                   byref(prop))
        if r != 0 or not prop or n.value == 0:
            return False
        arr = ctypes.cast(prop, POINTER(c_ulong))
        hit = False
        for i in range(n.value):
            if arr[i] == a_full:
                hit = True
                break
        lib.XFree(prop)
        return hit
    except Exception:
        return False


def window_iconified(win):
    """判断窗口是否被最小化（WM_STATE == Iconic）。

    **不能用 Gdk.Window.get_state()**：实测 GTK3 下它返回的是 GDK
    内部缓存，iconify() 之后仍是旧值，不反映 WM 的真实状态。
    WM_STATE 是 ICCCM 标准属性、由窗口管理器写入：
        0 = Withdrawn，1 = Normal，3 = Iconic
    所以判断是否最小化就看它是不是 3。
    """
    ctx = _x11()
    if not ctx.get("ready"):
        return False
    try:
        gw = win.get_window()
        if gw is None:
            return False
        xid = gw.get_xid()
        lib, dpy = ctx["lib"], ctx["dpy"]
        c_ulong, c_int, c_void_p = ctx["c_ulong"], ctx["c_int"], ctx["c_void_p"]
        POINTER, byref, ctypes = ctx["POINTER"], ctx["byref"], ctx["ctypes"]
        atom = lib.XInternAtom(dpy, b"WM_STATE", 1)     # only_if_exists
        if not atom:
            return False
        t, f, n, b = c_ulong(), c_int(), c_ulong(), c_ulong()
        prop = c_void_p()
        # req_type=0 表示 AnyPropertyType；长度取 2 个 CARDINAL 就够
        r = lib.XGetWindowProperty(dpy, xid, atom, 0, 2, 0, 0,
                                   byref(t), byref(f), byref(n), byref(b),
                                   byref(prop))
        if r != 0 or not prop or n.value == 0:
            return False
        state = ctypes.cast(prop, POINTER(c_ulong))[0]
        lib.XFree(prop)
        return state == 3            # 3 = IconicState
    except Exception:
        return False


CSS = """
/* 圆角方形 + 灰白极简 */
.window { background-color: #FAFAFA; }
.header { background-color: #FFFFFF; border-bottom: 1px solid #E6E6E6; }
/* 标题栏压细：从 58px 降到 34px，字与装饰同步缩小 */
.header-title { color: #2E2E2E; font-weight: 600; font-size: 13px; }
.header-sub { color: #A0A0A0; font-size: 9px; }

.side { background-color: #FAFAFA; }
/* 侧栏滚动条：常驻、细、灰，明确告诉用户"下面还有内容"。
   不给样式的话 GTK3 用 overlay 滑块，不悬停看不见，用户以为内容被裁了。 */
.side-scroll scrollbar { background-color: transparent; border: none; }
.side-scroll scrollbar slider {
    background-color: #C8C8C8; border-radius: 4px;
    min-width: 8px; min-height: 32px; border: 2px solid #FAFAFA;
}
.side-scroll scrollbar slider:hover { background-color: #A8A8A8; }
.side-scroll scrollbar slider:active { background-color: #8A8A8A; }
.side-scroll scrollbar trough { background-color: transparent; border: none; }
/* 卡片内边距统一交给 CSS：卡片内控件不再各自加 margin，避免叠加错位 */
.card { background-color: #FFFFFF; border: 1px solid #E6E6E6;
        border-radius: 12px; padding: 10px 12px; }

.btn-start { background-color: #4A4A4A; color: #FFFFFF; font-weight: bold;
             border-radius: 10px; padding: 10px 8px;
             background-image: none; box-shadow: none; text-shadow: none; }
.btn-start:hover { background-color: #2E2E2E; }
/* 运行中：绿底白字，按钮本身就是状态指示器 */
.btn-running { background-color: #2E9E4F; color: #FFFFFF; font-weight: bold;
               border-radius: 10px; padding: 10px 8px; }
.btn-running:hover { background-color: #268944; }
/* 暂停：琥珀色，一眼能区分 */
.btn-paused { background-color: #E0A030; color: #FFFFFF; font-weight: bold;
              border-radius: 10px; padding: 10px 8px; }
.btn-paused:hover { background-color: #C98C24; }
.btn-pause { background-color: #ECECEC; color: #3A3A3A; font-weight: bold;
             border-radius: 10px; padding: 10px 8px; }
.btn-pause:hover { background-color: #DEDEDE; }
.btn-stop { background-color: #FFFFFF; color: #5A5A5A; font-weight: bold;
            border: 1px solid #E0E0E0; border-radius: 10px; padding: 10px 8px; }
.btn-stop:hover { background-color: #F2F2F2; }
.btn-nav { background-color: #FFFFFF; color: #5A5A5A;
           border: 1px solid #E6E6E6; border-radius: 10px; padding: 8px; }
.btn-nav:hover { background-color: #F2F2F2; }

.lbl-section { font-weight: 600; font-size: 13px; color: #3A3A3A; }
/* 复选框文字：12px 深灰，可换行不裁切 */
.lbl-check { font-size: 12px; color: #3A3A3A; }
/* 时间行的“从/到”：清晰可读的深灰，14px */
.lbl-inline { font-size: 13px; color: #4A4A4A; font-weight: 500; }
checkbutton { padding: 3px 0; }
/* 勾选框：加粗边框、选中时绿底白勾，状态一眼可辨 */
checkbutton check { min-width: 16px; min-height: 16px; border-radius: 4px;
                    border: 1.5px solid #B0B0B0; background-color: #FFFFFF; }
checkbutton check:checked { background-color: #2E9E4F; border: 1.5px solid #2E9E4F;
                            color: #FFFFFF; }
checkbutton check:checked:hover { background-color: #268944; }
/* 时间输入框：等宽数字，居中，灰底圆角，统一高度 */
.entry-time { font-size: 13px; padding: 3px 6px; border-radius: 7px;
              border: 1px solid #E0E0E0; background-color: #F7F7F7;
              min-height: 24px; }
.entry-time:focus { border-color: #2E9E4F; background-color: #FFFFFF; }
.lbl-cap { font-size: 11px; color: #9A9A9A; padding: 0; margin: 0; }
.lbl-status { font-size: 12px; color: #4A4A4A; }

/* 今日时长用大字：这是用户最想第一眼看到的数 */
.lbl-stats-big { font-size: 22px; font-weight: bold; color: #2B2B2B; }

/* 标题栏按钮：压扁（默认 Gtk 按钮内边距会把 34px 标题栏撑高） */
/* 标题栏内的按钮：字号压小、内边距收窄，具体高度与上下留白在代码里设
   （GTK3 的 CSS margin 对盒子子部件不总生效，用 set_size_request + valign 更稳）。 */
.btn-header { padding: 2px 10px; font-size: 12px; min-height: 0;
              border-radius: 6px; }
/* 后台计时图标按钮：贴最小化左边，尺寸对齐窗口按钮 */
.headerbar button.bg-toggle { padding: 2px 7px; min-height: 22px; min-width: 22px;
                             border-radius: 6px; }
/* 开启态：蓝色描边 + 浅蓝底，一眼能看出当前挂着后台计时 */
.headerbar button.bg-toggle:checked {
    background-color: #E3F0FF; border-color: #3A8EE6; color: #1B6FD1; }
.headerbar button.bg-toggle:checked:hover { background-color: #D2E6FF; }
/* 圆角方形装饰块（随标题栏缩小） */
.geo-a { background-color: #9E9E9E; border-radius: 4px; }
.geo-b { background-color: #CFCFCF; border-radius: 4px; }
.geo-c { background-color: #E3E3E3; border-radius: 4px; }

spin { font-size: 16px; font-weight: bold; }
""".encode("utf-8")

# ---------- 注入用 JS ----------
def _pump_events(max_n=200):
    """把 GTK 事件队列里已排队的事件跑完，最多跑 max_n 轮。

    用途：hide() 之后立刻把这一帧画出来。平时主循环会自己转，
    但退出路径上我们没时间等下一轮 —— 不等，窗口就"按了关闭还在"。
    加上限是防止某些控件持续产生事件（动画/flash）把这里变成死循环。
    """
    try:
        n = 0
        while Gtk.events_pending() and n < max_n:
            Gtk.main_iteration_do(False)
            n += 1
    except Exception:
        pass


def js_inject_auto_reader():
    # 把 auto_reader.js 内容读进来注入
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "auto_reader.js")
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


class WereadApp(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID,
                         flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.webview = None
        self.win = None          # 唯一主窗口；关窗只是隐藏，复用它恢复
        self.interval = 20   # 默认 20 秒/页（用户要求，与 JS 核心一致）
        self.running = False
        self.status_label = None
        self.page_label = None
        self.spin = None
        self.start_btn = None
        self.pause_btn = None
        self._everStarted = False   # 是否开始过（用于按钮状态回显）
        self._firstInject = True    # 程序启动后的首次注入（清除上次停止标记）
        self._local_book = None     # 当前打开的本地书（None = 在微信读书网页）
        # 用户主动点「⌂ 首页」/本地书返回：首页加载后要停在首页，
        # 不能被无人值守又拉回书里（站内点「首页」链接则由 JS 自己记标记）
        self._pending_home_hold = False
        # 阅读时长统计。模块加载失败时为 None，界面显示"—"，其余功能照常。
        self.stats = None
        if ReadingStats is not None:
            try:
                self.stats = ReadingStats(STATS_FILE)
            except Exception as e:
                print("[STATS] 初始化失败:", e, flush=True)
        self.stats_label = None     # 侧栏「今日阅读」大字
        self._stats_save_tick = 0   # 定期落盘的计数器
        # 时间段 / 无人值守
        self.win_switch = None
        self.time_start = None
        self.time_end = None
        self.auto_switch = None
        self.light_switch = None
        self.pure_switch = None
        # 启动时把上次的设置读回来（间隔/时间段/开关都记住）
        self.cfg = load_config()
        try:
            self.interval = int(self.cfg.get("interval", 20))
        except Exception:
            self.interval = 20

    @staticmethod
    def _workarea_size():
        """返回当前显示器工作区尺寸（已扣掉任务栏/面板）。

        直接读 GDK 的 monitor 工作区；取不到时退化成整屏尺寸。
        这样在 1080p + 45px 任务栏的机器上算出来是 1920x1035，
        窗口就不会挡住底部的翻页条。
        """
        try:
            disp = Gdk.Display.get_default()
            mon = disp.get_primary_monitor() or disp.get_monitor(0)
            geo = mon.get_workarea()
            if geo.width > 320 and geo.height > 240:
                return geo.width, geo.height
            geo = mon.get_geometry()
            return geo.width, geo.height
        except Exception:
            try:
                scr = Gdk.Screen.get_default()
                return scr.get_width(), scr.get_height()
            except Exception:
                return 1920, 1080

    def do_activate(self):
        # 关窗后进程仍在后台跑。再次从开始菜单/命令行启动时只恢复原窗口，
        # 绝不重建 WebView —— 重建会中断自动阅读，还可能丢登录态与翻页进度。
        if getattr(self, "win", None) is not None:
            self._restore_window()
            return
        # 关窗隐藏后必须 hold() 住应用，否则 GTK 见到最后一个窗口消失会
        # 自动退出进程 —— 那就又变成「关窗就不读了」。
        self.hold()
        win = Gtk.ApplicationWindow(application=self, title="微信读书 · 自动阅读")
        self.win = win
        # 默认尺寸按"工作区"算，而不是写死 1540x940。
        # 本机屏幕 1920x1080 但底部有 45px 任务栏（_NET_WORKAREA 只有 1035），
        # 写死高度会让窗口底边掉到屏幕外，阅读区底部的"上一页/下一页"被裁掉。
        # 这里取工作区的 96% 再夹到安全范围，保证整窗含翻页条完整可见。
        sw, sh = self._workarea_size()
        w = max(1000, min(1540, int(sw * 0.96)))
        h = max(620, min(940, int(sh * 0.94)))
        win.set_default_size(w, h)
        win.set_position(Gtk.WindowPosition.CENTER)
        win.set_resizable(True)
        try:
            _icon = app_icon_path()
            if _icon:
                win.set_icon_from_file(_icon)     # 设计图标（书 + 闹钟）
            else:
                win.set_icon_name("com.user.wereadautoread")
        except Exception:
            pass
        # 托盘图标不在这里建：Gtk.StatusIcon 要跟面板做一轮 XEmbed 协商，
        # 在 flatpak + UKUI 下可能卡住几十上百毫秒。它跟首屏无关，
        # 挪到窗口显示之后再建，别挡首帧。见 _init_tray_soon()。

        # 加载 CSS
        css_provider = Gtk.CssProvider()
        css_provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), css_provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        win.add(root)

        # ===== 顶部标题栏（GTK 自绘 / CSD）=====
        # 原来是系统装饰（SSD）：最小化/最大化/关闭由窗口管理器画，
        # 程序没有任何办法往那三个按钮里插自己的东西。
        # 改成 Gtk.HeaderBar 自绘标题栏后，三个窗口按钮仍由 GTK 按主题画在最右端，
        # 但可以在它们左边 pack 自己的按钮 —— 这是「后台计时」图标按钮
        # 能贴在最小化左边的唯一办法。
        hb = Gtk.HeaderBar()
        hb.set_show_close_button(True)
        # 标题文字用 custom_title 控制（显示为空），但窗口标题要留着：
        # 任务栏、窗口列表、wmctrl 都靠它识别窗口，清空就成无名窗口了。
        hb.set_title("微信读书 · 自动阅读")
        win.set_titlebar(hb)
        self.header = hb

        # 自定义标题：正常模式留空，后台计时模式显示提示语
        self.header_title = Gtk.Label(label="")
        self.header_title.get_style_context().add_class("header-title")
        # 后台模式下窗口只有 360px 宽，标题文字如果参与最小宽度计算
        # 会把窗口撑到 407（实测）。允许省略，宽度就不会反推上去。
        try:
            self.header_title.set_ellipsize(3)      # Pango.EllipsizeMode.END
            self.header_title.set_max_width_chars(12)
        except Exception:
            pass
        hb.set_custom_title(self.header_title)

        # 左侧灰阶圆角方块（包豪斯几何装饰）
        hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        for cls in ("geo-a", "geo-b", "geo-c"):
            b = Gtk.Box()
            b.get_style_context().add_class(cls)
            b.set_size_request(6, 14)
            b.set_valign(Gtk.Align.CENTER)
            hbox.pack_start(b, False, False, 0)
        hb.pack_start(hbox)
        self.header_left = hbox

        # 本地书的常驻出口：打开本地书时才出现，纯阅读模式下也可见
        # （控制台被藏起来时，这是窗口里唯一的返回入口）。
        self.back_btn = Gtk.Button(label="← 微信读书")
        self.back_btn.get_style_context().add_class("btn-header")
        self.back_btn.set_tooltip_text("退出本地图书，回到微信读书首页（Esc）")
        self.back_btn.connect("clicked", lambda w: self.open_home())
        self.back_btn.set_valign(Gtk.Align.CENTER)
        self.back_btn.set_no_show_all(True)   # 默认不随 show_all 冒出来
        # 纯阅读模式下右侧控制台会被整个隐藏，这里保留一个常驻切换入口，
        # 否则控制台藏起来后 pure_switch 也点不到、无法恢复。
        self.console_btn = Gtk.Button(label="隐藏控制台")
        self.console_btn.get_style_context().add_class("btn-header")
        self.console_btn.set_tooltip_text(
            "切换纯阅读模式（隐藏/显示控制台与网页工具栏），也可按 P 或 C 键")
        self.console_btn.connect("clicked", self.on_console_toggle)
        self.console_btn.set_valign(Gtk.Align.CENTER)

        # 后台计时开关：图标按钮，紧贴最小化按钮左边。
        # 用 ToggleButton 是为了它有「按下」的视觉状态，一眼看出当前开着。
        self.bg_btn = self._make_bg_icon_button()

        # pack_end 的规则是新加的往"远离末端"方向排，所以第一个 pack_end
        # 落在最右边。顺序必须是 bg → console → back，
        # 最终从左到右：back、console、bg，然后是 GTK 的最小化/最大化/关闭。
        hb.pack_end(self.bg_btn)
        hb.pack_end(self.console_btn)
        hb.pack_end(self.back_btn)

        # ===== 主体：左侧 WebView + 右侧控制面板 =====
        main = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        root.pack_start(main, True, True, 0)

        # 左侧浏览器
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        left.set_hexpand(True)   # 阅读界面吃掉所有剩余宽度
        left.set_size_request(900, -1)
        self.left_box = left     # 后台计时模式要把这个 900 的宽度下限放开
        # 持久化 WebView：cookie/登录态保存在应用数据目录，重启不丢
        web_data = os.path.join(DATA_DIR, "webdata")
        web_cache = os.path.join(DATA_DIR, "webcache")
        os.makedirs(web_data, exist_ok=True)
        os.makedirs(web_cache, exist_ok=True)
        dm = GObject.new(WebKit2.WebsiteDataManager,
                         base_data_directory=web_data,
                         base_cache_directory=web_cache)
        ctx = WebKit2.WebContext.new_with_website_data_manager(dm)
        # 关键：把 cookie 落到磁盘，否则登录态只活在内存里，关掉就得重新扫码
        try:
            cookie_file = os.path.join(web_data, "cookies.sqlite")
            dm.get_cookie_manager().set_persistent_storage(
                cookie_file, WebKit2.CookiePersistentStorage.SQLITE)
        except Exception as e:
            print("[WARN] cookie 持久化失败:", e, flush=True)
        self.webview = WebKit2.WebView.new_with_context(ctx)
        # WebView 在网页首帧到达前会先刷一层自己的底色（默认纯白），
        # 和窗口的 #FAFAFA 不一样，启动瞬间会看到一块白斑跳一下。
        # 把 WebView 底色设成同一个灰白，视觉上就无缝了。
        try:
            self.webview.set_background_color(Gdk.RGBA(0.98, 0.98, 0.98, 1.0))
        except Exception:
            pass
        self._setup_webview()
        left.pack_start(self.webview, True, True, 0)
        main.pack_start(left, True, True, 0)

        # 右侧窄竖条控制栏：固定宽度、占满整列高度，全部空间让给阅读界面
        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        side.get_style_context().add_class("side")
        side.set_size_request(SIDEBAR_W - 26, -1)   # 宽度扣掉外层留白
        side.set_hexpand(False)
        side.set_vexpand(True)          # 竖向撑满整个窗口高度
        # 侧栏内容比窗口高时（小屏/矮窗口）底部会被裁掉，
        # 外面套一层滚动区：内容再多也能滚到，不会永久看不见。
        sview = Gtk.ScrolledWindow()
        sview.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        sview.set_size_request(SIDEBAR_W, -1)
        sview.set_hexpand(False)
        sview.set_vexpand(True)
        sview.set_margin_left(6); sview.set_margin_right(14)
        sview.set_margin_top(10); sview.set_margin_bottom(10)
        # 关键：GTK3 默认 overlay 滚动条平时是隐形的，滚动条不悬停根本不出现。
        # 用户看到的就是"下面被切掉了、也没法滚"，压根不知道这里能滚。
        # 关掉 overlay 让它常驻成经典滚动条，宽度看得见、能拖。
        try:
            sview.set_overlay_scrolling(False)
            sview.get_style_context().add_class("side-scroll")
        except Exception as e:
            print("[WARN] 侧栏滚动条设置失败:", e, flush=True)
        sview.add(side)
        self.side = sview
        self.side_inner = side
        # 鼠标在侧栏上滚动时，滚轮事件常常被 WebView 抢去滚网页。
        # 这里在侧栏区域截住滚动事件，优先滚侧栏自己。
        sview.add_events(Gdk.EventMask.SCROLL_MASK)
        sview.connect("scroll-event", self._on_side_scroll)
        main.pack_start(sview, False, True, 0)

        # 今日阅读时长。放最上面，一眼可见。
        stats_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        stats_card.get_style_context().add_class("card")
        stats_card.set_margin_left(12); stats_card.set_margin_right(12)
        stats_card.set_margin_top(4); stats_card.set_margin_bottom(4)
        cap = Gtk.Label(label="今日阅读")
        cap.get_style_context().add_class("lbl-cap")
        cap.set_xalign(0)
        stats_card.pack_start(cap, False, False, 0)
        self.stats_label = Gtk.Label(label="—")
        self.stats_label.get_style_context().add_class("lbl-stats-big")
        self.stats_label.set_xalign(0)
        stats_card.pack_start(self.stats_label, False, False, 0)
        side.pack_start(stats_card, False, False, 0)

        # 间隔设置卡片（左右留白只由卡片 margin 决定，内部 padding 归 CSS）
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.get_style_context().add_class("card")
        card.set_margin_top(4); card.set_margin_bottom(4)
        card.set_margin_left(12); card.set_margin_right(12)
        cap = Gtk.Label(label="基准间隔（秒）")
        cap.get_style_context().add_class("lbl-cap")
        cap.set_xalign(0)
        cap.set_yalign(0.5)
        cap.set_valign(Gtk.Align.CENTER)
        cap.set_margin_bottom(4)
        cap.set_tooltip_text("每页间隔的基准秒数，实际会在 ±3 秒内随机波动，模拟人工阅读节奏")
        card.pack_start(cap, False, False, 0)
        adj = Gtk.Adjustment(value=self.interval, lower=1, upper=120,
                             step_increment=1, page_increment=5)
        self.spin = Gtk.SpinButton(adjustment=adj, climb_rate=1, digits=0)
        self.spin.get_style_context().add_class("spin")
        self.spin.set_value(self.interval)
        self.spin.set_hexpand(True)
        self.spin.set_valign(Gtk.Align.CENTER)
        self.spin.connect("value-changed", self.on_interval_changed)
        card.pack_start(self.spin, False, False, 0)
        side.pack_start(card, False, False, 0)

        # 阅读时间段卡片
        tcard = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        tcard.get_style_context().add_class("card")
        tcard.set_margin_top(4); tcard.set_margin_bottom(4)
        tcard.set_margin_left(12); tcard.set_margin_right(12)

        # 无人值守（默认开启，读回上次设置）
        # 文字精简成短标签：长句子在小侧栏里要换行，一行换行就白白多吃 20px。
        # 完整含义放进 tooltip，鼠标停一下就能看到。
        self.auto_switch = self._make_check("无人值守 · 自动找书、读完换书")
        self.auto_switch.set_tooltip_text("自动找书、读完自动换下一本")
        self.auto_switch.set_active(bool(self.cfg.get("auto_pilot", True)))
        self.auto_switch.connect("toggled", self.on_auto_toggled)
        tcard.pack_start(self.auto_switch, False, False, 0)

        # 时间段（默认开启）
        self.win_switch = self._make_check("仅在时间段内自动阅读")
        self.win_switch.set_tooltip_text("仅在设定的时间段内自动阅读（可跨午夜）")
        self.win_switch.set_active(bool(self.cfg.get("win_enabled", True)))
        self.win_switch.connect("toggled", self.on_win_toggled)
        tcard.pack_start(self.win_switch, False, False, 0)

        # 时间行：与复选框文字自然对齐（不再写死 26px 缩进——那个值随主题变化必然错位）
        trow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        trow.set_margin_left(24)
        trow.set_margin_top(2)
        cap2 = Gtk.Label(label="从")
        cap2.get_style_context().add_class("lbl-inline")
        cap2.set_valign(Gtk.Align.CENTER)
        trow.pack_start(cap2, False, False, 0)
        self.time_start = Gtk.Entry()
        self.time_start.set_text(str(self.cfg.get("time_start") or "08:00"))
        self.time_start.set_max_length(5)
        self.time_start.set_width_chars(7)
        self.time_start.set_alignment(0.5)
        self.time_start.get_style_context().add_class("entry-time")
        self.time_start.set_valign(Gtk.Align.CENTER)   # 与"从"字垂直居中对齐
        self.time_start.connect("changed", self.on_time_changed)
        trow.pack_start(self.time_start, False, False, 0)
        cap3 = Gtk.Label(label="到")
        cap3.get_style_context().add_class("lbl-inline")
        cap3.set_valign(Gtk.Align.CENTER)
        cap3.set_margin_left(4)
        trow.pack_start(cap3, False, False, 0)
        self.time_end = Gtk.Entry()
        self.time_end.set_text(str(self.cfg.get("time_end") or "22:00"))
        self.time_end.set_max_length(5)
        self.time_end.set_width_chars(7)
        self.time_end.set_alignment(0.5)
        self.time_end.get_style_context().add_class("entry-time")
        self.time_end.set_valign(Gtk.Align.CENTER)
        self.time_end.connect("changed", self.on_time_changed)
        trow.pack_start(self.time_end, False, False, 0)
        tcard.pack_start(trow, False, False, 0)
        side.pack_start(tcard, False, False, 0)

        # 外观卡片：浅色主题 / 纯阅读模式
        lcard = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        lcard.get_style_context().add_class("card")
        lcard.set_margin_top(4); lcard.set_margin_bottom(4)
        lcard.set_margin_left(12); lcard.set_margin_right(12)

        self.light_switch = self._make_check("浅色阅读主题（白天护眼模式）")
        self.light_switch.set_tooltip_text("浅色阅读主题（白天护眼）")
        self.light_switch.set_active(bool(self.cfg.get("light_theme", True)))
        self.light_switch.connect("toggled", self.on_look_toggled)
        lcard.pack_start(self.light_switch, False, False, 0)

        self.pure_switch = self._make_check("纯阅读模式（隐藏网页工具栏）")
        self.pure_switch.set_tooltip_text("纯阅读模式（隐藏网页工具栏与侧栏）")
        self.pure_switch.set_active(bool(self.cfg.get("pure_mode", True)))
        self.pure_switch.connect("toggled", self.on_look_toggled)
        lcard.pack_start(self.pure_switch, False, False, 0)

        # 后台计时：窗口缩成小条并置底，被别的窗口盖住也不影响微信计时。
        # 微信只在 document.visibilityState==='visible' 时才计阅读时长
        # （实测：最小化时一次都不上报，可见时每 30 秒上报 rt=30），
        # 所以想挂机刷时长就不能最小化，只能缩小 + 藏到后面。
        self.bg_switch = self._make_check("后台计时（小窗置底，微信照常计时）")
        self.bg_switch.set_tooltip_text(
            "把窗口缩成小条并置于其他窗口下方。微信只在窗口可见时计时，"
            "最小化会导致时长不涨，用这个模式可以一边干别的边挂着。")
        self.bg_switch.set_active(bool(self.cfg.get("bg_mode", False)))
        self.bg_switch.connect("toggled", self.on_bg_toggled)
        lcard.pack_start(self.bg_switch, False, False, 0)

        # 开机自动运行：勾选后写入 ~/.config/autostart，取消则删除
        self.autostart_switch = self._make_check("开机自动运行（登录后启动）")
        self.autostart_switch.set_tooltip_text("开机自动运行")
        self.autostart_switch.set_active(autostart_enabled())
        self.autostart_switch.connect("toggled", self.on_autostart_toggled)
        lcard.pack_start(self.autostart_switch, False, False, 0)

        side.pack_start(lcard, False, False, 0)

        # ===== 本地书架（导入自有图书）=====
        # 原来「导入按钮 + 每本书一个按钮」竖排，5 本书就吃掉 290px，
        # 把侧栏顶到窗口外。改成一行：导入按钮 +「我的书」下拉菜单，
        # 不管有几本书都只占一行高度。
        bcard = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        bcard.get_style_context().add_class("card")
        bcard.set_margin_top(4); bcard.set_margin_bottom(4)
        bcard.set_margin_left(12); bcard.set_margin_right(12)
        imp_btn = Gtk.Button(label="＋ 导入")
        imp_btn.get_style_context().add_class("btn-nav")
        imp_btn.set_tooltip_text("导入 txt / epub / mobi / pdf / word 本地图书")
        imp_btn.connect("clicked", self.on_import_book)
        bcard.pack_start(imp_btn, True, True, 0)
        # 书架：收进菜单，点开才展开，平时只占一个按钮
        self.shelf_btn = Gtk.MenuButton(label="📚 我的书")
        self.shelf_btn.get_style_context().add_class("btn-nav")
        self.shelf_btn.set_tooltip_text("已导入的本地图书")
        self.shelf_menu = Gtk.Menu()
        self.shelf_btn.set_popup(self.shelf_menu)
        bcard.pack_start(self.shelf_btn, True, True, 0)
        self.shelf_box = self.shelf_menu   # _rebuild_shelf 往这里填
        side.pack_start(bcard, False, False, 0)
        self._rebuild_shelf()

        # 按钮区
        btnbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        btnbox.set_margin_left(12); btnbox.set_margin_right(12)
        self.start_btn = Gtk.Button(label="▶  开始自动阅读")
        self.start_btn.get_style_context().add_class("btn-start")
        self.start_btn.connect("clicked", self.on_start)
        btnbox.pack_start(self.start_btn, False, False, 0)

        self.pause_btn = Gtk.Button(label="⏸  暂停 / 继续")
        self.pause_btn.get_style_context().add_class("btn-pause")
        self.pause_btn.connect("clicked", self.on_pause)
        btnbox.pack_start(self.pause_btn, False, False, 0)

        stop_btn = Gtk.Button(label="⏹  停止")
        # X 按钮直接退出应用，后台阅读能力改由这里提供
        bg_btn = Gtk.Button(label="⤓  后台阅读")
        bg_btn.set_tooltip_text(
            "最小化窗口，后台继续自动阅读（任务栏可恢复，回来按 Q 退出）")
        bg_btn.connect("clicked", self._on_bg_read_clicked)
        stop_btn.get_style_context().add_class("btn-stop")
        stop_btn.connect("clicked", self.on_stop)

        try:
            bg_btn.get_style_context().add_class("btn-start")
            # 与 stop_btn 同容器：取 stop_btn 的 parent 逐个尝试
            par = stop_btn.get_parent()
            if par is not None:
                par.pack_start(bg_btn, False, False, 0)
            else:
                bg_btn.set_no_show_all(False)
        except Exception:
            pass
        btnbox.pack_start(stop_btn, False, False, 0)
        side.pack_start(btnbox, False, False, 0)

        # 导航区
        nav = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        nav.set_margin_left(12); nav.set_margin_right(12)
        hb = Gtk.Button(label="← 上一页")
        hb.get_style_context().add_class("btn-nav")
        hb.set_label("⟵")
        hb.set_tooltip_text("上一页（键盘 ←）")
        hb.connect("clicked", lambda w: self.js("window.__WR && window.__WR.flipPrev && window.__WR.flipPrev()"))
        fb = Gtk.Button(label="⟶")
        fb.get_style_context().add_class("btn-nav")
        fb.set_tooltip_text("下一页（键盘 →）")
        fb.connect("clicked", self.on_next_page)
        home = Gtk.Button(label="⌂")
        home.get_style_context().add_class("btn-nav")
        home.set_label("⌂ 首页")
        home.set_tooltip_text("回到微信读书首页（退出本地书）")
        home.connect("clicked", lambda w: self.open_home())
        nav.pack_start(hb, True, True, 0)
        nav.pack_start(fb, True, True, 0)
        nav.pack_start(home, True, True, 0)
        side.pack_start(nav, False, False, 0)

        side.pack_start(self._section_title("状态", "STATUS"), False, False, 0)

        # 状态卡片
        scard = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        scard.get_style_context().add_class("card")
        scard.set_margin_left(12); scard.set_margin_right(12)
        scard.set_margin_top(4); scard.set_margin_bottom(4)
        self.status_label = Gtk.Label(label="● 未开始")
        self.status_label.get_style_context().add_class("lbl-status")
        self.status_label.set_xalign(0)
        self.status_label.set_line_wrap(True)
        self.page_label = Gtk.Label(label="已翻页：0")
        self.page_label.get_style_context().add_class("lbl-status")
        self.page_label.set_xalign(0)
        scard.pack_start(self.status_label, False, False, 0)
        scard.pack_start(self.page_label, False, False, 0)
        side.pack_start(scard, False, False, 0)

        # 本周阅读时长分布（扁长柱状图，柱顶标时长）
        # 先放 Key 卡片：填了就走官方统计，柱状图显示的是微信 server 记的数
        self._official_week = None
        self._official_total = 0
        self._fetching = False
        # 上报健康自愈：见 _check_report_health()
        self._prev_official_total = None
        self._active_acc = 0            # 自上次官方数值上涨以来，累计"在正文页阅读"的秒数
        self._last_reload_at = 0.0
        # 图在上、Key 输入在下（侧栏越往下越次要，输入是一次性的事）
        side.pack_start(self._build_week_chart(), False, False, 0)
        side.pack_start(self._build_official_card(), False, False, 0)
        self._update_week_chart(force=True)

        win.show_all()
        # 初始化外观：默认纯阅读模式下要把控制台收起来、按钮文字同步。
        # 必须在 show_all() 之后，否则 hide() 会被随后的 show_all() 覆盖。
        self._apply_look()
        self._sync_back_btn()
        # 托盘放到首帧之后建，避免它的 XEmbed 握手拖慢窗口出现
        GLib.idle_add(self._init_tray_soon)
        # 有 Key 就先拉一次官方统计，之后每 10 分钟刷新一次
        if (self.cfg.get("weread_api_key") or "").strip():
            GLib.timeout_add(1500, self._official_first)
            GLib.timeout_add_seconds(600, self._official_periodic)
        # 内存看门狗：不管有没有 Key 都要跑
        GLib.timeout_add_seconds(600, self._mem_watchdog)

        # 键盘左右键手动翻页：方向键在 WebView 内也能用，
        # 但有些情况下焦点在侧栏控件上会被吞掉，所以在窗口级兜一层。
        win.add_events(Gdk.EventMask.KEY_PRESS_MASK)
        win.connect("key-press-event", self.on_win_key_press)
        # 关窗 = 隐藏到后台继续读，不再销毁窗口退出进程
        win.connect("delete-event", self.on_win_delete)

        # 窗口映射后校正一次实际尺寸/位置：部分窗口管理器会把 set_default_size
        # 放大到整屏（本机实测 1540x940 被撑成 1920x1044），底边压到任务栏下面，
        # 阅读区底部的"上一页/下一页"就看不见了。这里按工作区硬收一遍。
        win.connect("map-event", self._fit_window)

        # 尺寸突变时先藏后显：WebKit 在窗口刚放大的一瞬间会先把旧画面
        # 拉伸一帧再重绘，看起来就是"卡一下 + 重影"。全屏切换正是最容易
        # 触发这个的场景，所以这里做一次短暂的遮罩。
        win.connect("window-state-event", self._on_window_state)

        # 先把空窗口显示出来，再异步加载网页。
        # 原来顺序是「建 UI → load_uri → 等首屏」，用户看到的是桌面光标转圈
        # 十几秒才有窗口；现在窗口立刻出现，网页在窗口里自己填进来，
        # 感知启动时间从"等首屏"降到"等窗口"。
        self._load_home_soon()

    def _load_home_soon(self):
        """延迟一点点再加载首页，让窗口先完成第一次 map + 首帧。"""
        def go():
            try:
                if self.webview is not None:
                    self._pending_home_hold = False
                    self.webview.load_uri(HOME_URL)
            except Exception as e:
                print("[WARN] 加载首页失败:", e, flush=True)
            return False
        # 50ms 足够让 GTK 走完 map-event 与首次绘制；再短就抢不到先机了
        GLib.timeout_add(50, go)

    def _on_window_state(self, win, event):
        """全屏/最大化切换时抑制 WebView 的拉伸重绘瑕疵。"""
        try:
            changed = event.changed_mask
            st = event.new_window_state
            # 同步内部的全屏标记：用户可能通过窗口管理器（双击标题栏、
            # 右上角全屏按钮）改变状态，不只走 F11。不同步的话下次按
            # F11 会判断反，出现"该退全屏却又进了一次"的怪象。
            if changed & Gdk.WindowState.FULLSCREEN:
                now_full = bool(st & Gdk.WindowState.FULLSCREEN)
                was_full = bool(getattr(self, "_is_fullscreen", False))
                self._is_fullscreen = now_full
                # 侧栏跟随全屏状态，两条入口（F11 / 窗口管理器按钮、
                # 双击标题栏）必须表现一致，否则用户从系统按钮进全屏
                # 会发现侧栏还杵在那儿，屏幕没让给正文。
                side = getattr(self, "side", None)
                if side is not None and now_full != was_full:
                    if now_full:
                        side.hide()
                    else:
                        # 退出全屏按当前设置恢复（纯阅读模式下仍保持隐藏）
                        self._apply_look()
            if changed & (Gdk.WindowState.FULLSCREEN | Gdk.WindowState.MAXIMIZED):
                self._mask_repaint()
            # 后台计时模式下不允许被最小化：最小化 = 微信停止计时。
            # 用 idle 延迟一拍再 deiconify，避免在状态事件回调里直接改状态。
            if changed & Gdk.WindowState.ICONIFIED and \
                    bool(st & Gdk.WindowState.ICONIFIED) and \
                    getattr(self, "_bg_on", False):
                GLib.idle_add(self._bg_restore_if_iconified)
        except Exception as e:
            print("[WARN] window-state 处理失败:", e, flush=True)
        return False

    def _mask_repaint(self):
        """全屏/最大化切换时压住 WebKit 的旧帧拉伸（重影）。

        原理：WebKitGTK 在窗口尺寸突变的瞬间会先把旧画面按新尺寸拉伸
        1~2 帧，然后才重绘 —— 这就是用户看到的"卡一下 + 重影"。
        软件渲染下这个窗口期更长（单帧合成几十毫秒），所以原来写死
        120ms 揭开是不够的：揭开那一刻新帧还没画完，重影照样看得见。

        做法：立刻盖住（opacity 只走合成、不触发布局，代价最低），
        然后等 WebKit 真正把新尺寸的帧画出来再揭开。判断依据是
        WebView 的实际分配尺寸已经稳定、且距切换已过一小段时间。

        揭开时机：单次定时器 + 分级重试（180ms 起，每次 +160ms，
        最多 3 次）。尺寸稳定就提前揭开，避免用户盯着黑屏等。
        """
        wv = self.webview
        if wv is None:
            return
        try:
            wv.set_opacity(0.0)
        except Exception:
            return
        # 连续快速切换（比如连按 F11）时作废旧的一轮，避免旧回调提前揭开
        token = getattr(self, "_mask_token", 0) + 1
        self._mask_token = token
        self._mask_size = None
        self._mask_try = 0
        self._mask_first = None
        GLib.timeout_add(100, self._try_reveal)   # 从 180ms 降到 100ms 提速

    def _try_reveal(self):
        """遮罩分级揭开：尺寸稳定了就揭，最多等 3 轮，之后强制揭开。"""
        token = getattr(self, "_mask_token", 0)
        wv = self.webview
        if wv is None or getattr(self, "_mask_forced", False):
            return False
        try:
            size = wv.get_allocation()
            cur = (size.width, size.height)
        except Exception:
            cur = None
        # 快速通道：WebView 已铺满窗口 = 布局落定，首轮即揭。
        # 原来要"连续两轮一致"（多等 160ms），软件渲染下黑屏 340~500ms，
        # 用户感知为"全屏卡一下"。窗口尺寸突变期间 wv 还是旧尺寸（不相等），
        # 落定后才相等，所以该判据不会在拉伸帧提前揭开。
        try:
            ws = self.win.get_allocation() if self.win is not None else None
            if (cur is not None and ws is not None and
                    cur[0] >= ws.width and cur[1] >= ws.height and
                    ws.width > 0):
                wv.set_opacity(1.0)
                return False
        except Exception:
            pass
        # 记录第一次看到的尺寸；连续两轮一致即认为布局已落定
        if cur is not None and cur == getattr(self, "_mask_size", None):
            try:
                wv.set_opacity(1.0)
            except Exception:
                pass
            return False
        self._mask_size = cur
        self._mask_try = getattr(self, "_mask_try", 0) + 1
        if self._mask_try >= 3:
            # 兜底：不再等，强制揭开，避免一直黑着
            try:
                wv.set_opacity(1.0)
            except Exception:
                pass
            return False
        GLib.timeout_add(80, self._try_reveal)   # 从 160ms 降到 80ms 提速
        return False

    def toggle_fullscreen(self):
        """切换全屏（F11）。全屏时把侧栏一起收掉，整屏让给正文。

        为什么顺手藏侧栏：全屏本身已经是整窗重排，侧栏若还留着，
        GTK 要重新分配两块区域、WebView 再跟着改宽度，等于一次切换里
        做了两轮布局。藏掉侧栏后 WebView 直接铺满，重排只算一遍，
        配合 _mask_repaint 的遮罩，切换就干净了。
        """
        win = self.win
        if win is None:
            return
        try:
            # 用自己记录的状态判断，而不是去问 X11。
            # window.fullscreen()/unfullscreen() 只是"请求"，窗口管理器要过
            # 一小会儿才真的改 _NET_WM_STATE；紧接着再按一次 F11 时
            # get_state() 还报告旧状态，于是"退出全屏"被误判成"进入全屏"，
            # 侧栏就再也回不来了（实测连按两次 F11 侧栏消失不恢复）。
            going_full = not getattr(self, "_is_fullscreen", False)
            if going_full:
                # 先遮再切：遮罩必须在尺寸变化之前落下，否则第一帧拉伸
                # 已经画出来了，遮罩只能盖住后面的帧，重影照样闪一下。
                self._mask_repaint()
                if getattr(self, "side", None) is not None:
                    self.side.hide()
                self._is_fullscreen = True
                win.fullscreen()
                print("[WRUI] 进入全屏", flush=True)
            else:
                self._is_fullscreen = False
                win.unfullscreen()
                # 退出全屏后按当前设置恢复侧栏（纯阅读模式下仍保持隐藏）
                self._apply_look()
                print("[WRUI] 退出全屏", flush=True)
        except Exception as e:
            print("[WARN] 全屏切换失败:", e, flush=True)

    def _fit_window(self, win, event):
        """把窗口收束到工作区内，保证底部翻页条完整可见。"""
        try:
            sw, sh = self._workarea_size()
            cw, ch = win.get_size()
            nw, nh = min(cw, sw), min(ch, sh)
            if (nw, nh) != (cw, ch):
                win.resize(nw, nh)
        except Exception as e:
            print("[WARN] 窗口尺寸校正失败:", e, flush=True)
        # 上次退出时勾着「后台计时」的，这次启动就直接进小窗置底。
        # 必须等窗口 map 之后再切 —— map 之前 resize/move 会被 WM 丢掉。
        if not getattr(self, "_bg_boot_done", False):
            self._bg_boot_done = True
            if bool(getattr(self, "cfg", {}).get("bg_mode", False)):
                GLib.timeout_add(700, self._bg_boot_apply)
        return False   # 不拦截事件，继续正常传播

    def _bg_block_minimize(self, on):
        """后台计时模式下阻止窗口被最小化。

        最小化会让页面 visibilityState 变成 hidden，微信立刻停止计时
        —— 那正是后台计时存在的全部意义。实测 UKUI 并不遵守
        _NET_WM_ALLOWED_ACTIONS 里的 MINIMIZE 位（手动去掉后 xdotool
        windowminimize 照样生效），所以靠两层：

          1) 任务栏/分页器不显示这个窗口 —— 面板上根本没图标可点；
          2) window-state-event 兜底 —— Alt+F9 之类的途径真把它最小化了，
             立刻 deiconify 拉回来。

        退出后台模式时两层都撤销，恢复正常行为。
        """
        win = getattr(self, "win", None)
        if win is None:
            return
        try:
            win.set_skip_taskbar_hint(bool(on))
            win.set_skip_pager_hint(bool(on))
            print("[BG] 任务栏隐藏=%s" % bool(on), flush=True)
        except Exception as e:
            print("[BG] 设置 skip_taskbar 失败:", e, flush=True)

    def _bg_restore_if_iconified(self):
        """后台模式下被最小化时立刻拉回来（延迟执行，避开状态事件回调里改状态）。"""
        if not getattr(self, "_bg_on", False):
            return False
        win = getattr(self, "win", None)
        if win is None:
            return False
        try:
            # deiconify() 在 UKUI 下不生效 —— 实测调用后 WM_STATE 仍是 Iconic。
            # 真正的解法是发 _NET_ACTIVE_WINDOW（等于 `wmctrl -a <id>`），
            # GTK 里对应的就是 present()。
            # 注意：窗口带 _NET_WM_STATE_BELOW 时，WM 会拒绝激活请求，
            # 只回一个 DEMANDS_ATTENTION，状态仍停在 Iconic。
            # 而且摘置底和发激活之间必须留时间让 WM 处理完属性变更，
            # 同一轮里连着做会被当成"仍在置底"而拒绝 —— 所以分三步延迟执行。
            win.set_keep_below(False)
            GLib.timeout_add(120, self._bg_do_present)
            # 无论激活成败，最后都把置底补回去
            GLib.timeout_add(900, self._bg_repin_below)
            print("[BG] 检测到最小化，开始恢复（后台计时需要窗口可见）", flush=True)
        except Exception as e:
            print("[BG] 自动恢复失败:", e, flush=True)
        return False

    # ---- 后台模式下绝不允许被最小化 ----
    # 用户要求：窗口可以被其他窗口覆盖（z-order 不管），
    # 但**绝对不能最小化到任务栏** —— 尤其是点「显示桌面」那一刻，
    # WM 会批量把窗口设成 Iconic，后台计时会因此中断。
    # 这里每秒兜底检查一次，发现被最小化就立刻拉回。
    # 不做置顶（keep_above）：用户明确说可以被覆盖，抢最前反而碍事。
    # 轮询只在后台模式下开，退出即停，正常阅读时不浪费。
    def _bg_start_desktop_watch(self):
        if getattr(self, "_bg_desktop_watch", None) is not None:
            return
        self._bg_desktop_watch = GLib.timeout_add_seconds(1, self._bg_check_desktop)
        print("[BG] 已开启防最小化检测（每秒 1 次，后台模式专用）", flush=True)

    def _bg_stop_desktop_watch(self):
        wid = getattr(self, "_bg_desktop_watch", None)
        if wid is not None:
            try:
                GLib.source_remove(wid)
            except Exception:
                pass
            self._bg_desktop_watch = None

    def _bg_check_desktop(self):
        """每秒检查一次，确保窗口不被最小化。返回 False 停止轮询。

        显示桌面时 WM 会批量最小化窗口，最容易中招；Alt+F9 之类的途径
        也会。这里兜底拉回 —— 用户要求「绝对不能最小化到任务栏」。

        **刻意不置顶**：用户明确说「可以被其他窗口覆盖」，
        所以 z-order 保持置底（keep_below），只保证不被最小化，
        不抢最前面。
        """
        if not getattr(self, "_bg_on", False):
            self._bg_desktop_watch = None
            return False
        win = getattr(self, "win", None)
        if win is None:
            return True
        try:
            # 用 WM_STATE 判断（Gdk.Window.get_state() 不可靠，见函数注释）
            if window_iconified(win):
                why = "显示桌面中" if showing_desktop() else "其他途径"
                print("[BG] 窗口被最小化（%s）→ 拉回，不允许缩到任务栏" % why,
                      flush=True)
                self._bg_restore_if_iconified()
        except Exception:
            pass
        return True

    # CSD 阴影宽度（左, 右, 上, 下）。GTK3 的 CSD 窗口会在内容外画一圈
    # 投影，_GTK_FRAME_EXTENTS 就是这个值 —— 本机实测 26,26,23,29。
    # GTK3 没有读取它的 API（get_frame_extents_impl 是 GTK4 的），
    # 而为了这一件事去 fork xprop / 调 Xlib 都不划算，
    # 直接按 gtk3 默认主题的值写死，取不到也无所谓（退化成 0 只是差一两像素）。
    BG_SHADOW = (26, 26, 23, 29)

    def _bg_shadow_extents(self, win):
        """返回 CSD 阴影的 (左, 右, 上, 下)。"""
        try:
            if win is not None and not win.get_decorated():
                return 0, 0, 0, 0     # 无装饰时没有阴影
        except Exception:
            pass
        return self.BG_SHADOW

    def _bg_do_present(self):
        """真正发激活请求（延后一拍，等 WM 处理完"取消置底"）。"""
        if not getattr(self, "_bg_on", False):
            return False
        win = getattr(self, "win", None)
        if win is None:
            return False
        try:
            win.deiconify()
            win.present()
        except Exception as e:
            print("[BG] present 失败:", e, flush=True)
        return False

    def _bg_repin_below(self):
        """恢复被最小化的窗口后，把置底补回去。"""
        if not getattr(self, "_bg_on", False):
            return False
        win = getattr(self, "win", None)
        if win is None:
            return False
        try:
            win.set_keep_below(True)
        except Exception:
            pass
        return False

    def _bg_refit(self):
        """后台模式：布局稳定后把窗口尺寸再压一次。

        GTK 的几何提示是按子控件的最小尺寸算的，首帧布局完成后会覆盖
        我们设的 resize 值（实测 360x120 被撑成 407x219）。
        """
        if not getattr(self, "_bg_on", False):
            return False
        win = getattr(self, "win", None)
        if win is None:
            return False
        try:
            sw, sh = self._workarea_size()
            w = min(self.BG_W, max(240, sw))
            h = min(self.BG_H, max(99, sh))
            cw, ch = win.get_size()
            print("[BG] 校正前 GTK尺寸=%dx%d 目标=%dx%d" % (cw, ch, w, h), flush=True)
            # win.resize() 在这里不管用：CSD 窗口下 GTK 认为自己已经是目标尺寸
            # （get_size 返回 360x120），但 WM 实际给的是 412x219 —— 两者差一圈
            # 装饰。直接对 Gdk 底层窗口 resize 才能真正压下去。
            # CSD 阴影补偿。
            # _GTK_FRAME_EXTENTS 是 (左, 右, 上, 下) 的阴影宽度，
            # GTK 里窗口的「尺寸」包含这圈阴影，但可见内容只有中间一块。
            # 实测 360x120 + 阴影(26,26,23,29) 的内容区右边界在 1893、
            # 底边界在 1004 —— 离屏幕右缘差 27px、离面板差 31px。
            # 所以要让「内容」贴死右下角，得把窗口整体往右下多推一个阴影宽度，
            # 并把尺寸加大同样数值。
            el, er, et, eb = self._bg_shadow_extents(win)
            gw = win.get_window()
            if gw is not None:
                # resize 必须走 Gdk：CSD 窗口下 win.resize() 不生效
                # （get_size 说已是目标值，WM 实际给的大一圈）。
                gw.resize(w + el + er, h + et + eb)
                # 必须紧跟一次 move：resize 会让 WM 重新摆位置，
                # 之前 move 的坐标会被丢掉。
                gw.move(max(0, sw - w - el), max(0, sh - h - et))
                print("[BG] resize %dx%d + move (%d,%d)（阴影 %d,%d,%d,%d）"
                      % (w + el + er, h + et + eb, sw - w - el, sh - h - et,
                         el, er, et, eb), flush=True)
            else:
                win.resize(w + el + er, h + et + eb)
            # 位置已经在上面的 gw.move 里做了，这里不再重复 move：
            # Gtk 的 win.move 会额外补偿一次阴影，叠加使用会偏移两倍。
            # 坐标推导（写在 gw.move 那行）：
            #   外框右下角要落在 (sw+er, sh+eb)，溢出的阴影被屏幕裁掉不可见。
        except Exception as e:
            print("[BG] 二次校正失败:", e, flush=True)
        return False

    def _bg_boot_apply(self):
        """开机进入后台计时模式（延迟到窗口 map 完成后再切）。"""
        self._bg_on = False      # 先复位，让 _set_bg_mode 能进去
        try:
            self._set_bg_mode(True)
        except Exception as e:
            print("[BG] 启动应用后台模式失败:", e, flush=True)
        return False

    # ---- 关窗后台运行 / 恢复 / 彻底退出 ----
    def on_win_delete(self, win, event):
        """点窗口 X：彻底退出。

        旧行为是 iconify 最小化、进程留在后台继续翻页 —— 用户不知道
        「要按 Q 才真退出」，感觉"关不掉"，且 WebKit 三个子进程整套
        常驻吃内存。现改为直接走 quit_app()：窗口立即消失、停阅读、
        释放 hold、主循环退出，进程与 WebKit 全部回收。
        后台续读功能保留：控制面板新增「⤓ 后台阅读」按钮主动触发。
        """
        self.quit_app()
        return True   # 阻止 GTK 默认销毁（quit_app 负责收尾）

    def _on_bg_read_clicked(self, btn):
        """「后台阅读」：最小化窗口，后台继续自动翻页（不计时长）。

        走 iconify()，任务栏会留图标，点它就能回来。
        （曾经改成 withdraw() 退到托盘、任务栏不留图标，后来撤回了——
        用户要的是任务栏保留图标。托盘图标仍在，单击也能恢复。）
        """
        try:
            if self.win is not None:
                self.win.iconify()
            self._set_render_priority(False)
            print("[WRBG] 手动转入后台继续自动阅读（任务栏可恢复，回来按 Q 退出）",
                  flush=True)
        except Exception as e:
            print("[WRBG] 后台阅读失败: %r" % (e,), flush=True)

    # ---- 系统托盘 ----
    def _init_tray_soon(self):
        """首帧画完后再建托盘图标（idle 回调，只跑一次）。"""
        try:
            self._init_tray()
        except Exception as e:
            print("[WRBG] 托盘延后初始化失败: %r" % (e,), flush=True)
        return False

    def _init_tray(self):
        """建系统托盘图标。单击=恢复/隐藏切换，右键=菜单（退出）。

        用 Gtk.StatusIcon（legacy XEmbed 托盘），因为系统里没有
        AppIndicator3/AyatanaAppIndicator3（都不可用），flatpak 运行时
        里也没有。UKUI panel 的 statusnotifier 插件两种托盘都收。
        """
        if getattr(self, "tray", None) is not None:
            return
        try:
            self.tray = Gtk.StatusIcon()
        except Exception as e:
            print("[WRBG] 托盘创建失败: %r（不影响主功能）" % (e,), flush=True)
            self.tray = None
            return
        # 用设计好的图标（书 + 闹钟），和窗口、启动器保持一致
        try:
            _icon = app_icon_path()
            if _icon:
                self.tray.set_from_file(_icon)
            else:
                self.tray.set_from_icon_name("com.user.wereadautoread")
        except Exception:
            try:
                self.tray.set_from_stock(Gtk.STOCK_INFO)
            except Exception:
                pass
        self.tray.set_tooltip_text("微信读书 · 自动阅读\n单击：恢复/隐藏窗口")
        self.tray.set_visible(True)
        self.tray.connect("activate", self._on_tray_activate)
        self.tray.connect("popup-menu", self._on_tray_menu)
        print("[WRBG] 托盘图标已就绪", flush=True)

    def _on_tray_activate(self, icon):
        """托盘单击：可见则最小化，已最小化则恢复。"""
        win = getattr(self, "win", None)
        if win is not None and win.get_visible():
            try:
                win.iconify()
                self._set_render_priority(False)
                print("[WRBG] 托盘单击 → 最小化（任务栏留图标，微信继续翻页）",
                      flush=True)
            except Exception as e:
                print("[WRBG] 最小化失败: %r" % (e,), flush=True)
        else:
            self._restore_window()

    def _on_tray_menu(self, icon, button, time):
        """托盘右键菜单：恢复 / 彻底退出。"""
        menu = Gtk.Menu()
        mi_show = Gtk.MenuItem(label="显示窗口")
        mi_show.connect("activate", lambda *_: self._restore_window())
        menu.append(mi_show)
        mi_quit = Gtk.MenuItem(label="彻底退出")
        mi_quit.connect("activate", lambda *_: self.quit_app())
        menu.append(mi_quit)
        menu.show_all()
        menu.popup(None, None, None, None, button, time)

    def _set_render_priority(self, foreground):
        """窗口最小化/恢复时降低 WebKit 的后台开销。

        先说明结论：WebKitGTK 4.1 没有暴露"设置可见性"的 API
        （只有 GTK4 的 WebKit 才有），所以不能直接把渲染挂起。
        这里做两件确实有效的事：

        ① 最小化时静音媒体：页面里的音频/视频不再解码，省掉一大块
           CPU。自动翻页是纯 JS + DOM 操作，不受影响。
        ② 恢复时不重复设置，避免无谓的属性变更触发重绘。

        真正让后台翻页继续的是宿主每 3 秒的 GLib 轮询（不受 WebKit
        节流影响），这条链路一直是通的，所以最小化不影响阅读。
        """
        wv = self.webview
        if wv is None:
            return
        if getattr(self, "_render_fg", None) == foreground:
            return
        self._render_fg = foreground
        try:
            wv.set_is_muted(not foreground)
        except Exception:
            pass

    def _restore_window(self):
        """重新显示窗口。show_all() 会把纯阅读模式隐藏的侧栏也显示出来，
        所以恢复后必须重新 _apply_look() 收回去。"""
        win = getattr(self, "win", None)
        if win is None:
            return
        win.deiconify()      # 从任务栏最小化状态还原
        win.show_all()
        # 恢复可见：把渲染优先级调回前台，否则一直停留在后台低帧率，
        # 用户会觉得"窗口回来了但画面还卡着"。
        self._set_render_priority(True)
        win.present()
        self._apply_look()
        self._sync_back_btn()
        # 重新读一次书架：后台可能导入过书，或上次关闭前刚导入
        try:
            self._rebuild_shelf()
        except Exception:
            pass
        print("[WRBG] 窗口已恢复", flush=True)

    def quit_app(self):
        """真正退出：停掉自动阅读，释放 hold，结束进程。

        退出慢的原因：WebKit 要逐个回收 Web/Network/GPU 三个子进程，
        软件渲染下每个都要等一轮超时，用户按 Q 后窗口会僵在那里好几秒。
        做法是「先让窗口消失，再慢慢收尾」——立刻 hide() 窗口，用户
        感知上已经关掉了；之后才去调 stop、落盘、quit，慢也看不见。
        """
        self.running = False
        # ① 先撤窗口：视觉上立即关闭，这是用户唯一能感知的部分
        try:
            if self.win is not None:
                self.win.hide()
            # 光 hide() 只是把请求排进队列，主循环忙着的时候这一帧不会立刻画出来，
            # 用户看到的就是"点了关闭窗口还在"。这里强制把队列里的事件跑完。
            _pump_events()
        except Exception:
            pass
        # ② 通知网页停止（不等待回调，发出去就行）
        try:
            self.js("window.__WR && window.__WR.stop && window.__WR.stop()")
        except Exception:
            pass
        print("[WRBG] 彻底退出", flush=True)
        self._flush_stats()
        self.release()   # 抵消 do_activate 里的 hold()，否则 quit 后主循环不退

        # ③ 给 GTK 一轮机会先把窗口销毁画出来，再退出主循环。
        #    直接 self.quit() 会让销毁和退出挤在同一帧，反而更卡。
        def _bye():
            try:
                self.quit()
            except Exception:
                pass
            # quit() 只是让主循环退出；之后 Python 还要跑 WebKit/GTK 的
            # 析构（Web/Network/GPU 三个子进程逐个回收），软件渲染下能拖好几秒，
            # 这期间任务栏图标和进程都还挂着。
            # 设置和统计在 ② 已经落过盘，这里直接硬退出，不做任何清理。
            try:
                _pump_events()
            except Exception:
                pass
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except Exception:
                pass
            os._exit(0)

        GLib.timeout_add(80, _bye)

    def _web_input_focused(self):
        """网页里的输入框（搜索/评论等）是否正在输入。

        快捷键是窗口级的，不判断焦点的话，用户在站内搜索框打 "b"/"q"
        会被当成"加书签"/"退出程序"。这里用 JS 查一次 activeElement，
        结果缓存到 self._input_focus，配合 key-press 的异步判断使用。
        """
        return bool(getattr(self, "_input_focus", False))

    def _refresh_input_focus(self):
        """异步刷新"网页输入框是否聚焦"，供下一次按键判断（约 2s 内有效）。"""
        def cb(v):
            self._input_focus = (v == "true")
        try:
            self.js(
                "(function(){"
                "  var a=document.activeElement; if(!a) return 'false';"
                "  var t=(a.tagName||'').toUpperCase();"
                "  return (t==='INPUT'||t==='TEXTAREA'||a.isContentEditable)?'true':'false';"
                "})()", cb)
        except Exception:
            pass
        return False

    def on_win_key_press(self, widget, event):
        """键盘快捷键（全窗口生效）：←/→ 翻页，B 书签，P/C 切换纯阅读模式，Q 彻底退出。

        微信读书网页本身对方向键的响应不稳定（有时焦点在侧栏、
        有时网页吞掉按键），所以统一由宿主接管，行为可预期。
        选 B（Bookmark）而非空格/Alt：空格易误触且网页会拿去滚动，
        Alt 是 GTK 修饰键有吞键陷阱；B 语义直观、不会被 WebView 消费。
        P（Pure）/ C（Console）都能切换纯阅读模式——控制台藏起来后靠它恢复。
        输入框里不拦截，保证还能正常编辑（含站内搜索框）。
        """
        key = event.keyval
        is_flip = key in (Gdk.KEY_Left, Gdk.KEY_Right, Gdk.KEY_KP_Left, Gdk.KEY_KP_Right)
        is_bookmark = key in (Gdk.KEY_b, Gdk.KEY_B)
        is_pure = key in (Gdk.KEY_p, Gdk.KEY_P, Gdk.KEY_c, Gdk.KEY_C)
        is_quit = key in (Gdk.KEY_q, Gdk.KEY_Q)
        is_full = key == Gdk.KEY_F11
        if not (is_flip or is_bookmark or is_pure or is_quit or is_full):
            return False
        # 输入框/数字框里 b/p/c 是输入字符、方向键是移光标，都不能拦截
        focus = widget.get_focus()
        if isinstance(focus, (Gtk.Entry, Gtk.SpinButton)):
            return False
        # 网页输入框（站内搜索等）同理：先按上次探测结果判断，再顺手刷新
        if self._web_input_focused():
            self._refresh_input_focus()
            return False
        self._refresh_input_focus()
        # 带 Ctrl/Alt 的留给系统快捷键（Ctrl+B 等不当书签）
        mods = (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK)
        if getattr(event, "state", 0) & mods:
            return False
        if is_full:
            self.toggle_fullscreen()
        elif is_quit:
            self.quit_app()
        elif is_bookmark:
            self.js("window.__WR && window.__WR.toggleBookmark && window.__WR.toggleBookmark()")
        elif is_pure:
            self.toggle_pure()
        elif key in (Gdk.KEY_Right, Gdk.KEY_KP_Right):
            self.js("window.__WR && window.__WR.flip && window.__WR.flip()")
        else:
            self.js("window.__WR && window.__WR.flipPrev && window.__WR.flipPrev()")
        return True

    def on_console_toggle(self, btn):
        """标题栏「隐藏/显示控制台」按钮：切换纯阅读模式。"""
        self.toggle_pure()

    # ---- 阅读统计 ----
    # ---------- 微信读书官方阅读统计 ----------
    # 官方 Skills API：POST i.weread.qq.com/api/agent/gateway
    #   api_name=/readdata/detail, mode=weekly, baseTime=0（当前周）
    # 返回里 readTimes 是「按天分桶的秒数」字典（key=当天时间戳），
    # totalReadTime 是本周期总和（秒）。
    # Key 从 https://weread.qq.com/r/weread-skills 取，形如 wrk-xxxx。
    WEREAD_GATEWAY = "https://i.weread.qq.com/api/agent/gateway"

    def _build_official_card(self):
        """侧栏里填官方 API Key 的小卡片（放在柱状图上方）。"""
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        card.get_style_context().add_class("card")
        card.set_margin_left(8); card.set_margin_right(8)
        card.set_margin_top(4); card.set_margin_bottom(2)

        head = Gtk.Label(label="官方阅读时长")
        head.set_xalign(0)
        head.get_style_context().add_class("lbl-inline")
        card.pack_start(head, False, False, 0)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self.wr_key_entry = Gtk.Entry()
        self.wr_key_entry.set_placeholder_text("wrk-...")
        self.wr_key_entry.set_text((self.cfg.get("weread_api_key") or ""))
        self.wr_key_entry.set_hexpand(True)
        self.wr_key_entry.set_width_chars(10)
        self.wr_key_entry.set_tooltip_text(
            "微信读书官方统计的 API Key，在 weread.qq.com/r/weread-skills 获取。\n"
            "填了之后柱状图显示官方数据，不填则用本机估算。")
        self.wr_key_entry.connect("activate", self.on_save_wr_key)
        row.pack_start(self.wr_key_entry, True, True, 0)

        btn = Gtk.Button(label="⟳")
        btn.set_tooltip_text("保存并拉取官方数据")
        btn.get_style_context().add_class("btn-header")
        btn.set_valign(Gtk.Align.CENTER)
        btn.connect("clicked", self.on_save_wr_key)
        row.pack_start(btn, False, False, 0)
        card.pack_start(row, False, False, 0)
        return card

    def on_save_wr_key(self, _w=None):
        key = (self.wr_key_entry.get_text() or "").strip()
        self.cfg["weread_api_key"] = key
        save_config(self.cfg)
        if not key:
            self._official_week = None
            self._update_week_chart(force=True)
            self._set_status("● 已清除 API Key，柱状图改回本机估算")
            return
        if not key.startswith("wrk-"):
            self._set_status("● Key 格式不对，应以 wrk- 开头")
            return
        self._set_status("● 正在拉取官方阅读统计…")
        self._fetch_official_week(force=True)

    def _fetch_official_week(self, force=False):
        """后台线程拉本周官方数据，避免卡住界面（网络慢时尤其明显）。"""
        key = (self.cfg.get("weread_api_key") or "").strip()
        if not key:
            return
        if getattr(self, "_fetching", False) and not force:
            return
        self._fetching = True

        def work():
            payload = json.dumps({
                "api_name": "/readdata/detail",
                "mode": "weekly",
                "baseTime": 0,          # 0 = 当前周期，服务端会归一到本周一
                "skill_version": "1.0.3",
            }).encode()
            req = urllib.request.Request(
                self.WEREAD_GATEWAY, data=payload, method="POST",
                headers={
                    "Authorization": "Bearer " + key,
                    "Content-Type": "application/json",
                    "User-Agent": "weread-auto/1.3.7",
                })
            try:
                with urllib.request.urlopen(req, timeout=12) as resp:
                    body = resp.read().decode("utf-8", "ignore")
                data = json.loads(body)
                GLib.idle_add(self._apply_official_week, data)
            except urllib.error.HTTPError as e:
                tip = "Key 无效或已过期" if e.code in (401, 403) else f"HTTP {e.code}"
                GLib.idle_add(self._official_failed, tip)
            except Exception as e:
                GLib.idle_add(self._official_failed, str(e)[:60])

        threading.Thread(target=work, daemon=True).start()

    def _official_failed(self, why):
        self._fetching = False
        print("[WRS] 官方统计拉取失败:", why, flush=True)
        self._set_status("● 官方统计拉取失败：%s" % why)
        return False

    def _apply_official_week(self, data):
        """把 /readdata/detail 的回包折算成「本周七天秒数」。"""
        self._fetching = False
        try:
            import datetime
            # 网关有时候 HTTP 200 但 errcode 非 0，这种要当失败处理
            errcode = data.get("errcode")
            if errcode not in (0, None) or (data.get("errmsg") and not data.get("readTimes")):
                self._official_failed(str(data.get("errmsg") or ("errcode %s" % errcode)))
                return False
            rt = data.get("readTimes") or {}
            base = int(data.get("baseTime") or 0)
            if base > 0:
                monday = datetime.date.fromtimestamp(base)   # 服务端已归一化到本周一
            else:
                today = datetime.date.today()
                monday = today - datetime.timedelta(days=today.weekday())

            week = [0] * 7
            for k, v in rt.items():
                try:
                    d = datetime.date.fromtimestamp(int(k))
                    sec = int(v)
                except (TypeError, ValueError):
                    continue
                idx = (d - monday).days
                if 0 <= idx < 7:
                    week[idx] += max(0, sec)

            self._official_week = week
            self._official_total = int(data.get("totalReadTime") or sum(week))
            self._check_report_health(self._official_total)
            self._official_days = int(data.get("readDays") or 0)
            print("[WRS] 官方本周:", week, "合计", self._official_total, "秒", flush=True)
            self._update_week_chart(force=True)
            self._set_status("● 已同步官方阅读时长（本周 %s）"
                             % fmt_duration(self._official_total))
        except Exception as e:
            print("[WRS] 官方数据解析失败:", e, flush=True)
            self._set_status("● 官方数据解析失败，先按本机估算显示")
        return False

    # ---------- 内存：定期回收 + WebKit 渲染进程看门狗 ----------
    def _webkit_rss_mb(self):
        """读自己名下的 WebKitWebProcess 占用（MB）。

        实测：连跑 30 小时后这个进程能涨到 670MB+，而主进程只有 110MB。
        真正的内存大头在渲染进程，宿主自己省不了多少。
        """
        total = 0
        me = os.getpid()
        try:
            for pid in os.listdir("/proc"):
                if not pid.isdigit():
                    continue
                try:
                    # 进程名在 /proc/*/comm 里会被截断到 15 字符（WebKitWebProces），
                    # 用 startswith 判断，别拿全名比。
                    with open("/proc/%s/comm" % pid, encoding="utf-8", errors="ignore") as f:
                        if not f.read().strip().startswith("WebKitWeb"):
                            continue
                    with open("/proc/%s/status" % pid, encoding="utf-8", errors="ignore") as f:
                        txt = f.read()
                    if "\nPPid:\t%d" % me not in txt:
                        continue
                    for line in txt.splitlines():
                        if line.startswith("VmRSS:"):
                            total += int(line.split()[1]) // 1024
                except Exception:
                    continue
        except Exception:
            return 0
        return total

    def _mem_trim(self):
        """把 Python 侧空闲内存还给系统（glibc 默认不还）。"""
        try:
            import gc
            gc.collect()
        except Exception:
            pass
        try:
            import ctypes
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass

    def _mem_watchdog(self):
        """每 10 分钟看一眼：渲染进程太大就重载页面（唯一能真正回收的办法）。"""
        mb = self._webkit_rss_mb()
        limit = int(self.cfg.get("webkit_mem_limit_mb", 800))
        if mb:
            print("[MEM] WebKitWebProcess %d MB（阈值 %d）" % (mb, limit), flush=True)
        self._mem_trim()
        if mb and mb > limit:
            now = time.monotonic()
            if now - getattr(self, "_last_mem_reload", 0.0) > 3600:
                self._last_mem_reload = now
                print("[MEM] 渲染进程 %d MB 超阈值，重载页面回收内存" % mb, flush=True)
                self._set_status("● 内存占用 %d MB，重载页面回收中…" % mb)
                try:
                    if self.webview is not None:
                        self.webview.reload()
                except Exception as e:
                    print("[MEM] 重载失败:", e, flush=True)
        return True

    # ---------- 上报健康自愈 ----------
    def _check_report_health(self, total):
        """官方数字不动、但我们确实在读 → 重载页面。

        实测（2026-12-05）：应用连续跑 18 小时后，微信那边的上报悄悄失效——
        页面自身状态仍是 running=true / reader=true / visible，本地统计照涨，
        但服务端的阅读时长纹丝不动。手动重启应用后立刻恢复（7668→7758 秒）。

        所以这里做个看门狗：只要「我们认定在正文页阅读的时间」累积够久，
        而官方总计一点没涨，就重载一次页面，把上报通道重新拉起来。
        有官方 Key 才启用；没 Key 无从判断，不动作。
        """
        import time as _t
        now = _t.monotonic()
        prev = getattr(self, "_prev_official_total", None)
        if prev is None or total > prev:
            # 第一次取到，或者官方在涨 —— 健康，清零计数
            self._prev_official_total = total
            self._active_acc = 0
            return

        # 官方没涨：看这期间我们累计了多少"真正在正文页"的时间
        if self._active_acc < 1200:          # 20 分钟
            return
        if now - getattr(self, "_last_reload_at", 0.0) < 1800:   # 半小时内只重载一次
            return

        self._last_reload_at = now
        self._active_acc = 0
        print("[WRS] 官方计数停滞 20 分钟，重载页面尝试恢复上报", flush=True)
        self._set_status("● 云端计数停滞，正在重载页面恢复…")
        try:
            if self.webview is not None:
                self.webview.reload()
        except Exception as e:
            print("[WRS] 重载失败:", e, flush=True)

    # ---------- 本周阅读时长柱状图 ----------
    # 侧栏只有 ~200px 宽，所以做成「扁长」：矮一点、七根柱子并排，
    # 柱顶直接标时长，下面一行周一~周日。不画 Y 轴刻度（宽度不够，
    # 而且柱顶数字已经比刻度更直接）。
    WEEK_CN = ("一", "二", "三", "四", "五", "六", "日")

    @staticmethod
    def _fmt_short(sec):
        """柱顶的紧凑时长：45m / 8.7h。0 或不足 1 分钟返回空串。"""
        try:
            sec = int(sec or 0)
        except (TypeError, ValueError):
            return ""
        if sec < 60:
            return ""
        minutes = sec // 60
        if minutes < 60:
            return "%dm" % minutes
        return "%.1fh" % (minutes / 60.0)

    def _build_week_chart(self):
        """建「本周阅读时长」卡片（放进侧栏滚动区）。"""
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        card.get_style_context().add_class("card")
        # 比别的卡片少留一点左右边距：柱子要 7 根，横向空间越多越好
        card.set_margin_left(8); card.set_margin_right(8)
        card.set_margin_top(4); card.set_margin_bottom(6)

        self.week_area = Gtk.DrawingArea()
        # 扁：84px 高，其中上下各留 13px 给数字和周几
        self.week_area.set_size_request(-1, 84)
        self.week_area.connect("draw", self._draw_week_chart)
        card.pack_start(self.week_area, False, False, 0)

        self._week_data = [0] * 7
        self._week_today = 0
        return card

    def _update_week_chart(self, force=False):
        """重算本周数据，有变化才重绘（避免每次轮询都刷一遍）。

        优先用官方统计（微信读书 server 记的那份），拿不到才退回本机估算。
        """
        area = getattr(self, "week_area", None)
        if area is None:
            return

        off = getattr(self, "_official_week", None)
        if off:
            data, src = list(off), "official"
            today = -1
            try:
                import datetime
                today = datetime.date.today().weekday()
            except Exception:
                pass
        elif self.stats is not None:
            try:
                data, today = self.stats.week_seconds()
            except Exception:
                data, today = [0] * 7, -1
            src = "local"
        else:
            data, today, src = [0] * 7, -1, "local"

        if not force and data == getattr(self, "_week_data", None) \
                and today == getattr(self, "_week_today", None) \
                and src == getattr(self, "_week_src", None):
            return
        self._week_data = data
        self._week_today = today
        self._week_src = src

        try:
            total = sum(data)
            peak = max(data) if data else 0
            tail = "（官方）" if src == "official" else "（本机估算，填 Key 可显示官方数据）"
            if peak > 0:
                who = self.WEEK_CN[data.index(peak)]
                area.set_tooltip_text("本周共 %s · 周%s最多 %s%s"
                                      % (fmt_duration(total), who, fmt_duration(peak), tail))
            else:
                area.set_tooltip_text(("本周还没有阅读记录" if src == "official"
                                       else "本周还没有本机阅读记录") + tail)
        except Exception:
            pass
        area.queue_draw()

    def _draw_week_chart(self, area, cr):
        """DrawingArea 的 draw 回调：拿到分配尺寸，交给纯绘图函数。"""
        self._paint_week(cr, area.get_allocated_width(), area.get_allocated_height())
        return False

    def _paint_week(self, cr, W, H):
        """把七根柱子画到任意 cairo 上下文上。

        单独拆出来是为了能离屏渲染成 PNG 做验证 —— 不用真开窗口。
        坐标全部按传入的 W/H 算，缩放窗口不会错位。
        """
        data = getattr(self, "_week_data", [0] * 7) or [0] * 7
        today = getattr(self, "_week_today", -1)

        pad_top = 13.0      # 柱顶数字
        pad_bot = 16.0      # 底部周几（留够，否则汉字下缘会被裁掉）
        base_y = H - pad_bot
        max_h = max(1.0, base_y - pad_top)

        slot = W / 7.0
        bw = max(6.0, min(18.0, slot * 0.56))
        vmax = max(data) if data else 0

        def set_color(r, g, b, a=1.0):
            cr.set_source_rgba(r / 255.0, g / 255.0, b / 255.0, a)

        # 基线
        set_color(0xEA, 0xEC, 0xEF)
        cr.set_line_width(1)
        cr.move_to(0, base_y + 0.5)
        cr.line_to(W, base_y + 0.5)
        cr.stroke()

        desc_val = Pango.FontDescription("Sans 7")
        desc_day = Pango.FontDescription("Sans 8")

        def draw_text(text, cx, y, desc, rgb):
            if not text:
                return
            try:
                lay = PangoCairo.create_layout(cr)
                lay.set_font_description(desc)
                lay.set_text(text, -1)
                tw, _th = lay.get_pixel_size()
                cr.move_to(cx - tw / 2.0, y)
                set_color(*rgb)
                PangoCairo.show_layout(cr, lay)
            except Exception:
                pass

        if vmax <= 0:
            # 空状态：别画一排 0 高的柱子，看着像坏了
            draw_text("本周还没有阅读记录", W / 2.0, base_y - 24,
                      Pango.FontDescription("Sans 8"), (0x9A, 0xA0, 0xA6))
            for i in range(7):
                draw_text(self.WEEK_CN[i], (i + 0.5) * slot, base_y + 2, desc_day,
                          (0x1E, 0x7B, 0xE8) if i == today else (0xA8, 0xAE, 0xB6))
            return

        for i, v in enumerate(data):
            cx = (i + 0.5) * slot
            is_today = (i == today)
            h = 0.0 if v <= 0 else max(3.0, max_h * (v / float(vmax)))

            if h > 0:
                # 柱子颜色：最高的一根深蓝，其余浅蓝
                if v == vmax:
                    set_color(0x1E, 0x7B, 0xE8)
                else:
                    set_color(0x6F, 0xB3, 0xF7)
                x = cx - bw / 2.0
                y = base_y - h
                r = min(3.0, h / 2.0, bw / 2.0)
                # 圆顶矩形：下面直角、上面圆角
                cr.move_to(x, base_y)
                cr.line_to(x, y + r)
                cr.arc(x + r, y + r, r, 3.14159, 4.71239)       # 左上角
                cr.line_to(x + bw - r, y)
                cr.arc(x + bw - r, y + r, r, 4.71239, 6.28319)  # 右上角
                cr.line_to(x + bw, base_y)
                cr.close_path()
                cr.fill()

            # 柱顶时长：柱子上方 2px
            label = self._fmt_short(v)
            if label:
                ly = (base_y - h) - 11.0 if h > 0 else (base_y - 11.0)
                draw_text(label, cx, max(0.0, ly), desc_val, (0x6B, 0x72, 0x80))

            draw_text(self.WEEK_CN[i], cx, base_y + 2, desc_day,
                      (0x1E, 0x7B, 0xE8) if is_today else (0xA8, 0xAE, 0xB6))

    def _official_first(self):
        """窗口起来后拉第一次（不跟首帧抢时间）。"""
        self._fetch_official_week()
        return False

    def _official_periodic(self):
        """每 10 分钟同步一次。返回 True 保持定时器。"""
        self._fetch_official_week()
        return True

    def _flush_stats(self):
        if self.stats is None:
            return
        try:
            self.stats.save(force=True)
        except Exception as e:
            print("[STATS] 退出保存失败:", e, flush=True)

    def toggle_pure(self):
        """切换纯阅读模式（含 GTK 控制台 + 网页工具栏）。"""
        if getattr(self, "pure_switch", None) is not None:
            self.pure_switch.set_active(not self.pure_switch.get_active())
            self._save_cfg()

    # ---- 本地书架 ----
    def _rebuild_shelf(self):
        """按索引重建书架菜单项（下拉里，不占侧栏高度）。"""
        box = getattr(self, "shelf_box", None)
        if box is None:
            return
        for ch in list(box.get_children()):
            box.remove(ch)
        shelf = load_shelf()
        if not shelf:
            lab = Gtk.MenuItem(label="（尚无本地图书）")
            lab.set_sensitive(False)
            box.append(lab)
            box.show_all()
            return
        for b in shelf[:12]:
            title = b.get("title", "未命名")
            src = b.get("source", "")
            ext = os.path.splitext(src)[1].lstrip(".").upper() if src else ""
            label = "📖 " + title[:20] + (("  ·" + ext) if ext else "")
            item = Gtk.MenuItem(label=label)
            item.set_tooltip_text("%s（%s，%d 段）"
                                  % (title, ext or "未知格式", b.get("blocks", 0)))
            item.connect("activate", self._on_shelf_pick, b)
            box.append(item)
        box.show_all()

    def _on_shelf_pick(self, _item, book):
        """菜单项选中：等价于点原来的书架按钮。"""
        self.on_open_book(None, book)

    def _on_shelf_right_click(self, btn, event, book):
        """书架右键：从书架删除（同时删掉转换出的 HTML）。"""
        if event.button != 3:
            return False
        menu = Gtk.Menu()
        it_del = Gtk.MenuItem(label="从书架删除")
        it_del.connect("activate", lambda m: self.remove_book(book))
        menu.append(it_del)
        menu.show_all()
        menu.popup_at_pointer(event)
        return True

    def remove_book(self, book):
        key = book.get("key")
        f = book.get("file")
        try:
            if f and os.path.isfile(f):
                os.remove(f)
        except Exception as e:
            print("[BOOK] 删除文件失败:", e, flush=True)
        shelf = [b for b in load_shelf() if b.get("key") != key]
        save_shelf(shelf)
        # 如果正打开这本书，退回微信读书首页
        cur = getattr(self, "_local_book", None)
        if cur and cur.get("key") == key:
            self.open_home()
        self._rebuild_shelf()
        self._set_status("● 已从书架删除《%s》" % book.get("title", "")[:16])

    def on_import_book(self, btn):
        """弹出文件选择框，导入一本本地书。"""
        dlg = Gtk.FileChooserDialog(
            title="选择要导入的图书", parent=self.win,
            action=Gtk.FileChooserAction.OPEN)
        dlg.add_buttons(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                        Gtk.STOCK_OPEN, Gtk.ResponseType.OK)
        f = Gtk.FileFilter(); f.set_name("支持的图书")
        # 注意不含 *.doc：老式 Word 是 OLE 复合文档，不是 zip，
        # parse_docx 打不开它。列出来只会让用户选了才报错，不如不列。
        for ext in ("*.txt", "*.epub", "*.mobi", "*.azw3", "*.pdf", "*.docx"):
            f.add_pattern(ext)
        dlg.add_filter(f)
        allf = Gtk.FileFilter(); allf.set_name("所有文件"); allf.add_pattern("*")
        dlg.add_filter(allf)
        try:
            dlg.set_current_folder(os.path.expanduser("~"))
        except Exception:
            pass
        resp = dlg.run()
        path = dlg.get_filename() if resp == Gtk.ResponseType.OK else None
        dlg.destroy()
        if not path:
            return
        self._set_status("● 正在导入图书…")
        GLib.idle_add(self._do_import, path)

    def _do_import(self, path):
        """在空闲回调里做转换，避免卡住 UI。"""
        name, err = import_book(path)
        if err:
            self._set_status("● 导入失败：" + err[:40])
            # 有些失败原因本身带着操作建议（如 HUFF 压缩要先用 Calibre 转 epub），
            # 状态栏塞不下，弹一个可复制的对话框，用户才知道该怎么办。
            self._show_error("导入失败", err)
        else:
            self._set_status("● 已导入《%s》" % name[:10])
            self._rebuild_shelf()
        return False

    def _show_error(self, title, detail):
        """错误详情对话框：状态栏只放一句话，长说明放这里。"""
        try:
            dlg = Gtk.MessageDialog(
                transient_for=getattr(self, "win", None),
                modal=True, message_type=Gtk.MessageType.WARNING,
                buttons=Gtk.ButtonsType.OK, text=title)
            dlg.format_secondary_text(detail)
            dlg.run()
            dlg.destroy()
        except Exception as e:
            print("[WARN] 错误对话框失败:", e, flush=True)
        return False

    def on_open_book(self, btn, book):
        """在 WebView 加载本地书 HTML，复用现有翻页/书签/外观逻辑。"""
        f = book.get("file")
        if not f or not os.path.isfile(f):
            self._set_status("● 图书文件已丢失，请重新导入")
            return
        self._firstInject = False   # 本地书不需要 freshStart 去微信读书找书
        self._pending_home_hold = False
        self._local_book = book
        # 旧版导入的书是旧模板烘焙的（没有返回按钮）：打开时顺手升级，
        # 否则升级程序后老书依然出不去。
        upgrade_book_html(book)
        self._sync_back_btn()
        self.webview.load_uri("file://" + f)
        self._set_status("● 正在打开《%s》…" % book.get("title", "")[:16])

    def open_home(self):
        """退出本地书 / 点「⌂ 首页」：回到微信读书首页并停在首页。

        以前首页加载后注入的 JS 看门狗会在"无人值守"开启时立刻
        自动找书（自动续读上次的书 / 点第一张书卡），用户看到的是
        "点了首页根本没回去，又跳回书里"。现在置一个「首页停留」标记
        （JS 侧 localStorage，跨页面重载保留），看门狗遇到它就不再
        自动找书；用户点「开始」或自己打开一本书后自动解除。
        不改 _firstInject：启动时的首次注入仍按正常无人值守流程找书。
        """
        self._local_book = None
        self._pending_home_hold = True
        self._sync_back_btn()
        # 尽力同步告知当前页（本站链接点击由 JS 监听器负责，这里是宿主按钮）
        self.js("window.__WR && window.__WR.setHomeHold && window.__WR.setHomeHold(true)")
        self.webview.load_uri(HOME_URL)
        self._set_status("● 已返回微信读书首页（点「开始」继续自动阅读）")

    def _sync_back_btn(self):
        """标题栏「← 微信读书」按钮只在看本地书时出现。"""
        b = getattr(self, "back_btn", None)
        if b is None:
            return
        if getattr(self, "_local_book", None):
            b.show()
        else:
            b.hide()

    def _make_check(self, text):
        """可换行 + 左对齐的复选框：不给 max_width_chars（那会裁字），
        让标签按面板宽度自然换行。"""
        cb = Gtk.CheckButton()
        lbl = Gtk.Label(label=text)
        lbl.set_xalign(0)
        lbl.set_yalign(0.5)
        lbl.set_line_wrap(True)
        lbl.set_line_wrap_mode(2)          # WORD_CHAR：中英文都能断行
        lbl.set_hexpand(True)
        lbl.get_style_context().add_class("lbl-check")
        cb.add(lbl)
        cb.set_hexpand(True)
        return cb

    def _on_side_scroll(self, widget, event):
        """侧栏滚轮：把滚轮事件转成侧栏自己的滚动。

        为什么需要这段：主区域是 WebView，滚轮事件在窗口层面会被它优先吃掉，
        结果就是"鼠标放在右侧控制栏上滚滚轮，滚的是网页，侧栏纹丝不动"。
        这里在侧栏的滚动容器上直接截住事件，主动改 vadjustment，
        确保鼠标在控制栏上时滚的一定是控制栏。
        """
        try:
            adj = self.side.get_vadjustment()
            if adj is None:
                return False
            step = adj.get_step_increment() or 48
            # 触控板/滚轮一次可能带多个 click，按倍数走，手感才跟手
            n = abs(getattr(event, "delta_y", 1.0)) or 1.0
            direction = event.direction
            if direction == Gdk.ScrollDirection.UP:
                delta = -step * n
            elif direction == Gdk.ScrollDirection.DOWN:
                delta = step * n
            else:
                return False
            maxv = max(0.0, adj.get_upper() - adj.get_page_size())
            adj.set_value(min(maxv, max(0.0, adj.get_value() + delta)))
            return True   # 吃掉事件，别传给 WebView
        except Exception as e:
            print("[WARN] 侧栏滚动失败:", e, flush=True)
            return False

    def _section_title(self, zh, en=""):
        """区块标题：只留中文。

        原来还跟一行「/ READING TIME」英文副标题，在窄侧栏里纯属占高度
        —— 整块高度从 20px 涨到 34px，三段标题就白吃 40px。
        英文放 tooltip，需要时鼠标停一下。
        """
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        l = Gtk.Label(label=zh)
        l.get_style_context().add_class("lbl-section")
        l.set_xalign(0)
        if en:
            box.set_tooltip_text("%s / %s" % (zh, en))
        box.pack_start(l, False, False, 0)
        return box

    def _setup_webview(self):
        st = self.webview.get_settings()
        st.set_property("enable-javascript", True)
        st.set_property("enable-webgl", True)
        st.set_property("minimum-font-size", 14)
        # 伪装成常规 Chrome，避免站点拦截内核
        st.set_property("user-agent",
            "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/605.1.15 "
            "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/605.1.15")
        uc = self.webview.get_user_content_manager()
        uc.register_script_message_handler("wrlog")
        uc.connect("script-message-received::wrlog", self.on_wr_log)
        uc.register_script_message_handler("wrnext")
        uc.connect("script-message-received::wrnext", self.on_wr_next)
        # 本地书页面里的"返回微信读书"按钮/Esc 键通过它通知宿主
        uc.register_script_message_handler("wrback")
        uc.connect("script-message-received::wrback", self.on_wr_back)
        self.webview.connect("load-changed", self.on_load_changed)

    def on_load_changed(self, webview, event):
        if event == WebKit2.LoadEvent.FINISHED:
            # 页面翻到非本地书（例如用户点了站内链接、或 JS 兜底跳转）时，
            # 清掉本地书状态，否则注入逻辑会继续按本地书去自动翻页/误报。
            uri = webview.get_uri() or ""
            if getattr(self, "_local_book", None) and not uri.startswith("file://"):
                self._local_book = None
                self._sync_back_btn()
            # 每次页面加载完成后重新注入脚本（SPA 路由切换也能覆盖）
            GLib.timeout_add(300, self._inject)

    def _inject(self):
        try:
            script = js_inject_auto_reader()
            if getattr(self, "_pending_home_hold", False):
                # 宿主主动回首页（⌂ 首页 / 本地书返回 / 删除本地书）：同一次
                # 求值里就置上停留标记，赶在 300ms 后重放设置之前生效。
                # 只在加载完成的确实不是书籍页面时才置：若用户在首页加载完成
                # 前又点进了某本书（reader/book 路由），不能把停留标记带过去。
                self._pending_home_hold = False
                try:
                    uri = self.webview.get_uri() or ""
                except Exception:
                    uri = ""
                if "/web/reader/" not in uri and "/web/book/" not in uri:
                    script += ("\n;window.__WR && window.__WR.setHomeHold && "
                               "window.__WR.setHomeHold(true);")
            self.js(script)
            if self._firstInject:
                # 程序刚启动：清掉上次残留的“停止”标记，按默认设置自动阅读
                self._firstInject = False
                GLib.timeout_add(150, self._fresh_start)
            # 脚本刚注入：恢复时间段/无人值守设置，让它立刻自己找书读
            GLib.timeout_add(300, self._apply_settings_later)
            GLib.timeout_add(600, self._apply_look)
            # 本地书：不走"找书"那套，注入后直接开始翻页
            if getattr(self, "_local_book", None):
                GLib.timeout_add(700, self._start_local)
        except Exception as e:
            self._set_status("注入失败: " + str(e))
        return False

    def _start_local(self):
        """本地书打开后自动开始阅读（复用已有的间隔与时段设置）。"""
        if not getattr(self, "_local_book", None):
            return False
        self.running = True
        self._everStarted = True
        self.js("window.__WR && window.__WR.start && window.__WR.start(%d)"
                % self.interval)
        self._set_btn_state("running")
        self._set_status("● 本地书自动阅读中（每 %ds）" % self.interval)
        print("[BOOK] 本地书自动开始阅读", flush=True)
        return False

    def _fresh_start(self):
        self.js("window.__WR && window.__WR.freshStart && window.__WR.freshStart()")
        return False

    def _apply_settings_later(self):
        try:
            self.apply_settings(from_host=True)
        except Exception:
            pass
        return False

    def js(self, script, cb=None):
        def done(webview, result, user_data):
            try:
                val = webview.run_javascript_finish(result)
                if cb and val:
                    cb(val.get_js_value().to_string())
            except Exception:
                pass
        self.webview.run_javascript(script, None, done, None)

    def on_wr_log(self, manager, msg):
        try:
            text = msg.get_js_value().to_string()
        except Exception:
            text = ""
        if not text:
            return
        # 打印到标准输出便于排查（flatpak run 时可见）
        try:
            print("[WRJS]", text, flush=True)
        except Exception:
            pass
        if ("开始" in text or "读完" in text or "时区" in text
                or "时段" in text or "暂停" in text or "找书" in text
                or "打开第一本" in text or "书签" in text or "BOOKMARK" in text):
            self._set_status("● " + text)

    def on_wr_next(self, manager, msg):
        # 读完通知：本地书停在末页；在线书回首页按「猜你喜欢」顺序换下一本
        try:
            url = msg.get_js_value().to_string()
        except Exception:
            url = ""
        if url == "__LOCAL_DONE__":
            self._set_status("● 本地书已读完（可换书）")
        else:
            self._set_status("● 本书读完，按「猜你喜欢」换下一本…")

    def on_wr_back(self, manager, msg):
        """本地书页面里的"返回微信读书"（顶栏按钮 / Esc 键）。"""
        self.open_home()

    # ---- 时间段 / 无人值守 ----
    @staticmethod
    def _parse_hhmm(s):
        try:
            p = s.strip().split(":")
            h, m = int(p[0]), int(p[1])
            if 0 <= h <= 23 and 0 <= m <= 59:
                return h * 60 + m
        except Exception:
            pass
        return None

    @staticmethod
    def _tz_offset_minutes():
        """真实本地时区相对 UTC 的偏移（分钟，东八区=+480）。"""
        try:
            import time
            return int((time.mktime(time.localtime()) - time.mktime(time.gmtime())) / 60)
        except Exception:
            return 8 * 60

    @staticmethod
    def _host_clock():
        """返回 (本地当天第几分钟, 当前UTC毫秒)。

        时间以宿主的 Python 时钟为准，彻底绕开 WebView 沙箱时区错误的问题。
        """
        import time
        lt = time.localtime()
        return lt.tm_hour * 60 + lt.tm_min, int(time.time() * 1000)

    def _push_clock(self):
        """把准确的本地时间推给 JS（每次轮询都推，防止长时间运行漂移）。"""
        m, ms = self._host_clock()
        self.js("window.__WR && window.__WR.setHostClock && window.__WR.setHostClock(%d,%d)"
                % (m, ms))

    def apply_settings(self, from_host=False):
        """把当前 UI 设置同步到已注入的 JS（页面重载后也会重新应用）。
        from_host=True 表示页面自动重放设置，不应解除用户“停止”决定；
        用户手动操作（默认 False）则可解除停止。

        顺序很重要：必须先校准时间，再设时段，最后才开无人值守——
        否则 setAutoPilot 立即触发的 watchdog 会用错误时间判定"时段外"，
        刚启动就被暂停（表现为"读一两秒就停"）。
        """
        # ① 时间校准（最优先）
        self._push_clock()
        self.js("window.__WR && window.__WR.setTimezoneOffset && window.__WR.setTimezoneOffset(%d)" %
                self._tz_offset_minutes())
        # ② 一次性把「时间 + 时段 + 无人值守」一起应用，避免中间态：
        #    以前先 setAutoPilot(false) 再 setTimeWindow 再 setAutoPilot(true)，
        #    中间那次 watchdog 会在时段尚未设好时把阅读暂停（读一两秒就停）。
        auto = self.auto_switch.get_active() if self.auto_switch else True
        if self.win_switch and self.win_switch.get_active():
            a = self._parse_hhmm(self.time_start.get_text()) if self.time_start else None
            b = self._parse_hhmm(self.time_end.get_text()) if self.time_end else None
            if a is None: a = 8 * 60
            if b is None: b = 22 * 60
            self.js(
                "(function(){"
                "  var W=window.__WR; if(!W) return;"
                "  if(W.setTimeWindow) W.setTimeWindow(true,%d,%d,true);"
                "  if(W.setAutoPilot) W.setAutoPilot(%s,%s);"
                "})()" % (a, b, "true" if auto else "false", "true" if from_host else "false"))
        else:
            self.js(
                "(function(){"
                "  var W=window.__WR; if(!W) return;"
                "  if(W.setTimeWindow) W.setTimeWindow(false,0,0,true);"
                "  if(W.setAutoPilot) W.setAutoPilot(%s,%s);"
                "})()" % ("true" if auto else "false", "true" if from_host else "false"))

    def on_auto_toggled(self, sw):
        self.apply_settings()
        self._save_cfg()

    def on_win_toggled(self, sw):
        self.apply_settings()
        self._save_cfg()

    def on_time_changed(self, entry):
        # 输入完整 HH:MM 才应用，避免边输边触发
        if self._parse_hhmm(entry.get_text()) is not None:
            self.apply_settings()
            self._save_cfg()

    def on_interval_changed(self, spin):
        v = int(spin.get_value())
        self.interval = v
        self.js("window.__WR && window.__WR.setInterval && window.__WR.setInterval(%d)" % v)
        self._save_cfg()

    def on_look_toggled(self, sw):
        self._apply_look()
        self._save_cfg()

    def on_autostart_toggled(self, sw):
        ok = set_autostart(sw.get_active())
        if not ok:
            self._set_status("● 设置开机自启失败（无权限写 autostart 目录）")
        else:
            print("[AUTOSTART] enabled=%s" % sw.get_active(), flush=True)

    # ---- 后台计时模式 ----
    # 微信只在 document.visibilityState === 'visible' 时计阅读时长：
    # 最小化后它一次都不上报（实测 6.5 分钟 0 次，服务端 readingTime 不涨），
    # 但"窗口被别的窗口盖住"仍然算 visible —— WebKitGTK 在 X11 下不做遮挡检测，
    # 实测被最大化浏览器完全覆盖时照样每 30 秒上报 rt=30。
    # 所以这里不最小化，只把窗口缩成小条并置底（keep_below）：
    # 正常用别的程序时它藏在后面看不见，微信那边时长照常累计。
    # 窗口收到的就是「标题栏 + 一条很窄的正文」，而不是只有标题栏。
    # 原因：微信除了看 document.visibilityState，还看页面的实际可见尺寸。
    # 实测（窗口高 → 页面视口高 → 微信是否上报）：
    #   99px  → 1px   → 0 次，完全不计时
    #   105px → 6px   → 0 次，完全不计时
    #   120px → 21px  → 每 30 秒 rt=30，正常计时
    #   150px → 51px  → 正常计时
    # 所以不能真的只留标题栏：视口被压到几乎为 0 时微信直接不计，
    # 后台计时就失去意义了。120 是实测能稳定计时的最小窗口高度。
    BG_W = 360
    BG_H = 120

    def _make_bg_icon_button(self):
        """标题栏上的「后台计时」图标按钮（紧贴最小化左边）。"""
        btn = Gtk.ToggleButton()
        btn.get_style_context().add_class("bg-toggle")
        btn.set_tooltip_text(
            "后台计时：窗口缩成小条并置底，微信照常计时。\n"
            "微信只在窗口可见时记时长，最小化会让时长停涨；"
            "用这个模式可以一边干别的边挂着。")
        # 优先用主题里的时钟图标；主题没装就退回符号，保证按钮一定看得见。
        img = None
        try:
            theme = Gtk.IconTheme.get_default()
            for name in ("alarm-symbolic", "preferences-system-time-symbolic",
                         "appointment-soon-symbolic", "alarm"):
                if theme is not None and theme.has_icon(name):
                    img = Gtk.Image.new_from_icon_name(name, Gtk.IconSize.BUTTON)
                    break
        except Exception as e:
            print("[BG] 取图标失败:", e, flush=True)
        if img is not None:
            btn.add(img)
        else:
            btn.set_label("◔")
            print("[BG] 主题无时钟图标，按钮改用文字符号", flush=True)
        btn.set_valign(Gtk.Align.CENTER)
        btn.connect("toggled", self.on_bg_toggled)
        return btn

    def _bg_ui_sync(self, on):
        """让标题栏图标和侧栏复选框保持一致，且不来回触发。"""
        if getattr(self, "_bg_syncing", False):
            return
        self._bg_syncing = True
        try:
            for w in (getattr(self, "bg_switch", None),
                      getattr(self, "bg_btn", None)):
                if w is not None and bool(w.get_active()) != bool(on):
                    w.set_active(bool(on))
        finally:
            self._bg_syncing = False

    def on_bg_toggled(self, cb):
        if getattr(self, "_bg_syncing", False):
            return       # 是 _bg_ui_sync 在同步状态，不重复执行
        self._set_bg_mode(bool(cb.get_active()), user=True)

    def on_bg_resume(self, _btn):
        # 走复选框的 toggled，保证开关状态和实际模式始终一致
        if getattr(self, "bg_switch", None) is not None:
            self.bg_switch.set_active(False)
        else:
            self._set_bg_mode(False, user=True)

    def _set_bg_mode(self, enable, user=False):
        win = getattr(self, "win", None)
        if win is None:
            return False
        self._bg_ui_sync(enable)     # 标题栏图标与侧栏复选框保持一致
        if enable == bool(getattr(self, "_bg_on", False)):
            return False
        if enable:
            # 记下原状态，退出时还原
            try:
                # 用 WM 的 _NET_WM_STATE 判断（is_maximized() 读的是
                # GTK 缓存，不可靠）。最大化状态不用存尺寸 —— 还原时
                # 直接 maximize()，存的尺寸是工作区大小、没意义。
                self._bg_saved = {
                    "full": window_fullscreen(win),   # F11 全屏（≠ 最大化）
                    "max": window_maximized(win),
                    "size": tuple(win.get_size()),
                    "pos": tuple(win.get_position()),
                }
                print("[BG] 保存原状态: full=%s max=%s size=%s pos=%s" % (
                    self._bg_saved["full"], self._bg_saved["max"],
                    self._bg_saved["size"], self._bg_saved["pos"]), flush=True)
            except Exception:
                self._bg_saved = {}
            self._bg_on = True
            self._bg_block_minimize(True)
            # 直接把标题栏的最小化按钮去掉。
            # 这是最彻底的一层：那个 — 按钮是 Gtk.HeaderBar 自己画的，
            # 点击由 GTK 内部处理，去点它比事后拦截可靠得多。
            # decoration_layout 语法是「左侧:右侧」，只留 close 即可。
            try:
                hb = getattr(self, "header", None)
                if hb is not None:
                    hb.set_decoration_layout(":close")
                    print("[BG] 标题栏已去掉最小化按钮", flush=True)
            except Exception as e:
                print("[BG] 去掉最小化按钮失败:", e, flush=True)
            # 标题栏不能整个藏 —— 那是 CSD 标题栏，藏了最小化/关闭按钮也就没了。
            # 只收起自定义控件，标题换成提示语；图标按钮保留（它就是开关本身）。
            for widget in (getattr(self, "header_left", None),
                           getattr(self, "back_btn", None),
                           getattr(self, "console_btn", None)):
                if widget is not None:
                    widget.hide()
            if getattr(self, "header_title", None) is not None:
                # 短文本：360px 宽的窗口里放不下长句，tooltip 里给完整说明
                self.header_title.set_text("后台计时中")
                self.header_title.set_tooltip_text(
                    "窗口已缩成小条并置于其他窗口下方，微信照常累计阅读时长。\n"
                    "点左侧时钟图标可恢复。")
            if getattr(self, "side", None) is not None:
                self.side.hide()
            # 阅读区的 900px 最小宽度是给正常界面用的；后台模式要能缩到
            # 400 左右，不放开就会带动整个窗口的 WM_NORMAL_HINTS 一起变大。
            if getattr(self, "left_box", None) is not None:
                self.left_box.set_size_request(1, -1)
            # 复位成 1x1 再 resize：WM 对"缩小"请求有时要两次才生效
            try:
                win.resize(1, 1)
            except Exception:
                pass
            # GTK 会把子控件的最小尺寸写进 WM_NORMAL_HINTS（本机实测 1198x90），
            # 不覆盖的话窗口缩不到 1198 以下，藏不住。
            try:
                geom = Gdk.Geometry()
                geom.min_width = 1
                geom.min_height = 1
                win.set_geometry_hints(None, geom, Gdk.WindowHints.MIN_SIZE)
            except Exception as e:
                print("[BG] 覆盖最小尺寸失败:", e, flush=True)
            try:
                win.unmaximize()
            except Exception:
                pass
            sw, sh = self._workarea_size()
            w = min(self.BG_W, max(240, sw))
            h = min(self.BG_H, max(120, sh))
            win.resize(w, h)
            # 这里只做一个粗略摆放；精确定位（含 CSD 阴影补偿）统一交给
            # _bg_refit —— 它要等 GTK 首帧布局完成，否则算出来的尺寸和
            # 位置会被 GTK 按子控件最小尺寸重排掉（实测 120 高被撑回 219）。
            GLib.timeout_add(350, self._bg_refit)
            try:
                win.set_keep_below(True)
            except Exception as e:
                print("[BG] 置底失败:", e, flush=True)
            self._bg_start_desktop_watch()
            self._set_status("● 后台计时 · 窗口已缩小置底（微信照常计时）")
            print("[BG] 进入后台计时模式 %dx%d" % (w, h), flush=True)
        else:
            self._bg_on = False
            self._bg_stop_desktop_watch()
            self._bg_block_minimize(False)
            try:
                hb = getattr(self, "header", None)
                if hb is not None:
                    hb.set_decoration_layout(":minimize,maximize,close")
            except Exception:
                pass
            try:
                win.set_keep_below(False)
            except Exception:
                pass
            # 解除最小尺寸覆盖，否则还原不回原大小
            try:
                win.set_geometry_hints(None, Gdk.Geometry(), 0)
            except Exception:
                pass
            if getattr(self, "header_title", None) is not None:
                self.header_title.set_text("")
            for widget in (getattr(self, "header_left", None),
                           getattr(self, "console_btn", None)):
                if widget is not None:
                    widget.show()
            # back_btn 只在本地书页面出现，交给原有逻辑，这里不动它
            if getattr(self, "left_box", None) is not None:
                self.left_box.set_size_request(900, -1)
            saved = getattr(self, "_bg_saved", None) or {}
            try:
                # 还原优先级：全屏 > 最大化 > 原尺寸+位置。
                # 全屏必须最先判断 —— 全屏窗口的 is_maximized/尺寸都不可信，
                # 混在 maximize 里会退化成「一块大窗口」而不是真全屏。
                if saved.get("full"):
                    win.fullscreen()
                    self._is_fullscreen = True
                elif saved.get("max"):
                    win.maximize()
                elif saved.get("size"):
                    win.resize(saved["size"][0], saved["size"][1])
                    if saved.get("pos"):
                        win.move(saved["pos"][0], saved["pos"][1])
            except Exception:
                pass
            print("[BG] 还原窗口: full=%s max=%s" % (
                saved.get("full"), saved.get("max")), flush=True)
            # 先别急着 present + 显示侧栏。
            # 刚才的 resize 已经触发一次整页重排；紧接着 show 侧栏（248px）
            # 又会改一次可用宽度，等于让 WebKit 连着重排两遍，这就是"卡"的来源。
            # 等这一帧尺寸落地后再一次性补 UI，只重排一次。
            self._transition_until = time.monotonic() + 0.9
            GLib.timeout_add(70, self._bg_restore_finish)
            print("[BG] 退出后台计时模式（UI 延后 70ms 补齐）", flush=True)
        if user:
            self._save_cfg()
        return False

    def _bg_restore_finish(self):
        """后台模式退出后的补帧：一次性把窗口提到前台并还原外观。

        推迟 70ms 的原因：resize 本身已经让 WebKit 重排一次，紧接着
        show 侧栏又改宽度会再排一次。等首帧落地后再补，只承担一次重排。
        """
        win = getattr(self, "win", None)
        if win is None:
            return False
        try:
            win.present()
        except Exception:
            pass
        try:
            self._apply_look()   # 侧栏要不要显示交回「纯阅读模式」决定
        except Exception:
            pass
        self._set_status("● 已恢复界面")
        # 过渡标志留到重排彻底结束（轮询已经停了 0.9 秒，够 WebKit 排完）
        return False

    def _apply_look(self):
        light = "true" if (self.light_switch and self.light_switch.get_active()) else "false"
        pure = "true" if (self.pure_switch and self.pure_switch.get_active()) else "false"
        print("[LOOK] apply light=%s pure=%s" % (light, pure), flush=True)
        # 纯阅读模式：连 GTK 控制台侧栏一起隐藏，让阅读区铺满整个窗口。
        # 网页工具栏由 JS 的 setLook 处理；这里只管宿主自己的控制台。
        # 注意：全屏时也必须保持隐藏 —— 页面重载、切外观都会重新走到这里，
        # 只看 pure 的话侧栏会在全屏下"自己冒出来"（实测复现）。
        if getattr(self, "side", None) is not None:
            fullscreen = bool(getattr(self, "_is_fullscreen", False))
            # 后台计时模式排在最前：它要求侧栏必须藏起来，
            # 否则 248px 的侧栏会把窗口最小宽度重新撑大，缩不成小条。
            if getattr(self, "_bg_on", False):
                self.side.hide()
            elif pure == "true" or fullscreen:
                self.side.hide()
            else:
                self.side.show()
        if getattr(self, "console_btn", None) is not None:
            self.console_btn.set_label("显示控制台" if pure == "true" else "隐藏控制台")
        self.js(
            "(function(){var W=window.__WR;if(!W){return 'no __WR';}"
            "if(!W.setLook){return 'no setLook';}"
            "try{W.setLook(%s,%s);}catch(e){return 'ERR '+e;}"
            "var b=document.body;"
            "var c=document.querySelector('.readerChapterContent');"
            "var p=document.querySelector('.wr_flyleaf_page_bookIntro_content');"
            "var st=document.getElementById('__wr_pure')?'pure-on':'pure-off';"
            "return 'body='+(b?b.className:'-')"
            "  +' | content='+(c?getComputedStyle(c).color:'-')"
            "  +' | p='+(p?getComputedStyle(p).color:'-')"
            "  +' | '+st;})()"
            % (light, pure),
            lambda v: print("[LOOK] ret:", v, flush=True))

    def _save_cfg(self):
        """把当前 UI 状态写盘（间隔/时间段/开关/外观）。"""
        cfg = {
            "interval": int(self.interval),
            "win_enabled": bool(self.win_switch and self.win_switch.get_active()),
            "auto_pilot": bool(self.auto_switch and self.auto_switch.get_active()),
            "time_start": self.time_start.get_text().strip() if self.time_start else "08:00",
            "time_end": self.time_end.get_text().strip() if self.time_end else "22:00",
            "light_theme": bool(self.light_switch and self.light_switch.get_active()),
            "pure_mode": bool(self.pure_switch and self.pure_switch.get_active()),
            "bg_mode": bool(getattr(self, "_bg_on", False)),
            # API Key 存在 self.cfg 里，这里必须带上，否则改任何设置都会把它抹掉。
            # 优先取输入框里的值：用户刚粘进去还没点保存时，别被旧值覆盖。
            "weread_api_key": ((self.wr_key_entry.get_text().strip()
                                if getattr(self, "wr_key_entry", None) is not None
                                else self.cfg.get("weread_api_key") or "") or ""),
        }
        self.cfg = cfg
        save_config(cfg)

    # ---- 按钮状态指示器：灰=待机 / 绿=自动阅读中 / 琥珀=已暂停 ----
    def _set_btn_state(self, state, interval=None):
        b = self.start_btn
        if b is None:
            return
        ctx = b.get_style_context()
        for c in ("btn-start", "btn-running", "btn-paused"):
            ctx.remove_class(c)
        if state == "running":
            ctx.add_class("btn-running")
            b.set_label("●  自动阅读中（每 %ds）" % (interval or self.interval))
        elif state == "paused":
            ctx.add_class("btn-paused")
            b.set_label("⏸  已暂停 · 点此继续")
        else:
            ctx.add_class("btn-start")
            b.set_label("▶  开始自动阅读")

    def on_start(self, btn):
        # 智能切换：未运行 → 开始（按钮变绿）；运行中 → 暂停（按钮变琥珀）
        def cb(s):
            d = {}
            try:
                d = json.loads(s) or {}
            except Exception:
                d = {}
            if not d.get("ready"):
                # 脚本还没注入（页面未加载完）：先注入再开始
                self._inject()
                GLib.timeout_add(600, self._start_now)
                return
            if d.get("running"):
                self.js("window.__WR && window.__WR.pause && window.__WR.pause()")
                self._set_btn_state("paused")
                self._set_status("● 已暂停（点按钮继续）")
            else:
                self._start_now()
        self.js("window.__WR && window.__WR.status ? window.__WR.status() : '{}'", cb)

    def _start_now(self):
        self.running = True
        self._everStarted = True
        self.js("window.__WR && window.__WR.start && window.__WR.start(%d)" % self.interval)
        self._set_btn_state("running")
        self._set_status("● 自动阅读中（每 %d 秒一页）" % self.interval)
        return False

    def _resume_after_reload(self):
        """页面在后台被 WebKit 重载后恢复自动阅读（节流，避免刷屏）。"""
        import time as _t
        now = _t.monotonic()
        if now - getattr(self, "_last_resume", 0) < 8:
            return
        self._last_resume = now
        print("[WRBG] 页面重载后恢复自动阅读", flush=True)
        self.running = True
        self._everStarted = True
        self.js("window.__WR && window.__WR.start && window.__WR.start(%d)" % self.interval)
        self._set_btn_state("running")

    def on_pause(self, btn):
        # 先读真实状态再切换，保证按钮与实际一致
        def cb(s):
            try:
                running = bool(json.loads(s).get("running"))
            except Exception:
                running = False
            if running:
                self.js("window.__WR && window.__WR.pause && window.__WR.pause()")
                self._set_btn_state("paused")
                self._set_status("● 已暂停（点绿色按钮或此处继续）")
            else:
                self.js("window.__WR && window.__WR.start && window.__WR.start(%d)" % self.interval)
                self._set_btn_state("running")
                self._set_status("● 自动阅读中（每 %d 秒一页）" % self.interval)
        self.js("window.__WR && window.__WR.status ? window.__WR.status() : '{}'", cb)

    def on_stop(self, btn):
        self.running = False
        self._everStarted = False
        self.js("window.__WR && window.__WR.stop && window.__WR.stop()")
        self._set_btn_state("idle")
        self._set_status("● 已停止（点开始恢复）")
        if self.page_label:
            self.page_label.set_label("已翻页：0")

    def on_next_page(self, btn):
        self.js("""
        (function(){
          var el = document.querySelector('.readerContent') || document.activeElement || document.body;
          function kb(t){ el.dispatchEvent(new KeyboardEvent(t,{key:'ArrowRight',code:'ArrowRight',
            bubbles:true,cancelable:true,keyCode:39,which:39,view:window})); }
          kb('keydown'); setTimeout(function(){ kb('keyup'); },50);
        })();
        """)

    def _set_status(self, text):
        # 只在文字真的变了才 set_label。GTK 的 set_label 即使内容相同也会
        # 走一遍尺寸重算 + 排队重绘，软件渲染下每次都是实打实的帧开销。
        # 状态文字 3 秒刷一次、多数时候不变，跳过能省掉绝大部分无效重绘。
        if self.status_label:
            if getattr(self, "_last_status", None) == text:
                return
            self._last_status = text
            self.status_label.set_label(text)

    def _poll_status(self):
        # 窗口尺寸切换的过渡期：直接跳过这一轮。
        # 回正常窗口时 WebKit 要对整页重排（这机器是软件渲染，重排很贵），
        # 这时候再往里丢 JS、再读一次状态，等于跟重排抢 CPU，表现为"卡一下"。
        if time.monotonic() < getattr(self, "_transition_until", 0.0):
            return True
        # 后台翻页兜底：窗口最小化(_render_fg=False)后 WebKit
        # 会节流 JS 定时器，翻页 timer 可能不触发——由宿主每 3 秒轮询驱动
        # hostTick（内部按"应翻时刻已到"幂等执行，不会重复翻页）。
        if getattr(self, "_render_fg", None) is False:
            try:
                self.js("window.__WR && window.__WR.hostTick && window.__WR.hostTick()")
            except Exception:
                pass
        # 时钟推送和状态查询合并成一次 JS 调用：
        # 原来每 2 秒要走两次 run_javascript（一次推时钟、一次取状态），
        # 每次都是一次跨进程 IPC + 一轮 JS 解析。软件渲染下这是白烧的
        # 帧时间，直接表现为界面发涩。合成一次后 IPC 立刻减半。
        m, ms = self._host_clock()

        # ---- 调试命令通道（存在 ~/.wr_debug 时启用）----
        # 无头运行时无法从外部执行 JS，排查"读完为什么没换书"这类问题只能靠它：
        # 往 ~/.wr_cmd.js 写一段 JS，下一次轮询执行一次后自动删除。
        # 用文件标记而不是环境变量：flatpak 会过滤自定义 env，文件不受影响。
        if os.path.exists(os.path.join(os.path.expanduser("~"), ".wr_debug")):
            try:
                _p = os.path.join(os.path.expanduser("~"), ".wr_cmd.js")
                if os.path.exists(_p):
                    with open(_p, "r", encoding="utf-8") as _f:
                        _dbg = _f.read()
                    os.remove(_p)
                    if _dbg.strip():
                        print("[WRCMD] 执行调试命令 %d 字节" % len(_dbg), flush=True)
                        self.js(_dbg)
            except Exception as _e:
                print("[WRCMD] 失败:", _e, flush=True)

        def cb(s):
            try:
                d = json.loads(s)
                # 状态变化时才写一行日志，便于事后排查（避免每 2 秒刷屏）
                sig = (d.get("running"), d.get("reader"), d.get("rs"),
                       d.get("halted"), d.get("manualPause"), d.get("autoPilot"),
                       d.get("switching"), d.get("winActive"), d.get("homeHold"))
                if sig != getattr(self, "_last_sig", None):
                    self._last_sig = sig
                    try:
                        print("[WRST]", s[:400], flush=True)
                    except Exception:
                        pass
                extra = ""
                if d.get("winEnabled"):
                    extra = " · 时段内" if d.get("winActive") else " · 时段外"
                # 截短：原来是「已翻页：2  ·  间隔 20s  ·  时段内」，24 个字符
                # 在 248px 的窄栏里正好在折行临界点上，一旦折行就多占 20px。
                page_text = ("已翻页：%d · 间隔 %ss%s" %
                             (d.get("pages", 0),
                              d.get("seconds") or self.interval, extra))
                # 同 _set_status：文字没变就不要 set_label，省掉一次重绘
                if getattr(self, "_last_page_text", None) != page_text:
                    self._last_page_text = page_text
                    self.page_label.set_label(page_text)
                # 状态行：异常优先显示原因，正常时显示在做什么
                if d.get("halted"):
                    self._set_status("● 已停止")
                elif d.get("switching"):
                    self._set_status("● 正在换书…")
                # 加载中优先于"已暂停"——翻页/导航瞬间
                # manualPause 若有残留或误判，不再闪"已暂停"，先如实显示加载
                elif d.get("rs") and d.get("rs") != "complete":
                    self._set_status("● 页面加载中…")
                elif d.get("manualPause"):
                    self._set_status("● 已暂停（点按钮继续）")
                elif d.get("homeHold") and not d.get("running"):
                    self._set_status("● 已停在首页（点「开始」继续自动阅读）")
                elif not d.get("autoPilot") and not d.get("running"):
                    self._set_status("● 手动模式（未开无人值守）")
                elif d.get("running"):
                    # 窗口在后台时微信不计时长（实测完全不涨），必须明说，
                    # 否则用户会以为时长在涨、手机端却对不上。
                    if not d.get("visible", True):
                        self._set_status("● 窗口在后台 · 微信不计时长（每 %ss 一页）" %
                                         (d.get("seconds") or self.interval))
                    else:
                        self._set_status("● 自动阅读中（每 %ss 一页）" %
                                         (d.get("seconds") or self.interval))
                elif (d.get("reader") and d.get("autoPilot") and
                      not d.get("manualPause") and
                      not d.get("homeHold") and
                      d.get("rs") == "complete"):
                    # 页面在后台被 WebKit 重载后，JS 状态归零但已在正文页：
                    # 不再干等 watchdog 下一轮，立刻拉起，避免用户回来看到“停了”。
                    self._set_status("● 正在恢复阅读…")
                    self._resume_after_reload()
                elif d.get("reader"):
                    self._set_status("● 已在书中，等待开始…")
                else:
                    self._set_status("● 正在找书…")
                # 按钮跟随真实运行状态（无人值守自动开始/时段自动暂停也能看到）
                if d.get("running"):
                    self._everStarted = True
                    self._set_btn_state("running", d.get("seconds"))
                elif self._everStarted:
                    self._set_btn_state("paused", d.get("seconds"))
                else:
                    self._set_btn_state("idle")

                # ---- 阅读时长统计（只记当天）----
                # 只认"真的在翻页"的状态：暂停、停止、时段外、换书、页面没加载完都不计。
                # 还要页面可见：微信自己的计时只发生在 visible 状态，
                # 窗口最小化后它一次都不上报（实测窗口隐藏 6.5 分钟，read 上报 0 次、
                # 服务端 readingTime 不涨；窗口可见时每 30 秒上报 rt=30）。
                # 所以窗口在后台时按墙钟累加出来的时长微信根本不认，
                # 必须和它对齐，否则界面显示会虚高好几倍。
                if self.stats is not None:
                    # 只统计「真在正文页、且页面已加载完」的时间。
                    # 之前漏了 reader / rs 两个条件，导致停在首页、书籍详情页、
                    # 或者页面加载中的时间也被算进去 —— 本地数字因此虚高，
                    # 和微信官方的统计差得越来越远。
                    active = bool(d.get("running")) and not d.get("manualPause") \
                        and not d.get("halted") and not d.get("switching") \
                        and d.get("reader") and d.get("rs") == "complete" \
                        and d.get("visible", True)
                    try:
                        self.stats.tick(active)
                    except Exception as e:
                        print("[STATS] tick 异常:", e, flush=True)
                    # 供上报自愈判断：这一轮是不是真的在正文页读
                    if active:
                        self._active_acc = getattr(self, "_active_acc", 0) + 3
                    # 每 30 轮（约 1 分钟）落一次盘，避免频繁写磁盘
                    self._stats_save_tick += 1
                    if self._stats_save_tick >= 30:
                        self._stats_save_tick = 0
                        self.stats.save()
                    if self.stats_label is not None:
                        # 只显示今天的时长，扫一眼就知道今天读了多少
                        # 同样跳过无变化的刷新：这段文字一分钟才变一次
                        t = self.stats.today_text()
                        if getattr(self, "_last_stats_text", None) != t:
                            self._last_stats_text = t
                            self.stats_label.set_label(t)
                            # 今日数字变了，本周柱状图大概率也变了
                            self._update_week_chart()

                # ---- 后台失焦兜底驱动 ----
                # WebKit 在窗口失焦/后台时会节流 WebView 里的 setTimeout，
                # 导致 JS 自己的翻页定时器不走，表现为“放一会儿就停了”。
                # 宿主的 GLib 轮询（每 2s）不受节流影响，这里检测：
                # 正在阅读 + 在正文页 + 页数长时间没涨 → 主动补翻一次。
                import time as _t
                pages = int(d.get("pages", 0) or 0)
                sec = int(d.get("seconds") or self.interval or 20)
                running = bool(d.get("running"))
                reader = bool(d.get("reader"))
                now = _t.monotonic()
                last_pages = getattr(self, "_fb_pages", None)
                if pages != last_pages:
                    self._fb_pages = pages
                    self._fb_last = now
                elif not hasattr(self, "_fb_last"):
                    self._fb_last = now
                threshold = sec * 2 + 10
                idle = now - self._fb_last
                if (running and reader and not d.get("switching") and
                        not d.get("manualPause") and idle > threshold):
                    self._fb_last = now
                    # 兜底改走 hostTick(force)，让它经过 tick 的
                    # 读完判定与空快照保护。原来裸调 flip() 会在全书末页
                    # 继续空翻，还可能和 hostTick 撞成一次翻两页。
                    self.js("window.__WR && window.__WR.hostTick && "
                            "window.__WR.hostTick(true)")
                    print("[WRBG] 后台兜底补翻页（%ds 无变化）" % int(idle), flush=True)
            except Exception:
                pass
        # 一次调用完成两件事：校准 JS 时钟 + 取回状态 JSON。
        # 注意 setHostClock 无返回值，所以用逗号表达式把 status() 放在最后，
        # 整个表达式的值就是要回传的 JSON 字符串。
        self.js("(function(){"
                "  var W=window.__WR; if(!W) return '{}';"
                "  if(W.setHostClock) W.setHostClock(%d,%d);"
                "  return W.status ? W.status() : '{}';"
                "})()" % (m, ms), cb)
        return True


def main():
    app = WereadApp()
    # 3 秒一轮而不是 2 秒：状态里最有意义的变化是"翻页"（间隔 20 秒起），
    # 2 秒采样属于过度轮询，白占 WebKit 的合成时间。3 秒仍然能及时反映
    # 开始/暂停/换书，但对阅读画面几乎无干扰。
    GLib.timeout_add_seconds(3, app._poll_status)
    app.run(sys.argv)


if __name__ == "__main__":
    main()
