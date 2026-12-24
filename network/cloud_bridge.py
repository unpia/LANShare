"""Клиент сервера-ретранслятора для режима «С телефона (Код)».

Логика режима:
  1. Создаём комнату на сервере (POST /api/room) и показываем 6-значный код.
  2. Пользователь открывает выданный адрес на телефоне, вводит код и загружает файл.
  3. Раз в 2 секунды опрашиваем статус комнаты (GET /api/status/{code}).
  4. Когда файл готов — подтверждение приёма (если выключен автоприём),
     защита от дубликатов, скачивание блоками по 1 МБ с прогрессом и скоростью.

Сетевые операции выполняются в отдельном потоке (daemon), UI обновляется
через колбэки, которые приложение превращает в события очереди.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import requests

from utils.archiver import remove_path, unique_path

POLL_INTERVAL = 2.0          # период опроса статуса комнаты, сек
CREATE_TIMEOUT = 60.0        # создание комнаты (контейнер Railway может просыпаться)
STATUS_TIMEOUT = 15.0        # запрос статуса
DOWNLOAD_TIMEOUT = (15.0, 30.0)  # (подключение, чтение) при скачивании
CHUNK_SIZE = 1024 * 1024     # чтение/запись блоками по 1 МБ
PROGRESS_INTERVAL = 0.25     # период отчётов о прогрессе, сек
PHONE_PEER_NAME = "Телефон"


class CloudBridge:
    """Управляет одной сессией приёма файла с телефона через сервер-ретранслятор."""

    def __init__(
        self,
        *,
        get_save_dir,
        get_auto_accept,
        on_log=None,
        on_code=None,
        on_status=None,
        on_progress=None,
        on_event=None,
        ask_incoming=None,
        ask_duplicate=None,
    ) -> None:
        self.get_save_dir = get_save_dir
        self.get_auto_accept = get_auto_accept
        self.on_log = on_log
        self.on_code = on_code
        self.on_status = on_status
        self.on_progress = on_progress
        self.on_event = on_event
        self.ask_incoming = ask_incoming
        self.ask_duplicate = ask_duplicate

        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self.code: str | None = None
        self.expires_at: float = 0.0
        self.active: bool = False

    # ------------------------------------------------------------ управление

    def start_session(self, relay_url: str) -> None:
        """Запускает получение кода и опрос статуса в отдельном потоке."""
        if self.is_running():
            return
        base_url = (relay_url or "").strip().rstrip("/")
        if not base_url:
            self._status("Адрес сервера не задан. Укажите его в настройках.")
            return
        self._stop_event.clear()
        self.active = True
        self._thread = threading.Thread(
            target=self._run, args=(base_url,),
            daemon=True, name="LANShare-CloudBridge",
        )
        self._thread.start()

    def stop(self) -> None:
        """Останавливает текущую сессию (например, при закрытии приложения)."""
        self._stop_event.set()
        self.active = False

    def is_running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    # ---------------------------------------------------------------- сессия

    def _run(self, base_url: str) -> None:
        try:
            self._status("Подключение к серверу…")
            try:
                response = requests.post(f"{base_url}/api/room", timeout=CREATE_TIMEOUT)
                response.raise_for_status()
                payload = response.json()
            except requests.exceptions.Timeout:
                self._status("Сервер не ответил за 60 с. Попробуйте снова.")
                return
            except requests.exceptions.RequestException as exc:
                self._status(f"Не удалось создать комнату: {exc}")
                return
            except ValueError:
                self._status("Сервер вернул некорректный ответ.")
                return

            code = str(payload.get("code") or "").strip()
            if not code:
                self._status("Сервер не выдал код комнаты.")
                return

            try:
                expires_in = int(payload.get("expires_in") or 900)
            except (TypeError, ValueError):
                expires_in = 900

            self.code = code
            self.expires_at = time.time() + expires_in
            if self.on_code:
                self.on_code(code, expires_in)
            self._status("Ожидание файла с телефона…")

            while not self._stop_event.is_set():
                if time.time() > self.expires_at:
                    self._status("Сессия истекла. Получите новый код.")
                    return

                try:
                    status_response = requests.get(
                        f"{base_url}/api/status/{code}", timeout=STATUS_TIMEOUT)
                    if status_response.status_code == 404:
                        self._status("Комната не найдена. Получите новый код.")
                        return
                    status_response.raise_for_status()
                    state = str((status_response.json() or {}).get("status") or "")
                except requests.exceptions.RequestException:
                    state = ""  # временная ошибка сети — просто продолжаем опрос

                if state == "ready":
                    self._receive_file(base_url, code)
                    return
                if state == "expired":
                    self._status("Сессия истекла. Получите новый код.")
                    return

                self._sleep(POLL_INTERVAL)
        except Exception as exc:  # noqa: BLE001 — поток не должен падать молча
            self._log(f"Ошибка режима «С телефона»: {exc}")
            self._status(f"Ошибка: {exc}")
        finally:
            self.active = False

    def _receive_file(self, base_url: str, code: str) -> None:
        """Скачивает готовый файл, применяя подтверждение и защиту от дубликатов."""
        try:
            info_response = requests.get(
                f"{base_url}/api/status/{code}", timeout=STATUS_TIMEOUT)
            info_response.raise_for_status()
            info = info_response.json() or {}
        except requests.exceptions.RequestException as exc:
            self._status(f"Не удалось получить данные о файле: {exc}")
            return

        filename = str(info.get("filename") or "file")
        try:
            size = int(info.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        peer_ip = urlparse(base_url).netloc or base_url
        transfer_id = uuid.uuid4().hex[:12]

        request_info = {
            "transfer_id": transfer_id,
            "kind": "file",
            "name": filename,
            "size": size,
            "sender_name": PHONE_PEER_NAME,
            "sender_ip": peer_ip,
            "peer_name": PHONE_PEER_NAME,
            "peer_ip": peer_ip,
        }

        # Подтверждение приёма (если автоприём выключен).
        if not self.get_auto_accept():
            accepted = True
            if self.ask_incoming:
                accepted = bool(self.ask_incoming(request_info))
            if not accepted:
                self._status("Приём отклонён.")
                return

        save_dir = Path(self.get_save_dir())
        try:
            save_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._status(f"Папка сохранения недоступна: {exc}")
            return

        dest = save_dir / filename
        mode = "new"
        if dest.exists():
            if self.get_auto_accept():
                mode = "copy"                     # автоматически сохраняем копией
            elif self.ask_duplicate:
                choice = self.ask_duplicate(filename)
                if choice == "cancel" or not choice:
                    self._status("Сохранение отменено.")
                    return
                mode = "overwrite" if choice == "overwrite" else "copy"
        if mode == "copy":
            dest = unique_path(dest)

        self._event(transfer_id, "started", kind="file", name=filename, size=size,
                    peer_name=PHONE_PEER_NAME, peer_ip=peer_ip, save_name=dest.name)

        temp = save_dir / f".lanshare_cloud_{transfer_id}.part"
        try:
            with requests.get(f"{base_url}/api/download/{code}", stream=True,
                              timeout=DOWNLOAD_TIMEOUT) as response:
                if response.status_code in (404, 410):
                    raise RuntimeError("комната больше недоступна")
                if response.status_code == 409:
                    raise RuntimeError("файл ещё не готов")
                response.raise_for_status()
                received = 0
                last_time = time.monotonic()
                last_bytes = 0
                with open(temp, "wb") as fp:
                    for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                        if not chunk:
                            continue
                        fp.write(chunk)
                        received += len(chunk)
                        now = time.monotonic()
                        if now - last_time >= PROGRESS_INTERVAL:
                            speed = (received - last_bytes) / max(now - last_time, 1e-6)
                            self._progress(transfer_id, received, size or received, speed)
                            last_time, last_bytes = now, received
                self._progress(transfer_id, received, size or received, 0.0)

            if mode == "overwrite" and dest.exists():
                remove_path(dest)
            os.replace(temp, dest)
            self._event(transfer_id, "completed", path=str(dest))
            self._status("Файл получен.")
        except Exception as exc:  # noqa: BLE001
            remove_path(temp)
            self._event(transfer_id, "failed", error=str(exc))
            self._status(f"Ошибка загрузки: {exc}")

    # -------------------------------------------------------------- служебное

    def _sleep(self, seconds: float) -> None:
        """Прерываемый сон: завершается досрочно при остановке сессии."""
        self._stop_event.wait(seconds)

    def _status(self, message: str) -> None:
        if self.on_status:
            try:
                self.on_status(message)
            except Exception:
                pass

    def _progress(self, transfer_id: str, processed: int, total: int, speed: float) -> None:
        if self.on_progress:
            try:
                self.on_progress(transfer_id, processed, total, speed)
            except Exception:
                pass

    def _event(self, transfer_id: str, event: str, **data) -> None:
        if self.on_event:
            try:
                self.on_event(transfer_id, event, **data)
            except Exception:
                pass

    def _log(self, message: str) -> None:
        if self.on_log:
            try:
                self.on_log(message)
            except Exception:
                pass
