from __future__ import annotations

import json
import logging
from logging.handlers import RotatingFileHandler
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import unquote, urlparse

import requests
import websocket
from PySide6.QtCore import QObject, QPoint, QThread, Qt, Signal
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QApplication, QPushButton


def get_app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


APP_DIR = get_app_dir()
PROGRAM_FILE = APP_DIR / "program.json"
LOG_DIR = APP_DIR / "logs"
DEBUG_BASE_URL = "http://127.0.0.1:9222"
PROGRAM_RELOAD_SECONDS = 10.0
MONITOR_SECONDS = 1.0
PAGE_LOAD_TIMEOUT_SECONDS = 15.0
HTTP_TIMEOUT_SECONDS = 0.6
logger = logging.getLogger("ExpoAgentBrowserGuard")


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOG_DIR / f"ExpoAgentBrowserGuard_{datetime.now():%Y%m%d}.log"
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(threadName)s %(name)s: %(message)s"
    )

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=2 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    if sys.stderr is not None:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)


@dataclass(frozen=True)
class GuardState:
    configured: bool
    needs_return_button: bool
    reason: str = ""


class ProgramConfig:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._last_read_at = 0.0
        self._main_url: str | None = None

    @property
    def main_url(self) -> str | None:
        now = time.monotonic()
        if self._main_url and now - self._last_read_at < PROGRAM_RELOAD_SECONDS:
            return self._main_url

        self._last_read_at = now
        self._main_url = self._read_main_url()
        return self._main_url

    def _read_main_url(self) -> str | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except OSError as exc:
            logger.info("program.json is not available: %s", exc)
            return None
        except json.JSONDecodeError as exc:
            logger.warning("program.json is invalid JSON: %s", exc)
            return None

        programs = data.get("programs")
        if not isinstance(programs, list):
            logger.warning("program.json does not contain a programs list")
            return None

        for program in programs:
            if not isinstance(program, dict):
                continue
            if program.get("type") != "webpage":
                continue
            url = program.get("url")
            if isinstance(url, str) and url.strip():
                return url.strip()
        logger.info("program.json does not contain a webpage program")
        return None


class ChromeController:
    def __init__(self, base_url: str = DEBUG_BASE_URL) -> None:
        self.base_url = base_url.rstrip("/")
        self._message_id = 0

    def healthcheck(self) -> bool:
        try:
            response = requests.get(f"{self.base_url}/json/version", timeout=HTTP_TIMEOUT_SECONDS)
            return response.ok
        except requests.RequestException as exc:
            logger.debug("Chrome healthcheck failed: %s", exc)
            return False

    def get_pages(self) -> list[dict[str, Any]] | None:
        try:
            response = requests.get(f"{self.base_url}/json", timeout=HTTP_TIMEOUT_SECONDS)
            response.raise_for_status()
            data = response.json()
        except (requests.RequestException, ValueError) as exc:
            logger.debug("failed to read Chrome pages: %s", exc)
            return None

        if not isinstance(data, list):
            return None
        return [item for item in data if isinstance(item, dict) and item.get("type") == "page"]

    def find_main_page(self, main_url: str, pages: list[dict[str, Any]]) -> dict[str, Any] | None:
        for page in pages:
            if self._same_page_url(page.get("url", ""), main_url):
                return page
        return None

    def is_page_active(self, page: dict[str, Any]) -> bool:
        visibility = self.evaluate(page, "document.visibilityState")
        has_focus = self.evaluate(page, "document.hasFocus()")
        return visibility == "visible" and has_focus is True

    def activate_page(self, page_id: str) -> bool:
        try:
            response = requests.get(f"{self.base_url}/json/activate/{page_id}", timeout=HTTP_TIMEOUT_SECONDS)
            if response.ok:
                logger.info("activated Chrome page: %s", page_id)
                return True
            logger.warning("failed to activate Chrome page %s: %s", page_id, response.text)
            return False
        except requests.RequestException as exc:
            logger.warning("failed to activate Chrome page %s: %s", page_id, exc)
            return False

    def new_page(self, url: str) -> dict[str, Any] | None:
        encoded_url = requests.utils.quote(url, safe="")
        for method in ("PUT", "GET"):
            try:
                response = requests.request(
                    method,
                    f"{self.base_url}/json/new?{encoded_url}",
                    timeout=HTTP_TIMEOUT_SECONDS,
                )
                if response.ok:
                    data = response.json()
                    if isinstance(data, dict):
                        logger.info("created Chrome page for URL: %s", url)
                        return data
            except (requests.RequestException, ValueError) as exc:
                logger.debug("failed to create Chrome page with %s: %s", method, exc)
                continue
        logger.warning("failed to create Chrome page for URL: %s", url)
        return None

    def close_page(self, page_id: str) -> None:
        try:
            requests.get(f"{self.base_url}/json/close/{page_id}", timeout=HTTP_TIMEOUT_SECONDS)
            logger.info("closed Chrome page: %s", page_id)
        except requests.RequestException as exc:
            logger.warning("failed to close Chrome page %s: %s", page_id, exc)
            return

    def close_unrelated_pages(self, main_page: dict[str, Any], pages: list[dict[str, Any]]) -> None:
        main_id = main_page.get("id")
        for page in pages:
            page_id = page.get("id")
            if not isinstance(page_id, str) or page_id == main_id:
                continue

            parent_id = page.get("parentId") or page.get("parentID")
            if parent_id == main_id:
                continue

            self.close_page(page_id)

    def ensure_main_page(self, main_url: str) -> None:
        pages = self.get_pages() or []
        main_page = self.find_main_page(main_url, pages)

        if main_page is None:
            logger.info("main page is missing, creating it: %s", main_url)
            main_page = self.new_page(main_url)
            if main_page is None:
                return
            main_page = self.wait_for_page(main_url) or main_page
        else:
            page_id = main_page.get("id")
            if isinstance(page_id, str):
                logger.info("main page exists, activating it: %s", page_id)
                self.activate_page(page_id)

        self.wait_until_loaded(main_page)
        pages = self.get_pages() or []
        refreshed_main = self.find_main_page(main_url, pages) or main_page
        self.close_unrelated_pages(refreshed_main, pages)

    def wait_for_page(self, main_url: str) -> dict[str, Any] | None:
        deadline = time.monotonic() + PAGE_LOAD_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            pages = self.get_pages() or []
            main_page = self.find_main_page(main_url, pages)
            if main_page:
                return main_page
            time.sleep(0.25)
        return None

    def wait_until_loaded(self, page: dict[str, Any]) -> bool:
        deadline = time.monotonic() + PAGE_LOAD_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            ready_state = self.evaluate(page, "document.readyState")
            if ready_state in {"interactive", "complete"}:
                return True
            time.sleep(0.25)
        return False

    def evaluate(self, page: dict[str, Any], expression: str) -> Any:
        ws_url = page.get("webSocketDebuggerUrl")
        if not isinstance(ws_url, str) or not ws_url:
            return None

        self._message_id += 1
        payload = {
            "id": self._message_id,
            "method": "Runtime.evaluate",
            "params": {
                "expression": expression,
                "returnByValue": True,
            },
        }

        ws = websocket.WebSocket()
        try:
            ws.settimeout(HTTP_TIMEOUT_SECONDS)
            ws.connect(ws_url)
            ws.send(json.dumps(payload))
            while True:
                data = json.loads(ws.recv())
                if data.get("id") != self._message_id:
                    continue
                result = data.get("result", {}).get("result", {})
                return result.get("value")
        except Exception as exc:
            logger.debug("CDP evaluate failed for %s: %s", expression, exc)
            return None
        finally:
            try:
                ws.close()
            except Exception:
                pass

    @staticmethod
    def _same_page_url(candidate: str, expected: str) -> bool:
        if not candidate or not expected:
            return False

        candidate = unquote(candidate).rstrip("/")
        expected = unquote(expected).rstrip("/")
        if candidate == expected:
            return True

        candidate_parts = urlparse(candidate)
        expected_parts = urlparse(expected)
        return (
            candidate_parts.scheme == expected_parts.scheme
            and candidate_parts.netloc == expected_parts.netloc
            and candidate_parts.path.rstrip("/") == expected_parts.path.rstrip("/")
            and candidate_parts.query == expected_parts.query
        )


class GuardWorker(QObject):
    state_changed = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.program = ProgramConfig(PROGRAM_FILE)
        self.chrome = ChromeController()
        self._running = True
        self._return_requested = False
        self._request_lock = Lock()
        self._last_state: GuardState | None = None

    def stop(self) -> None:
        self._running = False

    def request_return_to_main(self) -> None:
        logger.info("return button clicked")
        with self._request_lock:
            self._return_requested = True

    def run(self) -> None:
        logger.info("guard worker started")
        while self._running:
            if self._take_return_request():
                self.return_to_main()

            state = self.check_once()
            if state != self._last_state:
                logger.info(
                    "guard state changed: configured=%s needs_button=%s reason=%s",
                    state.configured,
                    state.needs_return_button,
                    state.reason,
                )
                self._last_state = state
                self.state_changed.emit(state)
            self._sleep(MONITOR_SECONDS if state.configured else PROGRAM_RELOAD_SECONDS)
        logger.info("guard worker stopped")

    def _take_return_request(self) -> bool:
        with self._request_lock:
            requested = self._return_requested
            self._return_requested = False
            return requested

    def _sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while self._running and time.monotonic() < deadline:
            time.sleep(min(0.1, deadline - time.monotonic()))

    def check_once(self) -> GuardState:
        main_url = self.program.main_url
        if not main_url:
            return GuardState(False, False, "waiting-for-program")

        if not self.chrome.healthcheck():
            return GuardState(True, True, "chrome-debug-port-unavailable")

        pages = self.chrome.get_pages()
        if pages is None:
            return GuardState(True, True, "tabs-unavailable")

        main_page = self.chrome.find_main_page(main_url, pages)
        if main_page is None:
            return GuardState(True, True, "main-page-missing")

        if not self.chrome.is_page_active(main_page):
            return GuardState(True, True, "main-page-inactive")

        return GuardState(True, False, "main-page-active")

    def return_to_main(self) -> None:
        main_url = self.program.main_url
        if main_url:
            logger.info("returning to main page: %s", main_url)
            self.chrome.ensure_main_page(main_url)
            state = self.check_once()
            self._last_state = state
            self.state_changed.emit(state)


class ReturnButton(QPushButton):
    clicked_request = Signal()

    def __init__(self) -> None:
        super().__init__("返回展厅")
        self.setCursor(QCursor(Qt.PointingHandCursor))
        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.Tool
            | Qt.WindowStaysOnTopHint
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setFixedSize(132, 48)
        self.setStyleSheet(
            """
            QPushButton {
                border: none;
                border-radius: 24px;
                background-color: rgba(20, 20, 20, 110);
                color: rgba(255, 255, 255, 235);
                font-family: "SimHei", "Microsoft YaHei";
                font-size: 17px;
                font-weight: 600;
                padding: 0 18px;
            }
            QPushButton:hover {
                background-color: rgba(20, 20, 20, 145);
            }
            QPushButton:pressed {
                background-color: rgba(0, 0, 0, 170);
            }
            """
        )
        self.clicked.connect(self.clicked_request.emit)
        self.hide()

    def show_at_bottom_right(self) -> None:
        screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        rect = screen.availableGeometry()
        margin = 28
        position = QPoint(rect.right() - self.width() - margin, rect.bottom() - self.height() - margin)
        self.move(position)
        self.show()
        self.raise_()


class AppController(QObject):
    def __init__(self, app: QApplication) -> None:
        super().__init__()
        self.app = app
        self.button = ReturnButton()
        self.worker = GuardWorker()
        self.thread = QThread()

        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.state_changed.connect(self.on_state_changed)
        self.button.clicked_request.connect(self.worker.request_return_to_main, Qt.DirectConnection)
        self.app.aboutToQuit.connect(self.shutdown)
        self.thread.start()

    def on_state_changed(self, state: GuardState) -> None:
        if state.needs_return_button:
            logger.info("show return button: %s", state.reason)
            self.button.show_at_bottom_right()
        else:
            logger.info("hide return button: %s", state.reason)
            self.button.hide()

    def shutdown(self) -> None:
        logger.info("application shutting down")
        self.worker.stop()
        self.thread.quit()
        self.thread.wait(1500)


def main() -> int:
    setup_logging()
    logger.info("application started from %s", APP_DIR)
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    controller = AppController(app)
    app.setProperty("controller", controller)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
