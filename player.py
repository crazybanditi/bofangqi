# -*- coding: utf-8 -*-
"""
多画面监控视频播放器
====================
功能：
  1. 布局切换：1 / 2 / 4 / 8 画面
  2. 每个画面可独立加载视频文件，独立播放/暂停/拖动进度
  3. 统一时间线模式：为每个视频设置"起始时间"（自动读取文件名/修改时间），
     多路视频按同一全局时钟同步播放（时间未到的画面显示"未开始"）
  4. 快进/慢放：0.25x ~ 8x 变速播放
  5. 截图：保存当前画面或全部画面到 screenshots 目录
  6. 标记录制起点：一键记录当前播放位置（含绝对时间），标记列表可查看、
     可跳转、可导出 CSV，方便后续剪辑取证

技术：PySide6 (Qt6) + OpenCV 解码，支持 mp4/avi/mkv/mov/flv/ts/h264 等主流格式
注意：OpenCV 不解码音频，监控视频通常无音轨；如需声音需换 FFmpeg 方案
"""

import os
import re
import sys
import csv
import time
from datetime import datetime, timedelta

import cv2
import numpy as np
from PySide6.QtCore import Qt, QTimer, QSize, QUrl
from PySide6.QtGui import QImage, QPixmap, QAction, QKeySequence, QFont
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel, QFrame, QVBoxLayout,
    QHBoxLayout, QGridLayout, QFileDialog, QPushButton, QComboBox, QSlider,
    QMessageBox, QTableWidget, QTableWidgetItem, QDialog, QSplitter,
    QStyle, QGroupBox, QDoubleSpinBox, QDateTimeEdit, QSizePolicy, QMenu,
    QToolBar, QStatusBar, QInputDialog, QCheckBox,
)
try:
    from PySide6.QtMultimedia import QMediaPlayer, QAudioOutput
    AUDIO_AVAILABLE = True
except Exception:
    AUDIO_AVAILABLE = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SHOT_DIR = os.path.join(BASE_DIR, "screenshots")
MARK_DIR = os.path.join(BASE_DIR, "marks")
os.makedirs(SHOT_DIR, exist_ok=True)
os.makedirs(MARK_DIR, exist_ok=True)

VIDEO_EXTS = (".mp4", ".avi", ".mkv", ".mov", ".flv", ".ts", ".h264", ".264", ".dav", ".wmv", ".mpg", ".mpeg")

# 常见监控文件名中的时间模式，例如 20260101120000 / 2026-01-01_12-00-00
TIME_PATTERNS = [
    re.compile(r"(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})[-_. T]?(\d{2})[-_.]?(\d{2})[-_.]?(\d{2})"),
    re.compile(r"(20\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})"),
]


def guess_start_time(path):
    """从文件名猜测视频起始时间，失败则用文件修改时间"""
    name = os.path.basename(path)
    for pat in TIME_PATTERNS:
        m = pat.search(name)
        if m:
            try:
                y, mo, d, h, mi, s = (int(x) for x in m.groups())
                return datetime(y, mo, d, h, mi, s)
            except ValueError:
                pass
    try:
        return datetime.fromtimestamp(os.path.getmtime(path))
    except OSError:
        return datetime.now()


def fmt_ms(ms):
    """毫秒 -> HH:MM:SS.mmm"""
    if ms < 0:
        ms = 0
    total_s = int(ms // 1000)
    return "%02d:%02d:%02d.%03d" % (total_s // 3600, (total_s % 3600) // 60, total_s % 60, ms % 1000)


class AudioEngine:
    """全局唯一音频引擎：同一时刻只播放"声音跟随画面"的声音（Qt6 API）"""

    def __init__(self):
        self.player = None
        self._cur_path = None
        self._pending_pos = None
        if not AUDIO_AVAILABLE:
            return
        self.player = QMediaPlayer()
        self.audio_out = QAudioOutput()
        self.audio_out.setVolume(1.0)
        self.player.setAudioOutput(self.audio_out)
        self.player.mediaStatusChanged.connect(self._on_media_status)

    def set_volume(self, v):
        if self.player:
            self.audio_out.setVolume(float(max(0.0, min(v, 1.0))))

    def apply(self, path, pos_ms, rate, playing):
        if not self.player:
            return
        if path is None:
            self.player.stop()
            self._cur_path = None
            return
        if self._cur_path != path:
            self._cur_path = path
            self._pending_pos = int(pos_ms)
            self.player.setSource(QUrl.fromLocalFile(path))
        else:
            self.player.setPosition(int(pos_ms))
            self._pending_pos = None
        self.player.setPlaybackRate(float(rate))
        if playing:
            self.player.play()
        else:
            self.player.pause()

    def silence(self):
        if self.player:
            self.player.pause()

    def position(self):
        return self.player.position() if self.player else 0

    def is_playing(self):
        if not self.player:
            return False
        return self.player.playbackState() == QMediaPlayer.PlayingState

    def _on_media_status(self, st):
        if st == QMediaPlayer.LoadedMedia and self._pending_pos is not None:
            self.player.setPosition(self._pending_pos)
            self._pending_pos = None


class VideoPane(QFrame):
    """单个视频画面"""

    POSITION_CHANGED = 0  # 占位

    def __init__(self, index, main_win):
        super().__init__()
        self.index = index
        self.main_win = main_win
        self.setFrameShape(QFrame.StyledPanel)
        self.setMinimumSize(160, 120)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        self.cap = None            # cv2.VideoCapture
        self.path = None
        self.fps = 25.0
        self.frame_count = 0
        self.duration_ms = 0
        self.pos_ms = 0            # 当前播放位置（相对视频开头）
        self.playing = False
        self.start_dt = None       # 该视频对应的绝对起始时间（时间线同步用）
        self.last_frame = None     # 最后一帧（截图用）
        self._last_render_frame_idx = -1
        self._file_mtime = None
        self._in_window = True    # 同步模式下该画面是否处于"已开始未播完"窗口（发声用）

        self._build_ui()

    # ---------- UI ----------
    def _build_ui(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(2, 2, 2, 2)
        lay.setSpacing(2)

        self.video_label = QLabel("画面 %d\n\n双击加载视频\n或右键菜单操作" % (self.index + 1))
        self.video_label.setAlignment(Qt.AlignCenter)
        self.video_label.setStyleSheet(
            "background:#000;color:#666;font-size:14px;border:none;")
        self.video_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        lay.addWidget(self.video_label, 1)

        bottom = QHBoxLayout()
        bottom.setSpacing(4)

        self.play_btn = QPushButton()
        self.play_btn.setIcon(self.style().standardIcon(QStyle.SP_MediaPlay))
        self.play_btn.setFixedSize(28, 24)
        self.play_btn.setToolTip("播放/暂停（本画面）")
        self.play_btn.clicked.connect(self.toggle_play)
        bottom.addWidget(self.play_btn)

        self.slider = QSlider(Qt.Horizontal)
        self.slider.setRange(0, 1000)
        self.slider.sliderPressed.connect(self._on_slider_press)
        self.slider.sliderReleased.connect(self._on_slider_release)
        self.slider.sliderMoved.connect(self._on_slider_moved)
        bottom.addWidget(self.slider, 1)

        self.pos_label = QLabel("00:00:00.000")
        pf = QFont("Consolas")
        pf.setPointSize(8)
        self.pos_label.setFont(pf)
        bottom.addWidget(self.pos_label)

        lay.addLayout(bottom)

        self.menu = QMenu(self)
        act_open = QAction("加载视频...", self)
        act_open.triggered.connect(self.choose_file)
        self.menu.addAction(act_open)
        act_time = QAction("设置起始时间(时间线)...", self)
        act_time.triggered.connect(self.set_start_time)
        self.menu.addAction(act_time)
        self.menu.addSeparator()
        act_shot = QAction("截图本画面", self)
        act_shot.triggered.connect(self.screenshot)
        self.menu.addAction(act_shot)
        act_mark = QAction("标记录制起点(本画面)", self)
        act_mark.triggered.connect(self.mark_start)
        self.menu.addAction(act_mark)
        self.menu.addSeparator()
        act_close = QAction("关闭/清空本画面", self)
        act_close.triggered.connect(self.close_video)
        self.menu.addAction(act_close)

    # ---------- 文件加载 ----------
    def choose_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择视频文件 - 画面 %d" % (self.index + 1), BASE_DIR,
            "视频文件 (%s);;所有文件 (*.*)" % " ".join("*" + e for e in VIDEO_EXTS))
        if path:
            self.open_video(path)

    def open_video(self, path):
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            QMessageBox.warning(self, "打开失败",
                                "无法解码该视频：\n%s\n\n请确认文件完整、编码受支持\n"
                                "(H.264/H.265 mp4/avi/mkv/ts 等)" % path)
            return
        self.close_video(silent=True)
        self.cap = cap
        self.path = path
        self.fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        if self.fps <= 0 or self.fps > 240:
            self.fps = 25.0
        self.frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        self.duration_ms = int(self.frame_count / self.fps * 1000)
        self.pos_ms = 0
        self._last_render_frame_idx = -1
        self.start_dt = guess_start_time(path)
        self.playing = False
        self._update_play_icon()
        self.slider.blockSignals(True)
        self.slider.setRange(0, max(self.duration_ms, 1))
        self.slider.blockSignals(False)
        self._render_frame_at(0)
        self._update_pos_label()
        self.main_win.statusBar().showMessage(
            "画面 %d 已加载: %s | 分辨率 %dx%d | 时长 %s | 起始时间 %s" % (
                self.index + 1, os.path.basename(path),
                int(self.cap.get(cv2.CAP_PROP_FRAME_WIDTH)),
                int(self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT)),
                fmt_ms(self.duration_ms), self.start_dt.strftime("%Y-%m-%d %H:%M:%S")), 8000)
        self._in_window = True
        self.main_win.update_audio()

    def close_video(self, silent=False):
        if self.cap is not None:
            self.cap.release()
            self.cap = None
        self.path = None
        self.last_frame = None
        self.playing = False
        self.pos_ms = 0
        self.start_dt = None
        self._update_play_icon()
        self.video_label.setText("画面 %d\n\n双击加载视频\n或右键菜单操作" % (self.index + 1))
        self.video_label.setPixmap(QPixmap())
        self.slider.blockSignals(True)
        self.slider.setRange(0, 1000)
        self.slider.setValue(0)
        self.slider.blockSignals(False)
        self.pos_label.setText("00:00:00.000")
        self._in_window = True
        self.main_win.update_audio()
        if not silent:
            self.main_win.refresh_global_controls()

    def set_start_time(self):
        if self.start_dt is None:
            self.start_dt = datetime.now()
        dlg = QDateTimeEdit(self.start_dt)
        dlg.setDisplayFormat("yyyy-MM-dd HH:mm:ss")
        dlg.setCalendarPopup(True)
        from PySide6.QtWidgets import QDialog as _D, QVBoxLayout as _V, QDialogButtonBox as _B
        d = _D(self)
        d.setWindowTitle("画面 %d - 设置视频起始时间(绝对时间)" % (self.index + 1))
        v = _V(d)
        tip = QLabel("该时间为视频 00:00:00 对应的现实时间。\n用于多路视频统一时间线同步播放。")
        v.addWidget(tip)
        v.addWidget(dlg)
        bb = _B(_B.Ok | _B.Cancel)
        bb.accepted.connect(d.accept)
        bb.rejected.connect(d.reject)
        v.addWidget(bb)
        if d.exec() == _D.Accepted:
            self.start_dt = dlg.dateTime().toPython()
            self.main_win.refresh_global_controls()

    # ---------- 播放控制 ----------
    def toggle_play(self):
        if self.cap is None:
            self.choose_file()
            return
        if self.main_win.sync_mode.isChecked():
            self.main_win.toggle_global_play()
            return
        self.playing = not self.playing
        self._update_play_icon()
        self.main_win.update_audio()

    def set_playing(self, on):
        if self.cap is not None:
            self.playing = on
            self._update_play_icon()
            self.main_win.update_audio()

    def _update_play_icon(self):
        icon = QStyle.SP_MediaPause if self.playing else QStyle.SP_MediaPlay
        self.play_btn.setIcon(self.style().standardIcon(icon))

    def seek_ms(self, ms):
        if self.cap is None:
            return
        ms = max(0, min(ms, self.duration_ms))
        self.pos_ms = int(ms)
        target = int(ms / 1000.0 * self.fps)
        self.cap.set(cv2.CAP_PROP_POS_FRAMES, target)
        self._last_render_frame_idx = target - 1
        self._render_frame_at(target)
        self._update_pos_label()
        self._in_window = True
        self.main_win.update_audio()

    # ---------- 进度条 ----------
    def _on_slider_press(self):
        self._slider_drag = True

    def _on_slider_moved(self, val):
        if self.cap is not None:
            self.pos_label.setText(fmt_ms(val))

    def _on_slider_release(self):
        self._slider_drag = False
        if self.cap is not None and not self.main_win.sync_mode.isChecked():
            self.seek_ms(self.slider.value())

    def _update_pos_label(self):
        self.pos_label.setText(fmt_ms(self.pos_ms))
        if not getattr(self, "_slider_drag", False):
            self.slider.blockSignals(True)
            self.slider.setValue(int(self.pos_ms))
            self.slider.blockSignals(False)

    # ---------- 帧解码与渲染 ----------
    def _read_frame(self, target_idx):
        """顺序读取到 target_idx；跳跃过大时直接 seek"""
        cur = self._last_render_frame_idx
        if target_idx <= cur or target_idx - cur > 60:
            self.cap.set(cv2.CAP_PROP_POS_FRAMES, target_idx)
            self._last_render_frame_idx = target_idx - 1
        while self._last_render_frame_idx < target_idx:
            ok, frame = self.cap.read()
            if not ok:
                # 到结尾：停止播放（独立模式）
                if self.playing and not self.main_win.sync_mode.isChecked():
                    self.playing = False
                    self._update_play_icon()
                return None
            self._last_render_frame_idx += 1
            self.last_frame = frame
        return self.last_frame

    def _render_frame_at(self, idx):
        frame = self._read_frame(idx)
        if frame is None:
            return
        self._draw(frame)

    def _draw(self, frame):
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        h, w, ch = rgb.shape
        img = QImage(rgb.data, w, h, ch * w, QImage.Format_RGB888)
        # 等比缩放铺满 label
        lw, lh = self.video_label.width(), self.video_label.height()
        if lw < 10 or lh < 10:
            lw, lh = 320, 240
        scale = min(lw / w, lh / h)
        img = img.scaled(int(w * scale), int(h * scale),
                         Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.video_label.setPixmap(QPixmap.fromImage(img))

    # ---------- 时钟驱动 ----------
    def tick(self, dt_ms, global_ms=None):
        """每帧由主时钟调用。
        global_ms 非 None 表示时间线同步模式：传入全局时钟(自最早起始时间的毫秒)"""
        if self.cap is None:
            return
        if global_ms is not None:
            # 全局时间 -> 本视频相对时间
            if self.start_dt is None:
                local_ms = global_ms
            else:
                offset = self.main_win.timeline_origin_ms(self.start_dt)
                local_ms = global_ms - offset
            if local_ms < 0:
                # 视频尚未开始
                self.video_label.setText("画面 %d\n未开始\n(开始于 T+%s)" % (
                    self.index + 1, fmt_ms(-local_ms)))
                self.video_label.setPixmap(QPixmap())
                self.last_frame = None
                self.playing = False
                self.pos_ms = 0
                self._in_window = False
                self._update_pos_label()
                return
            target_idx = int(local_ms / 1000.0 * self.fps)
            if target_idx >= self.frame_count > 0:
                self.video_label.setText("画面 %d\n已播完" % (self.index + 1))
                self.video_label.setPixmap(QPixmap())
                self.last_frame = None
                self.pos_ms = self.duration_ms
                self._in_window = False
                self._update_pos_label()
                return
            self.pos_ms = local_ms
            self._in_window = True
            self._render_frame_at(target_idx)
            self._update_pos_label()
        else:
            if not self.playing:
                return
            self.pos_ms += dt_ms * self.main_win.speed()
            self.pos_ms = min(self.pos_ms, self.duration_ms)
            target_idx = int(self.pos_ms / 1000.0 * self.fps)
            self._render_frame_at(target_idx)
            self._update_pos_label()
            if self.pos_ms >= self.duration_ms:
                self.playing = False
                self._update_play_icon()

    # ---------- 截图与标记 ----------
    def _shot_name(self, tag):
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
        base = os.path.splitext(os.path.basename(self.path))[0] if self.path else "empty"
        return os.path.join(SHOT_DIR, "画面%d_%s_%s_%s.png" % (self.index + 1, base, tag, ts))

    def screenshot(self):
        if self.last_frame is None:
            self.main_win.statusBar().showMessage("画面 %d 没有可截图的内容" % (self.index + 1), 3000)
            return None
        out = self._shot_name("截图")
        try:
            # imencode+tofile 方式，兼容含中文/特殊字符的 Windows 路径
            ok, buf = cv2.imencode(".png", self.last_frame)
            if ok:
                buf.tofile(out)
        except Exception as e:
            self.main_win.statusBar().showMessage("截图失败: %s" % e, 5000)
            return None
        if not os.path.exists(out):
            self.main_win.statusBar().showMessage("截图写入失败: %s" % out, 5000)
            return None
        self.main_win.statusBar().showMessage("已截图: %s" % out, 5000)
        return out

    def current_abs_time(self):
        """当前帧对应的绝对时间（若设置了起始时间）"""
        if self.start_dt is None:
            return None
        return self.start_dt + timedelta(milliseconds=self.pos_ms)

    def mark_start(self):
        if self.cap is None:
            self.main_win.statusBar().showMessage("画面 %d 未加载视频" % (self.index + 1), 3000)
            return
        note, ok = QInputDialog.getText(self, "标记录制起点",
                                        "备注(可选，如'报警发生/开始录制'):")
        if not ok:
            note = ""
        self.main_win.add_mark(self, note.strip())

    # ---------- 事件 ----------
    def mousePressEvent(self, event):
        # 左键点击任意画面：声音切换到该画面
        if event.button() == Qt.LeftButton:
            self.main_win.set_audio_pane(self)
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        self.choose_file()

    def contextMenuEvent(self, event):
        self.menu.exec(event.globalPos())

    def paintEvent(self, ev):
        super().paintEvent(ev)
        from PySide6.QtGui import QPainter, QPen, QColor
        pt = QPainter(self)
        # 发声画面：绿色边框 + 声音角标
        if self.main_win.audio_pane is self and self.cap is not None:
            pt.setPen(QPen(QColor("#2ecc71"), 3))
            pt.drawRect(self.rect().adjusted(1, 1, -2, -2))
            pt.setPen(QPen(QColor("#2ecc71")))
            f = pt.font()
            f.setPointSize(10)
            f.setBold(True)
            pt.setFont(f)
            pt.drawText(6, 20, "\U0001F50A 声音")
        # 点击选中：红色边框
        if self.main_win.active_pane is self:
            pt.setPen(QPen(QColor("#e74c3c"), 3))
            pt.drawRect(self.rect().adjusted(1, 1, -2, -2))
        pt.end()


class MarkDialog(QDialog):
    """标记列表：查看 / 跳转 / 导出 CSV"""

    def __init__(self, main_win):
        super().__init__(main_win)
        self.main_win = main_win
        self.setWindowTitle("录制起点标记列表")
        self.resize(860, 420)
        v = QVBoxLayout(self)
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(
            ["序号", "画面", "文件", "视频内位置", "绝对时间", "备注", "操作"])
        self.table.setColumnWidth(2, 220)
        self.table.setColumnWidth(4, 170)
        self.table.setColumnWidth(5, 180)
        self.table.setColumnWidth(6, 90)
        v.addWidget(self.table)
        h = QHBoxLayout()
        btn_csv = QPushButton("导出 CSV")
        btn_csv.clicked.connect(self.export_csv)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.accept)
        h.addWidget(btn_csv)
        h.addStretch(1)
        h.addWidget(btn_close)
        v.addLayout(h)
        self.reload()

    def reload(self):
        self.table.setRowCount(0)
        for i, m in enumerate(self.main_win.marks):
            r = self.table.rowCount()
            self.table.insertRow(r)
            vals = [str(i + 1), str(m["pane"] + 1), os.path.basename(m["file"]),
                    fmt_ms(m["pos_ms"]),
                    m["abs_time"].strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] if m["abs_time"] else "-",
                    m["note"]]
            for c, val in enumerate(vals):
                item = QTableWidgetItem(val)
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                self.table.setItem(r, c, item)
            btn = QPushButton("跳转")
            pane_idx, pos = m["pane"], m["pos_ms"]
            btn.clicked.connect(lambda _, p=pane_idx, ps=pos:
                                self.main_win.jump_to_mark(p, ps))
            self.table.setCellWidget(r, 6, btn)

    def export_csv(self):
        if not self.main_win.marks:
            QMessageBox.information(self, "提示", "暂无标记")
            return
        out = os.path.join(MARK_DIR, "marks_%s.csv" % datetime.now().strftime("%Y%m%d_%H%M%S"))
        with open(out, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["序号", "画面", "文件", "视频内位置(ms)", "视频内位置", "绝对时间", "备注"])
            for i, m in enumerate(self.main_win.marks):
                w.writerow([i + 1, m["pane"] + 1, m["file"], m["pos_ms"], fmt_ms(m["pos_ms"]),
                            m["abs_time"].strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] if m["abs_time"] else "",
                            m["note"]])
        QMessageBox.information(self, "导出成功", "已导出至:\n%s" % out)


class MainWindow(QMainWindow):
    LAYOUTS = {1: (1, 1), 2: (2, 1), 4: (2, 2), 8: (4, 2)}  # (cols, rows)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("多画面监控视频播放器 - PySide6 + OpenCV")
        self.resize(1280, 800)

        self.panes = []
        self.marks = []          # 录制起点标记
        self.active_pane = None
        self.global_playing = False
        self._clock_last = None
        self.global_ms = 0       # 同步模式全局时钟（自最早起始时间起的毫秒）
        self._origin_dt = None   # 时间线原点(最早起始时间)
        self._sync_base = {}     # pane -> 全局时钟偏移缓存
        self.audio = AudioEngine()      # 全局音频引擎
        self.audio_pane = None          # 当前发声画面（鼠标点击选择，默认第一个）
        self._audio_resync_at = 0.0     # 上次音频纠偏时间

        self._build_ui()

        # 主时钟 30ms
        self.timer = QTimer(self)
        self.timer.setInterval(30)
        self.timer.timeout.connect(self.on_tick)
        self.timer.start()

        self.statusBar().showMessage(
            "提示：双击画面加载视频 | 右键画面有更多操作 | 勾选'统一时间线'可多路同步播放", 10000)

    # ================= UI 构建 =================
    def _build_ui(self):
        # ---- 工具栏 ----
        tb = QToolBar("主工具栏")
        tb.setMovable(False)
        tb.setIconSize(QSize(18, 18))
        self.addToolBar(tb)

        def add_btn(text, tip, slot, icon=None):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(slot)
            tb.addWidget(b)
            return b

        add_btn("打开视频", "为当前选中画面加载视频", self.open_for_active,
                QStyle.SP_DialogOpenButton)
        add_btn("全部打开...", "批量选择多个视频按顺序填入画面", self.open_many)
        tb.addSeparator()

        # 布局选择
        tb.addWidget(QLabel(" 布局: "))
        self.layout_combo = QComboBox()
        for n in (1, 2, 4, 8):
            self.layout_combo.addItem("%d 画面" % n, n)
        self.layout_combo.setCurrentIndex(2)  # 默认 4 画面
        self.layout_combo.currentIndexChanged.connect(self.apply_layout)
        tb.addWidget(self.layout_combo)
        tb.addSeparator()

        self.btn_play = QPushButton(" 全局播放 ")
        self.btn_play.setToolTip("播放/暂停所有已加载画面（快捷键 空格）")
        self.btn_play.clicked.connect(self.toggle_global_play)
        tb.addWidget(self.btn_play)
        add_btn("停止", "全部停止并回到各视频开头/全局零点", self.stop_all)

        tb.addWidget(QLabel(" 倍速: "))
        self.speed_combo = QComboBox()
        for s in ("0.25", "0.5", "1.0", "2.0", "4.0", "8.0", "16.0"):
            self.speed_combo.addItem(s + "x", float(s))
        self.speed_combo.setCurrentIndex(2)
        self.speed_combo.currentIndexChanged.connect(lambda _: self.update_audio())
        tb.addWidget(self.speed_combo)
        tb.addSeparator()

        # 音量（作用于"声音跟随画面"）
        tb.addWidget(QLabel(" 音量: "))
        self.volume_slider = QSlider(Qt.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(80)
        self.volume_slider.setFixedWidth(90)
        self.volume_slider.setToolTip("当前发声画面的音量")
        self.volume_slider.valueChanged.connect(
            lambda v: self.audio.set_volume(v / 100.0))
        tb.addWidget(self.volume_slider)
        tb.addSeparator()

        add_btn("截图(选中画面)", "保存当前选中画面的帧", self.shot_active, QStyle.SP_DialogSaveButton)
        add_btn("截图(全部画面)", "保存所有画面的帧", self.shot_all)
        tb.addSeparator()

        add_btn("标记录制起点", "记录当前选中画面的播放位置", self.mark_active)
        add_btn("标记(全部画面)", "同时记录所有画面的当前位置", self.mark_all)
        add_btn("标记列表", "查看/跳转/导出标记", self.show_marks)

        # ---- 中央区域 ----
        central = QWidget()
        v = QVBoxLayout(central)
        v.setContentsMargins(4, 4, 4, 4)
        v.setSpacing(4)

        # 同步模式条
        sync_bar = QHBoxLayout()
        self.sync_mode = QCheckBox("统一时间线同步播放（按各画面视频的起始时间对齐）")
        f = self.sync_mode.font()
        f.setBold(True)
        self.sync_mode.setFont(f)
        self.sync_mode.toggled.connect(self.on_sync_toggled)
        sync_bar.addWidget(self.sync_mode)

        self.origin_label = QLabel("  时间线原点: -")
        sync_bar.addWidget(self.origin_label)
        sync_bar.addStretch(1)

        sync_bar.addWidget(QLabel("全局时间:"))
        self.global_time_label = QLabel("00:00:00.000")
        pf = QFont("Consolas")
        self.global_time_label.setFont(pf)
        sync_bar.addWidget(self.global_time_label)
        v.addLayout(sync_bar)

        # 全局进度条（同步模式下可拖动）
        self.global_slider = QSlider(Qt.Horizontal)
        self.global_slider.setRange(0, 1000)
        self.global_slider.setEnabled(False)
        self.global_slider.sliderPressed.connect(lambda: setattr(self, "_gdrag", True))
        self.global_slider.sliderReleased.connect(self._on_global_release)
        self.global_slider.sliderMoved.connect(self._on_global_move)
        v.addWidget(self.global_slider)

        # 画面网格
        self.grid_holder = QWidget()
        self.grid = QGridLayout(self.grid_holder)
        self.grid.setSpacing(4)
        v.addWidget(self.grid_holder, 1)
        self.setCentralWidget(central)

        self.apply_layout()

    # ================= 布局 =================
    def apply_layout(self):
        n = self.layout_combo.currentData() or 4
        cols, rows = self.LAYOUTS[n]
        # 清空网格
        while self.grid.count():
            it = self.grid.takeAt(0)
            w = it.widget()
            if w:
                w.setParent(None)
        # 补足画面
        while len(self.panes) < n:
            self.panes.append(VideoPane(len(self.panes), self))
        for i, pane in enumerate(self.panes):
            if i < n:
                pane.setVisible(True)
                self.grid.addWidget(pane, i // cols, i % cols)
            else:
                pane.setVisible(False)
        self.refresh_global_controls()
        self.update_audio()

    # ================= 打开视频 =================
    def active_or_first_pane(self):
        if self.active_pane and self.active_pane.isVisible():
            return self.active_pane
        for p in self.panes:
            if p.isVisible():
                return p
        return self.panes[0]

    def open_for_active(self):
        self.active_or_first_pane().choose_file()

    def open_many(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "批量选择视频(按选择顺序填入画面)", BASE_DIR,
            "视频文件 (%s);;所有文件 (*.*)" % " ".join("*" + e for e in VIDEO_EXTS))
        if not paths:
            return
        vis = [p for p in self.panes if p.isVisible()]
        if len(paths) > len(vis):
            # 自动扩展布局
            need = min(8, max(len(paths), 1))
            for k, v in self.LAYOUTS.items():
                if k >= need:
                    self.layout_combo.setCurrentIndex(
                        [self.layout_combo.itemData(i) for i in range(self.layout_combo.count())].index(k))
                    break
            vis = [p for p in self.panes if p.isVisible()]
        for p, path in zip(vis, paths):
            p.open_video(path)

    # ================= 时钟 =================
    def speed(self):
        return self.speed_combo.currentData() or 1.0

    # ================= 音频（声音跟随画面） =================
    def set_audio_pane(self, pane):
        """鼠标点击画面 → 声音跟随该画面"""
        if self.audio_pane is pane:
            return
        self.audio_pane = pane
        if pane is not None and pane.cap is not None:
            self.statusBar().showMessage("声音跟随: 画面 %d  %s" % (
                pane.index + 1, os.path.basename(pane.path or "")), 2500)
        self.update_audio()

    def _pane_playing(self, p):
        """该画面此刻是否应发声"""
        if self.sync_mode.isChecked():
            return self.global_playing and getattr(p, "_in_window", True)
        return p.playing

    def update_audio(self):
        """根据当前音频画面状态对齐声音引擎。
        音频画面失效（关闭/隐藏）时自动回退到第一个可见有视频的画面；
        从未点击过时默认跟随第一个有视频的画面。"""
        if not AUDIO_AVAILABLE:
            return
        p = self.audio_pane
        if p is not None and not (p.isVisible() and p.cap is not None):
            p = self.audio_pane = None
        if p is None:
            for q in self.panes:
                if q.isVisible() and q.cap is not None:
                    p = self.audio_pane = q
                    break
        if p is None:
            self.audio.apply(None, 0, 1.0, False)
            return
        self.audio.apply(p.path, p.pos_ms, self.speed(), self._pane_playing(p))

    def _audio_resync(self):
        """周期纠偏：音频位置偏离画面 >1.2s 时拉回（倍速/seek 漂移）"""
        if not (AUDIO_AVAILABLE and self.audio_pane and self.audio_pane.cap):
            return
        p = self.audio_pane
        playing = self._pane_playing(p)
        if playing != self.audio.is_playing():
            self.update_audio()
            return
        if playing and abs(self.audio.position() - p.pos_ms) > 1200:
            self.audio.player.setPosition(int(p.pos_ms))

    def on_sync_toggled(self, on):
        if on:
            dts = [p.start_dt for p in self.panes if p.isVisible() and p.cap and p.start_dt]
            if not dts:
                self.statusBar().showMessage(
                    "已进入统一时间线模式：请加载视频（起始时间自动从文件名识别，"
                    "也可右键画面手动设置），然后点击全局播放", 10000)
            else:
                self.statusBar().showMessage("统一时间线模式：以最早起始时间 %s 为原点同步播放" %
                                             min(dts).strftime("%Y-%m-%d %H:%M:%S"), 8000)
            self.global_playing = False
            self._update_origin()
        else:
            self.global_playing = False
        self.refresh_global_controls()
        self.update_audio()

    def _update_origin(self):
        dts = [p.start_dt for p in self.panes if p.isVisible() and p.cap and p.start_dt]
        self._origin_dt = min(dts) if dts else None
        self.origin_label.setText("  时间线原点: %s" % (
            self._origin_dt.strftime("%Y-%m-%d %H:%M:%S") if self._origin_dt else "-"))

    def timeline_origin_ms(self, dt):
        """某画面的起始时间相对时间线原点的毫秒偏移"""
        if self._origin_dt is None:
            return 0
        return int((dt - self._origin_dt).total_seconds() * 1000)

    def toggle_global_play(self):
        loaded = [p for p in self.panes if p.isVisible() and p.cap]
        if not loaded:
            self.statusBar().showMessage("请先加载视频", 3000)
            return
        self.global_playing = not self.global_playing
        if not self.sync_mode.isChecked():
            for p in loaded:
                p.set_playing(self.global_playing)
        self._update_play_btn()
        self.update_audio()

    def _update_play_btn(self):
        self.btn_play.setText(" 全局暂停 " if self.global_playing else " 全局播放 ")

    def stop_all(self):
        self.global_playing = False
        self._update_play_btn()
        for p in self.panes:
            if p.cap:
                if self.sync_mode.isChecked():
                    self.global_ms = 0
                else:
                    p.playing = False
                    p._update_play_icon()
                    p.seek_ms(0)
        self.refresh_global_controls()
        self.update_audio()

    def on_tick(self):
        now = time.monotonic()
        dt = int((now - self._clock_last) * 1000) if self._clock_last else 30
        self._clock_last = now
        dt = min(dt, 200)  # 防止后台休眠后跳变

        if self.sync_mode.isChecked():
            if self.global_playing:
                self.global_ms += dt * self.speed()
            loaded = [p for p in self.panes if p.isVisible() and p.cap]
            max_end = 0
            for p in loaded:
                p.tick(dt, global_ms=self.global_ms)
                if p.duration_ms:
                    off = self.timeline_origin_ms(p.start_dt) if p.start_dt else 0
                    max_end = max(max_end, off + p.duration_ms)
            if max_end > 0:
                self.global_slider.blockSignals(True)
                self.global_slider.setRange(0, max_end)
                self.global_slider.setValue(int(min(self.global_ms, max_end)))
                self.global_slider.blockSignals(False)
            self.global_time_label.setText(fmt_ms(int(self.global_ms)))
            self._update_global_clock_text()
        else:
            for p in self.panes:
                if p.isVisible():
                    p.tick(dt)
        # 音频周期纠偏（约每 2 秒）
        if now - self._audio_resync_at > 2.0:
            self._audio_resync_at = now
            self._audio_resync()
        # 同步模式下自动检测全部播完
        if self.sync_mode.isChecked() and self.global_playing:
            loaded = [p for p in self.panes if p.isVisible() and p.cap]
            if loaded and all(
                    (p.start_dt is None and p.pos_ms >= p.duration_ms) or
                    (p.start_dt is not None and
                     self.global_ms >= self.timeline_origin_ms(p.start_dt) + p.duration_ms)
                    for p in loaded):
                self.global_playing = False
                self._update_play_btn()

    def _update_global_clock_text(self):
        # 全局时间同时显示为绝对时间
        if self._origin_dt is not None:
            abs_t = self._origin_dt + timedelta(milliseconds=self.global_ms)
            self.global_time_label.setText(
                "%s  (%s)" % (fmt_ms(int(self.global_ms)), abs_t.strftime("%m-%d %H:%M:%S")))
        else:
            self.global_time_label.setText(fmt_ms(int(self.global_ms)))

    # ---- 全局进度条拖动 ----
    def _on_global_move(self, val):
        self.global_time_label.setText(fmt_ms(val))

    def _on_global_release(self):
        self._gdrag = False
        if self.sync_mode.isChecked():
            self.global_ms = self.global_slider.value()
            self._update_global_clock_text()

    def refresh_global_controls(self):
        if self.sync_mode.isChecked():
            self._update_origin()
            self.global_slider.setEnabled(True)
        else:
            self.global_slider.setEnabled(False)

    # ================= 截图 / 标记 =================
    def shot_active(self):
        p = self.active_or_first_pane()
        out = p.screenshot()
        if out:
            self._flash_pane(p)

    def shot_all(self):
        outs = []
        for p in self.panes:
            if p.isVisible() and p.last_frame is not None:
                o = p.screenshot()
                if o:
                    outs.append(o)
        self.statusBar().showMessage("已截图 %d 张" % len(outs) if outs else "没有可截图的画面", 5000)

    def _flash_pane(self, pane):
        pane.setStyleSheet("VideoPane{border:3px solid #2ecc71;}")
        QTimer.singleShot(250, lambda: pane.setStyleSheet(""))

    def mark_active(self):
        self.active_or_first_pane().mark_start()

    def mark_all(self):
        loaded = [p for p in self.panes if p.isVisible() and p.cap]
        if not loaded:
            self.statusBar().showMessage("没有已加载的画面", 3000)
            return
        note, ok = QInputDialog.getText(self, "批量标记录制起点",
                                        "备注(可选，应用于所有画面):")
        if not ok:
            return
        for p in loaded:
            self.add_mark(p, note.strip())
        self.statusBar().showMessage("已为 %d 个画面添加标记" % len(loaded), 4000)

    def add_mark(self, pane, note):
        m = {"pane": pane.index, "file": pane.path or "", "pos_ms": int(pane.pos_ms),
             "abs_time": pane.current_abs_time(), "note": note,
             "mark_time": datetime.now()}
        self.marks.append(m)
        self.statusBar().showMessage(
            "✔ 标记 #%d | 画面%d | %s | %s" % (
                len(self.marks), pane.index + 1, fmt_ms(m["pos_ms"]),
                m["abs_time"].strftime("%Y-%m-%d %H:%M:%S") if m["abs_time"] else ""), 6000)

    def show_marks(self):
        MarkDialog(self).exec()

    def jump_to_mark(self, pane_idx, pos_ms):
        pane = self.panes[pane_idx]
        if pane.cap is None:
            QMessageBox.warning(self, "无法跳转", "画面 %d 未加载视频" % (pane_idx + 1))
            return
        if self.sync_mode.isChecked():
            self.sync_mode.setChecked(False)
        pane.seek_ms(pos_ms)
        self.statusBar().showMessage("已跳转: 画面%d -> %s" % (pane_idx + 1, fmt_ms(pos_ms)), 4000)

    # ================= 其它 =================
    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key_Space:
            self.toggle_global_play()
        elif ev.key() == Qt.Key_S:
            self.shot_active()
        elif ev.key() == Qt.Key_M:
            self.mark_active()
        else:
            super().keyPressEvent(ev)


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("多画面监控视频播放器")
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
