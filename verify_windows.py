"""Windows 真机离线测量：仅对独立测试进程中自行创建的控件调用取词代码。"""
import gc
import multiprocessing
import os
from pathlib import Path
import tempfile
import time

SAMPLE = "We measured the baseline. The data indicate an increase. Measurements continued."


def _fixture(pipe):
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtWidgets import QApplication, QLineEdit

    app = QApplication([])
    edit = QLineEdit(SAMPLE)
    edit.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    edit.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    edit.setWindowTitle("WTranslator isolated verification fixture")
    edit.resize(750, 40)
    edit.show()
    edit.setSelection(SAMPLE.index("indicate"), 8)
    secret = QLineEdit("fixture only")
    secret.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    secret.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    secret.setEchoMode(QLineEdit.EchoMode.Password)
    secret.show()
    secret.selectAll()
    pipe.send((int(edit.winId()), int(secret.winId())))
    timer = QTimer()
    timer.timeout.connect(lambda: app.quit() if pipe.poll() else None)
    timer.start(100)
    QTimer.singleShot(90000, app.quit)
    app.exec()


def measure(handles, tmp):
    import psutil
    import config
    from PySide6.QtCore import QEvent, Qt
    from main import WTranslatorApp
    from storage import VocabStorage, now_iso
    from windows_selection import AutomationReader, Probe, SelectionHotkey

    hwnd, password = handles
    process = psutil.Process()
    config.APP_DIR = Path(tmp)
    config.CONFIG_PATH = config.APP_DIR / "config.json"
    config._CONFIG_CACHE = dict(config.DEFAULT_CONFIG, data_dir=tmp)
    store = VocabStorage()
    with store._connect() as db:
        stamp = now_iso()
        db.executemany("""INSERT INTO vocab(term_key,term,term_type,last_reviewed_at,created_at)
                         VALUES(?,?,'word',?,?)""",
                       [(f"term{i}", f"term{i}", stamp, stamp) for i in range(3000)])
    store.close()
    instance = WTranslatorApp()
    app = instance.app
    coordinator = instance.coordinator
    coordinator._poll_timer.stop()  # 不读取用户窗口或模拟按键
    window = instance.review_window
    instance.tray.setToolTip("WTranslator · 隔离测试")
    window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)

    def measure_mb():
        for _ in range(6):
            app.processEvents()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        gc.collect()
        return round(process.memory_info().private / 1048576, 2)

    window.show()
    for i in range(12):
        bar = window.scroll.verticalScrollBar()
        bar.setValue(int(bar.maximum() * i / 11))
        measure_mb()
    print("review MiB / widgets", measure_mb(), len(window._widget_pool), flush=True)
    window.close()
    # 验证 RegisterHotKey / UnregisterHotKey 和冲突恢复，只注册，不注入按键。
    primary = coordinator._hotkey
    other = SelectionHotkey(lambda: None)
    primary.configure("Ctrl+Alt+Shift+F9")
    try:
        other.configure("Ctrl+Alt+Shift+F9")
    except ValueError:
        pass
    else:
        raise AssertionError("a duplicate global shortcut was accepted")
    primary.configure(None)
    other.configure("Ctrl+Alt+Shift+F9")
    other.close()
    print("hotkey conflict and release OK")
    base = measure_mb()
    print("tray baseline MiB", base, flush=True)
    # 仅将来源替换为确定的测试控件，复用常驻程序实际的队列、线程、读取及释放逻辑。
    def fixture_read(reader, request, cancelled):
        element = reader.client.ElementFromHandle(request.hwnd)
        found = reader._selection(element, request.hwnd)
        if found:
            return (*found, "global_uia")

    original = AutomationReader.read
    AutomationReader.read = fixture_read
    try:
        coordinator.configure(dict(global_mode=True, selection_hotkey="Ctrl+Alt+Shift+F9"))
        worker = coordinator._worker
        assert worker
        results = []
        errors = []
        worker.ready.disconnect(coordinator._on_probe)
        worker.ready.connect(lambda req, data, error: results.append((data, error)),
                             Qt.ConnectionType.QueuedConnection)
        worker.failed.connect(errors.append)
        deadline = time.monotonic() + 75
        token = 0

        def read(target):
            nonlocal token
            token += 1
            worker.submit(Probe(token, target, (0, 0), None, False, 0))
            while not results:
                app.processEvents()
                if errors or time.monotonic() > deadline:
                    raise RuntimeError(f"UIA sample failed {errors}")
                time.sleep(0.001)
            return results.pop()

        assert read(password) == (None, "")
        print("password excluded OK", flush=True)
        expected = (("indicate", "The data indicate an increase.", "global_uia"), "")
        for _ in range(50):
            assert read(hwnd) == expected
        warm = measure_mb()
        for _ in range(1000):
            assert read(hwnd) == expected
        end = measure_mb()
        coordinator.configure(dict(global_mode=False))
        worker.thread.join(3)
        assert not worker.thread.is_alive() and coordinator._worker is None
        print("global disabled, UIA thread released OK", flush=True)
    finally:
        AutomationReader.read = original
        coordinator.shutdown()
        instance.tray.hide()
        instance.storage.close()
        app.aboutToQuit.disconnect(instance.fast_quit)
    print(f"global warm: {warm:.2f} MiB, increase: {warm-base:.2f} MiB, "
          f"after 1000: {end:.2f} MiB, growth: {end-warm:.2f} MiB")
    if max(warm, end) > 100 or warm-base > 20 or end-warm > 5:
        raise RuntimeError("memory target missed")


if __name__ == "__main__":
    os.environ["QT_QPA_PLATFORM"] = "windows"
    parent, child = multiprocessing.Pipe()
    proc = multiprocessing.Process(target=_fixture, args=(child,))
    proc.start()
    try:
        if not parent.poll(15):
            raise RuntimeError("test control not ready")
        with tempfile.TemporaryDirectory() as tmp:
            measure(parent.recv(), tmp)
    finally:
        if proc.is_alive():
            parent.send("done")
        proc.join(3)
