# -*- coding: utf-8 -*-
"""离屏冒烟测试：验证解码、播放、截图、时间线同步、标记、seek、布局"""
import sys, os
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, r"D:\bofangqi")
from PySide6.QtWidgets import QApplication
import player as P

app = QApplication([])
win = P.MainWindow()
win.show()  # offscreen 模式下也需 show，否则 isVisible()=False
app.processEvents()

files = sorted(os.listdir(r"D:\bofangqi\test_videos"))
for i, f in enumerate(files):
    win.panes[i].open_video(os.path.join(r"D:\bofangqi\test_videos", f))
    assert win.panes[i].cap is not None, "画面%d加载失败" % i
    print("画面%d 起始时间: %s" % (i + 1, win.panes[i].start_dt))

p0 = win.panes[0]
p0.playing = True
for _ in range(67):
    p0.tick(30)
print("独立播放2秒后 pos_ms =", p0.pos_ms)
assert 1500 < p0.pos_ms < 2600

out = p0.screenshot()
assert out and os.path.exists(out) and os.path.getsize(out) > 0, "截图失败: %r" % out
print("截图成功:", os.path.basename(out))

win.sync_mode.setChecked(True)
win._update_origin()
print("时间线原点:", win._origin_dt)
win.global_ms = 35000
for p in win.panes[:3]:
    p.tick(0, global_ms=35000)
print("全局T+35s: 画面1 =", p0.pos_ms, "| 画面2 =", win.panes[1].pos_ms, "| 画面3 =", win.panes[2].pos_ms)
assert p0.pos_ms == 20000
assert abs(win.panes[1].pos_ms - 5000) < 150
assert win.panes[2].pos_ms == 0  # 画面3 要 T+60s 才开始，此时应"未开始"

# 再验证全局 T+65s：画面1已播完、画面2在第35s(已播完20s)、画面3在第5s
win.global_ms = 65000
for p in win.panes[:3]:
    p.tick(0, global_ms=65000)
print("全局T+65s: 画面1 =", p0.pos_ms, "| 画面2 =", win.panes[1].pos_ms, "| 画面3 =", win.panes[2].pos_ms)
assert abs(win.panes[2].pos_ms - 5000) < 150

win.add_mark(p0, "测试标记")
assert len(win.marks) == 1
print("标记记录:", win.marks[0]["pos_ms"], "ms")

p0.seek_ms(10000)
print("seek到10s后 pos =", p0.pos_ms)
assert abs(p0.pos_ms - 10000) < 150

win.layout_combo.setCurrentIndex(3)
app.processEvents()
assert sum(1 for p in win.panes if p.isVisible()) == 8
print("8画面布局切换 OK")
print("=== 全部核心功能冒烟测试通过 ===")
