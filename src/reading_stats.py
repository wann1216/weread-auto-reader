#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""阅读时长统计（只统计当天）。

按自然日累计「真正在自动阅读」的秒数，数据落盘成一个 JSON，
主程序每次状态轮询时喂一次 tick()。

设计要点：
- 只统计 running 状态的时间，暂停/停止/时段外都不计。
- 单次 tick 有时长上限：宿主轮询是 2 秒一次，但机器休眠/挂起后
  两次轮询之间可能隔几小时，直接累加会把睡眠时间也算成阅读时间。
- 按本地日期切分，跨零点自动落到新的一天。
- 写入用临时文件 + os.replace，避免断电写坏。
"""
import json
import os
import time

# 单次 tick 最多认这么多秒。正常轮询 2 秒一次，留足余量也不至于把
# 休眠/卡顿的时长算进去。
MAX_TICK_SECONDS = 30

# 一天超过这个秒数就认为数据异常（不可能读满 20 小时），做保护性截断。
MAX_DAY_SECONDS = 20 * 3600

VERSION = 1


def today_str(now=None):
    """本地日期 YYYY-MM-DD。"""
    t = time.localtime(now if now is not None else time.time())
    return "%04d-%02d-%02d" % (t.tm_year, t.tm_mon, t.tm_mday)


def fmt_duration(seconds):
    """把秒数说成人话：不到 1 分钟、X 分钟、X 小时 Y 分钟。"""
    seconds = int(seconds or 0)
    if seconds < 60:
        return "不到 1 分钟"
    minutes = seconds // 60
    if minutes < 60:
        return "%d 分钟" % minutes
    hours, minutes = divmod(minutes, 60)
    if minutes == 0:
        return "%d 小时" % hours
    return "%d 小时 %d 分钟" % (hours, minutes)


class ReadingStats:
    """阅读时长统计。线程不安全，但本程序只在 GTK 主线程用。"""

    def __init__(self, path, now=None):
        self.path = path
        self.data = self._load()
        self._last_mono = None
        self._dirty = False

    # ---------- 落盘 ----------
    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict):
                raise ValueError("not a dict")
            days = d.get("days")
            if not isinstance(days, dict):
                days = {}
            # 逐天清洗，坏数据直接丢，别让一条脏记录毁掉整个统计
            clean = {}
            for k, v in days.items():
                if not isinstance(k, str) or len(k) != 10:
                    continue
                if not isinstance(v, dict):
                    continue
                try:
                    sec = max(0, min(int(v.get("sec", 0)), MAX_DAY_SECONDS))
                except (TypeError, ValueError):
                    continue
                clean[k] = {"sec": sec}
            return {"version": VERSION, "days": clean}
        except Exception:
            return {"version": VERSION, "days": {}}

    def save(self, force=False):
        if not self._dirty and not force:
            return True
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
            self._dirty = False
            return True
        except Exception as e:
            print("[STATS] 保存失败:", e, flush=True)
            return False

    # ---------- 累计 ----------
    def tick(self, active, now=None):
        """喂一次状态。active 为真的时长才计入。

        返回本次累计的秒数（0 表示没计）。
        """
        try:
            mono = time.monotonic()
        except Exception:
            mono = None

        if not active:
            # 停下来就把基准清掉，恢复阅读时不会把停顿算进去
            self._last_mono = None
            return 0

        delta_sec = 0.0
        if mono is not None and self._last_mono is not None:
            delta_sec = mono - self._last_mono
            if delta_sec < 0:
                delta_sec = 0.0        # 时钟回拨
            if delta_sec > MAX_TICK_SECONDS:
                delta_sec = 0.0        # 休眠/长卡顿，不算
        self._last_mono = mono

        if delta_sec <= 0:
            return 0

        day = today_str(now)
        days = self.data.setdefault("days", {})
        rec = days.setdefault(day, {"sec": 0})
        rec["sec"] = min(MAX_DAY_SECONDS, rec.get("sec", 0) + int(round(delta_sec)))
        self._dirty = True
        return int(round(delta_sec))

    # ---------- 读取 ----------
    def day_seconds(self, day=None):
        day = day or today_str()
        return int(self.data.get("days", {}).get(day, {}).get("sec", 0))

    def today_text(self):
        return fmt_duration(self.day_seconds())

    def week_seconds(self, now=None):
        """返回 (本周每天秒数[7], 今天是本周第几天 0=周一)。

        以周一为一周起点（与微信读书的「本周」一致）。
        未来几天返回 0，调用方自己决定要不要画。
        """
        try:
            import datetime
            t = time.localtime(now if now is not None else time.time())
            d = datetime.date(t.tm_year, t.tm_mon, t.tm_mday)
            monday = d - datetime.timedelta(days=d.weekday())
            days = self.data.get("days", {})
            out = []
            for i in range(7):
                key = (monday + datetime.timedelta(days=i)).strftime("%Y-%m-%d")
                rec = days.get(key) or {}
                try:
                    out.append(max(0, int(rec.get("sec", 0))))
                except (TypeError, ValueError):
                    out.append(0)
            return out, d.weekday()
        except Exception:
            return [0] * 7, 0

    def reset(self):
        self.data = {"version": VERSION, "days": {}}
        self._dirty = True
        return self.save(force=True)
