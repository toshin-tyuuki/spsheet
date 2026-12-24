"""Capture one synthetic Tk window through Win32 PrintWindow, without other apps."""

import ctypes
import os
import struct
import time
import zlib
from ctypes import wintypes
from pathlib import Path


class _Rect(ctypes.Structure):
    _fields_ = [(name, wintypes.LONG) for name in ("left", "top", "right", "bottom")]


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("width", wintypes.LONG),
        ("height", wintypes.LONG),
        ("planes", wintypes.WORD),
        ("bit_count", wintypes.WORD),
        ("compression", wintypes.DWORD),
        ("size_image", wintypes.DWORD),
        ("x_pixels_per_meter", wintypes.LONG),
        ("y_pixels_per_meter", wintypes.LONG),
        ("colors_used", wintypes.DWORD),
        ("colors_important", wintypes.DWORD),
    ]


class _BitmapInfo(ctypes.Structure):
    _fields_ = [("header", _BitmapInfoHeader), ("colors", wintypes.DWORD * 3)]


def _chunk(kind, data):
    body = kind + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def capture_tk_window(root, filename):
    if os.environ.get("SPSHEET_CAPTURE_TK") != "1":
        return
    if os.name != "nt":
        raise OSError("Tk screenshot capture requires Windows.")
    title = root.title()
    if not title.startswith("spsheet-test-"):
        raise ValueError("Only a specifically titled synthetic test window can be captured.")
    # One update can leave widgets half laid out or not yet repainted.
    settled = time.monotonic() + 0.4
    while time.monotonic() < settled:
        root.update()
        time.sleep(0.01)

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_Rect)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(_BitmapInfo),
        wintypes.UINT,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL

    hwnd = user32.GetAncestor(root.winfo_id(), 2)
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if pid.value != os.getpid() or not user32.IsWindowVisible(hwnd):
        raise RuntimeError("The visible Tk window is not owned by this synthetic test process.")
    rect = _Rect()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise ctypes.WinError(ctypes.get_last_error())
    width, height = rect.right - rect.left, rect.bottom - rect.top
    if width <= 0 or height <= 0:
        raise RuntimeError("The Tk window has no visible area.")

    screen_dc = user32.GetDC(hwnd)
    memory_dc = gdi32.CreateCompatibleDC(screen_dc)
    bitmap = gdi32.CreateCompatibleBitmap(screen_dc, width, height)
    previous = gdi32.SelectObject(memory_dc, bitmap)
    try:
        if not user32.PrintWindow(hwnd, memory_dc, 2):
            raise ctypes.WinError(ctypes.get_last_error())
        gdi32.SelectObject(memory_dc, previous)
        info = _BitmapInfo()
        info.header = _BitmapInfoHeader(
            ctypes.sizeof(_BitmapInfoHeader), width, height, 1, 32, 0, width * height * 4, 0, 0, 0, 0
        )
        pixels = (ctypes.c_ubyte * (width * height * 4))()
        if not gdi32.GetDIBits(memory_dc, bitmap, 0, height, pixels, ctypes.byref(info), 0):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory_dc)
        user32.ReleaseDC(hwnd, screen_dc)

    source = memoryview(pixels).cast("B")
    rows = []
    for y in range(height - 1, -1, -1):
        start = y * width * 4
        row = bytearray(width * 4)
        row[0::4] = source[start + 2 : start + width * 4 : 4]
        row[1::4] = source[start + 1 : start + width * 4 : 4]
        row[2::4] = source[start : start + width * 4 : 4]
        row[3::4] = source[start + 3 : start + width * 4 : 4]
        rows.append(b"\0" + row)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(b"".join(rows), 6))
        + _chunk(b"IEND", b"")
    )

    repo = Path(__file__).resolve().parents[1]
    folder = repo / "docs" / "_build" / "screenshots"
    destination = (folder / filename).resolve()
    if destination.parent != folder or destination.suffix != ".png":
        raise ValueError("Screenshot output must remain inside docs/_build/screenshots.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(png)
    return destination
