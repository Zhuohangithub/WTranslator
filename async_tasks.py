"""基于 Qt 线程池的轻量后台任务调度器。

设计要点：
- 每次提交都递增请求令牌，只有最新令牌的回调会被执行，避免快速连点时
  旧请求覆盖新弹窗；
- 所有回调都在创建 TaskRunner 的线程（通常是 Qt 主线程）执行；
- 调用方可以随时 cancel_pending()，让未完成任务的回调立即失效；
- 不依赖子目录或第三方库，PyInstaller / OTA 热更新可直接打包与替换。
"""

from __future__ import annotations

import traceback
from typing import Any, Callable, Dict, Optional, TypeVar

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

T = TypeVar("T")


class _TaskSignaler(QObject):
    """把工作线程的结果排队送回主线程的轻量信号载体。"""

    succeeded = Signal(int, object)
    failed = Signal(int, object)
    finished = Signal(int)


class _TaskRunnable(QRunnable):
    def __init__(
        self,
        token: int,
        fn: Callable[[], Any],
        signaler: _TaskSignaler,
    ) -> None:
        super().__init__()
        self._token = token
        self._fn = fn
        self._signaler = signaler
        # QRunnable 由 QThreadPool 接管后，Python 包装对象仍可能在 run() 期间
        # 被回收；自持有引用直到 run() 结束，避免 Qt 回调到已析构的 Python 对象。
        self._keep_alive = self

    def run(self) -> None:  # noqa: D401 - Qt 回调
        try:
            value = self._fn()
        except BaseException as exc:  # noqa: BLE001 - 必须把异常送回界面
            try:
                self._signaler.failed.emit(self._token, exc)
            except Exception:
                traceback.print_exc()
        else:
            try:
                self._signaler.succeeded.emit(self._token, value)
            except Exception:
                traceback.print_exc()
        finally:
            try:
                self._signaler.finished.emit(self._token)
            except Exception:
                traceback.print_exc()
            self._keep_alive = None


class TaskRunner(QObject):
    """串行化“最新请求生效”的后台任务调度器。

    每个窗口或协调器应各自持有一个实例。默认复用 Qt 全局线程池，
    避免窗口关闭时私有线程池析构等待网络请求而卡住界面。
    """

    # 部分任务（如划词入库）在返回前已完成写入。单独通知刷新，绝不替换新弹窗。
    superseded = Signal(object)

    def __init__(
        self,
        parent: Optional[QObject] = None,
        max_threads: Optional[int] = None,
    ) -> None:
        super().__init__(parent)
        if max_threads and max_threads > 0:
            self._pool = QThreadPool(self)
            self._pool.setMaxThreadCount(int(max_threads))
        else:
            self._pool = QThreadPool.globalInstance()
        self._latest_token = 0
        self._active: Dict[int, _TaskSignaler] = {}
        self._runnables: Dict[int, _TaskRunnable] = {}
        self._callbacks: Dict[
            int,
            tuple[
                Optional[Callable[[Any], None]],
                Optional[Callable[[Exception], None]],
                Optional[Callable[[], None]],
            ],
        ] = {}

    # ------------------------------------------------------------------
    # 提交与取消
    # ------------------------------------------------------------------
    def run_latest(
        self,
        fn: Callable[[], T],
        on_success: Callable[[T], None],
        on_error: Optional[Callable[[Exception], None]] = None,
        on_finally: Optional[Callable[[], None]] = None,
    ) -> int:
        """提交一个“最新请求生效”的任务，返回本次请求令牌。"""
        self._latest_token += 1
        token = self._latest_token

        signaler = _TaskSignaler()
        runnable = _TaskRunnable(token, fn, signaler)
        self._active[token] = signaler
        self._runnables[token] = runnable
        self._callbacks[token] = (on_success, on_error, on_finally)

        # 这些信号从工作线程发出，接收者 TaskRunner 位于主线程，Qt 会自动
        # 使用队列连接，保证回调安全地触碰界面。
        signaler.succeeded.connect(self._on_succeeded)
        signaler.failed.connect(self._on_failed)
        signaler.finished.connect(self._on_finished)

        self._pool.start(runnable)
        return token

    def cancel_pending(self) -> None:
        """立即让所有未完成任务的回调失效（不强行中断正在执行的 I/O）。"""
        self._latest_token += 1
        self._callbacks.clear()

    def is_busy(self) -> bool:
        """是否仍有任务在执行（仅供提示与测试使用）。"""
        return bool(self._active)

    @property
    def latest_token(self) -> int:
        return self._latest_token

    # ------------------------------------------------------------------
    # 主线程回调
    # ------------------------------------------------------------------
    def _pop_active(self, token: int) -> None:
        self._active.pop(token, None)
        self._runnables.pop(token, None)

    def _on_succeeded(self, token: int, value: Any) -> None:
        if token != self._latest_token:
            if token in self._callbacks:
                self.superseded.emit(value)
            return
        callbacks = self._callbacks.get(token)
        if not callbacks:
            return
        on_success = callbacks[0]
        if on_success is not None:
            try:
                on_success(value)
            except Exception:
                traceback.print_exc()

    def _on_failed(self, token: int, exc: Exception) -> None:
        if token != self._latest_token:
            return
        callbacks = self._callbacks.get(token)
        if not callbacks:
            return
        on_error = callbacks[1]
        if on_error is not None:
            try:
                on_error(exc)
            except Exception:
                traceback.print_exc()
        else:
            traceback.print_exception(type(exc), exc, exc.__traceback__)

    def _on_finished(self, token: int) -> None:
        self._pop_active(token)
        if token != self._latest_token:
            self._callbacks.pop(token, None)
            return
        callbacks = self._callbacks.pop(token, None)
        if callbacks and callbacks[2] is not None:
            try:
                callbacks[2]()
            except Exception:
                traceback.print_exc()
