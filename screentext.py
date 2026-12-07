#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ScreenText —— 屏幕取字工具

按热键把屏幕上"看得到但复制不了"的文字抓出来，放进剪贴板。

  F8   框选区域取字（鼠标拖一个框，只识别框里的内容）
  F9   当前窗口取字（优先直接读控件文字，读不到才用 OCR）
  F10  全屏取字（识别所有显示器上的文字）
  F12  退出（急用即退，不留任何文件）

设计原则：
  * 不落盘：截图只存在于内存里，识别完立刻释放，不保存任何图片
  * 不驻留：单进程，退出即彻底结束，没有后台服务、没有托盘残留
  * 双引擎：能用系统无障碍接口(UIA)直接读到文字就不做 OCR，又快又准
"""

from __future__ import annotations

import argparse
import ctypes
import gc
import os
import queue
import re
import sys
import threading
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk

IS_WINDOWS = sys.platform.startswith("win")


def enable_dpi_awareness() -> None:
    """
    声明进程 DPI 感知。

    必须做，否则在 125%/150% 缩放的屏幕上，窗口坐标系与真实像素坐标系不一致，
    框选出来的区域会整体偏移、放大，识别到的是别的地方的文字。
    """
    if not IS_WINDOWS:
        return
    try:  # Windows 10 1703+：Per-Monitor V2
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        return
    except Exception:
        pass
    try:  # Windows 8.1+
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:  # 兜底
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


enable_dpi_awareness()

# --------------------------------------------------------------------------
# 剪贴板（不依赖第三方库，Windows 直接用 ctypes）
# --------------------------------------------------------------------------


def copy_to_clipboard(text: str) -> bool:
    """把文本写入系统剪贴板。返回是否成功。"""
    if not text:
        return False
    if IS_WINDOWS:
        CF_UNICODETEXT = 13
        GMEM_MOVEABLE = 0x0002
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        # 必须声明 64 位指针类型，否则 HGLOBAL 句柄会被截断成 int 而溢出报错
        kernel32.GlobalAlloc.restype = ctypes.c_void_p
        kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.SetClipboardData.restype = ctypes.c_void_p
        user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]

        data = text.encode("utf-16-le") + b"\x00\x00"
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not h:
            return False
        ptr = kernel32.GlobalLock(h)
        if not ptr:
            kernel32.GlobalFree(h)
            return False
        ctypes.memmove(ptr, data, len(data))
        kernel32.GlobalUnlock(h)
        if not user32.OpenClipboard(None):
            kernel32.GlobalFree(h)
            return False
        try:
            user32.EmptyClipboard()
            user32.SetClipboardData(CF_UNICODETEXT, h)
        finally:
            user32.CloseClipboard()
        return True
    # 非 Windows 兜底：借助 tk（只在没有 GUI 时才会失败）
    try:
        r = tk.Tk()
        r.withdraw()
        r.clipboard_clear()
        r.clipboard_append(text)
        r.update()
        r.destroy()
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------
# 屏幕信息 / 截图
# --------------------------------------------------------------------------


def virtual_screen_rect() -> tuple[int, int, int, int]:
    """返回覆盖所有显示器的矩形 (left, top, right, bottom)。"""
    if IS_WINDOWS:
        u = ctypes.windll.user32
        left = u.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
        top = u.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
        width = u.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
        height = u.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
        if width > 0 and height > 0:
            return left, top, left + width, top + height
        w, h = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
        return 0, 0, w, h
    raise RuntimeError("仅支持 Windows")


def grab_screen(bbox: tuple[int, int, int, int] | None = None):
    """截取屏幕（或指定区域），返回 PIL.Image。图像只存在于内存中。"""
    from PIL import ImageGrab

    if bbox is None:
        bbox = virtual_screen_rect()
    return ImageGrab.grab(bbox=bbox, all_screens=True)


# --------------------------------------------------------------------------
# OCR 引擎：Windows.Media.Ocr（系统自带，无需下载模型）
# --------------------------------------------------------------------------


def _is_cjk(ch: str) -> bool:
    """判断一个字符是否属于中日韩文字/全角标点。"""
    o = ord(ch)
    return (
        0x3000 <= o <= 0x303F  # CJK 标点
        or 0x3040 <= o <= 0x30FF  # 假名
        or 0x3400 <= o <= 0x4DBF  # 扩展 A
        or 0x4E00 <= o <= 0x9FFF  # 基本汉字
        or 0xF900 <= o <= 0xFAFF  # 兼容汉字
        or 0xFF00 <= o <= 0xFFEF  # 全角字符
        or 0x20000 <= o <= 0x2FA1F  # 扩展 B~F
    )


def join_ocr_words(words: list[str]) -> str:
    """
    把 OCR 返回的"词"拼成一行文字。
    中文逐字成词，直接相连；英文/数字之间补一个空格。
    """
    out = ""
    for w in words:
        w = w or ""
        if not w:
            continue
        if not out:
            out = w
            continue
        if _is_cjk(out[-1]) and _is_cjk(w[0]):
            out += w
        else:
            out += " " + w
    return out


def _layout_lines(lines: list[list[tuple]]) -> str:
    """
    把 OCR 的词块还原成带版式的文本。

    lines: [[(text, x, y, width, height), ...], ...]

    不直接信任 OCR 给的分行——它在遇到宽间距（比如 `a == b`）时会把一行拆成两段。
    这里把所有词按"垂直中心重叠"重新聚合成行，再按 X 坐标补出缩进和对齐空格，
    复制出来的代码粘回编辑器才不会错位。
    """
    words: list[tuple] = []
    for ln in lines:
        for item in ln:
            words.append(item)
    if not words:
        return ""

    heights = sorted(w[4] for w in words if w[4] > 0)
    line_h = heights[len(heights) // 2] if heights else 20.0

    # 估算"一个半角字符"的像素宽度：取中位数，抗个别误识别
    samples = []
    for t, _x, _y, w, _h in words:
        units = sum(2 if _is_cjk(c) else 1 for c in t) or 1
        if w > 0:
            samples.append(w / units)
    samples.sort()
    char_w = samples[len(samples) // 2] if samples else 8.0
    if char_w <= 0:
        char_w = 8.0

    # 按垂直中心聚合成行
    rows: list[list[tuple]] = []
    for w in sorted(words, key=lambda w: (w[2] + w[4] / 2)):
        cy = w[2] + w[4] / 2
        if rows:
            last = rows[-1]
            prev_cy = sum(x[2] + x[4] / 2 for x in last) / len(last)
            if abs(cy - prev_cy) <= max(4.0, line_h * 0.55):
                last.append(w)
                continue
        rows.append([w])

    left = min(min(w[1] for w in row) for row in rows)

    def gap_spaces(px: float, minimum: int = 1) -> int:
        # 正常的词间空格约为 1 个字符宽；留 0.4 的余量避免误判成两个空格
        n = int(px / char_w + 0.4)
        return max(minimum, min(n, 64))

    out = []
    for row in rows:
        row = sorted(row, key=lambda w: w[1])
        parts = []
        prev_end = None
        prev_char = ""
        for i, (t, x, _y, w, _h) in enumerate(row):
            if i == 0:
                parts.append(" " * max(0, min(int(round((x - left) / char_w)), 64)))
            elif (
                prev_char
                and _is_cjk(prev_char)
                and _is_cjk(t[0])
                and (x - prev_end) < char_w * 1.5
            ):
                pass  # 相邻两个中文词之间本来就没有空格，不要硬塞
            else:
                parts.append(" " * gap_spaces(x - prev_end))
            parts.append(t)
            prev_end = x + w
            prev_char = t[-1]
        out.append("".join(parts).rstrip())
    return "\n".join(out)


# 全角 -> 半角：OCR 用中文引擎识别代码时，会把 : , = ( ) 之类认成全角，
# 粘回编辑器直接语法错误。只在"这一行基本是英文/代码"时才转换，避免破坏中文标点。
_FULLWIDTH_MAP = {
    "：": ":", "；": ";", "，": ",", "。": ".", "（": "(", "）": ")",
    "［": "[", "］": "]", "｛": "{", "｝": "}", "＜": "<", "＞": ">",
    "＝": "=", "＋": "+", "－": "-", "＊": "*", "／": "/", "＼": "\\",
    "｜": "|", "！": "!", "？": "?", "＂": '"', "＇": "'", "＃": "#",
    "＄": "$", "％": "%", "＆": "&", "＾": "^", "＠": "@", "＿": "_",
    "～": "~", "．": ".", "｀": "`", "　": " ",
}
_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
_LATIN = str.maketrans(
    "ａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ"
    "ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺ",
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
)


def normalize_code_punct(text: str, threshold: float = 0.6) -> str:
    """
    整理 OCR 出来的代码行：
      1. 把全角标点转回半角（中文引擎常把 : , = 认成全角）
      2. 把被空格拆散的运算符拼回去（`! =` -> `!=`、`= =` -> `==`）
    中文为主的行保持原样，不动它的标点。
    """
    out = []
    for line in text.split("\n"):
        visible = [c for c in line if not c.isspace()]
        if not visible:
            out.append(line)
            continue
        cjk = sum(1 for c in visible if _is_cjk(c))
        if cjk / len(visible) > (1 - threshold):
            out.append(line)  # 这行主要是中文，别动它的标点
            continue
        fixed = "".join(_FULLWIDTH_MAP.get(c, c) for c in line)
        fixed = fixed.translate(_DIGITS).translate(_LATIN)
        fixed = re.sub(_SPLIT_OPERATOR_RE, _join_operator, fixed)
        # OCR 会在标点前留一个空隙（`target) :`），代码里不该有
        fixed = re.sub(r"[ \t]+([:;,)\]}])", r"\1", fixed)
        out.append(fixed)
    return "\n".join(out)


# OCR 经常把一个双字符运算符拆成两个词，中间塞个空格。只合并这些确定的组合，
# 避免误伤 `a = -1` 这种"等号后面跟负号"的正常写法。
_SPLIT_OPERATORS = {
    ("!", "="): "!=", ("=", "="): "==", ("<", "="): "<=", (">", "="): ">=",
    ("+", "="): "+=", ("-", "="): "-=", ("*", "="): "*=", ("/", "="): "/=",
    ("-", ">"): "->", ("=", ">"): "=>", ("+", "+"): "++", ("-", "-"): "--",
    ("|", "|"): "||", ("&", "&"): "&&", (":", ":"): "::",
}
_SPLIT_OPERATOR_RE = re.compile(r"([!<>=+\-*/&|:]) ([!<>=+\-*/&|:])")


def _join_operator(m: "re.Match") -> str:
    pair = (m.group(1), m.group(2))
    return _SPLIT_OPERATORS.get(pair, m.group(0))


class WindowsOCR:
    """封装 Windows 10/11 自带的 OCR 引擎。"""

    def __init__(self) -> None:
        self._engine = None
        self._lang = None
        self._error: str | None = None
        self._lock = threading.Lock()
        self.prefer = "zh"  # "zh" 中英混排优先中文；"en" 代码模式优先英文

    def set_preference(self, prefer: str) -> None:
        """切换识别引擎，下次识别时生效。"""
        prefer = "en" if str(prefer).lower().startswith("en") else "zh"
        if prefer != self.prefer:
            self.prefer = prefer
            self._engine = None  # 丢掉缓存的引擎，重新按语言创建
            self._lang = None
            self._error = None

    @property
    def lang(self) -> str | None:
        return self._lang

    def _build_engine(self):
        if self._engine is not None:
            return self._engine
        if not IS_WINDOWS:
            self._error = "OCR 仅支持 Windows 10/11"
            return None
        try:
            from winrt.windows.globalization import Language
            from winrt.windows.media.ocr import OcrEngine
        except Exception as exc:  # pragma: no cover - 环境缺依赖
            self._error = f"未安装 WinRT OCR 组件：{exc}"
            return None

        engine = None
        # 中文引擎认中文准、但会把代码里的 : = , 认成全角；
        # 英文引擎认代码准、但不认汉字。所以做成可切换，默认中英混排优先中文。
        if self.prefer == "en":
            tags = ("en-US", "en-GB", "zh-Hans-CN", "zh-Hans")
        else:
            tags = ("zh-Hans-CN", "zh-Hans", "zh-Hant", "en-US")
        for tag in tags:
            try:
                if OcrEngine.is_language_supported(Language(tag)):
                    engine = OcrEngine.try_create_from_language(Language(tag))
                    if engine:
                        self._lang = tag
                        break
            except Exception:
                continue
        if engine is None:
            try:
                engine = OcrEngine.try_create_from_user_profile_languages()
                self._lang = "user-profile"
            except Exception:
                engine = None
        if engine is None:
            self._error = (
                "系统没有可用的 OCR 语言包。请到「设置 → 时间和语言 → 语言和区域 → "
                "中文(简体) → 语言选项」里勾选「光学字符识别」后重试。"
            )
            return None
        self._engine = engine
        return engine

    @property
    def available(self) -> bool:
        return self._build_engine() is not None

    @property
    def error(self) -> str | None:
        return self._error

    def recognize(self, image, keep_layout: bool = True) -> str:
        """
        识别一张 PIL 图像，返回纯文本。

        keep_layout=True 时会尽量还原代码的缩进与列间距（按词的位置推算空格数）。
        """
        engine = self._build_engine()
        if engine is None:
            raise RuntimeError(self._error or "OCR 引擎不可用")

        import asyncio
        import io

        from winrt.windows.graphics.imaging import BitmapDecoder
        from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

        buf = io.BytesIO()
        image.save(buf, format="PNG")
        raw = buf.getvalue()
        buf.close()
        del buf

        async def _grab():
            """跑一次 OCR，把结果拍平成纯 Python 数据（脱离 WinRT 对象，避免跨线程问题）。"""
            stream = InMemoryRandomAccessStream()
            writer = DataWriter(stream.get_output_stream_at(0))
            writer.write_bytes(raw)
            await writer.store_async()
            await writer.flush_async()
            decoder = await BitmapDecoder.create_async(stream)
            bitmap = await decoder.get_software_bitmap_async()
            result = await engine.recognize_async(bitmap)
            data = []
            for line in result.lines:
                words = []
                for w in line.words:
                    r = w.bounding_rect
                    words.append((w.text, r.x, r.y, r.width, r.height))
                data.append(words)
            bitmap.close()
            stream.close()
            return data

        with self._lock:
            try:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    lines = loop.run_until_complete(_grab())
                finally:
                    loop.close()
            finally:
                del raw
                gc.collect()

        if not lines:
            return ""
        if not keep_layout:
            return "\n".join(join_ocr_words([w[0] for w in line]) for line in lines if line)
        return _layout_lines(lines)


OCR = WindowsOCR()


DEFAULT_CODE_MODE = False  # 命令行模式下的代码模式开关


def ocr_region(
    bbox: tuple[int, int, int, int] | None = None, code_mode: bool | None = None
) -> str:
    """
    截取屏幕区域并识别。图像只存在于内存，识别完立刻释放，不落盘。

    code_mode=True 时切到英文引擎，代码里的 : = , ( ) 等符号更准。
    """
    from PIL import Image

    if code_mode is None:
        code_mode = DEFAULT_CODE_MODE
    OCR.set_preference("en" if code_mode else "zh")
    img = grab_screen(bbox)
    try:
        w, h = img.size
        if w < 1600:  # 小区域放大能显著提高小字号代码的识别率
            scale = min(3.0, 1600.0 / max(w, 1))
            if scale > 1.05:
                img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
        text = OCR.recognize(img)
        return normalize_code_punct(text)
    finally:
        img.close()
        del img
        gc.collect()


# --------------------------------------------------------------------------
# UIA 引擎：直接读控件里的文字（不截图、不识别，最准最快）
# --------------------------------------------------------------------------


def read_window_text(max_controls: int = 4000) -> tuple[str, str]:
    """
    读取当前前台窗口的文字。
    返回 (文本, 来源说明)。读不到时文本为空字符串。
    """
    try:
        import uiautomation as auto
    except Exception as exc:
        return "", f"UIA 组件不可用（{exc}）"

    try:
        fg = auto.GetForegroundControl()
        if fg is None:
            return "", "找不到前台窗口"
        title = fg.Name or "(未知窗口)"
    except Exception as exc:
        return "", f"获取前台窗口失败：{exc}"

    chunks: list[str] = []
    seen: set[str] = set()
    count = 0

    def add(text: str) -> None:
        t = (text or "").strip()
        if not t or t in seen:
            return
        seen.add(t)
        chunks.append(t)

    def walk(control, depth: int) -> None:
        nonlocal count
        if count >= max_controls or depth > 40:
            return
        count += 1
        # 优先取"值"（输入框、编辑器、文档里的真实内容）
        try:
            vp = control.GetValuePattern()
            if vp is not None:
                add(vp.Value)
        except Exception:
            pass
        try:
            tp = control.GetTextPattern()
            if tp is not None:
                add(tp.DocumentRange.GetText(-1))
        except Exception:
            pass
        try:
            add(control.Name)
        except Exception:
            pass
        try:
            child = control.GetFirstChildControl()
            while child is not None:
                walk(child, depth + 1)
                if count >= max_controls:
                    break
                child = child.GetNextSiblingControl()
        except Exception:
            pass

    try:
        walk(fg, 0)
    except Exception as exc:
        return "", f"遍历控件失败：{exc}"

    # 去掉窗口自带的按钮文字，它们不是"内容"
    noise = {
        "系统", "最小化", "最大化", "关闭", "还原",
        "System", "Minimize", "Maximize", "Restore", "Close",
    }
    chunks = [c for c in chunks if c not in noise]
    text = "\n".join(chunks).strip()

    # 文字太少说明这个程序没把内容暴露给无障碍接口（tk、游戏、视频画面、
    # 部分浏览器/Electron 应用很常见），与其返回几个按钮名，不如退回 OCR。
    if len(text) < 60:
        return "", f"「{title}」控件里可读文字太少（{len(text)} 字），已改用 OCR"
    return text, f"控件直读：{title}（{len(chunks)} 段）"


# --------------------------------------------------------------------------
# 图形界面
# --------------------------------------------------------------------------


class ScreenTextApp:
    ACCENT = "#2f81f7"

    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("ScreenText 屏幕取字")
        self.root.geometry("680x460+160+120")
        self.root.minsize(460, 300)

        self.events: queue.Queue = queue.Queue()
        self.overlay: tk.Toplevel | None = None
        self.status_var = tk.StringVar(value="就绪")
        self.auto_copy_var = tk.BooleanVar(value=True)
        self.code_mode_var = tk.BooleanVar(value=False)
        self.last_text = ""
        self.last_source = ""

        self._build_ui()
        self._start_hotkeys()
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self.root.after(60, self._drain_events)

    # ---------------- UI ----------------

    def _build_ui(self) -> None:
        base_font = tkfont.nametofont("TkDefaultFont")
        try:
            base_font.configure(family="Microsoft YaHei UI", size=10)
        except Exception:
            pass

        pad = {"padx": 12, "pady": 6}
        top = ttk.Frame(self.root)
        top.pack(fill="x", **pad)
        ttk.Label(top, text="屏幕取字", font=("", 14, "bold")).pack(side="left")
        ttk.Label(
            top,
            text="F8 框选   F9 当前窗口   F10 全屏   F11 代码模式   F12 退出",
            foreground="#666",
        ).pack(side="right")

        bar = ttk.Frame(self.root)
        bar.pack(fill="x", padx=12)
        ttk.Button(bar, text="框选区域取字 (F8)", command=lambda: self.push("region")).pack(
            side="left", padx=(0, 6)
        )
        ttk.Button(bar, text="当前窗口取字 (F9)", command=lambda: self.push("window")).pack(
            side="left", padx=6
        )
        ttk.Button(bar, text="全屏取字 (F10)", command=lambda: self.push("full")).pack(
            side="left", padx=6
        )
        ttk.Button(bar, text="退出", command=self.quit).pack(side="right")

        body = ttk.Frame(self.root)
        body.pack(fill="both", expand=True, padx=12, pady=10)
        self.text = tk.Text(
            body,
            wrap="none",
            undo=True,
            font=("Consolas", 11),
            relief="solid",
            borderwidth=1,
        )
        vsb = ttk.Scrollbar(body, orient="vertical", command=self.text.yview)
        hsb = ttk.Scrollbar(body, orient="horizontal", command=self.text.xview)
        self.text.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.text.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)

        bottom = ttk.Frame(self.root)
        bottom.pack(fill="x", padx=12, pady=(0, 10))
        ttk.Button(bottom, text="复制全部", command=self.copy_all).pack(side="left")
        ttk.Button(bottom, text="复制选中", command=self.copy_selected).pack(side="left", padx=6)
        ttk.Button(bottom, text="清空", command=self.clear).pack(side="left")
        ttk.Checkbutton(
            bottom, text="识别后自动复制", variable=self.auto_copy_var
        ).pack(side="left", padx=(12, 0))
        ttk.Checkbutton(
            bottom,
            text="代码模式 (F11)",
            variable=self.code_mode_var,
            command=self.on_mode_change,
        ).pack(side="left", padx=8)
        ttk.Label(bottom, textvariable=self.status_var, foreground="#666").pack(side="right")

    def on_mode_change(self) -> None:
        OCR.set_preference("en" if self.code_mode_var.get() else "zh")
        self.set_status(
            "代码模式：英文引擎，代码符号更准" if self.code_mode_var.get()
            else "普通模式：中文引擎，中英混排更准"
        )

    def toggle_code_mode(self) -> None:
        self.code_mode_var.set(not self.code_mode_var.get())
        self.on_mode_change()

    def set_status(self, msg: str) -> None:
        self.status_var.set(msg)

    # ---------------- 事件队列（热键在别的线程触发） ----------------

    def push(self, action: str) -> None:
        self.events.put(action)

    def _drain_events(self) -> None:
        try:
            while True:
                action = self.events.get_nowait()
                self._handle(action)
        except queue.Empty:
            pass
        self.root.after(60, self._drain_events)

    def _handle(self, action) -> None:
        """处理来自热键线程 / 工作线程的消息。tuple 是结果，str 是动作。"""
        if isinstance(action, tuple):
            kind = action[0]
            if kind == "result":
                self.show_result(action[1], action[2])
            elif kind == "error":
                self.set_status(action[1])
                try:
                    self.root.bell()
                except Exception:
                    pass
            return
        if action == "region":
            self.start_region_select()
        elif action == "window":
            self.capture_window()
        elif action == "full":
            self.capture_full()
        elif action == "toggle_code":
            self.toggle_code_mode()
        elif action == "quit":
            self.quit()

    # ---------------- 热键 ----------------

    def _start_hotkeys(self) -> None:
        try:
            from pynput import keyboard
        except Exception as exc:
            self.set_status(f"热键不可用：{exc}（可以用界面上的按钮）")
            return

        mapping = {
            "<f8>": lambda: self.push("region"),
            "<f9>": lambda: self.push("window"),
            "<f10>": lambda: self.push("full"),
            "<f11>": lambda: self.push("toggle_code"),
            "<f12>": lambda: self.push("quit"),
        }
        try:
            self._hotkeys = keyboard.GlobalHotKeys(mapping)
            self._hotkeys.daemon = True
            self._hotkeys.start()
        except Exception as exc:
            self.set_status(f"热键注册失败：{exc}")

    # ---------------- 框选 ----------------

    def start_region_select(self) -> None:
        if self.overlay is not None:
            return
        l, t, r, b = virtual_screen_rect()
        w, h = r - l, b - t

        ov = tk.Toplevel(self.root)
        self.overlay = ov
        ov.attributes("-fullscreen", True)
        ov.attributes("-alpha", 0.30)
        ov.attributes("-topmost", True)
        ov.configure(bg="black", cursor="crosshair")
        ov.geometry(f"{w}x{h}+{l}+{t}")

        cv = tk.Canvas(ov, bg="black", highlightthickness=0, cursor="crosshair")
        cv.pack(fill="both", expand=True)
        tip = cv.create_text(
            w // 2,
            36,
            text="拖动鼠标框选要复制的文字区域     Esc 取消",
            fill="white",
            font=("", 14, "bold"),
        )

        state = {"x0": 0, "y0": 0, "rect": None, "dragging": False}

        def on_press(e):
            state["x0"], state["y0"], state["dragging"] = e.x, e.y, True
            if state["rect"]:
                cv.delete(state["rect"])
            state["rect"] = cv.create_rectangle(
                e.x, e.y, e.x, e.y, outline="#2f81f7", width=2
            )

        def on_move(e):
            if not state["dragging"]:
                return
            cv.coords(state["rect"], state["x0"], state["y0"], e.x, e.y)

        def on_release(e):
            if not state["dragging"]:
                return
            state["dragging"] = False
            x0, y0 = state["x0"], state["y0"]
            x1, y1 = e.x, e.y
            if abs(x1 - x0) < 6 or abs(y1 - y0) < 6:
                self.close_overlay()
                self.set_status("框选区域太小，已取消")
                return
            box = (min(x0, x1) + l, min(y0, y1) + t, max(x0, x1) + l, max(y0, y1) + t)
            cv.delete("all")
            cv.create_text(w // 2, 36, text="正在识别…", fill="white", font=("", 14, "bold"))
            self.close_overlay()
            self.run_ocr_async(box, "框选区域")

        cv.bind("<ButtonPress-1>", on_press)
        cv.bind("<B1-Motion>", on_move)
        cv.bind("<ButtonRelease-1>", on_release)
        ov.bind("<Escape>", lambda e: (self.close_overlay(), self.set_status("已取消")))
        ov.focus_force()

    def close_overlay(self) -> None:
        if self.overlay is not None:
            try:
                self.overlay.destroy()
            except Exception:
                pass
            self.overlay = None

    # ---------------- 取字动作 ----------------

    def capture_full(self) -> None:
        self.set_status("正在识别全屏文字…")
        threading.Thread(
            target=self._ocr_worker, args=(None, "全屏"), daemon=True
        ).start()

    def capture_window(self) -> None:
        self.set_status("正在读取当前窗口…")

        def work():
            text, source = read_window_text()
            if text:
                self.events.put(("result", text, source))
            else:
                # 控件读不到（比如投屏画面、视频），退回 OCR 当前窗口区域
                box = foreground_window_rect()
                if box:
                    self._ocr_worker(box, f"当前窗口（OCR，{source}）")
                else:
                    self._ocr_worker(None, f"全屏（OCR，{source}）")

        threading.Thread(target=work, daemon=True).start()

    def run_ocr_async(self, box, label: str) -> None:
        self.set_status(f"正在识别{label}…")
        threading.Thread(target=self._ocr_worker, args=(box, label), daemon=True).start()

    def _ocr_worker(self, box, label: str) -> None:
        try:
            text = ocr_region(box, code_mode=self.code_mode_var.get())
            if not text.strip():
                self.events.put(("error", f"{label}没有识别到文字", ""))
                return
            n_lines = len([x for x in text.splitlines() if x.strip()])
            self.events.put(("result", text, f"OCR · {label} · {n_lines} 行"))
        except Exception as exc:
            self.events.put(("error", f"{label}识别失败：{exc}", ""))

    # ---------------- 结果处理 ----------------

    def show_result(self, text: str, source: str) -> None:
        self.last_text = text
        self.last_source = source
        self.text.delete("1.0", "end")
        self.text.insert("1.0", text)
        self.text.edit_reset()
        self.text.mark_set("insert", "1.0")

        chars = len(text)
        lines = len([x for x in text.splitlines() if x.strip()])
        if self.auto_copy_var.get() and copy_to_clipboard(text):
            self.set_status(f"{source} · {lines} 行 {chars} 字 · 已复制到剪贴板")
        else:
            self.set_status(f"{source} · {lines} 行 {chars} 字")
        self.root.lift()
        self.root.focus_force()

    def copy_all(self) -> None:
        text = self.text.get("1.0", "end-1c")
        if copy_to_clipboard(text):
            self.set_status(f"已复制全部（{len(text)} 字）")
        else:
            self.set_status("复制失败")

    def copy_selected(self) -> None:
        try:
            text = self.text.get("sel.first", "sel.last")
        except tk.TclError:
            self.set_status("请先用鼠标或 Shift+方向键选中文字")
            return
        if copy_to_clipboard(text):
            self.set_status(f"已复制选中内容（{len(text)} 字）")

    def clear(self) -> None:
        self.text.delete("1.0", "end")
        self.last_text = ""
        self.set_status("已清空")

    # ---------------- 生命周期 ----------------

    def quit(self) -> None:
        try:
            if getattr(self, "_hotkeys", None):
                self._hotkeys.stop()
        except Exception:
            pass
        self.close_overlay()
        try:
            self.root.destroy()
        except Exception:
            pass
        gc.collect()

    def run(self) -> None:
        if not OCR.available:
            self.set_status(OCR.error or "OCR 不可用")
        self.root.mainloop()


def foreground_window_rect() -> tuple[int, int, int, int] | None:
    """当前前台窗口在虚拟屏幕坐标系中的矩形。"""
    if not IS_WINDOWS:
        return None
    try:
        import ctypes.wintypes as wt

        u = ctypes.windll.user32
        hwnd = u.GetForegroundWindow()
        if not hwnd:
            return None
        rect = wt.RECT()
        if not u.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        l, t, r, b = rect.left, rect.top, rect.right, rect.bottom
        vl, vt, vr, vb = virtual_screen_rect()
        l, t = max(l, vl), max(t, vt)
        r, b = min(r, vr), min(b, vb)
        if r - l < 20 or b - t < 20:
            return None
        return l, t, r, b
    except Exception:
        return None


def pick_region() -> tuple[int, int, int, int] | None:
    """
    独立的全屏拖框选区（命令行模式用）。
    返回屏幕坐标 (left, top, right, bottom)，用户取消则返回 None。
    """
    root = getattr(tk, "_default_root", None)
    own_root = root is None
    if own_root:
        root = tk.Tk()
        root.withdraw()

    l, t, r, b = virtual_screen_rect()
    w, h = r - l, b - t
    result: dict = {"bbox": None}

    ov = tk.Toplevel(root)
    ov.attributes("-fullscreen", True)
    ov.attributes("-alpha", 0.30)
    ov.attributes("-topmost", True)
    ov.configure(bg="black", cursor="crosshair")
    ov.geometry(f"{w}x{h}+{l}+{t}")

    cv = tk.Canvas(ov, bg="black", highlightthickness=0, cursor="crosshair")
    cv.pack(fill="both", expand=True)
    cv.create_text(
        w // 2, 36,
        text="拖动鼠标框选要复制的文字区域     Esc 取消",
        fill="white", font=("", 14, "bold"),
    )
    st = {"x0": 0, "y0": 0, "rect": None, "drag": False}

    def finish(bbox):
        result["bbox"] = bbox
        ov.destroy()

    def press(e):
        st["x0"], st["y0"], st["drag"] = e.x, e.y, True
        if st["rect"]:
            cv.delete(st["rect"])
        st["rect"] = cv.create_rectangle(e.x, e.y, e.x, e.y, outline="#2f81f7", width=2)

    def move(e):
        if st["drag"]:
            cv.coords(st["rect"], st["x0"], st["y0"], e.x, e.y)

    def release(e):
        if not st["drag"]:
            return
        st["drag"] = False
        x0, y0, x1, y1 = st["x0"], st["y0"], e.x, e.y
        if abs(x1 - x0) < 6 or abs(y1 - y0) < 6:
            finish(None)
            return
        finish((min(x0, x1) + l, min(y0, y1) + t, max(x0, x1) + l, max(y0, y1) + t))

    cv.bind("<ButtonPress-1>", press)
    cv.bind("<B1-Motion>", move)
    cv.bind("<ButtonRelease-1>", release)
    ov.bind("<Escape>", lambda e: finish(None))
    ov.focus_force()

    # 局部事件循环：一直等到用户拖完框（或按 Esc）窗口被销毁
    root.wait_window(ov)
    if own_root:
        root.destroy()
    return result["bbox"]


# --------------------------------------------------------------------------
# 命令行模式（不开窗口，适合脚本/快速用一次就走）
# --------------------------------------------------------------------------


def cli_mode(args) -> int:
    global DEFAULT_CODE_MODE
    DEFAULT_CODE_MODE = bool(getattr(args, "code", False))
    if args.cmd == "full":
        text = ocr_region(None)
    elif args.cmd == "window":
        text, source = read_window_text()
        if not text:
            sys.stderr.write(f"[提示] {source}，改用 OCR\n")
            text = ocr_region(foreground_window_rect())
    elif args.cmd == "region":
        box = pick_region()
        if box is None:
            sys.stderr.write("已取消框选\n")
            return 1
        text = ocr_region(box)
    else:
        sys.stderr.write("未知命令\n")
        return 2

    text = (text or "").strip()
    if not text:
        sys.stderr.write("没有取到文字\n")
        return 1
    if not args.no_copy:
        copy_to_clipboard(text)
    if args.stdout:
        sys.stdout.write(text + "\n")
    else:
        sys.stderr.write(f"[ScreenText] 已复制 {len(text)} 字到剪贴板\n")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        description="ScreenText —— 读取屏幕上的文字并复制",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python screentext.py            启动带热键的小窗口（推荐）\n"
            "  python screentext.py region     直接框选一次，复制后退出\n"
            "  python screentext.py full -o    全屏取字并打印到终端\n"
            "  python screentext.py window     读取当前窗口文字\n"
        ),
    )
    p.add_argument("cmd", nargs="?", choices=["region", "full", "window"], help="取字方式")
    p.add_argument("-o", "--stdout", action="store_true", help="把结果打印到标准输出")
    p.add_argument("--no-copy", action="store_true", help="不写入剪贴板")
    p.add_argument("--code", action="store_true", help="代码模式：用英文引擎，代码符号更准")
    p.add_argument("--check", action="store_true", help="只做环境自检")
    args = p.parse_args()

    if args.check:
        print("Python :", sys.version.split()[0])
        print("平台   :", sys.platform)
        try:
            import PIL  # noqa: F401

            print("Pillow : OK")
        except Exception as exc:
            print("Pillow : 缺失 ->", exc)
        try:
            import pynput  # noqa: F401

            print("pynput : OK（全局热键）")
        except Exception as exc:
            print("pynput : 缺失 ->", exc)
        try:
            import uiautomation  # noqa: F401

            print("UIA    : OK（控件直读）")
        except Exception as exc:
            print("UIA    : 缺失 ->", exc)
        print("OCR    :", "OK" if OCR.available else f"不可用 -> {OCR.error}")
        print("屏幕   :", virtual_screen_rect())
        return 0 if OCR.available else 1

    if args.cmd:
        return cli_mode(args)

    app = ScreenTextApp()
    app.run()
    return 0


if __name__ == "__main__":
    try:
        _code = main()
    except KeyboardInterrupt:
        _code = 0
    # WinRT/COM 组件在解释器正常关闭时偶发崩溃，这里刷完输出直接硬退出，
    # 既避免报错弹窗，也符合"急用即退"：进程立刻消失，不留后台。
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(_code or 0)
