"""Главное окно LANShare.

Два режима работы (переключатель вверху окна):

  * «Локальная сеть (LAN)» — поиск устройств по UDP-broadcast и передача
    файлов/папок по TCP (существующий функционал);
  * «С телефона (Код)» — приём файла с телефона через сервер-ретранслятор:
    приложение получает 6-значный код, телефон загружает файл, приложение
    скачивает его по тому же коду.

Сетевые операции выполняются в отдельных потоках; интерфейс обновляется через
потокобезопасную очередь queue.Queue и периодический разбор в потоке Tk.
"""

from __future__ import annotations

import queue
import threading
import time
import uuid
from pathlib import Path

import customtkinter as ctk

from network.cloud_bridge import CloudBridge
from network.discovery import DiscoveryService, Peer
from network.transfer import TCP_PORT, TransferClient, TransferServer
from ui.widgets import (
    BG_COLOR,
    ERROR_COLOR,
    FONT_CODE,
    FONT_SMALL,
    FONT_TITLE,
    FONT_UI,
    MUTED_COLOR,
    OK_COLOR,
    PANEL_COLOR,
    TEXT_COLOR,
    DeviceCard,
    TransferRow,
    format_size,
)
from utils.archiver import folder_total_size
from utils.config import Config

MODE_LAN = "Локальная сеть (LAN)"
MODE_PHONE = "С телефона (Код)"

# Таймаут ожидания ответа пользователя в диалоге (защита от «зависшего» соединения).
DIALOG_WAIT_SECONDS = 300.0


class MainWindow(ctk.CTk):
    """Главное окно приложения."""

    def __init__(self) -> None:
        super().__init__()

        self.cfg = Config()

        self.title("LANShare — локальный файлообменник")
        self.geometry("1080x700")
        self.minsize(960, 620)
        self.configure(fg_color=BG_COLOR)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # --------------------------------------------------------- состояние
        self._ui_queue: queue.Queue = queue.Queue()
        self._pending: dict = {}              # req_id -> (Event, box)
        self._dialog_open = False
        self._rows: dict = {}                 # transfer_id -> TransferRow
        self._local_paths: dict = {}          # transfer_id -> локальный путь
        self._row_widgets: list = []          # виджеты строк в порядке отображения
        self._device_cards: dict = {}         # device_id -> DeviceCard
        self._selected_peer: Peer | None = None
        self._mode = MODE_LAN
        self._room_deadline: float | None = None

        # ----------------------------------------------------------- сервисы
        self.discovery = DiscoveryService(
            get_nickname=lambda: self.cfg.nickname,
            tcp_port=TCP_PORT,
            device_id=self.cfg.device_id,
            on_peers_changed=lambda peers: self._push("peers", peers),
            on_log=self._push_log,
        )
        self.server = TransferServer(
            device_id=self.cfg.device_id,
            get_nickname=lambda: self.cfg.nickname,
            get_save_dir=lambda: self.cfg.save_dir,
            on_incoming=self._on_incoming,
            on_progress=lambda tid, p, t, s: self._push("progress", tid, p, t, s),
            on_event=lambda tid, ev, **d: self._push("event", "in", tid, ev, d),
            on_log=self._push_log,
            port=TCP_PORT,
        )
        self.client = TransferClient(
            device_id=self.cfg.device_id,
            get_nickname=lambda: self.cfg.nickname,
            on_progress=lambda tid, p, t, s: self._push("progress", tid, p, t, s),
            on_event=lambda tid, ev, **d: self._push("event", "out", tid, ev, d),
            on_log=self._push_log,
        )
        self.bridge = CloudBridge(
            get_save_dir=lambda: self.cfg.save_dir,
            get_auto_accept=lambda: self.cfg.auto_accept,
            on_log=self._push_log,
            on_code=lambda code, expires: self._push("code", code, expires),
            on_status=lambda text: self._push("status", text),
            on_progress=lambda tid, p, t, s: self._push("progress", tid, p, t, s),
            on_event=lambda tid, ev, **d: self._push("event", "cloud", tid, ev, d),
            ask_incoming=self._ask_incoming_dialog,
            ask_duplicate=self._ask_duplicate_dialog,
        )

        # -------------------------------------------------------------- окно
        self._build_ui()
        self._load_history()

        self.discovery.start()
        self.server.start()

        self.after(80, self._drain_queue)
        self.after(1000, self._tick_timer)
        self._set_status(f"LANShare готов. Ник: {self.cfg.nickname}")

    # =====================================================================
    # Потокобезопасные «мосты» из сетевых потоков в интерфейс
    # =====================================================================

    def _push(self, tag: str, *args) -> None:
        self._ui_queue.put((tag, *args))

    def _push_log(self, message: str) -> None:
        self._ui_queue.put(("log", message))

    def _ask_ui(self, ask_kind: str, payload: dict,
                timeout: float = DIALOG_WAIT_SECONDS):
        """Запрашивает решение у пользователя из фонового потока (ждёт ответ)."""
        event = threading.Event()
        box: dict = {}
        req_id = uuid.uuid4().hex
        self._pending[req_id] = (event, box)
        self._ui_queue.put(("ask", req_id, ask_kind, payload))
        event.wait(timeout)
        self._pending.pop(req_id, None)
        return box.get("result")

    # =====================================================================
    # Построение интерфейса
    # =====================================================================

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=0, minsize=360)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(1, weight=1)

        # Переключатель режимов.
        top = ctk.CTkFrame(self, fg_color=PANEL_COLOR, corner_radius=0)
        top.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.mode_switch = ctk.CTkSegmentedButton(
            top, values=[MODE_LAN, MODE_PHONE], command=self._on_mode_change,
            font=FONT_UI,
        )
        self.mode_switch.set(MODE_LAN)
        self.mode_switch.pack(padx=14, pady=12, anchor="w")

        # Левая панель с двумя «страницами» (LAN и телефон).
        self.left = ctk.CTkFrame(self, fg_color=PANEL_COLOR, corner_radius=0)
        self.left.grid(row=1, column=0, sticky="nsew")
        self.left.grid_rowconfigure(0, weight=1)
        self.left.grid_columnconfigure(0, weight=1)

        self.left_lan = ctk.CTkFrame(self.left, fg_color="transparent")
        self.left_phone = ctk.CTkFrame(self.left, fg_color="transparent")
        for frame in (self.left_lan, self.left_phone):
            frame.grid(row=0, column=0, sticky="nsew")
        self._build_left_lan()
        self._build_left_phone()

        # Правая панель: получатель, кнопки отправки, история передач.
        right = ctk.CTkFrame(self, fg_color=BG_COLOR, corner_radius=0)
        right.grid(row=1, column=1, sticky="nsew")
        right.grid_columnconfigure(0, weight=1)
        right.grid_rowconfigure(1, weight=1)

        header = ctk.CTkFrame(right, fg_color=PANEL_COLOR, corner_radius=0)
        header.grid(row=0, column=0, sticky="ew")
        self.recipient_label = ctk.CTkLabel(
            header, text="Получатель: не выбран", font=FONT_TITLE,
            text_color=TEXT_COLOR, anchor="w",
        )
        self.recipient_label.pack(side="left", padx=14, pady=14)

        self.btn_send_files = ctk.CTkButton(
            header, text="Отправить файлы", width=150, command=self._send_files)
        self.btn_send_files.pack(side="right", padx=(8, 14), pady=14)
        self.btn_send_folder = ctk.CTkButton(
            header, text="Отправить папку", width=150, command=self._send_folder)
        self.btn_send_folder.pack(side="right", padx=0, pady=14)

        hist_title = ctk.CTkLabel(right, text="ИСТОРИЯ ПЕРЕДАЧ", font=FONT_SMALL,
                                  text_color=MUTED_COLOR, anchor="w")
        hist_title.grid(row=1, column=0, sticky="new", padx=14, pady=(10, 0))
        self.history_frame = ctk.CTkScrollableFrame(right, fg_color=BG_COLOR)
        self.history_frame.grid(row=1, column=0, sticky="nsew", padx=8, pady=(30, 8))

        self.left_lan.tkraise()

    def _build_left_lan(self) -> None:
        frame = self.left_lan

        ctk.CTkLabel(frame, text="ВАШ НИК", font=FONT_SMALL,
                     text_color=MUTED_COLOR, anchor="w").pack(
            fill="x", padx=14, pady=(14, 4))
        nick_row = ctk.CTkFrame(frame, fg_color="transparent")
        nick_row.pack(fill="x", padx=14)
        self.nick_entry = ctk.CTkEntry(nick_row, font=FONT_UI)
        self.nick_entry.pack(side="left", fill="x", expand=True)
        self.nick_entry.insert(0, self.cfg.nickname)
        ctk.CTkButton(nick_row, text="Применить", width=100,
                      command=self._apply_nickname).pack(side="left", padx=(8, 0))

        ctk.CTkLabel(frame, text="УСТРОЙСТВА В СЕТИ", font=FONT_SMALL,
                     text_color=MUTED_COLOR, anchor="w").pack(
            fill="x", padx=14, pady=(16, 4))
        self.devices_frame = ctk.CTkScrollableFrame(frame, fg_color="transparent",
                                                    height=220)
        self.devices_frame.pack(fill="both", expand=True, padx=8)

        ctk.CTkLabel(frame, text="ПАПКА СОХРАНЕНИЯ", font=FONT_SMALL,
                     text_color=MUTED_COLOR, anchor="w").pack(
            fill="x", padx=14, pady=(16, 4))
        self.save_dir_label = ctk.CTkLabel(
            frame, text=self.cfg.save_dir, font=FONT_SMALL, text_color=TEXT_COLOR,
            anchor="w", justify="left", wraplength=320)
        self.save_dir_label.pack(fill="x", padx=14)
        ctk.CTkButton(frame, text="Выбрать папку", command=self._choose_save_dir,
                      width=140).pack(anchor="w", padx=14, pady=(6, 4))

        self.auto_accept_var = ctk.BooleanVar(value=self.cfg.auto_accept)
        ctk.CTkCheckBox(
            frame, text="Принимать все файлы автоматически",
            variable=self.auto_accept_var, command=self._toggle_auto_accept,
            font=FONT_SMALL,
        ).pack(anchor="w", padx=14, pady=(8, 6))

        self.status_label = ctk.CTkLabel(
            frame, text="", font=FONT_SMALL, text_color=MUTED_COLOR,
            anchor="w", justify="left", wraplength=330)
        self.status_label.pack(fill="x", side="bottom", padx=14, pady=10)

    def _build_left_phone(self) -> None:
        frame = self.left_phone

        ctk.CTkLabel(frame, text="ПЕРЕДАЧА С ТЕЛЕФОНА", font=FONT_SMALL,
                     text_color=MUTED_COLOR, anchor="w").pack(
            fill="x", padx=14, pady=(14, 6))

        self.btn_get_code = ctk.CTkButton(
            frame, text="Получить код", height=40, font=FONT_UI,
            command=self._get_code)
        self.btn_get_code.pack(fill="x", padx=14, pady=(0, 14))

        self.code_label = ctk.CTkLabel(
            frame, text="— — —", font=FONT_CODE, text_color=TEXT_COLOR)
        self.code_label.pack(fill="x", padx=14, pady=(6, 2))
        ctk.CTkLabel(frame, text="Введите этот код на телефоне",
                     font=FONT_SMALL, text_color=MUTED_COLOR).pack(pady=(0, 12))

        ctk.CTkLabel(frame, text="АДРЕС ДЛЯ ТЕЛЕФОНА", font=FONT_SMALL,
                     text_color=MUTED_COLOR, anchor="w").pack(
            fill="x", padx=14, pady=(6, 4))
        self.relay_link_label = ctk.CTkLabel(
            frame, text=self.cfg.relay_url, font=FONT_SMALL, text_color=TEXT_COLOR,
            anchor="w", justify="left", wraplength=320)
        self.relay_link_label.pack(fill="x", padx=14)

        link_row = ctk.CTkFrame(frame, fg_color="transparent")
        link_row.pack(fill="x", padx=14, pady=(8, 4))
        self.btn_copy_link = ctk.CTkButton(
            link_row, text="Копировать ссылку", width=160,
            command=self._copy_link, state="disabled")
        self.btn_copy_link.pack(side="left")
        self.timer_label = ctk.CTkLabel(
            link_row, text="15:00", font=FONT_TITLE, text_color=TEXT_COLOR)
        self.timer_label.pack(side="right")

        self.phone_status_label = ctk.CTkLabel(
            frame, text="", font=FONT_SMALL, text_color=MUTED_COLOR,
            anchor="w", justify="left", wraplength=320)
        self.phone_status_label.pack(fill="x", padx=14, pady=(8, 4))

        ctk.CTkLabel(frame, text="АДРЕС СЕРВЕРА (relay_url)", font=FONT_SMALL,
                     text_color=MUTED_COLOR, anchor="w").pack(
            fill="x", padx=14, pady=(16, 4))
        self.relay_entry = ctk.CTkEntry(frame, font=FONT_SMALL)
        self.relay_entry.pack(fill="x", padx=14)
        self.relay_entry.insert(0, self.cfg.relay_url)
        ctk.CTkButton(frame, text="Сохранить адрес", width=160,
                      command=self._save_relay_url).pack(anchor="w", padx=14,
                                                         pady=(8, 6))
        ctk.CTkLabel(
            frame, text="Адрес можно изменить при переезде на внутренний сервер.",
            font=FONT_SMALL, text_color=MUTED_COLOR, anchor="w",
            justify="left", wraplength=320).pack(fill="x", padx=14)

    # =====================================================================
    # Разбор событий из очереди (выполняется в потоке Tk)
    # =====================================================================

    def _drain_queue(self) -> None:
        if self._dialog_open:
            self.after(80, self._drain_queue)
            return
        try:
            while True:
                item = self._ui_queue.get_nowait()
                self._handle_ui_item(item)
        except queue.Empty:
            pass
        self.after(80, self._drain_queue)

    def _handle_ui_item(self, item: tuple) -> None:
        tag = item[0]
        if tag == "log":
            self._set_status(item[1])
        elif tag == "status":
            self._set_status(item[1])
            self.phone_status_label.configure(text=item[1])
        elif tag == "peers":
            self._refresh_devices(item[1])
        elif tag == "code":
            self._on_code_ready(item[1], item[2])
        elif tag == "progress":
            self._on_progress(item[1], item[2], item[3], item[4])
        elif tag == "event":
            self._on_transfer_event(item[1], item[2], item[3], item[4])
        elif tag == "ask":
            self._handle_ask(item[1], item[2], item[3])

    def _handle_ask(self, req_id: str, ask_kind: str, payload: dict) -> None:
        self._dialog_open = True
        try:
            if ask_kind == "incoming":
                accepted = _IncomingDialog(self, payload).result
                result: object = {"accepted": bool(accepted)}
            elif ask_kind == "duplicate":
                result = _DuplicateDialog(self, payload.get("name", "")).result
            else:
                result = None
        finally:
            self._dialog_open = False
            entry = self._pending.pop(req_id, None)
            if entry:
                event, box = entry
                box["result"] = result
                event.set()

    # =====================================================================
    # Отображение устройств и выбор получателя
    # =====================================================================

    def _refresh_devices(self, peers: list) -> None:
        for child in list(self.devices_frame.winfo_children()):
            child.destroy()
        self._device_cards.clear()

        if not peers:
            ctk.CTkLabel(self.devices_frame, text="Поиск устройств…",
                         font=FONT_SMALL, text_color=MUTED_COLOR).pack(pady=10)
            return

        for peer in peers:
            card = DeviceCard(self.devices_frame, peer, on_select=self._select_peer)
            card.pack(fill="x", padx=4, pady=4)
            self._device_cards[peer.device_id] = card
            if self._selected_peer and self._selected_peer.device_id == peer.device_id:
                card.set_selected(True)

    def _select_peer(self, peer: Peer) -> None:
        self._selected_peer = peer
        for device_id, card in self._device_cards.items():
            card.set_selected(device_id == peer.device_id)
        self.recipient_label.configure(text=f"Получатель: {peer.name} ({peer.ip})")
        self._set_status(f"Выбран получатель: {peer.name} ({peer.ip})")

    # =====================================================================
    # Действия в режиме локальной сети
    # =====================================================================

    def _apply_nickname(self) -> None:
        value = self.nick_entry.get().strip()
        if not value:
            self._set_status("Ник не может быть пустым.")
            return
        self.cfg.nickname = value
        self.nick_entry.delete(0, "end")
        self.nick_entry.insert(0, self.cfg.nickname)
        self._set_status(f"Ник изменён: {self.cfg.nickname}")

    def _choose_save_dir(self) -> None:
        from tkinter import filedialog

        chosen = filedialog.askdirectory(title="Папка для сохранения файлов")
        if chosen:
            self.cfg.save_dir = chosen
            self.save_dir_label.configure(text=self.cfg.save_dir)
            self._set_status(f"Папка сохранения: {self.cfg.save_dir}")

    def _toggle_auto_accept(self) -> None:
        self.cfg.auto_accept = bool(self.auto_accept_var.get())
        state = "включён" if self.cfg.auto_accept else "выключен"
        self._set_status(f"Автоприём {state}.")

    def _send_files(self) -> None:
        from tkinter import filedialog

        if not self._selected_peer:
            self._set_status("Сначала выберите устройство в списке слева.")
            return
        paths = filedialog.askopenfilenames(title="Выберите файлы для отправки")
        for path in paths:
            self._start_send(path)

    def _send_folder(self) -> None:
        from tkinter import filedialog

        if not self._selected_peer:
            self._set_status("Сначала выберите устройство в списке слева.")
            return
        chosen = filedialog.askdirectory(title="Выберите папку для отправки")
        if chosen:
            self._start_send(chosen)

    def _start_send(self, path: str) -> None:
        peer = self._selected_peer
        if not peer:
            return
        source = Path(path)
        is_folder = source.is_dir()
        if is_folder:
            try:
                size = folder_total_size(source)
            except Exception:
                size = 0
        else:
            try:
                size = source.stat().st_size
            except OSError:
                size = 0

        transfer_id = uuid.uuid4().hex[:12]
        self._local_paths[transfer_id] = str(source)

        entry = {
            "id": transfer_id,
            "direction": "out",
            "name": source.name,
            "size": size,
            "is_folder": is_folder,
            "peer_name": peer.name,
            "peer_ip": peer.ip,
            "status": "sending",
            "path": str(source),
        }
        self.cfg.add_history(entry)
        self._add_row(entry, status_text="Подготовка…")

        threading.Thread(
            target=self.client.send_path,
            args=(str(source), peer.ip, peer.tcp_port, transfer_id),
            daemon=True, name="LANShare-Send",
        ).start()

    # =====================================================================
    # События передачи (прогресс и статусы)
    # =====================================================================

    def _on_progress(self, transfer_id: str, processed: int, total: int,
                     speed: float) -> None:
        row = self._rows.get(transfer_id)
        if row and total > 0:
            row.set_progress(processed / total, speed)

    def _on_transfer_event(self, source: str, transfer_id: str, event: str,
                           data: dict) -> None:
        if event == "started":
            if source == "in":
                self._create_incoming_row(transfer_id, data)
            return

        row = self._rows.get(transfer_id)
        if row is None:
            return

        if event == "packing":
            row.set_status("Упаковка папки в .zip…", MUTED_COLOR)
        elif event == "sending":
            row.set_status("Отправка…", MUTED_COLOR)
        elif event == "completed":
            path = data.get("path") or self._local_paths.get(transfer_id, "")
            row.set_progress(1.0)
            peer = row.entry.get("peer_name") or row.entry.get("peer_ip") or ""
            if row.entry.get("direction") == "out":
                row.set_status(f"Готово · Отправлено в {peer}", OK_COLOR)
                open_path = self._local_paths.get(transfer_id, path)
            else:
                row.set_status(f"Готово · Сохранено в {Path(path).parent}", OK_COLOR)
                open_path = path
            row.set_open_path(open_path)
            self.cfg.update_history(transfer_id, status="completed", path=open_path)
        elif event == "rejected":
            row.set_status("Отклонено", ERROR_COLOR)
            self.cfg.update_history(transfer_id, status="rejected")
        elif event == "failed":
            error = data.get("error") or "неизвестная ошибка"
            row.set_status(f"Ошибка передачи: {error}", ERROR_COLOR)
            self.cfg.update_history(transfer_id, status="failed")

    def _create_incoming_row(self, transfer_id: str, data: dict) -> None:
        entry = {
            "id": transfer_id,
            "direction": "in",
            "name": data.get("name", ""),
            "size": data.get("size", 0),
            "is_folder": data.get("kind") == "folder",
            "peer_name": data.get("peer_name", ""),
            "peer_ip": data.get("peer_ip", ""),
            "status": "receiving",
            "path": "",
        }
        self.cfg.add_history(entry)
        self._add_row(entry, status_text="Приём…")

    # =====================================================================
    # Приём в режиме локальной сети (решение о приёме и дубликаты)
    # =====================================================================

    def _on_incoming(self, request: dict) -> dict:
        name = request.get("name", "file")
        save_dir = Path(self.cfg.save_dir)

        if self.cfg.auto_accept:
            target = save_dir / name
            mode = "copy" if target.exists() else "new"
            return {"status": "ok", "mode": mode, "save_name": name}

        decision = self._ask_ui("incoming", request)
        if not decision or not decision.get("accepted"):
            return {"status": "reject", "reason": "получатель отклонил передачу"}

        mode = "new"
        target = save_dir / name
        if target.exists():
            choice = self._ask_ui("duplicate", {"name": name})
            if not choice or choice == "cancel":
                return {"status": "reject", "reason": "приём отменён"}
            mode = "overwrite" if choice == "overwrite" else "copy"
        return {"status": "ok", "mode": mode, "save_name": name}

    def _ask_incoming_dialog(self, info: dict) -> bool:
        result = self._ask_ui("incoming", info)
        return bool(result and result.get("accepted"))

    def _ask_duplicate_dialog(self, name: str) -> str:
        result = self._ask_ui("duplicate", {"name": name})
        return str(result or "cancel")

    # =====================================================================
    # Режим «С телефона (Код)»
    # =====================================================================

    def _get_code(self) -> None:
        url = self.relay_entry.get().strip() or self.cfg.relay_url
        self.cfg.relay_url = url
        self.relay_link_label.configure(text=self.cfg.relay_url)
        self.btn_get_code.configure(state="disabled")
        self.code_label.configure(text="— — —")
        self.timer_label.configure(text="15:00")
        self.phone_status_label.configure(text="Подключение к серверу…",
                                          text_color=MUTED_COLOR)
        self._set_status("Подключение к серверу…")
        self.bridge.start_session(self.cfg.relay_url)

    def _on_code_ready(self, code: str, expires_in: int) -> None:
        formatted = f"{code[:3]} {code[3:]}" if len(code) == 6 else code
        self.code_label.configure(text=formatted)
        self.btn_get_code.configure(state="normal")
        self.btn_copy_link.configure(state="normal")
        self._room_deadline = time.time() + int(expires_in)
        self.phone_status_label.configure(
            text="Ожидание файла с телефона…", text_color=TEXT_COLOR)

    def _copy_link(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self.cfg.relay_url)
        self.phone_status_label.configure(
            text="Ссылка скопирована. Откройте её в браузере телефона.",
            text_color=OK_COLOR)

    def _save_relay_url(self) -> None:
        value = self.relay_entry.get().strip()
        if not value:
            self._set_status("Адрес сервера не может быть пустым.")
            return
        self.cfg.relay_url = value
        self.relay_entry.delete(0, "end")
        self.relay_entry.insert(0, self.cfg.relay_url)
        self.relay_link_label.configure(text=self.cfg.relay_url)
        self._set_status(f"Адрес сервера сохранён: {self.cfg.relay_url}")

    def _tick_timer(self) -> None:
        if self._room_deadline:
            remaining = int(self._room_deadline - time.time())
            if remaining <= 0:
                self.timer_label.configure(text="00:00")
                self._room_deadline = None
            else:
                self.timer_label.configure(text=f"{remaining // 60:02d}:{remaining % 60:02d}")
        self.after(1000, self._tick_timer)

    def _on_mode_change(self, value: str) -> None:
        self._mode = value
        if value == MODE_LAN:
            self.left_lan.tkraise()
            self.recipient_label.configure(
                text="Получатель: не выбран" if not self._selected_peer
                else f"Получатель: {self._selected_peer.name} "
                     f"({self._selected_peer.ip})")
            self.btn_send_files.configure(state="normal")
            self.btn_send_folder.configure(state="normal")
        else:
            self.left_phone.tkraise()
            self.recipient_label.configure(
                text="Режим «С телефона (Код)» — приём файла с телефона")
            self.btn_send_files.configure(state="disabled")
            self.btn_send_folder.configure(state="disabled")

    # =====================================================================
    # История передач
    # =====================================================================

    def _add_row(self, entry: dict, status_text: str = "") -> TransferRow:
        if status_text:
            entry = dict(entry)
            entry["status_text"] = status_text
        row = TransferRow(self.history_frame, entry)
        row.set_open_path(entry.get("path", ""))
        if self._row_widgets:
            row.pack(fill="x", padx=8, pady=6, before=self._row_widgets[0])
        else:
            row.pack(fill="x", padx=8, pady=6)
        self._row_widgets.insert(0, row)
        transfer_id = entry.get("id")
        if transfer_id:
            self._rows[transfer_id] = row
        return row

    def _load_history(self) -> None:
        for entry in self.cfg.history():
            status = entry.get("status", "")
            if status == "completed":
                text, color = "Готово", OK_COLOR
            elif status in ("failed", "rejected"):
                text, color = "Ошибка", ERROR_COLOR
            else:
                text, color = "Ожидание", MUTED_COLOR
            data = dict(entry)
            data["status_text"] = text
            row = self._add_row(data, status_text=text)
            row.set_status(text, color)
            if status == "completed":
                row.set_progress(1.0)
            row.set_open_path(entry.get("path", ""))

    # =====================================================================
    # Прочее
    # =====================================================================

    def _set_status(self, message: str) -> None:
        try:
            self.status_label.configure(text=message)
        except Exception:
            pass

    def _on_close(self) -> None:
        try:
            self.bridge.stop()
            self.discovery.stop()
            self.server.stop()
            self.cfg.save()
        except Exception:
            pass
        self.destroy()


# =====================================================================
# Диалоговые окна
# =====================================================================

class _IncomingDialog(ctk.CTkToplevel):
    """Окно подтверждения входящей передачи."""

    def __init__(self, master, info: dict) -> None:
        super().__init__(master)
        self.result = False

        self.title("Входящая передача")
        self.configure(fg_color=PANEL_COLOR)
        self.resizable(False, False)
        self.transient(master)

        sender = info.get("sender_name") or info.get("peer_name") or "Неизвестный"
        sender_ip = info.get("peer_ip", "")
        name = info.get("name", "")
        size = info.get("size", 0)

        ctk.CTkLabel(
            self, text=f"Пользователь {sender} ({sender_ip})",
            font=FONT_TITLE, text_color=TEXT_COLOR, wraplength=360,
            justify="left").pack(padx=20, pady=(20, 6))
        ctk.CTkLabel(
            self, text=f"хочет отправить «{name}» ({format_size(size)})",
            font=FONT_UI, text_color=TEXT_COLOR, wraplength=360,
            justify="left").pack(padx=20, pady=(0, 16))

        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(padx=20, pady=(0, 20), fill="x")
        ctk.CTkButton(row, text="Принять", width=140,
                      command=self._accept).pack(side="left", expand=True,
                                                 padx=(0, 6))
        ctk.CTkButton(row, text="Отклонить", width=140, fg_color="#5a3a3a",
                      hover_color="#6d4646",
                      command=self._reject).pack(side="left", expand=True,
                                                 padx=(6, 0))

        self.protocol("WM_DELETE_WINDOW", self._reject)
        self._center(master)
        self.grab_set()
        self.lift()
        self.wait_window(self)

    def _accept(self) -> None:
        self.result = True
        self.destroy()

    def _reject(self) -> None:
        self.result = False
        self.destroy()

    def _center(self, master) -> None:
        self.update_idletasks()
        try:
            x = master.winfo_rootx() + (master.winfo_width() - self.winfo_width()) // 2
            y = master.winfo_rooty() + (master.winfo_height() - self.winfo_height()) // 3
            self.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        except Exception:
            pass


class _DuplicateDialog(ctk.CTkToplevel):
    """Диалог защиты от перезаписи: перезаписать / сохранить копией / отмена."""

    def __init__(self, master, name: str) -> None:
        super().__init__(master)
        self.result = "cancel"

        self.title("Файл уже существует")
        self.configure(fg_color=PANEL_COLOR)
        self.resizable(False, False)
        self.transient(master)

        ctk.CTkLabel(
            self, text=f"Файл «{name}» уже существует.",
            font=FONT_TITLE, text_color=TEXT_COLOR, wraplength=360,
            justify="left").pack(padx=20, pady=(20, 6))
        ctk.CTkLabel(
            self, text="Вы точно хотите скачать его ещё раз?",
            font=FONT_UI, text_color=MUTED_COLOR, wraplength=360,
            justify="left").pack(padx=20, pady=(0, 16))

        ctk.CTkButton(self, text="Перезаписать", width=320,
                      command=lambda: self._choose("overwrite")).pack(
            padx=20, pady=4)
        ctk.CTkButton(self, text="Сохранить как копию", width=320,
                      command=lambda: self._choose("copy")).pack(
            padx=20, pady=4)
        ctk.CTkButton(self, text="Отмена", width=320, fg_color="#444444",
                      hover_color="#555555",
                      command=lambda: self._choose("cancel")).pack(
            padx=20, pady=(4, 20))

        self.protocol("WM_DELETE_WINDOW", lambda: self._choose("cancel"))
        self._center(master)
        self.grab_set()
        self.lift()
        self.wait_window(self)

    def _choose(self, value: str) -> None:
        self.result = value
        self.destroy()

    def _center(self, master) -> None:
        self.update_idletasks()
        try:
            x = master.winfo_rootx() + (master.winfo_width() - self.winfo_width()) // 2
            y = master.winfo_rooty() + (master.winfo_height() - self.winfo_height()) // 3
            self.geometry(f"+{max(x, 0)}+{max(y, 0)}")
        except Exception:
            pass
