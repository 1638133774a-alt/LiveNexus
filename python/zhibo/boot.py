"""启动屏、端口冲突与会话结束提示。

控制台首屏统一在这里绘制：启动脚本只负责找到解释器，画面和事实由服务进程输出，
避免批处理与服务各写一套风格不一致的文案。渲染只依赖标准库，并按终端能力降级：

1. Windows Terminal 与 xterm 类终端使用真彩色、Unicode 线框和可点击链接；
2. 传统 Windows 控制台只使用 GBK 能编码的符号，配色关闭后仍然可读；
3. 输出被重定向、设置 NO_COLOR 或 ZHIBO_PLAIN=1 时压成一行，方便写入日志。

所有事实由调用方传入，本模块不推测数字。取不到的项不显示，也不补默认值。
"""
from __future__ import annotations

import os
import shutil
import sys
import unicodedata
from dataclasses import dataclass
from typing import Optional, Sequence, Tuple

__all__ = [
    "BootReport",
    "display_width",
    "print_boot",
    "print_port_conflict",
    "print_shutdown",
]

_RESET = "\x1b[0m"
_ATTRIBUTES = {"bold": "1", "dim": "2", "underline": "4"}

# 与 public/css/app.css 的设计令牌保持一致：深底、薄荷主色、琥珀提示色。
_PALETTE = {
    "brand": ("#eef6f2", ("bold",)),
    "mark": ("#6fe7bf", ()),
    "tagline": ("#8fa39b", ()),
    "rule": ("#31423c", ()),
    "label": ("#7d938a", ()),
    "value": ("#c5d4ce", ()),
    "url": ("#6fe7bf", ("bold", "underline")),
    "note": ("#8fa39b", ()),
    "ok": ("#6fe7bf", ("bold",)),
    "warn": ("#e8c17b", ()),
    "danger": ("#ff8092", ("bold",)),
}

_UNICODE = {"mark": "●", "rule": "─", "ellipsis": "…"}
_ASCII = {"mark": "*", "rule": "-", "ellipsis": "..."}

_HYPERLINK_HOSTS = ("vscode", "wezterm", "iterm.app", "hyper", "tabby")

_vt_probe_cache: Optional[bool] = None


@dataclass(frozen=True)
class BootReport:
    """启动屏内容。事实为空时对应行不显示。"""

    url: str
    rows: Sequence[Tuple[str, str]] = ()
    entries: Sequence[Tuple[str, str]] = ()
    note: str = ""
    product: str = "智播中枢"
    latin: str = "ZHIBO NEXUS"
    tagline: str = "直播全流程多智能体运营中枢"
    compact: str = ""


# ---------------------------------------------------------------- 文本度量


def display_width(text: str) -> int:
    """按终端显示列数计算宽度：全角字符占两列，组合符不占列。"""
    width = 0
    for char in text:
        if unicodedata.combining(char) or char in ("\u200b", "\ufe0e", "\ufe0f"):
            continue
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def _pad(text: str, width: int) -> str:
    gap = width - display_width(text)
    return text + " " * gap if gap > 0 else text


def _clip(text: str, width: int, ellipsis: str) -> str:
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    if width <= display_width(ellipsis):
        return text[:width]
    budget = width - display_width(ellipsis)
    kept = []
    used = 0
    for char in text:
        step = display_width(char)
        if used + step > budget:
            break
        kept.append(char)
        used += step
    return "".join(kept).rstrip() + ellipsis


# ---------------------------------------------------------------- 终端能力


class _Theme:

    def __init__(self, enabled: bool):
        self.enabled = enabled

    def paint(self, text: str, role: str) -> str:
        if not self.enabled or not text:
            return text
        color, attributes = _PALETTE.get(role, _PALETTE["value"])
        codes = [_truecolor(color)] + [_ATTRIBUTES[name] for name in attributes]
        return "\x1b[" + ";".join(codes) + "m" + text + _RESET


def _truecolor(value: str) -> str:
    body = value.lstrip("#")
    red, green, blue = (int(body[index:index + 2], 16) for index in (0, 2, 4))
    return f"38;2;{red};{green};{blue}"


def _is_interactive(stream) -> bool:
    try:
        return bool(stream.isatty())
    except Exception:
        return False


def _enable_windows_vt() -> bool:
    global _vt_probe_cache
    if _vt_probe_cache is not None:
        return _vt_probe_cache
    _vt_probe_cache = False
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        if mode.value & 0x0004:  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
            _vt_probe_cache = True
        else:
            _vt_probe_cache = bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        pass
    return _vt_probe_cache


def _use_color(stream) -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("ZHIBO_PLAIN") == "1":
        return False
    if not _is_interactive(stream):
        return False
    if os.name != "nt":
        return True
    return _enable_windows_vt()


def _glyphs_for(stream) -> dict:
    """UTF-8 与 GBK 都能容纳这组符号，其余编码退回 ASCII。"""
    name = (getattr(stream, "encoding", "") or "").lower().replace("-", "").replace("_", "")
    if "utf8" in name or "65001" in name or "gb" in name or "936" in name:
        return _UNICODE
    return _ASCII


def _supports_hyperlink() -> bool:
    if os.environ.get("WT_SESSION"):
        return True
    return (os.environ.get("TERM_PROGRAM") or "").lower() in _HYPERLINK_HOSTS


def _hyperlink(url: str) -> str:
    if not _supports_hyperlink():
        return url
    return f"\x1b]8;;{url}\x1b\\{url}\x1b]8;;\x1b\\"


def _content_width() -> int:
    try:
        columns = shutil.get_terminal_size(fallback=(80, 24)).columns
    except Exception:
        columns = 80
    return max(34, min(columns - 4, 78))


def _write(stream, text: str) -> None:
    stream.write(text)
    stream.flush()


# ---------------------------------------------------------------- 版面


def _fit_entries(entries: Sequence[Tuple[str, str]], available: int) -> list:
    kept = []
    for entry in entries:
        candidate = kept + [entry]
        plain = "    ".join(f"{path} {name}" for path, name in candidate)
        if display_width(plain) > available:
            break
        kept = candidate
    return kept


def _render(report: BootReport, width: int, glyphs: dict, theme: _Theme) -> list:
    margin = "  "
    label_width = max([4] + [display_width(label) for label, _ in report.rows])
    ellipsis = glyphs["ellipsis"]

    lines = [""]

    left = f"{glyphs['mark']}  {report.product}"
    gap = width - display_width(left) - display_width(report.latin)
    brand = margin + theme.paint(glyphs["mark"], "mark") + "  " + theme.paint(report.product, "brand")
    if gap >= 2:
        brand += " " * gap + theme.paint(report.latin, "tagline")
    lines.append(brand)

    tagline = _clip(report.tagline, width - 3, ellipsis)
    lines.append(margin + "   " + theme.paint(tagline, "tagline"))
    lines.append(margin + theme.paint(glyphs["rule"] * width, "rule"))

    lines.append(
        margin + theme.paint(_pad("控制台", label_width), "label")
        + "    " + theme.paint(_hyperlink(report.url), "url")
    )

    entries = _fit_entries(report.entries, width - label_width - 4)
    if entries:
        segments = []
        for index, (path, name) in enumerate(entries):
            if index:
                segments.append(("    ", "note"))
            segments.append((path, "value"))
            segments.append((" ", "note"))
            segments.append((name, "note"))
        lines.append(
            margin + theme.paint(_pad("入口", label_width), "label") + "    "
            + "".join(theme.paint(text, role) for text, role in segments)
        )

    if report.rows:
        lines.append("")
        for label, value in report.rows:
            lines.append(
                margin + theme.paint(_pad(label, label_width), "label") + "    "
                + theme.paint(_clip(value, width - label_width - 4, ellipsis), "value")
            )

    lines.append(margin + theme.paint(glyphs["rule"] * width, "rule"))

    status = f"{glyphs['mark']}  已就绪"
    tail = f"。{report.note}" if report.note else "。"
    tail = _clip(tail, width - display_width(status), ellipsis)
    lines.append(
        margin + theme.paint(glyphs["mark"], "ok") + "  "
        + theme.paint("已就绪", "ok") + theme.paint(tail, "note")
    )
    lines.append("")
    return lines


def print_boot(report: BootReport, stream=None) -> None:
    """打印启动屏。非交互场景退化为一行，避免污染日志。"""
    stream = stream or sys.stdout
    if not _is_interactive(stream):
        line = report.compact or f"{report.product}  {report.url}"
        try:
            _write(stream, "  " + line + "\n")
        except UnicodeEncodeError:
            _write(stream, "  " + line.encode("ascii", "replace").decode("ascii") + "\n")
        return

    width = _content_width()
    theme = _Theme(_use_color(stream))
    glyphs = _glyphs_for(stream)
    try:
        _write(stream, "\n".join(_render(report, width, glyphs, theme)) + "\n")
    except UnicodeEncodeError:
        _write(stream, "\n".join(_render(report, width, _ASCII, _Theme(False))) + "\n")


def print_port_conflict(port: int, stream=None) -> None:
    """端口被占用时给出可执行的处置路径，替代 Python 的异常堆栈。"""
    stream = stream or sys.stdout
    theme = _Theme(_use_color(stream))
    glyphs = _glyphs_for(stream)
    width = _content_width()
    ellipsis = glyphs["ellipsis"]

    suggested = 4180 if port == 4173 else min(port + 1, 65535)
    if os.name == "nt":
        look = f"netstat -ano | findstr :{port}"
        switch = f"set PORT={suggested} && 启动.bat"
        kill = "taskkill /PID 进程号 /F"
    else:
        look = f"lsof -i :{port}"
        switch = f"PORT={suggested} python server.py"
        kill = "kill -9 进程号"

    lines = [
        "",
        "  " + theme.paint(glyphs["mark"], "mark") + "  " + theme.paint("智播中枢", "brand"),
        "  " + theme.paint(glyphs["rule"] * width, "rule"),
        "  " + theme.paint("!", "danger") + "  "
        + theme.paint(_clip(f"控制台没有启动，端口 {port} 已被占用", width - 3, ellipsis), "danger"),
        "",
        "  " + theme.paint(_clip("本机可能已有一个实例在运行，也可能是其它程序占用了该端口。", width, ellipsis), "note"),
        "",
    ]
    rows = [("查看占用", look), ("换端口", switch), ("结束旧实例", kill)]
    label_width = max(display_width(label) for label, _ in rows)
    for label, value in rows:
        lines.append(
            "  " + theme.paint(_pad(label, label_width), "label") + "    "
            + theme.paint(_clip(value, width - label_width - 4, ellipsis), "value")
        )
    lines.append("")
    _write(stream, "\n".join(lines) + "\n")


def _duration(seconds: float) -> str:
    total = int(round(seconds))
    if total < 60:
        return f"{total} 秒"
    minutes, rest = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} 分 {rest} 秒" if rest else f"{minutes} 分"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


def print_shutdown(seconds: Optional[float] = None, stream=None) -> None:
    """交互式会话结束时补一行收尾，便于确认进程已经退出。"""
    stream = stream or sys.stdout
    if not _is_interactive(stream):
        return
    text = "  服务已停止"
    if seconds and seconds >= 1:
        text += f"，本次运行 {_duration(seconds)}"
    text += "。"
    _write(stream, _Theme(_use_color(stream)).paint(text, "note") + "\n")
