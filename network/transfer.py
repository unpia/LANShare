"""TCP-передача файлов и папок между устройствами локальной сети.

Одно TCP-соединение = одна операция передачи (один файл или одна папка).
Протокол (порт 50506):

    1) Клиент → Сервер: JSON-заголовок + "\\n"
       {"magic":"LANSHARE1","version":1,"type":"file"|"folder",
        "transfer_id":"...","name":"report.pdf","size":12345,
        "sender_name":"PC-A","sender_id":"..."}
    2) Сервер → Клиент: JSON-ответ + "\\n"
       {"status":"ok","mode":"new"|"overwrite"|"copy","save_name":"...","name":"PC-B"}
       или {"status":"reject","reason":"..."}
    3) Клиент → Сервер: ровно size байт данных
    4) Сервер → Клиент: {"status":"done","path":"C:\\\\Users\\\\...\\\\report.pdf"} + "\\n"

Папки передаются как ZIP-архив без сжатия (ZIP_STORED): упаковка выполняется
на отправителе перед передачей, распаковка — на получателе после приёма.
Буфер обмена данными — 1 МБ, сетевые буферы увеличены, искусственных
ограничений скорости нет.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import uuid
from pathlib import Path

from utils.archiver import remove_path, unique_path, unzip_archive, zip_folder

# ------------------------------------------------------------------ константы

MAGIC = "LANSHARE1"
PROTOCOL_VERSION = 1
TCP_PORT = 50506

BUFFER_SIZE = 1024 * 1024           # буфер обмена данными — 1 МБ
SOCKET_BUFFER = 4 * 1024 * 1024      # размер сетевых буферов сокета — 4 МБ
HANDSHAKE_TIMEOUT = 120.0            # ожидание заголовка и решения о приёме
DATA_TIMEOUT = 120.0                 # ожидание порции данных
ACK_TIMEOUT = 600.0                  # ожидание финального подтверждения
PROGRESS_INTERVAL = 0.25             # период отчётов о прогрессе, сек
MAX_HEADER_BYTES = 65536


# -------------------------------------------------------------------- утилиты

def _tune_socket(sock: socket.socket) -> None:
    """Включает TCP_NODELAY и увеличивает сетевые буферы для высокой скорости."""
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    for option in (socket.SO_SNDBUF, socket.SO_RCVBUF):
        try:
            sock.setsockopt(socket.SOL_SOCKET, option, SOCKET_BUFFER)
        except OSError:
            pass


def _send_json(sock: socket.socket, payload: dict) -> None:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"
    sock.sendall(raw)


def _recv_json(sock: socket.socket) -> dict:
    """Читает одну строку JSON (до '\\n') и разбирает её."""
    data = bytearray()
    while len(data) < MAX_HEADER_BYTES:
        chunk = sock.recv(1)
        if not chunk:
            break
        if chunk == b"\n":
            break
        data += chunk
    if not data:
        raise ConnectionError("заголовок не получен")
    try:
        parsed = json.loads(data.decode("utf-8"))
    except Exception as exc:
        raise ConnectionError(f"некорректный заголовок: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ConnectionError("некорректный заголовок")
    return parsed


def _safe_name(name: str) -> str:
    """Очищает имя от разделителей пути (защита от выхода за папку назначения)."""
    cleaned = Path(str(name).replace("\\", "/")).name.strip()
    if cleaned in ("", ".", ".."):
        return "file"
    return cleaned


def _send_payload(sock: socket.socket, fp, total: int, progress_cb=None) -> None:
    """Отправляет ровно total байт блоками по 1 МБ, сообщая прогресс и скорость."""
    sent = 0
    last_time = time.monotonic()
    last_bytes = 0
    while sent < total:
        chunk = fp.read(min(BUFFER_SIZE, total - sent))
        if not chunk:
            raise ConnectionError("не удалось прочитать данные файла")
        sock.sendall(chunk)
        sent += len(chunk)
        now = time.monotonic()
        if progress_cb and (now - last_time >= PROGRESS_INTERVAL or sent >= total):
            speed = (sent - last_bytes) / max(now - last_time, 1e-6)
            progress_cb(sent, total, speed)
            last_time, last_bytes = now, sent


def _recv_payload(sock: socket.socket, fp, total: int, progress_cb=None) -> None:
    """Принимает ровно total байт и пишет на диск блоками по 1 МБ."""
    received = 0
    last_time = time.monotonic()
    last_bytes = 0
    while received < total:
        chunk = sock.recv(min(BUFFER_SIZE, total - received))
        if not chunk:
            raise ConnectionError("соединение прервано")
        fp.write(chunk)
        received += len(chunk)
        now = time.monotonic()
        if progress_cb and (now - last_time >= PROGRESS_INTERVAL or received >= total):
            speed = (received - last_bytes) / max(now - last_time, 1e-6)
            progress_cb(received, total, speed)
            last_time, last_bytes = now, received


# --------------------------------------------------------------------- сервер

class TransferServer(threading.Thread):
    """TCP-сервер приёма файлов и папок (порт 50506).

    Колбэки:
        on_incoming(request) -> dict   решение о приёме: {"status":"ok",
                                        "mode":"new|overwrite|copy","save_name":...}
                                        или {"status":"reject","reason":...}
        on_progress(transfer_id, received, total, speed)
        on_event(transfer_id, event, **data)
        on_log(message)
    """

    def __init__(
        self,
        *,
        device_id: str,
        get_nickname,
        get_save_dir,
        on_incoming=None,
        on_progress=None,
        on_event=None,
        on_log=None,
        port: int = TCP_PORT,
    ) -> None:
        super().__init__(daemon=True, name="LANShare-TransferServer")
        self.device_id = device_id
        self.get_nickname = get_nickname
        self.get_save_dir = get_save_dir
        self.on_incoming = on_incoming
        self.on_progress = on_progress
        self.on_event = on_event
        self.on_log = on_log
        self.port = port

        self._stop_event = threading.Event()
        self._sock: socket.socket | None = None

    # ------------------------------------------------------------ управление

    def stop(self) -> None:
        self._stop_event.set()
        sock = self._sock
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    # ---------------------------------------------------------------- поток

    def run(self) -> None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", self.port))
            sock.listen(16)
            sock.settimeout(0.5)
        except OSError as exc:
            self._log(f"Не удалось открыть TCP-порт {self.port}: {exc}")
            return

        self._sock = sock
        self._log(f"TCP-приём запущен на порту {self.port}")

        try:
            while not self._stop_event.is_set():
                try:
                    conn, addr = sock.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                worker = threading.Thread(
                    target=self._handle_connection, args=(conn, addr),
                    daemon=True, name="LANShare-Receive",
                )
                worker.start()
        finally:
            try:
                sock.close()
            except Exception:
                pass
            self._sock = None

    # ------------------------------------------------------------- обработка

    def _handle_connection(self, conn: socket.socket, addr) -> None:
        peer_ip = addr[0] if addr else ""
        transfer_id = ""
        try:
            _tune_socket(conn)
            conn.settimeout(HANDSHAKE_TIMEOUT)
            header = _recv_json(conn)
            if header.get("magic") != MAGIC:
                _send_json(conn, {"status": "reject", "reason": "неверный формат запроса"})
                return

            kind = str(header.get("type") or "file")
            if kind not in ("file", "folder"):
                _send_json(conn, {"status": "reject", "reason": "неизвестный тип передачи"})
                return

            try:
                size = int(header.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            if size < 0:
                _send_json(conn, {"status": "reject", "reason": "некорректный размер"})
                return

            transfer_id = str(header.get("transfer_id") or uuid.uuid4().hex[:12])
            name = _safe_name(str(header.get("name") or "file"))
            sender_name = str(header.get("sender_name") or peer_ip) or peer_ip

            request = {
                "transfer_id": transfer_id,
                "kind": kind,
                "name": name,
                "size": size,
                "sender_name": sender_name,
                "sender_id": str(header.get("sender_id") or ""),
                "peer_ip": peer_ip,
            }

            decision = {"status": "reject", "reason": "приём недоступен"}
            if self.on_incoming:
                try:
                    decision = self.on_incoming(request) or decision
                except Exception as exc:
                    decision = {"status": "reject", "reason": str(exc)}

            if str(decision.get("status")) != "ok":
                _send_json(conn, {"status": "reject",
                                  "reason": decision.get("reason") or "отклонено"})
                return

            mode = str(decision.get("mode") or "new")
            save_name = _safe_name(str(decision.get("save_name") or name))
            save_dir = Path(self.get_save_dir())
            save_dir.mkdir(parents=True, exist_ok=True)
            dest = self._resolve_destination(save_dir, save_name, mode, kind)

            _send_json(conn, {
                "status": "ok",
                "mode": mode,
                "save_name": dest.name,
                "name": self.get_nickname(),
            })

            self._event(transfer_id, "started", kind=kind, name=name, size=size,
                        peer_name=sender_name, peer_ip=peer_ip, save_name=dest.name)

            suffix = ".zip" if kind == "folder" else ".part"
            temp = save_dir / f".lanshare_{transfer_id}{suffix}"
            try:
                with open(temp, "wb") as fp:
                    conn.settimeout(DATA_TIMEOUT)
                    _recv_payload(
                        conn, fp, size,
                        lambda processed, total, speed: self._progress(
                            transfer_id, processed, total, speed),
                    )
                self._finalize(temp, dest, kind, mode, save_dir)
            except Exception:
                remove_path(temp)
                raise

            conn.settimeout(ACK_TIMEOUT)
            _send_json(conn, {"status": "done", "path": str(dest)})
            self._event(transfer_id, "completed", path=str(dest))
        except (socket.timeout, TimeoutError):
            self._event(transfer_id, "failed", error="превышено время ожидания")
        except OSError as exc:
            self._event(transfer_id, "failed", error=f"соединение прервано ({exc})")
        except Exception as exc:
            self._event(transfer_id, "failed", error=str(exc))
        finally:
            try:
                conn.close()
            except Exception:
                pass

    @staticmethod
    def _resolve_destination(save_dir: Path, name: str, mode: str, kind: str) -> Path:
        """Определяет итоговый путь с учётом режима разрешения конфликта имён."""
        target = save_dir / name
        if mode == "copy":
            target = unique_path(target, is_dir=(kind == "folder"))
        return target

    @staticmethod
    def _finalize(temp: Path, dest: Path, kind: str, mode: str, save_dir: Path) -> None:
        """Превращает принятый временный файл в итоговый файл или папку."""
        if kind == "folder":
            # При перезаписи старая папка заменяется полностью.
            if mode == "overwrite" and dest.exists():
                remove_path(dest)
            dest.mkdir(parents=True, exist_ok=True)
            unzip_archive(temp, dest)
            remove_path(temp)
        else:
            if mode == "overwrite" and dest.exists():
                try:
                    dest.unlink()
                except OSError:
                    pass
            os.replace(temp, dest)

    # -------------------------------------------------------------- колбэки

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


# --------------------------------------------------------------------- клиент

class TransferClient:
    """TCP-клиент отправки одного файла или одной папки.

    Колбэки:
        on_progress(transfer_id, sent, total, speed)
        on_event(transfer_id, event, **data)   события: packing, sending,
                                               completed, rejected, failed
        on_log(message)
    """

    def __init__(
        self,
        *,
        device_id: str,
        get_nickname,
        on_progress=None,
        on_event=None,
        on_log=None,
    ) -> None:
        self.device_id = device_id
        self.get_nickname = get_nickname
        self.on_progress = on_progress
        self.on_event = on_event
        self.on_log = on_log

    def send_path(self, path, peer_ip: str, peer_port: int, transfer_id: str) -> str:
        """Отправляет файл или папку и возвращает итоговый статус.

        Возвращает: "completed" | "rejected" | "failed".
        """
        source_path = Path(path)
        is_folder = source_path.is_dir()
        kind = "folder" if is_folder else "file"
        temp_zip: str | None = None
        source_file: str = str(source_path)
        send_name = source_path.name or "file"

        try:
            if is_folder:
                self._event(transfer_id, "packing")
                temp_zip = zip_folder(source_path)
                source_file = temp_zip
                try:
                    size = os.path.getsize(temp_zip)
                except OSError:
                    size = 0
            else:
                try:
                    size = source_path.stat().st_size
                except OSError:
                    size = 0

            try:
                sock = socket.create_connection((peer_ip, int(peer_port)),
                                                timeout=HANDSHAKE_TIMEOUT)
            except OSError as exc:
                self._event(transfer_id, "failed", error=f"сеть недоступна ({exc})")
                return "failed"

            try:
                _tune_socket(sock)
                sock.settimeout(HANDSHAKE_TIMEOUT)
                header = {
                    "magic": MAGIC,
                    "version": PROTOCOL_VERSION,
                    "type": kind,
                    "transfer_id": transfer_id,
                    "name": send_name,
                    "size": size,
                    "sender_name": self.get_nickname(),
                    "sender_id": self.device_id,
                }
                _send_json(sock, header)
                response = _recv_json(sock)

                if str(response.get("status")) != "ok":
                    reason = str(response.get("reason") or "получатель отклонил передачу")
                    self._event(transfer_id, "rejected", reason=reason)
                    return "rejected"

                self._event(transfer_id, "sending")
                sock.settimeout(DATA_TIMEOUT)
                with open(source_file, "rb") as fp:
                    _send_payload(
                        sock, fp, size,
                        lambda processed, total, speed: self._progress(
                            transfer_id, processed, total, speed),
                    )

                sock.settimeout(ACK_TIMEOUT)
                ack = _recv_json(sock)
                if str(ack.get("status")) == "done":
                    self._event(transfer_id, "completed", path=str(ack.get("path") or ""))
                    return "completed"
                error = str(ack.get("reason") or "получатель не подтвердил приём")
                self._event(transfer_id, "failed", error=error)
                return "failed"
            finally:
                try:
                    sock.close()
                except Exception:
                    pass
        except (socket.timeout, TimeoutError):
            self._event(transfer_id, "failed", error="превышено время ожидания")
            return "failed"
        except OSError as exc:
            self._event(transfer_id, "failed", error=f"сеть недоступна ({exc})")
            return "failed"
        except Exception as exc:
            self._event(transfer_id, "failed", error=str(exc))
            return "failed"
        finally:
            if temp_zip:
                remove_path(temp_zip)

    # -------------------------------------------------------------- колбэки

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
