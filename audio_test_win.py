# -*- coding: utf-8 -*-
"""Windows 版音频功能冒烟测试（PySide6/Qt6 通道）"""
import sys, os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, r"D:\bofangqi")
import player as P

print("AUDIO_AVAILABLE =", P.AUDIO_AVAILABLE)
assert P.AUDIO_AVAILABLE

app = P.QApplication([])
win = P.MainWindow()
win.show()
app.processEvents()

files = sorted(os.listdir(r"D:\bofangqi\test_videos"))
for i, f in enumerate(files):
    win.panes[i].open_video(os.path.join(r"D:\bofangqi\test_videos", f))
app.processEvents()

assert win.audio_pane is win.panes[0], "默认应跟随画面1"
print("默认跟随画面1: OK")

win.set_audio_pane(win.panes[1])
assert win.audio_pane is win.panes[1]
print("点击切换到画面2: OK")

win.panes[1].close_video()
assert win.audio_pane is win.panes[0], "关闭后应回退画面1"
print("失效回退画面1: OK")

win.panes[0].toggle_play()
assert win._pane_playing(win.panes[0]) is True
win.panes[0].toggle_play()
assert win._pane_playing(win.panes[0]) is False
print("独立模式播放/暂停联动: OK")

win.sync_mode.setChecked(True)
app.processEvents()
win.global_playing = True
assert win._pane_playing(win.panes[0]) is True
win.global_playing = False
assert win._pane_playing(win.panes[0]) is False
win.sync_mode.setChecked(False)
print("同步模式全局联动: OK")

win.volume_slider.setValue(50)
print("音量 50%: OK")

win._audio_resync()
app.processEvents()
print("纠偏调用: OK")

win.set_audio_pane(win.panes[3])  # 无视频画面
assert win.audio_pane is win.panes[0]
win.layout_combo.setCurrentIndex(0)
app.processEvents()
if win.audio_pane and not win.audio_pane.isVisible():
    raise AssertionError("音频画面隐藏后未回退")
print("布局切换回退: OK")

print("=== Windows 版音频冒烟测试全部通过 ===")
