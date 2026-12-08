#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
九号电动车电脑桌面监控程序（只读监控版）
========================================

功能（只读，不含任何解锁/开机等控制操作）：
  - 使用「九号出行」App 账号登录：支持 密码登录 / 手机短信验证码登录
  - 车辆列表（多车可切换）
  - 剩余电量、续航预估（精准 / 估算 / AI）
  - 充电状态：是否充电、剩余充电时间、充电功率
  - 车辆位置：内嵌 OSM 地图 + 浏览器打开 + 逆地理编码地址
  - 电池详情：电压、温度、循环次数、电池类型
  - 自动刷新（充电时自动加速）

依赖：
  pip install ninecli
  pip install pillow        # 可选，用于内嵌地图（无 pillow 时显示坐标文本）

运行：
  python ninebot_monitor.py            # 正式模式
  python ninebot_monitor.py --demo     # 演示模式（不需要账号，用于预览界面）

说明：
  - 登录与数据查询由开源工具 ninecli（逆向「九号出行」官方 App 协议）完成，
    程序不保存云端通信，token 保存在本机 ninecli 配置目录。
  - 本程序仅供个人学习研究使用，请遵守九号服务条款；请勿部署到公网。

Linux (Tk) / Windows / macOS 通用。Windows 下请用:
  pythonw ninebot_monitor.py   （无黑窗）
"""

from __future__ import annotations

import argparse
import collections
import ctypes
from datetime import datetime
import json
import math
import os
import queue
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass, field
from typing import Any

try:
    import tkinter as tk
    from tkinter import messagebox, ttk
except Exception:  # pragma: no cover
    tk = None  # type: ignore[assignment]

APP_TITLE = "九号电动车监控"
APP_DIR_NAME = ".ninebot-monitor"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))   # 程序目录（图标等资源在这）
ICON_PATH = os.path.join(BASE_DIR, "icon.ico")
APP_HOME = os.path.join(os.path.expanduser("~"), APP_DIR_NAME)
APP_CONFIG_PATH = os.path.join(APP_HOME, "config.json")
NINECLI_CONFIG_DIR = os.path.join(APP_HOME, "ninecli-data")
TILE_CACHE_DIR = os.path.join(APP_HOME, "tiles")

DEFAULT_REFRESH_OPTIONS = [30, 60, 120, 300]  # 秒
REFRESH_WHEN_CHARGING = 30

LOG_PATH = os.path.join(APP_HOME, "monitor.log")
LOG_BUFFER: "collections.deque[str]" = collections.deque(maxlen=800)

# ---------------------------------------------------------------- 基础工具


def log(msg: str) -> None:
    """写日志：内存（界面实时显示）+ 文件（pythonw 下没有 stdout，必须落盘）。"""
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    LOG_BUFFER.append(line)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d')} {line}\n")
    except Exception:
        pass
    try:
        if sys.stdout is not None:  # pythonw 下 stdout 为 None
            sys.stdout.write(line + "\n")
            sys.stdout.flush()
    except Exception:
        pass


def log_block(title: str, text: str) -> None:
    """按行记录一段原始输出（ninecli 的 stdout/stderr）。"""
    body = (text or "").rstrip()
    if not body:
        log(f"{title}: (空)")
        return
    for line in body.splitlines():
        log(f"{title}| {line}")


def ensure_dirs() -> None:
    for d in (APP_HOME, NINECLI_CONFIG_DIR, TILE_CACHE_DIR):
        os.makedirs(d, exist_ok=True)


def draw_round_rect(c, x0: float, y0: float, x1: float, y1: float, r: float, fill: str) -> None:
    """Canvas 画实心圆角矩形（Tk 没有原生圆角矩形，用两个矩形 + 四个圆角拼）。"""
    r = max(0.0, min(r, (x1 - x0) / 2.0, (y1 - y0) / 2.0))
    if r <= 0.5:
        c.create_rectangle(x0, y0, x1, y1, fill=fill, outline="")
        return
    c.create_rectangle(x0 + r, y0, x1 - r, y1, fill=fill, outline="")
    c.create_rectangle(x0, y0 + r, x1, y1 - r, fill=fill, outline="")
    for ex0, ey0 in ((x0, y0), (x1 - 2 * r, y0), (x0, y1 - 2 * r), (x1 - 2 * r, y1 - 2 * r)):
        c.create_oval(ex0, ey0, ex0 + 2 * r, ey0 + 2 * r, fill=fill, outline="")


def speed_color(kmh: float) -> str:
    """时速 -> 轨迹颜色。蓝(0) → 青(10) → 绿(20) → 黄(30) → 红(45+)。"""
    stops = (
        (0.0, (59, 130, 246)),
        (10.0, (6, 182, 212)),
        (20.0, (34, 197, 94)),
        (30.0, (234, 179, 8)),
        (45.0, (239, 68, 68)),
    )
    v = max(0.0, float(kmh or 0))
    if v <= stops[0][0]:
        rgb = stops[0][1]
    elif v >= stops[-1][0]:
        rgb = stops[-1][1]
    else:
        for (a, ca), (b, cb) in zip(stops, stops[1:]):
            if a <= v <= b:
                t = (v - a) / (b - a)
                rgb = tuple(int(ca[i] + (cb[i] - ca[i]) * t) for i in range(3))
                break
        else:
            rgb = stops[-1][1]
    return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


def project_on_segment(px: float, py: float, x1: float, y1: float,
                       x2: float, y2: float) -> tuple[float, float]:
    """返回 (点到线段的距离, 投影比例 0~1)，用于在轨迹上插值出时间/时速/电压。"""
    dx, dy = x2 - x1, y2 - y1
    if dx == 0 and dy == 0:
        return math.hypot(px - x1, py - y1), 0.0
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy)), t


def dist_to_segment(px: float, py: float, x1: float, y1: float,
                    x2: float, y2: float) -> float:
    """点到线段的最短距离，用来判断鼠标是否落在轨迹上。"""
    return project_on_segment(px, py, x1, y1, x2, y2)[0]


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """两点球面距离（公里），用于按里程/速度推算轨迹点时间。"""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(min(1.0, a)))


def enrich_track(detail: TripDetail,
                 ref_voltage: float | None = None,
                 ref_pct: float | None = None) -> None:
    """给轨迹点补上推算时间与估算电压（原地修改）。

    ninecli 的 trail 是 `经度,纬度,速度,电量`，**没有逐点时间戳，也没有电压**。
    时间：按相邻点球面距离 / 两点均速累加，再整体缩放，使首尾对齐 start_time/end_time。
    电压：按电量做线性曲线（13 串锂电约 42.0V 空电 ~ 54.6V 满电）；
          若提供当前实测电压/电量，则用它们的差值校准，更贴近这台车。
    两者都是推算值，界面会标注“推算/估算”，不冒充服务端原始数据。
    """
    pts = detail.points
    if not pts:
        return

    offsets = [0.0]
    for i in range(1, len(pts)):
        a, b = pts[i - 1], pts[i]
        km = _haversine_km(a.lat, a.lon, b.lat, b.lon)
        v = (a.speed + b.speed) / 2.0
        if v < 1.0:
            v = 1.0
        offsets.append(offsets[-1] + km / v * 3600.0)

    duration = 0.0
    if detail.start_ts is not None and detail.end_ts is not None:
        duration = max(0.0, detail.end_ts - detail.start_ts)
    total = offsets[-1]
    scale = duration / total if total > 0 and duration > 0 else 0.0

    def curve(pct: float) -> float:
        return 42.0 + 12.6 * max(0.0, min(100.0, pct)) / 100.0

    offset = 0.0
    if ref_voltage is not None and ref_pct is not None:
        offset = ref_voltage - curve(ref_pct)

    for i, p in enumerate(pts):
        p.t_offset = offsets[i] * scale
        if p.pct is not None:
            p.voltage = round(max(38.0, min(60.0, curve(p.pct) + offset)), 1)


def _run_quiet(cmd: list[str], timeout: float = 10.0) -> str:
    """跑一条系统命令并把输出解码成字符串（中文 Windows 是 GBK，不能按 utf-8 解）。"""
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        completed = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=creation)
    except Exception:
        return ""
    raw = completed.stdout or b""
    if isinstance(raw, str):
        return raw
    for enc in ("gbk", "utf-8"):
        try:
            return raw.decode(enc, "replace")
        except Exception:
            continue
    return ""


def _netstat_tcp_listen() -> list[tuple[int, int]]:
    """解析 netstat 的 TCP LISTENING 行，返回 [(pid, 本地端口), ...]。"""
    if os.name != "nt":
        return []
    rows: list[tuple[int, int]] = []
    for line in _run_quiet(["netstat", "-ano", "-p", "TCP"]).splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0] == "TCP" and parts[3] == "LISTENING":
            try:
                port = int(parts[1].rsplit(":", 1)[1])
                pid = int(parts[4])
            except (ValueError, IndexError):
                continue
            rows.append((pid, port))
    return rows


def _pids_by_image(image: str) -> list[int]:
    """列出指定映像名的进程 PID（用 tasklist，不依赖已被微软弃用的 wmic）。"""
    if os.name != "nt":
        return []
    out = _run_quiet(["tasklist", "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH"])
    pids: list[int] = []
    for line in out.splitlines():
        line = line.strip()
        if not line.startswith('"'):
            continue  # 没有匹配时这里是 "信息: 没有运行的任务..."
        cells = [c.strip('"') for c in line.split('","')]
        if len(cells) < 2:
            continue
        try:
            pids.append(int(cells[1]))
        except ValueError:
            continue
    return pids


def _cleanup_orphan_serves() -> int:
    """清理上一轮遗留的 ninecli serve 后台服务，返回清理的进程数。

    坑点：`ninecli serve` 只是启动器，把真正的服务交给后台子进程后自己立刻退出（rc=0）。
    主程序被强杀或崩溃后，这些后台服务不会跟着退出，会一直滞留在系统里——
    实测反复开关十几次能攒下 20 个，每个都占着内存和端口。
    这里只清理"正在监听端口"的 ninecli 进程（也就是 serve 的实际服务端），
    并且只在启动阶段、本进程还没起自己的 serve 时调用，所以不会误杀自己。
    """
    if os.name != "nt":
        return 0
    mine = set(_pids_by_image("ninecli.exe"))
    if not mine:
        return 0
    victims = {pid for pid, _port in _netstat_tcp_listen() if pid in mine and pid != os.getpid()}
    cleaned = 0
    for pid in sorted(victims):
        out = _run_quiet(["taskkill", "/PID", str(pid), "/F"], timeout=8)
        if "SUCCESS" in out.upper() or "成功" in out:
            cleaned += 1
        else:
            log(f"启动清理: 结束残留服务 pid={pid} 未确认成功（{out.strip()[:80]}）")
    return cleaned


def load_app_config() -> dict:
    try:
        with open(APP_CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_app_config(cfg: dict) -> None:
    try:
        with open(APP_CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        log(f"保存配置失败: {exc}")


def _num(value: Any, lo: float | None = None, hi: float | None = None) -> float | None:
    """宽容解析数值：None / 非法值返回 None。"""
    if value is None or isinstance(value, (dict, list, bool)):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(v) or math.isinf(v):
        return None
    if lo is not None and (v < lo or v > hi if hi is not None else v < lo):
        return None
    if lo is not None and hi is not None and not (lo <= v <= hi):
        return None
    return v


def _txt(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _bool(value: Any) -> bool | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "on", "open", "on:", "power_on"):
        return True
    if s in ("0", "false", "no", "off", "close", "power_off", "not_charge"):
        return False
    return None


# ---------------------------------------------------------------- 数据模型


@dataclass
class Vehicle:
    sn: str
    name: str
    model: str | None = None
    image_url: str | None = None


@dataclass
class StatusInfo:
    battery: float | None = None            # 剩余电量 %
    charging: bool | None = None            # 是否充电中
    powered: bool | None = None             # 整车是否开机
    locked: bool | None = None              # 是否锁定（只读展示）
    range_precise: float | None = None      # 精准预估续航 km
    range_estimate: float | None = None     # 估算续航 km
    range_ai: float | None = None           # AI 预估续航 km
    charge_remain: str | None = None        # 剩余充电时间（文本）
    latitude: float | None = None
    longitude: float | None = None
    gsm: int | None = None                  # 信号强度（部分车型提供）
    raw: dict = field(default_factory=dict)


@dataclass
class BatteryPack:
    sn: str | None = None
    voltage: float | None = None            # 电压 V
    temperature: float | None = None        # 温度 ℃
    cycles: int | None = None               # 循环次数
    score: float | None = None              # 评分
    electricity: float | None = None        # 单包电量 %


@dataclass
class BatteryInfo:
    packs: list[BatteryPack] = field(default_factory=list)
    charging_power: float | None = None     # 充电功率 W
    battery_type: str | None = None         # lithium / lead_acid
    main_electricity: float | None = None   # 主电池电量 %
    raw: dict = field(default_factory=dict)


@dataclass
class Trip:
    """一次骑行记录（数据来自 ninecli travel <SN> --json 的 list 项）。"""

    travel_id: str = ""
    end_ts: float | None = None             # 结束时间戳（秒）
    end_text: str = ""                      # "2026-12-08 08:03:37"
    km: float | None = None                 # 本次里程 km
    seconds: int = 0                         # 时长（秒）
    top_speed: float | None = None          # 最高速度 km/h（九号字段名就叫 speed）
    used_pct: float | None = None           # 耗电 %
    used_wh: float | None = None            # ec 字段（九号内部计数，仅作参考）

    @property
    def day_key(self) -> str:
        """分组用的日期，如 "12/08"。"""
        return self.end_text[5:10].replace("-", "/") if len(self.end_text) >= 10 else "--/--"

    @property
    def time_text(self) -> str:
        return self.end_text[11:16] if len(self.end_text) >= 16 else "--:--"

    @property
    def weekday_text(self) -> str:
        if self.end_ts is None:
            return ""
        try:
            return "周" + "一二三四五六日"[time.localtime(self.end_ts).tm_wday]
        except Exception:
            return ""

    def duration_text(self) -> str:
        total = int(self.seconds or 0)
        h, rest = divmod(total, 3600)
        m, s = divmod(rest, 60)
        if h:
            return f"{h}时{m:02d}分"
        if m:
            return f"{m}分{s:02d}秒"
        return f"{s}秒"

    def avg_speed(self) -> float | None:
        if not self.seconds or self.km is None:
            return None
        return self.km / (self.seconds / 3600.0)


@dataclass
class TrackPoint:
    """轨迹上的一个采样点。trail 字段格式：经度,纬度,速度,电量（分号分隔）。"""

    lon: float
    lat: float
    speed: float = 0.0        # 设备上报的瞬时时速 km/h
    pct: float | None = None  # 该点电量 %（trail 第 4 字段）
    t_offset: float | None = None   # 距出发的秒数（按里程/速度推算，非服务端原值）
    voltage: float | None = None    # 电压估算值 V（trail 没有电压字段，由电量曲线推算）


@dataclass
class TripDetail:
    """一次骑行的完整轨迹。"""

    travel_id: str = ""
    points: list[TrackPoint] = field(default_factory=list)
    start_ts: float | None = None
    end_ts: float | None = None
    km: float | None = None
    top_speed: float | None = None
    raw: dict = field(default_factory=dict)

    @property
    def speed_range(self) -> tuple[float, float]:
        if not self.points:
            return 0.0, 0.0
        vals = [p.speed for p in self.points]
        return min(vals), max(vals)


class NinebotAuthError(Exception):
    """登录态失效（401），需要重新登录。"""


class NinebotError(Exception):
    pass


def explain_ninecli_failure(err: str, out: str = "") -> str:
    """把 ninecli / 九号服务端的原始报错翻译成能照着做的中文说明。"""
    text = f"{err}\n{out}"
    low = text.lower()
    if "90202" in text or "send code need verify" in low:
        return (
            "九号服务端要求先完成人机验证（resultCode 90202），所以短信验证码发不出来。\n"
            "ninecli 0.1.7 没有实现这个验证流程，短信登录当前走不通。\n"
            "建议：改用「密码登录」，或先在手机「九号出行」App 里正常登录一次再回来试。"
        )
    if "tokens.json not found" in low:
        return "尚未登录（本地没有 token 文件），请先完成登录。"
    if "missing access_token" in low:
        return "服务端没有返回登录凭证：账号或密码可能不正确，或该账号触发了风控。"
    if "unauthorized" in low or "401" in text or "token_expired" in low:
        return "登录凭证无效或已过期，请重新登录。"
    lines = [ln.strip() for ln in (err or out or "").splitlines() if ln.strip()]
    if lines:
        return " / ".join(lines[-3:])
    return "ninecli 没有返回任何信息（服务端拒绝但没有给出原因）"


# ---------------------------------------------------------------- 后端：ninecli


def _resolve_ninecli() -> list[str]:
    """返回启动 ninecli 的命令前缀（优先用随 Runtime 安装的 exe，避免多包一层进程）。"""
    cand = os.path.join(
        os.path.dirname(os.path.abspath(sys.executable)), "Scripts", "ninecli.exe"
    )
    if os.path.isfile(cand):
        return [cand]
    exe = shutil.which("ninecli")
    if exe:
        return [exe]
    return [sys.executable, "-m", "ninecli"]


class NinebotBackend:
    """基于 ninecli serve 的本地 REST 后端（loopback，仅本机访问）。"""

    def __init__(self, demo: bool = False):
        self.demo = demo
        self._proc: subprocess.Popen | None = None
        self._base = ""
        self._port: int | None = None
        self._token = ""
        self._serve_lock = threading.Lock()
        self._log_fh = None

    # ---- serve 进程管理 ----

    def _free_port(self) -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    def start_serve(self, timeout: float = 8.0) -> None:
        with self._serve_lock:
            if self._healthy():
                log("步骤 serve: 已有可用服务，直接复用")
                return
            self._stop_serve_locked()
            port = self._free_port()
            self._token = secrets.token_urlsafe(32)
            cmd = _resolve_ninecli() + [
                "serve",
                "--config", NINECLI_CONFIG_DIR,
                "--bind", f"127.0.0.1:{port}",
                "--token", self._token,
                "--quiet",
            ]
            log(f"步骤 serve: 启动本地服务 {cmd[0]} serve 127.0.0.1:{port}")
            creation = 0
            if os.name == "nt":
                creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            env = dict(os.environ)
            env["NO_PROXY"] = "127.0.0.1,localhost,::1"
            # serve 的 stdout/stderr 直接追加进日志文件，不再丢进 DEVNULL
            self._log_fh = open(LOG_PATH, "a", encoding="utf-8", errors="replace")
            # 注意：ninecli serve 是个启动器，把服务交给后台子进程后自己就退出（rc=0），
            # 所以不能用 proc.poll() 判断服务是否活着 —— 只能用 /healthz 探测。
            self._proc = subprocess.Popen(
                cmd,
                stdout=self._log_fh,
                stderr=self._log_fh,
                stdin=subprocess.DEVNULL,
                env=env,
                creationflags=creation,
            )
            self._port = port
            self._base = f"http://127.0.0.1:{port}"
            started = time.time()
            deadline = started + timeout
            while time.time() < deadline:
                if self._healthy(timeout=0.6):
                    log(f"步骤 serve: 就绪 ✓（耗时 {time.time() - started:.1f}s）")
                    return
                time.sleep(0.1)
            log("步骤 serve: 等待 /healthz 超时")
            raise NinebotError("ninecli serve 启动超时（未响应 /healthz）")

    def _healthy(self, timeout: float = 1.0) -> bool:
        """服务的真实存活判据：/healthz 能返回 200。"""
        if not self._base:
            return False
        try:
            with urllib.request.urlopen(f"{self._base}/healthz", timeout=timeout) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _port_owner_pids(self, port: int) -> list[int]:
        """找出监听指定端口的进程 PID（仅 Windows）。"""
        return [pid for pid, listen_port in _netstat_tcp_listen() if listen_port == port]

    def _kill_port_owner(self, port: int) -> None:
        """杀掉真正占着端口的后台服务进程（启动器早已退出，terminate 打不到它）。"""
        for pid in self._port_owner_pids(port):
            _run_quiet(["taskkill", "/PID", str(pid), "/F"], timeout=8)
            log(f"步骤 serve: 已清理端口 {port} 上的残留进程 pid={pid}")

    def _stop_serve_locked(self) -> None:
        proc, self._proc = self._proc, None
        port, self._port = getattr(self, "_port", None), None
        self._base = ""
        if proc is not None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except Exception:
                pass
        if port:
            self._kill_port_owner(port)
        fh = getattr(self, "_log_fh", None)
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
            self._log_fh = None

    def stop(self) -> None:
        with self._serve_lock:
            self._stop_serve_locked()

    def ensure_serve(self) -> None:
        if self.demo:
            return
        if not self._healthy():
            self.start_serve()

    # ---- REST ----

    def _request(
        self, method: str, path: str, body: dict | None = None, _warm: bool = True
    ) -> Any:
        self.ensure_serve()
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{self._base}{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            raw = exc.read()[:4096] if hasattr(exc, "read") else b""
            status = exc.code
            log(f"REST {method} {path} → HTTP {status}")
        except urllib.error.URLError as exc:
            log(f"REST {method} {path} → 连接本地服务失败: {exc.reason}")
            raise NinebotError(f"本地服务连接失败: {exc.reason}") from None
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except Exception:
            raise NinebotError(f"响应解析失败 (HTTP {status})") from None
        if not isinstance(envelope, dict):
            raise NinebotError("响应格式异常")
        if envelope.get("ok") is True:
            return envelope.get("data")
        err = envelope.get("error") if isinstance(envelope.get("error"), dict) else {}
        code = _txt(err.get("code")) or ""
        if status == 401 or code in ("unauthorized", "invalid_auth", "token_expired"):
            raise NinebotAuthError(code or "unauthorized")
        detail = _txt(err.get("message")) or code or f"HTTP {status}"
        # serve 是无状态的：进程重启后缓存为空，查 battery/status 会先报 no vehicle cache。
        # 这里自动预热一次 /vehicles 再重试，避免电池详情一直是“暂无数据”。
        if _warm and path != "/vehicles" and "no vehicle cache" in detail:
            log("serve 缓存为空，先预热 /vehicles 再重试")
            try:
                self._request("GET", "/vehicles", _warm=False)
            except Exception as exc:
                log(f"预热 /vehicles 失败: {exc}")
            return self._request(method, path, body, _warm=False)
        raise NinebotError(f"请求失败: {detail}")

    # ---- 登录（经 CLI 子进程，支持区号/验证码） ----

    def _cli_raw(
        self, args: list[str], timeout: float = 30.0, verbose: bool = True
    ) -> tuple[int, str, str, float]:
        """执行 ninecli 子命令，返回 (rc, stdout, stderr, 耗时秒) 并记录日志。

        注意：ninecli 0.1.7 在服务端拒绝时依然返回 rc=0，
        所以成败必须结合 stdout / stderr 的内容判断。
        verbose=False 时只记录输出长度（行程 JSON 有几千字节，全量打印会冲掉日志缓冲）。
        """
        cmd = _resolve_ninecli() + ["--config", NINECLI_CONFIG_DIR, *args]
        shown = list(cmd)
        for i in range(len(shown) - 1):
            if shown[i] in ("-p", "--password"):
                shown[i + 1] = "***"
        log("执行: " + " ".join(shown))
        creation = 0
        if os.name == "nt":
            creation = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        t0 = time.time()
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=creation,
                encoding="utf-8",
                errors="replace",
            )
        except subprocess.TimeoutExpired:
            dt = time.time() - t0
            log(f"执行超时: {dt:.1f}s（上限 {timeout:.0f}s），已强制中断")
            raise NinebotError(
                f"ninecli 超过 {timeout:.0f} 秒没有返回，已中断。"
                "通常是网络不通或被代理拦住了。"
            ) from None
        except FileNotFoundError:
            log("找不到 ninecli 可执行文件")
            raise NinebotError("找不到 ninecli，请重新安装：pip install ninecli") from None
        dt = time.time() - t0
        out, err = proc.stdout or "", proc.stderr or ""
        log(f"返回 rc={proc.returncode} 耗时={dt:.1f}s")
        if verbose:
            log_block("stdout", out)
            log_block("stderr", err)
        else:
            log(f"stdout: {len(out)} 字节（已省略）" + (f"，stderr: {err.strip()[:200]}" if err.strip() else ""))
        return proc.returncode, out, err, dt

    def login_password(self, account: str, password: str, area: str = "+86") -> None:
        log(f"=== 密码登录 开始 (account={account}, area={area}) ===")
        log("步骤 1/3：调用 ninecli login（向九号 Passport 提交账号密码）")
        rc, out, err, dt = self._cli_raw(["login", "-a", area, "-u", account, "-p", password])
        if rc != 0 or err.strip() or "resultCode" in out or "missing" in out.lower():
            log("步骤 1/3：失败")
            raise NinebotError("登录失败：" + explain_ninecli_failure(err, out))
        log("步骤 2/3：重启本地服务并校验登录状态（whoami）")
        self.restart_serve()
        try:
            who = self.whoami()
        except NinebotAuthError:
            log("步骤 2/3：whoami 未通过，服务端没有给出有效凭证")
            raise NinebotError(
                "ninecli 没有拿到有效的登录凭证（服务端未返回 token）。\n"
                "常见原因：账号或密码不正确、账号被风控、或九号要求人机验证。\n"
                "点「后台日志」查看每一步的原文。"
            ) from None
        log(f"步骤 3/3：登录成功 whoami={who}")

    def sms_send(self, phone: str, area: str = "+86") -> None:
        log(f"=== 发送验证码 开始 (phone={phone}, area={area}) ===")
        rc, out, err, dt = self._cli_raw(["login-code", "-a", area, "-m", phone])
        if rc != 0 or err.strip() or "SMS sent" not in out:
            log("发送验证码：失败")
            raise NinebotError("发送验证码失败：" + explain_ninecli_failure(err, out))
        log("发送验证码：成功（服务端已受理）")

    def sms_consume(self, phone: str, code: str, area: str = "+86") -> None:
        log(f"=== 验证码登录 开始 (phone={phone}, area={area}) ===")
        log("步骤 1/3：提交验证码换取 token")
        rc, out, err, dt = self._cli_raw(["login-code", "-a", area, "-m", phone, "-c", code])
        if rc != 0 or err.strip() or "resultCode" in out:
            log("步骤 1/3：失败")
            raise NinebotError("验证码登录失败：" + explain_ninecli_failure(err, out))
        log("步骤 2/3：重启本地服务并校验登录状态（whoami）")
        self.restart_serve()
        try:
            self.whoami()
        except NinebotAuthError:
            raise NinebotError(
                "验证码已提交，但没有拿到有效登录凭证。详见后台日志。"
            ) from None
        log("步骤 3/3：登录成功")

    def restart_serve(self) -> None:
        self.start_serve()

    def has_token(self) -> bool:
        return os.path.exists(os.path.join(NINECLI_CONFIG_DIR, "tokens.json"))

    def logout(self) -> None:
        tk_path = os.path.join(NINECLI_CONFIG_DIR, "tokens.json")
        try:
            if os.path.exists(tk_path):
                os.remove(tk_path)
        except Exception:
            pass
        self.restart_serve()

    # ---- 查询 ----

    def whoami(self) -> dict:
        data = self._request("GET", "/whoami")
        return data if isinstance(data, dict) else {}

    def vehicles(self) -> list[Vehicle]:
        if self.demo:
            return self._demo_vehicles()
        raw = self._request("GET", "/vehicles")
        result: list[Vehicle] = []
        if isinstance(raw, dict):
            for key in ("vehicles", "data", "list"):
                if isinstance(raw.get(key), list):
                    raw = raw[key]
                    break
        if not isinstance(raw, list):
            raise NinebotError("车辆列表格式异常")
        for row in raw:
            if not isinstance(row, dict):
                continue
            sn = _txt(row.get("wnumber")) or _txt(row.get("sn"))
            if not sn:
                continue
            name = (
                _txt(row.get("device_name"))
                or _txt(row.get("ble_name"))
                or sn
            )
            model = _txt(row.get("vehicle_name_en")) or _txt(row.get("vehicle_name"))
            image = _txt(row.get("v6_light_img_url")) or _txt(row.get("img_url"))
            result.append(Vehicle(sn, name, model, image))
        return result

    def status(self, sn: str) -> StatusInfo:
        if self.demo:
            return self._demo_status(sn)
        raw = self._request("GET", f"/vehicles/{urllib.parse.quote(sn, safe='')}/status")
        item = raw if isinstance(raw, dict) else {}
        loc = item.get("loc") if isinstance(item.get("loc"), dict) else {}
        lat = _num(loc.get("lat"), -90, 90)
        lon = _num(loc.get("lon"), -180, 180)
        if lat is None or lon is None:
            lat = lon = None
        gsm_v = _num(item.get("gsm"))
        return StatusInfo(
            battery=_num(item.get("dump_energy"), 0, 100),
            charging=_bool(item.get("charging")),
            powered=_bool(item.get("pwr")),
            locked=_bool(loc.get("lock", item.get("lock_status"))),
            range_precise=_num(item.get("precise_estimate_mileage"), 0, 5000),
            range_estimate=_num(item.get("estimate_mileage"), 0, 5000),
            range_ai=_num(item.get("ai_estimate_mileage"), 0, 5000),
            charge_remain=_txt(item.get("remain_charge_time")),
            latitude=lat,
            longitude=lon,
            gsm=int(gsm_v) if gsm_v is not None else None,
            raw=item,
        )

    def battery(self, sn: str) -> BatteryInfo:
        if self.demo:
            return self._demo_battery(sn)
        raw = self._request("GET", f"/vehicles/{urllib.parse.quote(sn, safe='')}/battery")
        item = raw if isinstance(raw, dict) else {}
        if isinstance(item.get("data"), dict):
            item = item["data"]
        info = BatteryInfo(raw=item)
        rows = item.get("battery_list")
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                cycles_v = _num(row.get("bms_cycle"), 0, 100000)
                info.packs.append(
                    BatteryPack(
                        sn=_txt(row.get("battery_sn")) or _txt(row.get("sn")),
                        voltage=_num(row.get("bms_volt"), 0, 300),
                        temperature=_num(row.get("bat_temp"), -50, 150),
                        cycles=int(cycles_v) if cycles_v is not None else None,
                        score=_num(row.get("score"), 0, 100),
                        electricity=_num(row.get("electricity"), 0, 100),
                    )
                )
        power = _num(item.get("charging_power"), 0, 100000)
        info.charging_power = power
        btype = item.get("battery_type")
        code = _num(btype)
        if code is not None:
            info.battery_type = {1: "锂电池", 2: "铅酸电池"}.get(int(code), "未知类型")
        main = item.get("battery_main")
        if isinstance(main, dict):
            info.main_electricity = _num(main.get("electricity"), 0, 100)
        return info

    def travels(self, sn: str, month: str = "") -> list[Trip]:
        """读取某月的骑行记录（默认本月），按结束时间倒序。

        只走 CLI：ninecli serve 没有暴露 travel 端点，只有 `travel <SN>` 子命令。
        加 --json 拿原始结构，比解析人类可读文本稳。
        """
        if self.demo:
            return self._demo_travels()
        args = ["travel", sn, "--json"]
        if month:
            args.extend(["--month", month])
        rc, out, err, _dt = self._cli_raw(args, timeout=45, verbose=False)
        body = out.strip()
        if not body.startswith("{"):
            # 失败时 ninecli 只在 stderr 里说话，rc 依然是 0
            raise NinebotError("读取行程失败：" + explain_ninecli_failure(err, out))
        try:
            data = json.loads(body)
        except Exception:
            # 极少数情况下前面混了提示行，退一步取最外层花括号
            start, end = body.find("{"), body.rfind("}")
            if start < 0 or end <= start:
                raise NinebotError("行程数据解析失败（返回内容不是 JSON）") from None
            try:
                data = json.loads(body[start : end + 1])
            except Exception:
                raise NinebotError("行程数据解析失败（JSON 格式异常）") from None
        rows = data.get("list") if isinstance(data, dict) else None
        trips: list[Trip] = []
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                trips.append(
                    Trip(
                        travel_id=_txt(row.get("travel_id")) or "",
                        end_ts=_num(row.get("end_time")),
                        end_text=_txt(row.get("end_time_format")) or "",
                        km=_num(row.get("mileages"), 0, 10000),
                        seconds=int(_num(row.get("duration"), 0, 86400) or 0),
                        top_speed=_num(row.get("speed"), 0, 300),
                        used_pct=_num(row.get("used_electricity"), 0, 100),
                        used_wh=_num(row.get("ec"), 0, 100000),
                    )
                )
        trips.sort(key=lambda t: t.end_ts or 0, reverse=True)
        log(f"行程：取到 {len(trips)} 条记录")
        return trips

    def travel_detail(self, sn: str, travel_id: str) -> TripDetail:
        """取一次骑行的逐点轨迹：travel <SN> --detail <id> --json。

        trail 字段是 `经度,纬度,速度,电量;...` 的字符串，速度由设备直接上报，
        不必再按距离/时间推算（trail 里没有逐点时间戳，推算反而失真）。
        """
        if self.demo:
            return self._demo_trip_detail(travel_id)
        args = ["travel", sn, "--detail", travel_id, "--json"]
        rc, out, err, _dt = self._cli_raw(args, timeout=45, verbose=False)
        body = out.strip()
        if not body.startswith("{"):
            raise NinebotError("读取轨迹失败：" + explain_ninecli_failure(err, out))
        try:
            data = json.loads(body)
        except Exception:
            start, end = body.find("{"), body.rfind("}")
            if start < 0 or end <= start:
                raise NinebotError("轨迹数据解析失败（返回内容不是 JSON）") from None
            try:
                data = json.loads(body[start : end + 1])
            except Exception:
                raise NinebotError("轨迹数据解析失败（JSON 格式异常）") from None
        if not isinstance(data, dict):
            raise NinebotError("轨迹数据格式异常")

        pts: list[TrackPoint] = []
        trail = data.get("trail")
        if isinstance(trail, str):
            for seg in trail.split(";"):
                bits = seg.split(",")
                if len(bits) < 2:
                    continue
                try:
                    lon, lat = float(bits[0]), float(bits[1])
                except ValueError:
                    continue
                if not (-180 <= lon <= 180 and -90 <= lat <= 90):
                    continue
                speed = (_num(bits[2], 0, 400) or 0.0) if len(bits) > 2 else 0.0
                pct = _num(bits[3], 0, 100) if len(bits) > 3 else None
                pts.append(TrackPoint(lon, lat, speed, pct))
        if not pts:
            raise NinebotError("这次骑行没有轨迹点")

        detail = TripDetail(
            travel_id=travel_id,
            points=pts,
            start_ts=_num(data.get("start_time")),
            end_ts=_num(data.get("end_time")),
            km=_num(data.get("mileages"), 0, 10000),
            top_speed=_num(data.get("speed"), 0, 400),
            raw=data,
        )
        log(f"轨迹：{travel_id[:8]} 取到 {len(pts)} 个点")
        return detail

    # ---- 演示数据 ----

    _demo_t0 = time.time()

    def _demo_vehicles(self) -> list[Vehicle]:
        return [
            Vehicle("DEMO0001SN", "小九", "九号电动 E200P"),
            Vehicle("DEMO0002SN", "小白", "九号电动 F90"),
        ]

    def _demo_status(self, sn: str) -> StatusInfo:
        t = time.time() - self._demo_t0
        if sn == "DEMO0001SN":
            charging = True
            battery = min(95.0, 42.0 + t / 60)  # 慢慢充电
            return StatusInfo(
                battery=battery,
                charging=charging,
                powered=False,
                locked=True,
                range_precise=1.8 * battery,
                range_estimate=1.6 * battery,
                range_ai=1.7 * battery,
                charge_remain="约 1 小时 40 分",
                latitude=39.9847 + math.sin(t / 60) * 1e-5,
                longitude=116.4860 + math.cos(t / 60) * 1e-5,
                gsm=22,
                raw={"demo": True},
            )
        battery = max(28.0, 63.0 - t / 300)
        return StatusInfo(
            battery=battery,
            charging=False,
            powered=False,
            locked=True,
            range_precise=1.9 * battery,
            range_estimate=1.7 * battery,
            latitude=39.9042,
            longitude=116.4074,
            gsm=18,
            raw={"demo": True},
        )

    def _demo_battery(self, sn: str) -> BatteryInfo:
        if sn == "DEMO0001SN":
            return BatteryInfo(
                packs=[
                    BatteryPack("DEMOBAT01", 58.6, 31.5, 118, 92, 42),
                ],
                charging_power=180.0,
                battery_type="锂电池",
                main_electricity=42,
                raw={"demo": True},
            )
        return BatteryInfo(
            packs=[
                BatteryPack("DEMOBAT11", 54.1, 28.0, 305, 78, 63),
            ],
            charging_power=0.0,
            battery_type="锂电池",
            main_electricity=63,
            raw={"demo": True},
        )

    def _demo_travels(self) -> list[Trip]:
        """演示用骑行记录：覆盖「今日多条 / 昨日 / 隔几天长途」几种形态。"""
        now = time.time()
        plan = [
            (0, "08:03", 0.9, 182, 36.1, 3.0),
            (0, "07:59", 1.0, 232, 26.9, 6.0),
            (1, "18:07", 0.5, 259, 26.9, 2.0),
            (1, "17:56", 0.5, 121, 32.5, 0.0),
            (2, "09:58", 0.7, 147, 36.5, 2.0),
            (4, "18:37", 13.3, 1754, 51.8, 38.0),
            (4, "13:43", 3.9, 721, 42.9, 12.0),
            (4, "13:05", 8.4, 1500, 49.0, 34.0),
            (4, "09:03", 3.9, 671, 48.4, 10.0),
            (5, "13:31", 5.4, 1308, 42.6, 23.0),
            (5, "08:51", 13.5, 1845, 51.1, 42.0),
            (7, "12:15", 9.3, 1194, 49.4, 28.0),
        ]
        trips: list[Trip] = []
        for i, (days_ago, hhmm, km, secs, spd, used) in enumerate(plan):
            ts = now - days_ago * 86400
            text = time.strftime("%Y-%m-%d ", time.localtime(ts)) + hhmm
            trips.append(
                Trip(
                    travel_id=f"demo{i:04d}",
                    end_ts=ts,
                    end_text=text + ":00",
                    km=km,
                    seconds=secs,
                    top_speed=spd,
                    used_pct=used,
                    used_wh=round(used * 12, 1),
                )
            )
        trips.sort(key=lambda t: t.end_ts or 0, reverse=True)
        return trips

    def _demo_trip_detail(self, travel_id: str) -> TripDetail:
        """演示模式的假轨迹：绕一个环，速度连续变化，方便看着色和悬停。"""
        pts: list[TrackPoint] = []
        n = 26
        for i in range(n):
            a = 2 * math.pi * i / (n - 1)
            lat = 39.9000 + 0.0024 * math.sin(a)
            lon = 116.3000 + 0.0032 * math.cos(a)
            speed = max(0.0, 24.0 * math.sin(a) + 10.0)
            pts.append(TrackPoint(round(lon, 7), round(lat, 7), round(speed, 1),
                                  round(80 - i * 0.5, 1)))
        return TripDetail(
            travel_id=travel_id, points=pts,
            start_ts=time.time() - 1200, end_ts=time.time(),
            km=1.6, top_speed=max(p.speed for p in pts),
        )


# ---------------------------------------------------------------- 地图工具


class MapTiles:
    """极简地图瓦片渲染（Tk Canvas）。

    支持两种瓦片源：
      amap — 高德矢量路网（国内访问快，中文标注，GCJ-02 坐标系）
      osm  — OpenStreetMap（国际，WGS-84 坐标系）
    高德瓦片使用 GCJ-02，需要把 WGS-84 坐标先偏移后再计算瓦片号，
    否则标记会整体偏移数百米。
    """

    TILE = 256
    UA = "ninebot-monitor-desktop/1.0 (personal, read-only)"

    def __init__(self, source: str = "amap"):
        self.source = source
        self._mem: dict[str, Any] = {}
        self._photo_cache: dict[str, Any] = {}

    def clear(self) -> None:
        self._mem.clear()

    # ---- 坐标系 ----

    @staticmethod
    def wgs2gcj(lat: float, lon: float) -> tuple[float, float]:
        """WGS-84 → GCJ-02（中国境内偏移，标准近似算法；境外原样返回）。"""
        a = 6378245.0
        ee = 0.00669342162296594323
        # 粗判是否在中国境外（矩形框外不偏移）
        if not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271):
            return lat, lon

        def transform_lat(x: float, y: float) -> float:
            ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
            ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
            ret += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
            ret += (160.0 * math.sin(y / 12.0 * math.pi) + 320 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
            return ret

        def transform_lon(x: float, y: float) -> float:
            ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
            ret += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
            ret += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
            ret += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
            return ret

        try:
            dlat = transform_lat(lon - 105.0, lat - 35.0)
            dlon = transform_lon(lon - 105.0, lat - 35.0)
            radlat = lat / 180.0 * math.pi
            magic = math.sin(radlat)
            magic = 1 - ee * magic * magic
            sqrtmagic = math.sqrt(magic)
            dlat = (dlat * 110.0) / ((a * (1 - ee)) / (magic * sqrtmagic) * math.pi)
            dlon = (dlon * 110.0) / (a / sqrtmagic * math.cos(radlat) * math.pi)
            return lat + dlat, lon + dlon
        except Exception:
            return lat, lon

    @staticmethod
    def deg2num(lat: float, lon: float, zoom: int) -> tuple[float, float]:
        lat_rad = math.radians(lat)
        n = 2.0**zoom
        x = (lon + 180.0) / 360.0 * n
        y = (1.0 - math.log(math.tan(lat_rad) + 1 / math.cos(lat_rad)) / math.pi) / 2.0 * n
        return x, y

    @staticmethod
    def num2deg(x: float, y: float, zoom: int) -> tuple[float, float]:
        n = 2.0**zoom
        lon = x / n * 360.0 - 180.0
        lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
        return lat, lon

    def tile_url(self, z: int, x: int, y: int) -> str:
        if self.source == "amap":
            shard = (x + y) % 4 + 1
            return (
                f"https://webrd0{shard}.is.autonavi.com/appmaptile"
                f"?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}"
            )
        sub = "abc"[(x + y) % 3]
        return f"https://{sub}.tile.openstreetmap.org/{z}/{x}/{y}.png"

    def _tile_path(self, z: int, x: int, y: int) -> str:
        return os.path.join(TILE_CACHE_DIR, f"{self.source}_{z}_{x}_{y}.png")

    def load_tile(self, z: int, x: int, y: int, timeout: float = 6.0):
        """返回 PIL.Image 或 None（离线时）。可在任意线程调用。"""
        try:
            from PIL import Image  # noqa
        except Exception:
            return None
        x = x % (2**z)
        key = f"{z}/{x}/{y}"
        if key in self._mem:
            return self._mem[key]
        path = self._tile_path(z, x, y)
        if os.path.exists(path) and os.path.getsize(path) > 0:
            img = self._open_image(path)
            self._mem[key] = img
            return img
        url = self.tile_url(z, x, y)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": self.UA})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
            with open(path, "wb") as f:
                f.write(data)
            img = self._open_image(path)
            self._mem[key] = img
            return img
        except Exception as exc:
            log(f"瓦片下载失败 {key}: {exc}")
            return None

    @staticmethod
    def _open_image(path: str):
        try:
            from PIL import Image

            return Image.open(path).convert("RGB")
        except Exception:
            return None

    def peek(self, z: int, x: int, y: int):
        """仅读取内存缓存，不做任何网络/磁盘 IO（主线程安全）。"""
        x = x % (2**z)
        return self._mem.get(f"{z}/{x}/{y}")

    def photo(self, img, canvas: tk.Canvas):
        """PIL.Image -> Tk PhotoImage（按 canvas 缓存，避免被 GC）。"""
        if img is None:
            return None
        key = f"{id(canvas)}:{img.filename if hasattr(img, 'filename') else ''}:{time.time() // 3600}"
        from PIL import ImageTk

        ph = ImageTk.PhotoImage(img, master=canvas)
        self._photo_cache.setdefault(id(canvas), []).append(ph)
        if len(self._photo_cache[id(canvas)]) > 64:
            self._photo_cache[id(canvas)] = self._photo_cache[id(canvas)][-32:]
        return ph


def reverse_geocode(lat: float, lon: float) -> str | None:
    """OSM Nominatim 逆地理编码（尽力而为）。"""
    url = (
        "https://nominatim.openstreetmap.org/reverse?format=jsonv2&zoom=18"
        f"&lat={lat:.6f}&lon={lon:.6f}&accept-language=zh-CN"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": MapTiles.UA})
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        name = data.get("display_name")
        return _txt(name)
    except Exception:
        return None


# ---------------------------------------------------------------- GUI


class LoginFrame(ttk.Frame):
    """登录视图：密码 / 短信验证码。"""

    def __init__(self, master, app: "App"):
        super().__init__(master)
        self.app = app
        cfg = app.config
        self.sms_sent_phone: str | None = None

        # 固定尺寸的登录卡，水平居中显示（窗口变宽时不会把内容挤到一侧）
        holder = ttk.Frame(self, padding=24)
        holder.pack(expand=True)
        self.holder = holder

        title = ttk.Label(holder, text="九号电动车监控", font=("", 20, "bold"))
        title.grid(row=0, column=0, columnspan=2, pady=(0, 4))
        sub = ttk.Label(
            holder,
            text="使用「九号出行」App 账号登录 · 仅只读监控，不含解锁/开机等控制功能",
            foreground="#666",
            wraplength=460,
            justify="center",
        )
        sub.grid(row=1, column=0, columnspan=2, pady=(0, 16))

        nb = ttk.Notebook(holder)
        nb.grid(row=2, column=0, columnspan=2, sticky="ew")
        self.pw_tab = ttk.Frame(nb, padding=12)
        self.sms_tab = ttk.Frame(nb, padding=12)
        nb.add(self.pw_tab, text="  密码登录  ")
        nb.add(self.sms_tab, text="  短信验证码登录  ")

        # --- 密码登录 ---
        ttk.Label(self.pw_tab, text="区号：").grid(row=0, column=0, sticky="w", pady=4)
        self.area_pw = tk.StringVar(value=cfg.get("area", "+86"))
        ttk.Entry(self.pw_tab, textvariable=self.area_pw, width=10).grid(row=0, column=1, sticky="w", pady=4)
        ttk.Label(self.pw_tab, text="账号：").grid(row=1, column=0, sticky="w", pady=4)
        self.acc_var = tk.StringVar(value=cfg.get("saved_account", ""))
        ttk.Entry(self.pw_tab, textvariable=self.acc_var, width=26).grid(row=1, column=1, pady=4)
        ttk.Label(self.pw_tab, text="密码：").grid(row=2, column=0, sticky="w", pady=4)
        self.pwd_var = tk.StringVar(value=cfg.get("saved_password", ""))
        self.pwd_entry = ttk.Entry(self.pw_tab, textvariable=self.pwd_var, width=26, show="•")
        self.pwd_entry.grid(row=2, column=1, pady=4)
        self.remember = tk.BooleanVar(value=bool(cfg.get("remember_password")))
        ttk.Checkbutton(
            self.pw_tab, text="记住账号密码（明文保存在本机配置，请注意安全）",
            variable=self.remember,
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=4)
        self.btn_pw = ttk.Button(self.pw_tab, text="登 录", command=self._login_password)
        self.btn_pw.grid(row=4, column=0, columnspan=2, pady=(12, 0), sticky="ew")

        # --- 短信登录 ---
        ttk.Label(self.sms_tab, text="区号：").grid(row=0, column=0, sticky="w", pady=4)
        self.area_sms = tk.StringVar(value=cfg.get("area", "+86"))
        ttk.Entry(self.sms_tab, textvariable=self.area_sms, width=10).grid(row=0, column=1, sticky="w", pady=4)
        ttk.Label(self.sms_tab, text="手机号：").grid(row=1, column=0, sticky="w", pady=4)
        self.phone_var = tk.StringVar()
        ttk.Entry(self.sms_tab, textvariable=self.phone_var, width=26).grid(row=1, column=1, pady=4)
        self.btn_send = ttk.Button(self.sms_tab, text="发送验证码", command=self._send_code)
        self.btn_send.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(self.sms_tab, text="验证码：").grid(row=3, column=0, sticky="w", pady=4)
        self.code_var = tk.StringVar()
        ttk.Entry(self.sms_tab, textvariable=self.code_var, width=26).grid(row=3, column=1, pady=4)
        self.btn_sms = ttk.Button(self.sms_tab, text="登 录", command=self._login_sms)
        self.btn_sms.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(12, 0))

        self.msg_var = tk.StringVar(value="")
        ttk.Label(holder, textvariable=self.msg_var, foreground="#b00", wraplength=380).grid(
            row=3, column=0, columnspan=2, pady=(10, 0)
        )
        tip = ttk.Label(
            holder,
            text="演示界面可在命令行运行：python ninebot_monitor.py --demo",
            foreground="#888",
            font=("", 9),
        )
        tip.grid(row=4, column=0, columnspan=2, pady=(6, 0))

        ttk.Button(
            holder, text="查看后台日志（登录卡在哪一步）", command=self.app.open_log_window
        ).grid(row=5, column=0, columnspan=2, pady=(10, 0), sticky="ew")

        holder.columnconfigure(0, weight=1)
        holder.columnconfigure(1, weight=1)

    def set_msg(self, text: str, color: str = "#b00") -> None:
        self.msg_var.set(text)
        # 前景色随消息更新
        for w in self.holder.winfo_children():
            if isinstance(w, ttk.Label) and str(w.cget("textvariable")) == str(self.msg_var):
                w.configure(foreground=color)

    def _busy(self, button: ttk.Button, text: str):
        button.configure(state="disabled", text=text)

    def _idle(self, button: ttk.Button, text: str):
        button.configure(state="normal", text=text)

    def _login_password(self) -> None:
        acc = self.acc_var.get().strip()
        pwd = self.pwd_var.get()
        area = self.area_pw.get().strip() or "+86"
        if not acc or not pwd:
            self.set_msg("请输入账号和密码")
            return
        self._busy(self.btn_pw, "登录中…")
        self.set_msg("正在登录，请稍候…", "#06c")

        def work():
            try:
                self.app.backend.login_password(acc, pwd, area)
                cfg = self.app.config
                if self.remember.get():
                    cfg["saved_account"], cfg["saved_password"] = acc, pwd
                    cfg["remember_password"] = True
                else:
                    cfg.pop("saved_password", None)
                    cfg["remember_password"] = False
                    cfg.setdefault("saved_account", acc)
                cfg["area"] = area
                save_app_config(cfg)
                self.app.post(self.app.on_logged_in)
            except Exception as exc:
                self.app.post( lambda: self._fail(str(exc), self.btn_pw, "登 录"))

        threading.Thread(target=work, daemon=True).start()

    def _send_code(self) -> None:
        phone = self.phone_var.get().strip()
        area = self.area_sms.get().strip() or "+86"
        if not phone:
            self.set_msg("请输入手机号")
            return
        self._busy(self.btn_send, "发送中…")
        self.set_msg("正在发送验证码…", "#06c")

        def work():
            try:
                self.app.backend.sms_send(phone, area)
                self.sms_sent_phone = phone
                self.app.post( lambda: self._idle(self.btn_send, "重新发送"))
                self.app.post( lambda: self.set_msg("验证码已发送，请查收短信", "#080"))
            except Exception as exc:
                self.app.post( lambda: self._fail(str(exc), self.btn_send, "发送验证码"))

        threading.Thread(target=work, daemon=True).start()

    def _login_sms(self) -> None:
        phone = self.phone_var.get().strip()
        code = self.code_var.get().strip()
        area = self.area_sms.get().strip() or "+86"
        if not self.sms_sent_phone or self.sms_sent_phone != phone:
            self.set_msg("请先发送验证码")
            return
        if not code:
            self.set_msg("请输入短信验证码")
            return
        self._busy(self.btn_sms, "登录中…")
        self.set_msg("正在验证…", "#06c")

        def work():
            try:
                self.app.backend.sms_consume(phone, code, area)
                cfg = self.app.config
                cfg["area"] = area
                cfg.setdefault("saved_account", phone)
                save_app_config(cfg)
                self.app.post(self.app.on_logged_in)
            except Exception as exc:
                self.app.post( lambda: self._fail(str(exc), self.btn_sms, "登 录"))

        threading.Thread(target=work, daemon=True).start()

    def _fail(self, msg: str, button: ttk.Button, text: str) -> None:
        self._idle(button, text)
        log("界面提示: " + msg.replace("\n", " ／ "))
        lines = [ln for ln in msg.strip().splitlines() if ln.strip()]
        head = lines[0] if lines else msg
        if len(lines) > 1:
            head += "（完整过程见「后台日志」）"
        self.set_msg(head)


class MonitorFrame(ttk.Frame):
    """主监控视图。"""

    def __init__(self, master, app: "App"):
        super().__init__(master, padding=10)
        self.app = app
        self.vehicles: list[Vehicle] = []
        self.current: Vehicle | None = None
        self.last_status: StatusInfo | None = None
        self.last_battery: BatteryInfo | None = None
        self._addr_cache: dict[tuple[float, float], str] = {}
        self._refresh_job: str | None = None
        self._tiles = MapTiles(app.config.get("tile_source", "amap"))

        # 顶部工具栏
        top = ttk.Frame(self)
        top.pack(fill="x")
        ttk.Label(top, text="车辆：").pack(side="left")
        self.vehicle_var = tk.StringVar()
        self.vehicle_box = ttk.Combobox(
            top, textvariable=self.vehicle_var, state="readonly", width=24
        )
        self.vehicle_box.pack(side="left", padx=(0, 10))
        self.vehicle_box.bind("<<ComboboxSelected>>", lambda _e: self.refresh_now())
        self.btn_refresh = ttk.Button(top, text="立即刷新", command=self.refresh_now)
        self.btn_refresh.pack(side="left")
        ttk.Label(top, text="    自动刷新：").pack(side="left")
        self.interval_var = tk.StringVar(value=f"{app.config.get('interval', 60)} 秒")
        self.interval_box = ttk.Combobox(
            top, textvariable=self.interval_var, state="readonly", width=8,
            values=[f"{v} 秒" for v in DEFAULT_REFRESH_OPTIONS],
        )
        self.interval_box.pack(side="left")
        self.interval_box.bind("<<ComboboxSelected>>", self._on_interval_change)
        ttk.Label(top, text="    地图：").pack(side="left")
        self.mapsrc_var = tk.StringVar(value={"amap": "高德"}.get(
            app.config.get("tile_source", "amap"), "OSM"
        ))
        self.mapsrc_box = ttk.Combobox(
            top, textvariable=self.mapsrc_var, state="readonly", width=6,
            values=["高德", "OSM"],
        )
        self.mapsrc_box.pack(side="left")
        self.mapsrc_box.bind("<<ComboboxSelected>>", self._on_map_source_change)
        btn_out = ttk.Button(top, text="退出登录", command=app.logout)
        btn_out.pack(side="right")
        btn_map = ttk.Button(top, text="浏览器打开地图", command=self._open_browser_map)
        btn_map.pack(side="right", padx=6)
        btn_log = ttk.Button(top, text="后台日志", command=app.open_log_window)
        btn_log.pack(side="right", padx=6)

        body = ttk.Frame(self)
        body.pack(fill="both", expand=True, pady=8)

        # 左侧信息栏
        left = ttk.Frame(body)
        left.pack(side="left", fill="both", expand=True)

        # 电量卡片
        card_bat = ttk.LabelFrame(left, text="电量与充电", padding=10)
        card_bat.pack(fill="x", pady=(0, 8))
        self.battery_big = tk.StringVar(value="--")
        ttk.Label(card_bat, textvariable=self.battery_big, font=("", 34, "bold")).pack(anchor="w")
        self.battery_bar = ttk.Progressbar(card_bat, maximum=100, length=240)
        self.battery_bar.pack(fill="x", pady=6)
        self.charge_var = tk.StringVar(value="充电状态：--")
        ttk.Label(card_bat, textvariable=self.charge_var).pack(anchor="w")
        self.charge_detail = tk.StringVar(value="")
        ttk.Label(card_bat, textvariable=self.charge_detail, foreground="#06c").pack(anchor="w")

        # 续航卡片
        card_range = ttk.LabelFrame(left, text="续航预估", padding=10)
        card_range.pack(fill="x", pady=(0, 8))
        self.range_var = tk.StringVar(value="精准 -- km\n估算 -- km\nAI   -- km")
        ttk.Label(card_range, textvariable=self.range_var, justify="left").pack(anchor="w")

        # 车辆状态卡片
        card_state = ttk.LabelFrame(left, text="车辆状态", padding=10)
        card_state.pack(fill="x")
        self.state_var = tk.StringVar(value="整车开机：--\n锁定状态：--\n信号强度：--")
        ttk.Label(card_state, textvariable=self.state_var, justify="left").pack(anchor="w")

        # 电池详情
        card_bms = ttk.LabelFrame(left, text="电池详情", padding=10)
        card_bms.pack(fill="x", pady=(8, 0))
        self.bms_var = tk.StringVar(value="暂无数据")
        ttk.Label(card_bms, textvariable=self.bms_var, justify="left").pack(anchor="w")

        # 右侧地图
        right = ttk.Frame(body)
        right.pack(side="left", fill="both", expand=True, padx=(10, 0))
        card_map = ttk.LabelFrame(right, text="车辆位置", padding=8)
        card_map.pack(fill="both", expand=True)
        self.map_canvas = tk.Canvas(card_map, width=430, height=330, bg="#dde6ee", highlightthickness=0)
        self.map_canvas.pack(fill="both", expand=True)
        self.map_tip = tk.StringVar(value="等待位置数据…")
        ttk.Label(card_map, textvariable=self.map_tip, foreground="#555", wraplength=430).pack(anchor="w", pady=(4, 0))

        # 底部状态栏
        bottom = ttk.Frame(self)
        bottom.pack(fill="x")
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(bottom, textvariable=self.status_var, foreground="#555").pack(side="left")
        self.demo_tag = ttk.Label(bottom, text="（演示数据）" if app.demo else "", foreground="#b60")
        self.demo_tag.pack(side="right")

    # ---- 数据刷新 ----

    def _current_interval(self) -> int:
        try:
            idx = [f"{v} 秒" for v in DEFAULT_REFRESH_OPTIONS].index(self.interval_var.get())
            return DEFAULT_REFRESH_OPTIONS[idx]
        except ValueError:
            return 60

    def _on_interval_change(self, _e=None) -> None:
        cfg = self.app.config
        cfg["interval"] = self._current_interval()
        save_app_config(cfg)
        self.schedule_next(0.1)

    def _on_map_source_change(self, _e=None) -> None:
        src = "amap" if self.mapsrc_var.get() == "高德" else "osm"
        self.app.config["tile_source"] = src
        save_app_config(self.app.config)
        self._tiles.source = src
        self._tiles.clear()
        self._map_gen = getattr(self, "_map_gen", 0) + 1  # 取消在途瓦片任务
        if self.last_status is not None:
            self.render_map(self.last_status)

    def load_vehicles(self) -> None:
        self.set_status("正在获取车辆列表…")

        def work():
            try:
                vs = self.app.backend.vehicles()
                self.app.post( lambda: self._vehicles_ready(vs))
            except NinebotAuthError:
                self.app.post( self.app.force_relogin)
            except Exception as exc:
                self.app.post( lambda: self._error(str(exc)))

        threading.Thread(target=work, daemon=True).start()

    def _vehicles_ready(self, vs: list[Vehicle]) -> None:
        self.vehicles = vs
        if not vs:
            self.set_status("账号下没有车辆")
            return
        names = [f"{v.name}（{v.model}）" if v.model else v.name for v in vs]
        self.vehicle_box["values"] = names
        keep = self.current
        if keep is not None and any(v.sn == keep.sn for v in vs):
            self.current = next(v for v in vs if v.sn == keep.sn)
        else:
            self.current = vs[0]
        self.vehicle_var.set(names[vs.index(self.current)])
        self.refresh_now()

    def refresh_now(self) -> None:
        if self.current is None:
            return
        self.btn_refresh.configure(state="disabled")
        self.set_status("正在刷新…")
        sn = self.current.sn

        def work():
            st = bt = err = None
            auth_fail = False
            try:
                st = self.app.backend.status(sn)
                try:
                    bt = self.app.backend.battery(sn)
                except Exception as exc2:
                    log(f"电池详情获取失败: {exc2}")
            except NinebotAuthError:
                auth_fail = True
            except Exception as exc:
                err = str(exc)
            self.after(
                0,
                lambda: self._apply(st, bt, err, auth_fail),
            )

        threading.Thread(target=work, daemon=True).start()

    def _apply(self, st: StatusInfo | None, bt: BatteryInfo | None,
               err: str | None, auth_fail: bool) -> None:
        self.btn_refresh.configure(state="normal")
        if auth_fail:
            self.app.force_relogin()
            return
        if err is not None:
            self.set_status(f"刷新失败：{err}（保留上次数据）")
            self.schedule_next()
            return
        if st is not None:
            self.last_status = st
        if bt is not None:
            self.last_battery = bt
        self.render()
        self.set_status(f"上次刷新：{time.strftime('%H:%M:%S')}")
        self.schedule_next()

    def render(self) -> None:
        st = self.last_status
        bt = self.last_battery
        if st is None:
            return

        # 电量
        if st.battery is not None:
            b = int(round(st.battery))
            self.battery_big.set(f"{b} %")
            self.battery_bar["value"] = b
            color = "#0a0" if b >= 40 else "#d80" if b >= 20 else "#c00"
            self.battery_bar.configure(style="Horizontal.TProgressbar")  # 样式保持默认
            self._tint_battery(b)
        else:
            self.battery_big.set("--")

        # 充电状态
        if st.charging is True:
            self.charge_var.set("充电状态：⚡ 充电中")
            detail = []
            if st.charge_remain:
                detail.append(f"剩余充电时间：{st.charge_remain}")
            if bt and bt.charging_power:
                detail.append(f"充电功率：{bt.charging_power:.0f} W")
            self.charge_detail.set("  ".join(detail))
        elif st.charging is False:
            self.charge_var.set("充电状态：未充电")
            self.charge_detail.set("")
        else:
            self.charge_var.set("充电状态：--")
            self.charge_detail.set("")

        # 续航
        def fmt_km(v):
            return f"{v:.1f} km" if v is not None else "--"

        self.range_var.set(
            f"精准预估：{fmt_km(st.range_precise)}\n"
            f"一般估算：{fmt_km(st.range_estimate)}\n"
            f"AI 预估 ：{fmt_km(st.range_ai)}"
        )

        # 状态
        powered = {True: "开机", False: "关机", None: "--"}[st.powered]
        locked = {True: "已锁定", False: "未锁定", None: "--"}[st.locked]
        gsm = f"{st.gsm}/31" if st.gsm is not None else "--"
        self.state_var.set(f"整车开机：{powered}\n锁定状态：{locked}\n信号强度：{gsm}")

        # 电池详情
        if bt is not None:
            lines = []
            tname = bt.battery_type
            if tname:
                lines.append(f"电池类型：{tname}")
            for i, p in enumerate(bt.packs, 1):
                parts = []
                if p.voltage is not None:
                    parts.append(f"电压 {p.voltage:.1f} V")
                if p.temperature is not None:
                    parts.append(f"温度 {p.temperature:.1f} ℃")
                if p.electricity is not None:
                    parts.append(f"电量 {p.electricity:.0f}%")
                if p.cycles is not None:
                    parts.append(f"循环 {p.cycles} 次")
                if p.score is not None:
                    parts.append(f"评分 {p.score:.0f}")
                lines.append(f"电池包 {i}：" + ("，".join(parts) if parts else "暂无数据"))
            if bt.main_electricity is not None and not bt.packs:
                lines.append(f"主电池电量：{bt.main_electricity:.0f}%")
            self.bms_var.set("\n".join(lines) if lines else "暂无数据")
        else:
            self.bms_var.set("暂无数据（车型可能不支持）")

        # 地图
        self.render_map(st)

    def _tint_battery(self, b: int) -> None:
        try:
            style = ttk.Style(self)
            style_name = "Ninebat.Horizontal.TProgressbar"
            color = "#2aa515" if b >= 40 else "#d99a1f" if b >= 20 else "#c62f2f"
            style.configure(style_name, troughcolor="#e6e6e6", background=color)
            self.battery_bar.configure(style=style_name)
        except Exception:
            pass

    # ---- 地图渲染 ----

    def render_map(self, st: StatusInfo) -> None:
        canvas = self.map_canvas
        canvas.delete("all")
        lat, lon = st.latitude, st.longitude
        if lat is None or lon is None:
            self.map_tip.set("暂无位置数据（车辆休眠或未上报定位时，云端可能没有最新坐标）")
            return
        self.map_tip.set(f"坐标：{lat:.6f}, {lon:.6f}（最后上报时间以云端为准）")
        try:
            import PIL  # noqa
        except Exception:
            canvas.create_text(
                canvas.winfo_width() // 2 or 215,
                canvas.winfo_height() // 2 or 165,
                text=f"未安装 pillow，无法显示地图\n坐标：{lat:.6f}, {lon:.6f}\n"
                     f"安装：pip install pillow",
                justify="center", fill="#555",
            )
            self._start_geocode(lat, lon)
            return
        zoom = 15
        plat, plon = lat, lon
        if self._tiles.source == "amap":
            plat, plon = self._tiles.wgs2gcj(lat, lon)  # 高德瓦片为 GCJ-02
        cx, cy = self._tiles.deg2num(plat, plon, zoom)
        w = max(canvas.winfo_width(), 430)
        h = max(canvas.winfo_height(), 330)
        cols = math.ceil(w / self._tiles.TILE) + 1
        rows = math.ceil(h / self._tiles.TILE) + 1
        x0 = int(math.floor(cx - cols / 2))
        y0 = int(math.floor(cy - rows / 2))
        ox = int(round((cx - x0) * self._tiles.TILE - w / 2))
        oy = int(round((cy - y0) * self._tiles.TILE - h / 2))
        self._map_geo = (zoom, x0, y0, ox, oy, cols, rows, w, h)
        # 立即绘制已缓存的瓦片 + 标记，避免 UI 卡顿
        self._paint_map()
        # 后台线程补齐缺失瓦片，完成后重绘
        gen = getattr(self, "_map_gen", 0) + 1
        self._map_gen = gen
        need = [
            (zoom, x0 + i, y0 + j)
            for i in range(cols)
            for j in range(rows)
        ]
        need = [t for t in need if self._tiles.peek(t[0], t[1], t[2]) is None]
        if need:
            canvas.create_text(
                w - 10, 10, anchor="ne", text="地图加载中…", fill="#345", font=("", 9)
            )

            def work():
                for (tz, tx, ty) in need:
                    if getattr(self, "_map_gen", 0) != gen:
                        return  # 位置已更新，放弃本轮
                    self._tiles.load_tile(tz, tx, ty)
                self.app.post(lambda: self._map_redraw(gen))

            threading.Thread(target=work, daemon=True).start()
        self._start_geocode(lat, lon)

    def _map_redraw(self, gen: int) -> None:
        if gen != getattr(self, "_map_gen", 0):
            return
        self._paint_map()

    def _paint_map(self) -> None:
        """按当前地理位置绘制缓存的瓦片与标记（仅主线程调用）。"""
        geo = getattr(self, "_map_geo", None)
        if geo is None:
            return
        zoom, x0, y0, ox, oy, cols, rows, w, h = geo
        canvas = self.map_canvas
        canvas.delete("all")
        for i in range(cols):
            for j in range(rows):
                img = self._tiles.peek(zoom, x0 + i, y0 + j)
                if img is None:
                    continue
                ph = self._tiles.photo(img, canvas)
                if ph is None:
                    continue
                canvas.create_image(
                    i * self._tiles.TILE - ox, j * self._tiles.TILE - oy,
                    anchor="nw", image=ph,
                )
        mx = w / 2
        my = h / 2
        canvas.create_oval(mx - 10, my - 22, mx + 10, my - 2, fill="#e53935", outline="#fff", width=2)
        canvas.create_polygon(mx, my, mx - 5, my - 4, mx + 5, my - 4, fill="#e53935", outline="")
        canvas.create_text(mx, my + 8, text="🛵", font=("", 14))

    def _start_geocode(self, lat: float, lon: float) -> None:
        key = (round(lat, 4), round(lon, 4))
        if key in self._addr_cache:
            self.map_tip.set(
                f"坐标：{lat:.6f}, {lon:.6f}\n地址：{self._addr_cache[key]}"
            )
            return
        if getattr(self, "_geocoding", False):
            return

        def work():
            self._geocoding = True
            try:
                addr = reverse_geocode(lat, lon)
            finally:
                self._geocoding = False
            if addr:
                self._addr_cache[key] = addr
            self.after(
                0,
                lambda: self.map_tip.set(
                    f"坐标：{lat:.6f}, {lon:.6f}"
                    + (f"\n地址：{addr}" if addr else "\n（地址解析失败，可点击地图链接查看）")
                ),
            )

        threading.Thread(target=work, daemon=True).start()

    def _open_browser_map(self) -> None:
        st = self.last_status
        if st and st.latitude is not None and st.longitude is not None:
            lat, lon = st.latitude, st.longitude
            if self._tiles.source == "amap":
                glat, glon = self._tiles.wgs2gcj(lat, lon)
                url = f"https://uri.amap.com/marker?position={glon:.6f},{glat:.6f}&name=我的电动车"
            else:
                url = (
                    f"https://www.openstreetmap.org/?mlat={lat:.6f}&mlon={lon:.6f}"
                    f"#map=16/{lat:.6f}/{lon:.6f}"
                )
            webbrowser.open(url)
        else:
            messagebox.showinfo(APP_TITLE, "暂无位置数据")

    # ---- 调度 ----

    def schedule_next(self, delay_s: float | None = None) -> None:
        if self._refresh_job:
            try:
                self.after_cancel(self._refresh_job)
            except Exception:
                pass
            self._refresh_job = None
        if delay_s is None:
            interval = self._current_interval()
            if self.last_status and self.last_status.charging is True:
                interval = min(interval, REFRESH_WHEN_CHARGING)
            delay_s = interval
        self._refresh_job = self.after(int(delay_s * 1000), self.refresh_now)

    def set_status(self, text: str) -> None:
        self.status_var.set(text)


class LogWindow:
    """后台日志窗口：以 tail -f 的方式实时显示 monitor.log。"""

    def __init__(self, app: "App"):
        self.app = app
        self.win = tk.Toplevel(app.root)
        self.win.title("后台日志 — 九号电动车监控")
        self.win.geometry("920x540")
        self.win.minsize(600, 320)

        bar = ttk.Frame(self.win, padding=(8, 6))
        bar.pack(fill="x")
        ttk.Label(
            bar,
            text="每一步 ninecli 的命令、耗时和服务端原文都会记在这里",
            foreground="#666",
        ).pack(side="left")
        ttk.Button(bar, text="打开日志文件", command=self._open_file).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="复制全部", command=self._copy_all).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="刷新", command=self._reload).pack(side="right", padx=(6, 0))

        wrap = ttk.Frame(self.win)
        wrap.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.text = tk.Text(
            wrap,
            wrap="none",
            font=("Consolas", 9),
            bg="#1b1b1b",
            fg="#d8d8d8",
            insertbackground="#d8d8d8",
        )
        ysb = ttk.Scrollbar(wrap, orient="vertical", command=self.text.yview)
        xsb = ttk.Scrollbar(wrap, orient="horizontal", command=self.text.xview)
        self.text.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.text.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)
        self.text.configure(state="disabled")

        self._offset = 0
        self._reload()
        self.win.after(400, self._poll)

    # ---- 文件读取 ----

    def _read_tail(self, max_lines: int = 300) -> str:
        try:
            size = os.path.getsize(LOG_PATH)
            with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
                if size <= 256 * 1024:
                    f.seek(0)
                    lines = f.readlines()
                else:
                    f.seek(size - 256 * 1024)
                    f.readline()  # 丢掉半行
                    lines = f.readlines()
                self._offset = f.tell()
                return "".join(lines[-max_lines:])
        except Exception:
            self._offset = 0
            return ""

    def _read_new(self) -> str:
        try:
            size = os.path.getsize(LOG_PATH)
            if size < self._offset:  # 文件被清空或替换
                self._offset = 0
            with open(LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
                f.seek(self._offset)
                data = f.read()
                self._offset = f.tell()
            return data
        except Exception:
            return ""

    def _append(self, s: str) -> None:
        if not s:
            return
        self.text.configure(state="normal")
        self.text.insert("end", s)
        self.text.see("end")
        self.text.configure(state="disabled")

    def _reload(self) -> None:
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.configure(state="disabled")
        head = self._read_tail()
        if not head.strip():
            self._append("（暂无日志。点一下登录或刷新后，这里会实时出现每一步）\n")
        else:
            self._append(head)

    def _poll(self) -> None:
        try:
            if not self.win.winfo_exists():
                return
        except Exception:
            return
        self._append(self._read_new())
        self.win.after(400, self._poll)

    def _copy_all(self) -> None:
        try:
            content = self.text.get("1.0", "end")
            self.win.clipboard_clear()
            self.win.clipboard_append(content)
            self.win.title("后台日志 — 已复制到剪贴板")
            self.win.after(1500, lambda: self.win.title("后台日志 — 九号电动车监控"))
        except Exception as exc:
            log(f"复制日志失败: {exc}")

    def _open_file(self) -> None:
        try:
            os.startfile(LOG_PATH)  # type: ignore[attr-defined]
        except Exception as exc:
            log(f"打开日志文件失败: {exc}")
            messagebox.showinfo(APP_TITLE, f"日志文件位置：\n{LOG_PATH}")


class DesktopCard:
    """桌面右上角常驻卡片：默认极简胶囊，鼠标悬停展开为完整卡片。

    实现说明（Windows）：
      - 无边框 + 置顶 + 整窗半透明（-alpha）；
      - 圆角用 SetWindowRgn + CreateRoundRectRgn 裁剪；
      - 亚克力毛玻璃（SetWindowCompositionAttribute）在部分系统/云桌面上无效，
        调用成功也不改变画面，因此这里只用半透明底，视觉上等同磨砂深色玻璃。
    """

    W_COLLAPSE = 405
    H_COLLAPSE = 114
    W_EXPAND = 450
    H_EXPAND = 432
    RADIUS = 27
    BG = "#141418"

    TEXT = "#f5f5f7"
    SUB = "#9b9ba3"
    DIM = "#6e6e78"

    def __init__(self, app: "App"):
        self.app = app
        self.expanded = False
        self._collapse_job = None
        self._refresh_job = None
        self._busy = False
        self._drag = None
        self.status: StatusInfo | None = None
        self.batt: BatteryInfo | None = None
        self.sn = ""
        self.vehicle_name = "—"
        self.sub_name = ""
        self.updated = ""
        self.message = ""
        self.panel: "TravelPanel | None" = None
        self._btn_hover = False

        self.win = tk.Toplevel(app.root)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        try:
            self.win.attributes("-alpha", float(app.config.get("card_alpha", 0.86)))
        except Exception:
            pass
        self.win.configure(bg=self.BG)

        self.canvas = tk.Canvas(self.win, bg=self.BG, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)

        sw = self.win.winfo_screenwidth()
        w, h = self.W_COLLAPSE, self.H_COLLAPSE
        saved_x = app.config.get("card_x")
        saved_y = app.config.get("card_y")
        if isinstance(saved_x, int) and isinstance(saved_y, int) and saved_x > 0 and saved_y > 0:
            self.right = saved_x
            self.top = saved_y
        else:
            self.right = sw - 36
            self.top = 36
        self._apply_geometry(w, h)

        self.canvas.bind("<Enter>", self._on_enter)
        self.canvas.bind("<Leave>", self._on_leave)
        self.canvas.bind("<Motion>", self._on_motion_btn)
        self.canvas.bind("<Button-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Double-Button-1>", lambda e: self.app.open_full())
        self.canvas.bind("<Button-3>", self._on_menu)
        self.canvas.bind("<MouseWheel>", self._on_wheel)

        self.draw()
        self.refresh()

    # ---- 几何 / 圆角 ----

    def _hwnd(self) -> int:
        try:
            hwnd = int(self.win.winfo_id())
            parent = ctypes.windll.user32.GetParent(hwnd)
            return parent if parent else hwnd
        except Exception:
            return 0

    def _apply_geometry(self, w: int, h: int) -> None:
        alpha = 0.86
        try:
            alpha = float(self.app.config.get("card_alpha", 0.86))
        except Exception:
            pass
        x = self.right - w
        y = self.top
        self.win.geometry(f"{w}x{h}+{x}+{y}")
        self.win.update_idletasks()
        self.canvas.configure(width=w, height=h)
        self.win.update_idletasks()
        try:
            hwnd = self._hwnd()
            rgn = ctypes.windll.gdi32.CreateRoundRectRgn(
                0, 0, w + 1, h + 1, self.RADIUS * 2, self.RADIUS * 2
            )
            ctypes.windll.user32.SetWindowRgn(hwnd, rgn, True)
        except Exception:
            pass
        # SetWindowRgn 会重置分层窗口属性，这里把半透明重新应用一次
        try:
            self.win.attributes("-alpha", alpha)
        except Exception:
            pass
        if self.panel is not None:  # 卡片展开/收起后浮窗要跟着挪
            try:
                self.panel.reposition()
            except Exception:
                pass

    def _remember_pos(self) -> None:
        cfg = self.app.config
        cfg["card_x"], cfg["card_y"] = self.right, self.top
        save_app_config(cfg)

    # ---- 交互 ----

    def _on_enter(self, _evt=None):
        if self._collapse_job:
            try:
                self.canvas.after_cancel(self._collapse_job)
            except Exception:
                pass
            self._collapse_job = None
        if not self.expanded:
            self.expand()

    def _on_leave(self, _evt=None):
        # 行程浮窗打开时不要因为鼠标移过去就收起卡片，否则浮窗会跟着上下跳
        if self.panel is not None:
            return
        if self.expanded:
            self._collapse_job = self.canvas.after(450, self.collapse)

    def expand(self) -> None:
        self.expanded = True
        self._apply_geometry(self.W_EXPAND, self.H_EXPAND)
        self.draw()

    def collapse(self) -> None:
        self._collapse_job = None
        self.expanded = False
        self._apply_geometry(self.W_COLLAPSE, self.H_COLLAPSE)
        self.draw()

    def _on_press(self, evt):
        if self._hit_button(evt.x, evt.y):
            self._drag = None
            self.toggle_panel()
            return
        self._drag = (evt.x_root, evt.y_root, self.right, self.top)

    def _on_drag(self, evt):
        if not self._drag:
            return
        x0, y0, r0, t0 = self._drag
        self.right = r0 + (evt.x_root - x0)
        self.top = t0 + (evt.y_root - y0)
        w, h = (self.W_EXPAND, self.H_EXPAND) if self.expanded else (
            self.W_COLLAPSE, self.H_COLLAPSE)
        self.win.geometry(f"{w}x{h}+{self.right - w}+{self.top}")
        if self.panel is not None:
            self.panel.reposition()  # 拖动卡片时浮窗跟着走

    def _on_release(self, _evt):
        if self._drag:
            self._drag = None
            self._remember_pos()

    def _on_wheel(self, evt):
        alpha = float(self.app.config.get("card_alpha", 0.86))
        alpha = max(0.60, min(1.0, alpha + (-0.03 if evt.delta > 0 else 0.03)))
        self.app.config["card_alpha"] = round(alpha, 2)
        save_app_config(self.app.config)
        try:
            self.win.attributes("-alpha", alpha)
        except Exception:
            pass
        if self.panel is not None:  # 浮窗透明度跟着卡片走
            try:
                self.panel.reposition()
            except Exception:
                pass

    def _on_menu(self, evt):
        m = tk.Menu(self.win, tearoff=0)
        m.add_command(label="打开完整界面", command=self.app.open_full)
        m.add_command(label="查看近期行程", command=self.open_panel)
        m.add_command(label="立即刷新", command=self.refresh)
        m.add_separator()
        m.add_checkbutton(
            label="鼠标移开时收起", variable=tk.IntVar(value=1),
        )
        m.add_command(label="重新登录", command=self.app.show_login_from_card)
        m.add_command(label="后台日志", command=self.app.open_log_window)
        m.add_separator()
        m.add_command(label="退出", command=self.app.quit_app)
        try:
            m.tk_popup(evt.x_root, evt.y_root)
        finally:
            m.grab_release()

    # ---- 按钮 / 行程浮窗 ----

    def _btn_rect(self) -> tuple[int, int, int, int]:
        """「行程」图标按钮的矩形。

        位置按「距卡片右边缘的距离」而不是卡片宽度来算 —— 收起态 405 宽、展开态 450 宽，
        但右边缘不动，所以两种状态下按钮在**屏幕上位置完全相同**。
        这点很关键：鼠标移上卡片会触发展开，如果按钮跟着跳位置，用户就点不中。
        """
        w, h = 32, 26
        edge = (self.W_EXPAND if self.expanded else self.W_COLLAPSE) - 103
        return (edge - w, 10, edge, 10 + h)

    def _hit_button(self, x: int, y: int) -> bool:
        x0, y0, x1, y1 = self._btn_rect()
        return x0 - 4 <= x <= x1 + 4 and y0 - 4 <= y <= y1 + 4

    def _draw_button(self, c: tk.Canvas) -> None:
        x0, y0, x1, y1 = self._btn_rect()
        active = self._btn_hover or self.panel is not None
        fill = "#3a3a44" if active else "#2c2c34"
        draw_round_rect(c, x0, y0, x1, y1, (y1 - y0) / 2, fill)
        ink = self.TEXT if active else self.SUB
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        # 三条横线 = 列表图标（比文字标签省地方，撑得住 32px 宽度）
        for dy in (-6, 0, 6):
            c.create_line(cx - 7, cy + dy, cx + 7, cy + dy, fill=ink, width=2)

    def _on_motion_btn(self, evt) -> None:
        if self._drag:  # 拖动中不重绘，省得每帧刷一遍
            return
        hover = self._hit_button(evt.x, evt.y)
        if hover != self._btn_hover:
            self._btn_hover = hover
            self.draw()

    def toggle_panel(self) -> None:
        if self.panel is not None:
            self.close_panel()
        else:
            self.open_panel()

    def open_panel(self) -> None:
        if self.panel is not None:
            self.panel.reposition()
            self.panel.load()
            return
        try:
            self.panel = TravelPanel(self)
        except Exception as exc:
            log(f"行程浮窗打开失败: {exc}")
            self.panel = None
            return
        self.draw()
        if self._collapse_job:
            try:
                self.canvas.after_cancel(self._collapse_job)
            except Exception:
                pass
            self._collapse_job = None

    def close_panel(self) -> None:
        panel, self.panel = self.panel, None
        if panel is not None:
            panel.destroy()
        self._btn_hover = False
        self.draw()

    # ---- 数据 ----

    def refresh(self) -> None:
        if self._busy:
            return
        self._busy = True
        self.message = ""

        def work():
            try:
                vs = self.app.backend.vehicles()
                if not vs:
                    raise NinebotError("账号下没有车辆")
                v = vs[0]
                st = self.app.backend.status(v.sn)
                bt = None
                try:
                    bt = self.app.backend.battery(v.sn)
                except Exception as exc:
                    log(f"卡片：电池详情获取失败 {exc}")
                self.app.post(lambda: self._apply(v, st, bt))
            except NinebotAuthError:
                self.app.post(self._auth_failed)
            except Exception as exc:
                msg = str(exc)
                self.app.post(lambda: self._show_error(msg))
            finally:
                self._busy = False

        threading.Thread(target=work, daemon=True).start()
        self._schedule()

    def _schedule(self) -> None:
        if self._refresh_job:
            try:
                self.canvas.after_cancel(self._refresh_job)
            except Exception:
                pass
        interval = REFRESH_WHEN_CHARGING if (
            self.status and self.status.charging
        ) else int(self.app.config.get("refresh_seconds", 60))
        self._refresh_job = self.canvas.after(interval * 1000, self.refresh)

    def _apply(self, v: Vehicle, st: StatusInfo, bt: BatteryInfo | None) -> None:
        self.vehicle_name = v.name or v.sn
        self.sub_name = v.model or ""
        self.sn = v.sn
        self.status = st
        self.batt = bt
        self.updated = time.strftime("%H:%M")
        # 每次刷新在后台日志留一条可核对的摘要，方便排查「界面数字不对/一直没变」
        parts = [f"电量 {self._pct()}%" if self._pct() is not None else "电量 --"]
        if st.range_estimate is not None:
            parts.append(f"续航 {st.range_estimate:.1f}km")
        parts.append("充电中" if st.charging else "未充电")
        if st.locked is not None:
            parts.append("已锁定" if st.locked else "未锁定")
        if bt is not None and bt.packs:
            p = bt.packs[0]
            if p.voltage is not None:
                parts.append(f"电压 {p.voltage:.1f}V")
            if p.temperature is not None:
                parts.append(f"温度 {p.temperature:.1f}℃")
        log("卡片刷新: " + " · ".join(parts))
        # 托盘提示同步：鼠标悬停图标就能看到电量，不用把卡片调出来
        tip = [self.vehicle_name]
        if self._pct() is not None:
            tip.append(f"{self._pct()}%")
        if st.range_estimate is not None:
            tip.append(f"{st.range_estimate:.1f}km")
        self.app.update_tray_title(" · ".join(tip))
        self.draw()

    def _show_error(self, msg: str) -> None:
        log("卡片刷新失败: " + msg.splitlines()[0][:200])
        self.message = msg.splitlines()[0][:40]
        self.draw()

    def _auth_failed(self) -> None:
        self.message = "登录已失效，右键→重新登录"
        self.draw()

    def destroy(self) -> None:
        for job in (self._refresh_job, self._collapse_job):
            if job:
                try:
                    self.canvas.after_cancel(job)
                except Exception:
                    pass
        if self.panel is not None:
            try:
                self.panel.destroy()
            except Exception:
                pass
            self.panel = None
        self._remember_pos()
        try:
            self.win.destroy()
        except Exception:
            pass

    # ---- 绘制 ----

    def _pct(self) -> int | None:
        st = self.status
        if st is None or st.battery is None:
            return None
        return max(0, min(100, int(round(st.battery))))

    def _bar_color(self, pct: int) -> str:
        return "#34c759" if pct >= 40 else "#ff9500" if pct >= 20 else "#ff3b30"

    def draw(self) -> None:
        c = self.canvas
        c.delete("all")
        if self.expanded:
            self._draw_expanded()
        else:
            self._draw_collapsed()

    def _draw_collapsed(self) -> None:
        c = self.canvas
        P, W, H = 33, self.W_COLLAPSE, self.H_COLLAPSE
        pct = self._pct()
        st = self.status
        bt = self.batt

        if self.message:
            c.create_text(P, 30, text=self.message, fill="#ff9f0a", anchor="nw",
                          font=("Microsoft YaHei UI", -19))
            c.create_text(P, 62, text="右键 → 重新登录 / 查看日志", fill=self.DIM,
                          anchor="nw", font=("Microsoft YaHei UI", -16))
            return

        big = f"{pct}%" if pct is not None else "--"
        c.create_text(P - 4, 16, text=big, fill=self.TEXT, anchor="nw",
                      font=("Microsoft YaHei UI", -38, "bold"))

        bx = P + 92
        bw = 120
        c.create_rectangle(bx, 44, bx + bw, 50, fill="#3a3a40", outline="")
        if pct is not None:
            c.create_rectangle(bx, 44, bx + int(bw * pct / 100), 50,
                               fill=self._bar_color(pct), outline="")

        # 续航（右对齐，避免超出卡片）
        rng = st.range_estimate if st and st.range_estimate is not None else None
        c.create_text(W - P, 10, text=f"{rng:.1f}" if rng is not None else "--",
                      fill=self.TEXT, anchor="ne", font=("Microsoft YaHei UI", -28, "bold"))
        c.create_text(W - P, 50, text="km", fill=self.SUB, anchor="ne",
                      font=("Microsoft YaHei UI", -16))

        # 状态行
        bits = []
        if st is not None:
            bits.append("充电中" if st.charging else "未充电")
            bits.append("已锁定" if st.locked else "未锁定")
        if bt is not None:
            for p in bt.packs:
                if p.voltage is not None:
                    bits.append(f"{p.voltage:.1f}V")
                    break
        if not bits:
            bits.append("等待数据…")
        c.create_text(P, 66, text=" · ".join(bits), fill=self.SUB, anchor="nw",
                      font=("Microsoft YaHei UI", -17))
        self._draw_button(c)

    def _draw_expanded(self) -> None:
        c = self.canvas
        P, W, H = 33, self.W_EXPAND, self.H_EXPAND
        pct = self._pct()
        st = self.status
        bt = self.batt

        # 车名
        c.create_text(P, 26, text=self.vehicle_name, fill=self.TEXT, anchor="nw",
                      font=("Microsoft YaHei UI", -30, "bold"))
        if self.sub_name:
            c.create_text(P, 66, text=self.sub_name, fill=self.SUB, anchor="nw",
                          font=("Microsoft YaHei UI", -18))

        if self.message:
            c.create_text(P, 130, text=self.message, fill="#ff9f0a", anchor="nw",
                          font=("Microsoft YaHei UI", -20))
            return

        # 电量
        c.create_text(P, 96, text=f"{pct}" if pct is not None else "--",
                      fill=self.TEXT, anchor="nw", font=("Microsoft YaHei UI", -92, "normal"))
        c.create_text(P + 112, 160, text="%", fill=self.SUB, anchor="nw",
                      font=("Microsoft YaHei UI", -30))

        # 状态标签
        tag = "充电中" if (st and st.charging) else "未充电"
        c.create_text(W - P, 120, text=tag, fill=self.SUB, anchor="ne",
                      font=("Microsoft YaHei UI", -18))

        # 进度条
        c.create_rectangle(P, 229, W - P, 236, fill="#3a3a40", outline="")
        if pct is not None:
            c.create_rectangle(P, 229, P + int((W - 2 * P) * pct / 100), 236,
                               fill=self._bar_color(pct), outline="")

        # 续航 / 锁定
        rng = st.range_estimate if st and st.range_estimate is not None else None
        c.create_text(P, 252, text=f"续航约 {rng:.1f} km" if rng is not None else "续航 --",
                      fill=self.TEXT, anchor="nw", font=("Microsoft YaHei UI", -23, "bold"))
        bits = []
        if st is not None:
            bits.append("已锁定" if st.locked else "未锁定")
            bits.append(f"信号 {st.gsm}" if st.gsm is not None else "信号 --")
        c.create_text(P, 288, text=" · ".join(bits) or "—", fill=self.SUB, anchor="nw",
                      font=("Microsoft YaHei UI", -18))

        c.create_line(P, 321, W - P, 321, fill="#3a3a40")

        # 电池一行
        volt = temp = None
        if bt is not None:
            for p in bt.packs:
                volt, temp = p.voltage, p.temperature
                break
        c.create_text(P, 336, text="电压", fill=self.SUB, anchor="nw",
                      font=("Microsoft YaHei UI", -17))
        c.create_text(P, 358, text=f"{volt:.1f} V" if volt is not None else "--",
                      fill=self.TEXT, anchor="nw", font=("Microsoft YaHei UI", -23, "bold"))
        c.create_text(P + 132, 336, text="温度", fill=self.SUB, anchor="nw",
                      font=("Microsoft YaHei UI", -17))
        c.create_text(P + 132, 358, text=f"{temp:.1f} ℃" if temp is not None else "--",
                      fill=self.TEXT, anchor="nw", font=("Microsoft YaHei UI", -23, "bold"))
        c.create_text(W - P, 336, text=self.updated or "--:--", fill=self.SUB, anchor="ne",
                      font=("Microsoft YaHei UI", -17))
        c.create_text(W - P, 360, text="已更新", fill=self.DIM, anchor="ne",
                      font=("Microsoft YaHei UI", -16))
        self._draw_button(c)


class TravelPanel:
    """行程浮窗：点卡片上的「行程」按钮弹出，按天罗列最近的骑行记录。

    视觉与桌面卡片同一套（深色圆角 + 半透明 + Canvas 手绘）。
    列表没用 ttk.Treeview —— 原生控件在深色主题下改不干净，还会带一圈浅色边框，
    所以整块自己画，滚轮滚动靠重绘偏移量实现。
    """

    W = 450
    H = 470
    RADIUS = 27
    HEAD = 92          # 标题区高度（列表从这之下开始画）
    ROW_H = 52         # 单条行程高
    GROUP_H = 34       # 日期分组标题高
    PAD = 26

    BG = "#0f0f13"     # 比卡片深一档：弹出层层次更清楚，也压得住半透明透上来的背景
    TEXT = "#f5f5f7"
    SUB = "#9b9ba3"
    DIM = "#6e6e78"
    LINE = "#2a2a31"
    WARN = "#ff9f0a"
    TRACK = "#1e1e24"
    THUMB = "#4a4a55"

    def __init__(self, card: "DesktopCard"):
        self.card = card
        self.app = card.app
        self.trips: list[Trip] = []
        self.rows: list[tuple[str, Any]] = []
        self.offset = 0
        self.loading = False
        self.error = ""
        self.fetched_at = 0.0
        self._content_h = 0
        self._close_box = (0, 0, 0)
        self.map_panel: "TripMapPanel | None" = None
        self._hover_trip: Trip | None = None

        self.win = tk.Toplevel(card.win)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        try:
            self.win.attributes("-alpha", self._alpha())
        except Exception:
            pass
        self.win.configure(bg=self.BG)

        self.canvas = tk.Canvas(self.win, bg=self.BG, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<Leave>", lambda _e: self._clear_hover())
        self.canvas.bind("<Button-1>", self._on_click)

        self.reposition()
        self.draw()
        self.load()

    # ---- 几何 ----

    def _hwnd(self) -> int:
        try:
            hwnd = int(self.win.winfo_id())
            parent = ctypes.windll.user32.GetParent(hwnd)
            return parent if parent else hwnd
        except Exception:
            return 0

    def _alpha(self) -> float:
        a = 0.86
        try:
            a = float(self.app.config.get("card_alpha", 0.86))
        except Exception:
            pass
        # 列表信息密度比卡片高得多，给个更高的下限，否则背后是白底窗口时字会透上来
        return max(0.93, a)

    def reposition(self) -> None:
        """贴在卡片正下方（右侧对齐）；放不下就往上挪，绝不出屏。"""
        w, h = self.W, self.H
        card = self.card
        card_h = card.H_EXPAND if card.expanded else card.H_COLLAPSE
        x = card.right - w
        y = card.top + card_h + 8
        sh = self.win.winfo_screenheight()
        sw = self.win.winfo_screenwidth()
        if y + h > sh - 8:
            y = max(8, sh - h - 8)
        x = max(8, min(x, sw - w - 8))
        self.win.geometry(f"{w}x{h}+{x}+{y}")
        self.win.update_idletasks()
        self.canvas.configure(width=w, height=h)
        alpha = self._alpha()
        try:
            rgn = ctypes.windll.gdi32.CreateRoundRectRgn(
                0, 0, w + 1, h + 1, self.RADIUS * 2, self.RADIUS * 2
            )
            ctypes.windll.user32.SetWindowRgn(self._hwnd(), rgn, True)
        except Exception:
            pass
        try:
            self.win.attributes("-alpha", alpha)  # SetWindowRgn 会重置分层属性
        except Exception:
            pass

    def destroy(self) -> None:
        if self.map_panel is not None:
            try:
                self.map_panel.destroy()
            except Exception:
                pass
            self.map_panel = None
        try:
            self.win.destroy()
        except Exception:
            pass

    # ---- 数据 ----

    def load(self, force: bool = False) -> None:
        if self.loading:
            return
        if not force and self.trips and time.time() - self.fetched_at < 120:
            return  # 两分钟内不重复拉
        sn = getattr(self.card, "sn", "")
        if not sn:
            self.error = "车辆信息还没加载完，关掉重开即可"
            self.draw()
            return
        self.loading = True
        self.error = ""
        self.offset = 0
        self.draw()

        def work():
            try:
                trips = self.app.backend.travels(sn)
                self.app.post(lambda: self._apply(trips))
            except Exception as exc:
                msg = str(exc)
                self.app.post(lambda: self._fail(msg))

        threading.Thread(target=work, daemon=True).start()

    def _apply(self, trips: list[Trip]) -> None:
        self.trips = trips
        self.loading = False
        self.error = ""
        self.fetched_at = time.time()
        self.offset = 0
        self._build_rows()
        self.draw()

    def _fail(self, msg: str) -> None:
        self.loading = False
        self.error = msg
        self.draw()

    def _build_rows(self) -> None:
        rows: list[tuple[str, Any]] = []
        bucket: list[Trip] = []
        cur: str | None = None

        def flush() -> None:
            if not bucket:
                return
            head = bucket[0]
            km = sum(t.km or 0 for t in bucket)
            label = f"{head.day_key} {head.weekday_text} · {len(bucket)} 次 · {km:.1f} km"
            rows.append(("group", label))
            for t in bucket:
                rows.append(("trip", t))

        for t in self.trips:
            if t.day_key != cur:
                flush()
                bucket = []
                cur = t.day_key
            bucket.append(t)
        flush()
        self.rows = rows
        self._content_h = sum(self.GROUP_H if k == "group" else self.ROW_H for k, _ in rows)

    # ---- 绘制 ----

    def _view_h(self) -> int:
        return self.H - (self.HEAD + 6) - 12

    def draw(self) -> None:
        c = self.canvas
        c.delete("all")
        W, H = self.W, self.H
        view_top = self.HEAD + 6

        if self.error and not self.rows:
            c.create_text(self.PAD, H // 2 - 40, text="行程读取失败", fill=self.WARN,
                          anchor="nw", font=("Microsoft YaHei UI", -19, "bold"))
            c.create_text(self.PAD, H // 2 - 8, text=self.error[:120], fill=self.SUB,
                          anchor="nw", width=W - 2 * self.PAD,
                          font=("Microsoft YaHei UI", -14))
            c.create_text(self.PAD, H // 2 + 46, text="关掉重开可重试；仍失败请看右键 → 后台日志",
                          fill=self.DIM, anchor="nw", font=("Microsoft YaHei UI", -13))
        elif not self.rows:
            tip = "正在读取行程…" if self.loading else "这个月还没有骑行记录"
            c.create_text(W // 2, H // 2, text=tip, fill=self.SUB, anchor="center",
                          font=("Microsoft YaHei UI", -17))
        else:
            y = view_top - self.offset
            for kind, item in self.rows:
                h = self.GROUP_H if kind == "group" else self.ROW_H
                if y + h > self.HEAD + 2 and y < H:  # 只画可见的，省重绘开销
                    if kind == "group":
                        self._draw_group(c, y, item)
                    else:
                        if item is self._hover_trip:
                            c.create_rectangle(self.PAD - 10, y, W - self.PAD + 4,
                                               y + self.ROW_H, fill="#1d1d24", outline="")
                        self._draw_trip(c, y, item)
                y += h

        self._draw_head(c)
        self._draw_scroll(c)
        # 底部压一条底色，让滚到一半的行有个干净的下边界（Canvas 没有渐变，只能硬盖）
        c.create_rectangle(0, H - 12, W, H, fill=self.BG, outline="")

    def _draw_head(self, c: tk.Canvas) -> None:
        W = self.W
        # 用底色盖住滚到标题区下面的列表
        c.create_rectangle(0, 0, W, self.HEAD, fill=self.BG, outline="")
        c.create_text(self.PAD, 22, text="近期行程", fill=self.TEXT, anchor="nw",
                      font=("Microsoft YaHei UI", -25, "bold"))
        if self.trips:
            km = sum(t.km or 0 for t in self.trips)
            secs = sum(t.seconds or 0 for t in self.trips)
            hv, rest = divmod(secs, 3600)
            sub = (f"{time.strftime('%Y年%m月')} · {len(self.trips)} 次 · "
                   f"{km:.1f} km · {hv}时{rest // 60:02d}分")
        elif self.loading:
            sub = time.strftime("%Y年%m月") + " · 读取中…"
        else:
            sub = time.strftime("%Y年%m月")
        c.create_text(self.PAD, 56, text=sub, fill=self.SUB, anchor="nw",
                      font=("Microsoft YaHei UI", -14))
        c.create_line(self.PAD, self.HEAD - 2, W - self.PAD, self.HEAD - 2, fill=self.LINE)

        # 关闭 ×
        cx, cy, r = W - self.PAD - 6, 32, 13
        self._close_box = (cx, cy, r + 4)
        c.create_oval(cx - r, cy - r, cx + r, cy + r, outline=self.LINE, width=1)
        c.create_line(cx - 5, cy - 5, cx + 5, cy + 5, fill=self.SUB, width=2)
        c.create_line(cx - 5, cy + 5, cx + 5, cy - 5, fill=self.SUB, width=2)

    def _draw_group(self, c: tk.Canvas, y: int, text: str) -> None:
        c.create_text(self.PAD, y + 12, text=text, fill=self.DIM, anchor="nw",
                      font=("Microsoft YaHei UI", -14))

    def _draw_trip(self, c: tk.Canvas, y: int, t: Trip) -> None:
        W, PAD = self.W, self.PAD
        # 时间 + 日期：日期冗余一份，分组标题滚出视口时也知道是哪天
        c.create_text(PAD, y + 10, text=t.time_text, fill=self.TEXT, anchor="nw",
                      font=("Microsoft YaHei UI", -18, "bold"))
        c.create_text(PAD, y + 31, text=t.day_key, fill=self.DIM, anchor="nw",
                      font=("Microsoft YaHei UI", -11))
        c.create_text(PAD + 62, y + 9, text=f"{t.km:.2f} km" if t.km is not None else "-- km",
                      fill=self.TEXT, anchor="nw", font=("Microsoft YaHei UI", -20, "bold"))
        detail = [t.duration_text()]
        if t.top_speed is not None:
            detail.append(f"最高 {t.top_speed:.1f} km/h")
        c.create_text(PAD + 62, y + 31, text=" · ".join(detail), fill=self.SUB, anchor="nw",
                      font=("Microsoft YaHei UI", -12))
        if t.used_pct is not None:
            hot = t.used_pct >= 20
            c.create_text(W - PAD - 12, y + 26, text=f"{t.used_pct:.1f}%",
                          fill=self.WARN if hot else self.SUB, anchor="e",
                          font=("Microsoft YaHei UI", -18, "bold"))
        # 右侧箭头提示这一行点得开
        c.create_text(W - 8, y + 25, text="›",
                      fill=self.TEXT if t is self._hover_trip else self.DIM,
                      anchor="e", font=("Microsoft YaHei UI", -20, "bold"))

    def _draw_scroll(self, c: tk.Canvas) -> None:
        view_h = self._view_h()
        if self._content_h <= view_h:
            return
        top = self.HEAD + 6
        bar_h = max(34, int(view_h * view_h / self._content_h))
        max_off = self._content_h - view_h
        bar_y = top + int((view_h - bar_h) * (self.offset / max_off if max_off else 0))
        c.create_rectangle(self.W - 6, top, self.W - 3, top + view_h, fill=self.TRACK, outline="")
        c.create_rectangle(self.W - 6, bar_y, self.W - 3, bar_y + bar_h, fill=self.THUMB, outline="")

    # ---- 交互 ----

    def _row_bounds(self) -> list[int]:
        """每个行边界相对内容顶部的 y 偏移，用于把滚动位置吸附到整行。"""
        out = [0]
        for kind, _item in self.rows:
            out.append(out[-1] + (self.GROUP_H if kind == "group" else self.ROW_H))
        return out

    def _snap_offset(self, target: int) -> int:
        """滚动偏移吸附到最近的整行边界——否则半行会卡在分隔线下面，很脏。"""
        max_off = max(0, self._content_h - self._view_h())
        target = max(0, min(max_off, target))
        if not self.rows or target >= max_off:
            return target  # 到底/到顶就按原位，保证能看完最后一行
        limits = [b for b in self._row_bounds() if b <= max_off]
        if not limits:
            return target
        return min(limits, key=lambda b: abs(b - target))

    def _on_wheel(self, evt) -> None:
        view_h = self._view_h()
        if self._content_h <= view_h:
            return
        step = self.ROW_H
        nxt = self.offset + (-step if evt.delta > 0 else step)
        self.offset = self._snap_offset(nxt)
        self.draw()

    def _on_click(self, evt) -> None:
        cx, cy, r = self._close_box
        if (evt.x - cx) ** 2 + (evt.y - cy) ** 2 <= r * r:
            self.card.close_panel()
            return
        trip = self._hit_trip(evt.x, evt.y)
        if trip is not None:
            self.open_map(trip)

    def _hit_trip(self, x: int, y: int) -> "Trip | None":
        """命中测试：返回鼠标下的行程行（分组标题和滚动条不算）。"""
        if x > self.W - 14:      # 右侧滚动条
            return None
        cy = self.HEAD + 6 - self.offset
        for kind, item in self.rows:
            h = self.GROUP_H if kind == "group" else self.ROW_H
            if cy <= y < cy + h and kind == "trip":
                if cy + h > self.HEAD + 2 and cy < self.H - 12:  # 可见部分
                    return item
            cy += h
        return None

    def _clear_hover(self) -> None:
        if self._hover_trip is not None:
            self._hover_trip = None
            try:
                self.canvas.configure(cursor="")
            except Exception:
                pass
            self.draw()

    def _on_motion(self, evt) -> None:
        trip = self._hit_trip(evt.x, evt.y)
        if trip is not self._hover_trip:
            self._hover_trip = trip
            try:
                self.canvas.configure(cursor="hand2" if trip is not None else "")
            except Exception:
                pass
            self.draw()

    def open_map(self, trip: Trip) -> None:
        """点行程行 → 弹出该次骑行的地图轨迹浮窗。"""
        if self.map_panel is not None:
            try:
                self.map_panel.destroy()
            except Exception:
                pass
            self.map_panel = None
        try:
            self.map_panel = TripMapPanel(self, trip)
            log(f"轨迹浮窗：{trip.travel_id[:8]} {trip.time_text} {trip.km}km")
        except Exception as exc:
            log(f"轨迹浮窗打开失败：{exc}")


class TripMapPanel:
    """轨迹浮窗：在地图上画出一次骑行的完整路线，按速度着色。

    -  trace 点自带速度字段、电量字段，但**没有逐点时间戳和电压**；
         悬停时用里程/均速推算时间、用电量曲线估算电压，界面明确标“推算/估算”。
    -  地图瓦片复用主界面的 MapTiles（含本地缓存和 GCJ-02 偏移）。
    -  整块 Canvas 手绘，和卡片/行程列表保持同一套深色圆角风格。
    """

    W = 900
    H = 620
    HEAD = 84
    LEGEND = 52
    RADIUS = 24
    PAD = 26
    MAP_BG = "#e8e6e1"      # 瓦片底色，与高德/OSM 底图接近

    BG = "#0f0f13"
    TEXT = "#f5f5f7"
    SUB = "#9b9ba3"
    DIM = "#6e6e78"
    LINE = "#2a2a31"

    def __init__(self, panel: "TravelPanel", trip: Trip):
        self.panel = panel
        self.card = panel.card
        self.app = panel.app
        self.trip = trip
        self.detail: TripDetail | None = None
        self.loading = True
        self.error = ""
        self._geo = None
        self._pts_px: list[tuple[float, float]] = []
        self._segs: list[tuple[float, float, float, float, float]] = []
        self._hover: tuple[int, float] | None = None  # (段号, 段内比例)
        self._map_gen = 0
        self._close_box = (0, 0, 0)
        self._tiles = MapTiles(self.app.config.get("tile_source", "amap"))

        self.win = tk.Toplevel(panel.win)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        # 地图底图是浅色的，半透明会把背后窗口的文字透上来，这里必须实底
        try:
            self.win.attributes("-alpha", 1.0)
        except Exception:
            pass
        self.win.configure(bg=self.BG)
        self.canvas = tk.Canvas(self.win, bg=self.BG, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<Button-1>", self._on_click)
        self.canvas.bind("<Leave>", lambda _e: self._clear_hover())
        self.win.bind("<Escape>", lambda _e: self.destroy())

        self.reposition()
        self.draw()
        self.load()

    # ---- 几何 ----

    def _hwnd(self) -> int:
        try:
            return int(self.win.winfo_id())
        except Exception:
            return 0

    def reposition(self) -> None:
        """放在屏幕中间偏左，避免盖住右上角的卡片和行程列表。"""
        w, h = self.W, self.H
        sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
        x = max(20, (sw - w) // 2 - 180)
        y = max(20, (sh - h) // 2 - 40)
        self.win.geometry(f"{w}x{h}+{x}+{y}")
        self.win.update_idletasks()
        self.canvas.configure(width=w, height=h)
        self.win.update_idletasks()
        try:
            rgn = ctypes.windll.gdi32.CreateRoundRectRgn(
                0, 0, w + 1, h + 1, self.RADIUS * 2, self.RADIUS * 2)
            ctypes.windll.user32.SetWindowRgn(self._hwnd(), rgn, True)
        except Exception:
            pass
        try:
            self.win.attributes("-alpha", 1.0)  # SetWindowRgn 会重置分层属性
        except Exception:
            pass

    def destroy(self) -> None:
        self._map_gen += 1  # 让在跑的瓦片下载线程放弃
        try:
            self.win.destroy()
        except Exception:
            pass

    # ---- 数据 ----

    def load(self) -> None:
        sn = getattr(self.card, "sn", "")
        if not sn:
            self.loading = False
            self.error = "车辆信息还没加载完"
            self.draw()
            return

        def work():
            try:
                detail = self.app.backend.travel_detail(sn, self.trip.travel_id)
                # 用当前实测电压/电量校准电压曲线；取不到就用默认 13 串锂电曲线
                ref_v = ref_pct = None
                try:
                    bt = self.app.backend.battery(sn)
                    for pack in bt.packs:
                        if pack.voltage and pack.electricity is not None:
                            ref_v, ref_pct = pack.voltage, pack.electricity
                            break
                except Exception:
                    pass
                enrich_track(detail, ref_v, ref_pct)
                self.app.post(lambda: self._apply(detail))
            except Exception as exc:
                msg = str(exc)
                self.app.post(lambda: self._fail(msg))

        threading.Thread(target=work, daemon=True).start()

    def _apply(self, detail: TripDetail) -> None:
        self.detail = detail
        self.loading = False
        self.error = ""
        self._compute_geo()
        self.draw()
        self._load_tiles()

    def _fail(self, msg: str) -> None:
        self.loading = False
        self.error = msg
        self.draw()

    def _compute_geo(self) -> None:
        """选一个合适的 zoom，让整条轨迹落在地图区中间约 70% 的范围。"""
        if not self.detail or not self.detail.points:
            return
        pts = self.detail.points
        amap = self._tiles.source == "amap"

        def project(lat: float, lon: float, z: int) -> tuple[float, float]:
            if amap:
                lat, lon = self._tiles.wgs2gcj(lat, lon)
            fx, fy = self._tiles.deg2num(lat, lon, z)
            return fx * self._tiles.TILE, fy * self._tiles.TILE

        map_w, map_h = self.W, self.H - self.HEAD - self.LEGEND
        chosen = None
        for z in range(18, 10, -1):
            coords = [project(p.lat, p.lon, z) for p in pts]
            sx = max(c[0] for c in coords) - min(c[0] for c in coords)
            sy = max(c[1] for c in coords) - min(c[1] for c in coords)
            chosen = (z, coords)
            if sx <= map_w * 0.72 and sy <= map_h * 0.72:
                break
        if chosen is None:
            return
        z, coords = chosen
        cx = (min(c[0] for c in coords) + max(c[0] for c in coords)) / 2
        cy = (min(c[1] for c in coords) + max(c[1] for c in coords)) / 2
        ox, oy = cx - map_w / 2, cy - map_h / 2
        x0, y0 = math.floor(ox / self._tiles.TILE), math.floor(oy / self._tiles.TILE)
        cols = math.ceil((ox + map_w) / self._tiles.TILE) - x0
        rows = math.ceil((oy + map_h) / self._tiles.TILE) - y0

        self._geo = (z, x0, y0, ox, oy, cols, rows, map_w, map_h)
        self._pts_px = [(x - ox, y - oy) for x, y in coords]
        self._segs = []
        for i in range(len(self._pts_px) - 1):
            x1, y1 = self._pts_px[i]
            x2, y2 = self._pts_px[i + 1]
            speed = (pts[i].speed + pts[i + 1].speed) / 2
            self._segs.append((x1, y1, x2, y2, speed))
        log(f"轨迹地图：zoom={z} 瓦片 {cols}x{rows} 轨迹 {len(self._segs)} 段")

    def _load_tiles(self) -> None:
        if not self._geo:
            return
        z, x0, y0, _ox, _oy, cols, rows, _mw, _mh = self._geo
        need = [(z, x0 + i, y0 + j) for i in range(cols) for j in range(rows)]
        need = [t for t in need if self._tiles.peek(*t) is None]
        if not need:
            return
        gen = self._map_gen

        def work():
            for t in need:
                if gen != self._map_gen:
                    return
                self._tiles.load_tile(*t)
            self.app.post(lambda: self._redraw(gen))

        threading.Thread(target=work, daemon=True).start()

    def _redraw(self, gen: int) -> None:
        if gen == self._map_gen:
            self.draw()

    # ---- 绘制 ----

    def draw(self) -> None:
        c = self.canvas
        c.delete("all")
        W, H = self.W, self.H
        map_bottom = H - self.LEGEND

        # 地图区底色 + 瓦片
        c.create_rectangle(0, self.HEAD, W, map_bottom, fill=self.MAP_BG, outline="")
        if self._geo:
            z, x0, y0, ox, oy, cols, rows, _mw, _mh = self._geo
            tile = self._tiles.TILE
            for i in range(cols):
                for j in range(rows):
                    img = self._tiles.peek(z, x0 + i, y0 + j)
                    if img is None:
                        continue
                    ph = self._tiles.photo(img, c)
                    if ph is not None:
                        # ox/oy 是绝对像素坐标，必须先减去瓦片原点的绝对位置；
                        # 直接用 i*tile-ox 会把瓦片丢到屏幕外几千万像素处
                        px = (x0 + i) * tile - ox
                        py = (y0 + j) * tile - oy
                        c.create_image(px, self.HEAD + py, anchor="nw", image=ph)

        # 轨迹：每段一个颜色，慢→蓝，快→红
        for x1, y1, x2, y2, speed in self._segs:
            c.create_line(x1, self.HEAD + y1, x2, self.HEAD + y2,
                          fill=speed_color(speed), width=5, capstyle="round")
        if self._pts_px:
            sx, sy = self._pts_px[0]
            ex, ey = self._pts_px[-1]
            for px, py, fill, outline in ((sx, sy, "#22c55e", "#ffffff"),
                                          (ex, ey, "#ef4444", "#ffffff")):
                py += self.HEAD
                c.create_oval(px - 7, py - 7, px + 7, py + 7,
                              fill=fill, outline=outline, width=2)

        # 加载提示 / 错误
        if self.loading:
            c.create_text(W // 2, self.HEAD + 40, text="正在读取轨迹…",
                          fill="#334", anchor="n", font=("Microsoft YaHei UI", -18, "bold"))
        elif self.error:
            c.create_text(W // 2, self.HEAD + 40, text=self.error[:120],
                          fill="#c0392b", anchor="n", width=W - 80,
                          font=("Microsoft YaHei UI", -15))
        elif self.detail and len(self._pts_px) < 2:
            c.create_text(W // 2, self.HEAD + 40, text="这次行程只有 1 个轨迹点",
                          fill="#334", anchor="n", font=("Microsoft YaHei UI", -16))

        # 悬停气泡：时间 / 时速 / 电压（时间与电压均为推算值）
        if self._hover is not None and self._hover[0] < len(self._segs):
            idx, frac = self._hover
            x1, y1, x2, y2, seg_speed = self._segs[idx]
            tx, ty = x1 + (x2 - x1) * frac, self.HEAD + y1 + (y2 - y1) * frac
            c.create_oval(tx - 6, ty - 6, tx + 6, ty + 6,
                          fill=speed_color(seg_speed), outline="#ffffff", width=2)
            pts = self.detail.points if self.detail else []
            p1 = pts[idx] if idx < len(pts) else None
            p2 = pts[idx + 1] if idx + 1 < len(pts) else p1

            def lerp(a, b):
                if a is None:
                    return b
                if b is None:
                    return a
                return a + (b - a) * frac

            speed_v = lerp(p1.speed if p1 else None, p2.speed if p2 else None)
            if speed_v is None:
                speed_v = seg_speed
            t_off = lerp(p1.t_offset if p1 else None, p2.t_offset if p2 else None)
            volt = lerp(p1.voltage if p1 else None, p2.voltage if p2 else None)
            pct = lerp(p1.pct if p1 else None, p2.pct if p2 else None)

            if self.detail and self.detail.start_ts is not None and t_off is not None:
                try:
                    stamp = self.detail.start_ts + t_off
                    time_text = datetime.fromtimestamp(stamp).strftime("%H:%M:%S")
                except Exception:
                    time_text = "--:--:--"
            else:
                time_text = "--:--:--"

            lines = [f"{time_text}（推算）"]
            second = f"时速 {speed_v:.1f} km/h"
            if volt is not None:
                second += f"  ·  电压 ≈{volt:.1f} V"
            lines.append(second)
            if pct is not None:
                lines.append(f"电量 {pct:.1f}%  ·  电压按电量曲线估算")

            bw, bh = 250, 24 + 20 * len(lines)
            bx = max(6, min(W - bw - 6, tx - bw / 2))
            by = ty - bh - 20
            if by < self.HEAD + 6:
                by = ty + 20
            draw_round_rect(c, bx, by, bx + bw, by + bh, 10, "#141418")
            for j, text in enumerate(lines):
                c.create_text(bx + 12, by + 10 + j * 20, text=text,
                              fill=self.TEXT if j == 0 else self.SUB, anchor="nw",
                              font=("Microsoft YaHei UI",
                                    -14 if j == 0 else -12,
                                    "bold" if j == 0 else "normal"))

        self._draw_head(c)
        self._draw_legend(c)

    def _draw_head(self, c: tk.Canvas) -> None:
        W = self.W
        c.create_rectangle(0, 0, W, self.HEAD, fill=self.BG, outline="")
        t = self.trip
        c.create_text(self.PAD, 15, text=f"{t.day_key} {t.time_text} 的骑行轨迹",
                      fill=self.TEXT, anchor="nw", font=("Microsoft YaHei UI", -21, "bold"))
        bits = []
        if t.km is not None:
            bits.append(f"{t.km:.2f} km")
        bits.append(t.duration_text())
        if t.top_speed is not None:
            bits.append(f"最高 {t.top_speed:.1f} km/h")
        if t.used_pct is not None:
            bits.append(f"耗电 {t.used_pct:.1f}%")
        sub = " · ".join(bits)
        if self.detail is not None:
            lo, hi = self.detail.speed_range
            sub += f" · 轨迹 {len(self.detail.points)} 点（{lo:.0f}~{hi:.0f} km/h）"
        c.create_text(self.PAD, 50, text=sub, fill=self.SUB, anchor="nw",
                      font=("Microsoft YaHei UI", -13))
        c.create_line(self.PAD, self.HEAD - 2, W - self.PAD, self.HEAD - 2, fill=self.LINE)

        cx, cy, r = W - self.PAD - 6, 32, 13
        self._close_box = (cx, cy, r + 4)
        c.create_oval(cx - r, cy - r, cx + r, cy + r, outline=self.LINE, width=1)
        c.create_line(cx - 5, cy - 5, cx + 5, cy + 5, fill=self.SUB, width=2)
        c.create_line(cx - 5, cy + 5, cx + 5, cy - 5, fill=self.SUB, width=2)

    def _draw_legend(self, c: tk.Canvas) -> None:
        y0 = self.H - self.LEGEND
        c.create_rectangle(0, y0, self.W, self.H, fill=self.BG, outline="")
        c.create_line(self.PAD, y0, self.W - self.PAD, y0, fill=self.LINE)
        x0, bar_w, bar_h = self.PAD, 220, 12
        by = y0 + 16
        for i in range(bar_w):
            c.create_line(x0 + i, by, x0 + i, by + bar_h, fill=speed_color(i / bar_w * 45))
        for label, frac in (("0", 0.0), ("10", 10 / 45), ("20", 20 / 45),
                            ("30", 30 / 45), ("45+", 1.0)):
            lx = x0 + frac * bar_w
            c.create_text(lx, by + bar_h + 3, text=label, fill=self.DIM,
                          anchor="n" if frac < 0.1 else ("ne" if frac >= 1 else "n"),
                          font=("Microsoft YaHei UI", -11))
        c.create_text(self.W - self.PAD, y0 + 18, text="鼠标移到轨迹上看时间 / 时速 / 电压",
                      fill=self.SUB, anchor="ne", font=("Microsoft YaHei UI", -13))
        c.create_text(self.W - self.PAD, y0 + 35, text="蓝 → 青 → 绿 → 黄 → 红：由慢到快",
                      fill=self.DIM, anchor="ne", font=("Microsoft YaHei UI", -11))

    # ---- 交互 ----

    def _clear_hover(self) -> None:
        if self._hover is not None:
            self._hover = None
            self.draw()

    def _on_motion(self, evt) -> None:
        if not self._segs:
            return
        mx, my = evt.x, evt.y - self.HEAD
        best, best_t, best_d = None, 0.0, 14.0
        for i, (x1, y1, x2, y2, _v) in enumerate(self._segs):
            d, t = project_on_segment(mx, my, x1, y1, x2, y2)
            if d < best_d:
                best, best_t, best_d = i, t, d
        new_hover = None if best is None else (best, best_t)
        if new_hover != self._hover:
            self._hover = new_hover
            self.draw()

    def _on_click(self, evt) -> None:
        cx, cy, r = self._close_box
        if (evt.x - cx) ** 2 + (evt.y - cy) ** 2 <= r * r:
            self.destroy()


class TrayIcon:
    """右下角通知区域的程序图标（系统托盘）。

    为什么必须要有：卡片是 overrideredirect 的无边框窗口，Windows 不会把它
    注册进任务栏，Alt+Tab 也翻不到；程序又用 pythonw 启动没有控制台。
    没有托盘图标时，程序跑起来就只剩屏幕右上角那一小块，既找不到入口，
    也没有正常的退出途径。

    线程模型（关键）：pystray 在自己的线程里跑 Win32 消息循环，
    回调里绝不能直接碰 tkinter（会抛 "main thread is not in main loop"
    或干脆卡死），一律用 app.post() 投递回主线程。
    """

    def __init__(self, app: "App"):
        self.app = app
        self.icon = None
        self._image = None
        self._started = False

    # ---- 生命周期 ----

    def start(self) -> None:
        try:
            import pystray
        except Exception as exc:
            log(f"托盘图标不可用（未安装 pystray）：{exc}")
            return
        try:
            self._image = self._load_image()
            menu = pystray.Menu(
                pystray.MenuItem("显示 / 隐藏卡片", self._ui(self.app.toggle_card), default=True),
                pystray.MenuItem("打开完整界面", self._ui(self.app.open_full)),
                pystray.MenuItem("近期行程", self._ui(self.app.show_trips)),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("立即刷新", self._ui(self.app.refresh_card_now)),
                pystray.MenuItem("后台日志", self._ui(self.app.open_log_window)),
                pystray.MenuItem("重新登录", self._ui(self.app.show_login_from_card)),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("退出", self._ui(self.app.quit_app)),
            )
            self.icon = pystray.Icon("ninebot_monitor", self._image, APP_TITLE, menu)
            self.icon.run_detached()
            self._started = True
            log("托盘图标已启动")
        except Exception as exc:
            log(f"托盘图标启动失败：{exc}")
            self.icon = None

    def stop(self) -> None:
        icon, self.icon = self.icon, None
        self._started = False
        if icon is None:
            return
        try:
            icon.stop()
            log("托盘图标已关闭")
        except Exception as exc:
            log(f"托盘图标关闭失败：{exc}")

    # ---- 对外 ----

    def set_title(self, text: str) -> None:
        """鼠标悬停在托盘图标上时显示的提示文字（顺带把电量摆出来）。"""
        if self.icon is None or not self._started:
            return
        try:
            self.icon.title = text
        except Exception:
            pass

    # ---- 内部 ----

    def _ui(self, fn):
        """把回调包一层：pystray 线程 -> 主线程。

        pystray 调用时可能传 (icon,) 或 (icon, item)，这里用 *args 全接住。
        """

        def wrapped(*_args):
            self.app.post(fn)

        return wrapped

    def _load_image(self):
        from PIL import Image

        if os.path.exists(ICON_PATH):
            return Image.open(ICON_PATH)
        # 图标文件丢了也别让托盘消失，现场画一个
        from PIL import ImageDraw

        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([0, 0, 63, 63], radius=15, fill=(30, 30, 38, 255),
                            outline=(72, 72, 86, 255))
        d.rounded_rectangle([18, 14, 46, 52], radius=9, outline=(52, 208, 88, 255), width=4)
        d.rounded_rectangle([24, 32, 40, 46], radius=3, fill=(52, 208, 88, 255))
        log(f"图标文件缺失，使用内置图标：{ICON_PATH}")
        return img


class App:
    """应用外壳：登录视图 / 主视图切换 + 后端持有。

    工作线程不得直接调用 tkinter 方法，统一通过 post() 投递到主线程执行。
    """

    def __init__(self, demo: bool):
        if tk is None:
            raise SystemExit("缺少 tkinter，请安装 Python 的 Tk 支持（Windows 官方安装包默认包含）")
        self.demo = demo
        ensure_dirs()
        self.config = load_app_config()
        self.backend = NinebotBackend(demo=demo)
        self._q: "queue.Queue" = queue.Queue()
        self.root = tk.Tk()
        self.root.title(APP_TITLE)
        # 完整界面 / 登录页在任务栏用同一个图标（卡片是无边框窗口，不走任务栏）
        try:
            if os.path.exists(ICON_PATH):
                self.root.iconbitmap(default=ICON_PATH)
        except Exception as exc:
            log(f"设置窗口图标失败：{exc}")
        self.root.geometry("1100x730")
        self.root.minsize(900, 660)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        try:
            self.root.call("tk", "scaling", 1.2)
        except Exception:
            pass
        self.frame: ttk.Frame | None = None
        self._logwin: LogWindow | None = None
        self.card: DesktopCard | None = None
        self.tray: TrayIcon | None = None
        log(f"===== 程序启动 demo={demo} python={sys.version.split()[0]} =====")
        log(f"日志文件: {LOG_PATH}")
        self.root.withdraw()  # 先隐藏，由 start() 决定显示卡片还是登录页
        self.root.after(80, self._pump)

    def start(self) -> None:
        """决定首屏：已登录 -> 桌面卡片；未登录 -> 登录窗口。"""
        # 托盘图标先起来：卡片模式下它是唯一的常规入口
        self.tray = TrayIcon(self)
        self.tray.start()
        if self.demo:
            self.root.deiconify()
            self.enter_main()
            return
        if self.backend.has_token():
            log("检测到已保存的登录凭证，直接显示桌面卡片")
            self.show_card()
            return
        self.root.deiconify()
        self._show_login()

    # ---- 线程安全调度 ----

    def post(self, fn) -> None:
        """把回调投递到主线程执行（工作线程唯一入口）。"""
        self._q.put(fn)

    def _pump(self) -> None:
        try:
            while True:
                try:
                    fn = self._q.get_nowait()
                except queue.Empty:
                    break
                try:
                    fn()
                except Exception as exc:
                    log(f"回调执行出错: {exc}")
        finally:
            self.root.after(80, self._pump)

    # ---- 视图切换 ----

    def _clear(self) -> None:
        if self.frame is not None:
            self.frame.destroy()
            self.frame = None

    def _show_login(self) -> None:
        self._clear()
        self.frame = LoginFrame(self.root, self)
        self.frame.pack(fill="both", expand=True)

    def enter_main(self) -> None:
        self._clear()
        self.frame = MonitorFrame(self.root, self)
        self.frame.pack(fill="both", expand=True)
        self.frame.load_vehicles()

    # ---- 桌面卡片模式 ----

    def on_logged_in(self) -> None:
        """登录成功后进入桌面卡片模式。"""
        self.show_card()

    def show_card(self) -> None:
        self._clear()
        self.root.withdraw()
        if self.card is not None:
            try:
                self.card.destroy()
            except Exception:
                pass
            self.card = None
        try:
            self.card = DesktopCard(self)
        except Exception as exc:
            # 卡片创建失败就退回完整窗口，不要让程序"凭空消失"
            log(f"桌面卡片创建失败，改用完整窗口: {exc}")
            self.root.deiconify()
            self.enter_main()
            return
        log("已切换到桌面卡片模式")

    def maybe_start_card(self) -> None:
        """启动时如果已有登录凭证，直接进卡片，不再让用户看到登录页。"""
        if self.demo:
            return
        if self.backend.has_token():
            log("检测到已保存的登录凭证，直接显示桌面卡片")
            self.show_card()

    # ---- 托盘入口 ----

    def hide_card(self) -> None:
        """把卡片收起来（从托盘菜单或托盘图标切回）。"""
        card, self.card = self.card, None
        if card is None:
            return
        if card.panel is not None:
            try:
                card.close_panel()
            except Exception:
                pass
        try:
            card.destroy()   # destroy 里会记住位置，下次原地重建
            log("卡片已隐藏（可从托盘图标恢复）")
        except Exception as exc:
            log(f"隐藏卡片失败：{exc}")

    def toggle_card(self) -> None:
        if self.card is not None:
            self.hide_card()
            return
        if self.demo or self.backend.has_token():
            self.show_card()
        else:
            self.root.deiconify()
            self.root.lift()
            self._show_login()

    def show_trips(self) -> None:
        """托盘「近期行程」：确保卡片在，然后拉出行程浮窗。"""
        if self.card is None:
            if not (self.demo or self.backend.has_token()):
                self.toggle_card()
                return
            self.show_card()
        if self.card is not None and self.card.panel is None:
            self.card.open_panel()

    def refresh_card_now(self) -> None:
        if self.card is not None:
            log("托盘菜单：立即刷新")
            self.card.refresh()

    def update_tray_title(self, text: str) -> None:
        if self.tray is not None:
            self.tray.set_title(text)

    def open_full(self) -> None:
        """打开完整界面（地图 / 电池详情 / 全部数据）。"""
        if self.card is not None and self.card.panel is not None:
            self.card.close_panel()  # 别让行程浮窗飘在完整界面上面
        self.root.deiconify()
        self.root.lift()
        self.root.protocol("WM_DELETE_WINDOW", self._hide_full)
        self.enter_main()

    def _hide_full(self) -> None:
        self._clear()
        self.root.withdraw()

    def show_login_from_card(self) -> None:
        if self.card is not None:
            try:
                self.card.destroy()
            except Exception:
                pass
            self.card = None
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.deiconify()
        self.root.lift()
        self._show_login()

    def quit_app(self) -> None:
        self._on_close()

    def force_relogin(self) -> None:
        messagebox.showwarning(APP_TITLE, "登录已失效，请重新登录。")
        self.show_login_from_card()

    def open_log_window(self) -> None:
        win = getattr(self, "_logwin", None)
        try:
            if win is not None and win.win.winfo_exists():
                win.win.lift()
                win.win.focus_force()
                return
        except Exception:
            pass
        self._logwin = LogWindow(self)

    def logout(self) -> None:
        if not messagebox.askyesno(APP_TITLE, "确定退出登录？"):
            return
        try:
            self.backend.logout()
        except Exception as exc:
            log(f"退出登录失败: {exc}")
        self.show_login_from_card()

    def _on_close(self) -> None:
        try:
            if self.tray is not None:
                self.tray.stop()   # 不 stop 会在通知区域留个点不动的死图标
                self.tray = None
            if self.card is not None:
                try:
                    self.card.destroy()
                except Exception:
                    pass
                self.card = None
            self.backend.stop()
        finally:
            self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def _enable_dpi_awareness() -> None:
    """必须在创建任何窗口之前调用，否则 Windows 会把窗口按缩放比例放大，
    导致按像素计算的卡片尺寸/位置全部失准（卡片会被推到屏幕外）。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor DPI aware
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def main() -> None:
    ensure_dirs()
    _enable_dpi_awareness()
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument("--demo", action="store_true", help="演示模式（无需账号）")
    parser.add_argument("--full", action="store_true", help="以完整窗口启动（不用桌面卡片）")
    args = parser.parse_args()
    cleaned = _cleanup_orphan_serves()
    if cleaned:
        log(f"启动清理: 已结束上一轮遗留的 {cleaned} 个 ninecli 后台服务")
    app = App(demo=args.demo)
    if args.full:
        app.root.deiconify()
        app.enter_main()
    else:
        app.start()
    app.run()


if __name__ == "__main__":
    main()
