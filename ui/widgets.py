"""Переиспользуемые элементы интерфейса: карточка устройства и строка передачи.

Строгий тёмный стиль (как в qBittorrent): фон #1e1e1e, панели #2b2b2b,
без градиентов и анимаций.
"""

from __future__ import annotations

import os
from pathlib import Path

import customtkinter as ctk

# ------------------------------------------------------------- цветовая схема

BG_COLOR = "#1e1e1e"          # фон окна
PANEL_COLOR = "#2b2b2b"       # панели
CARD_COLOR = "#333333"        # карточки устройств и строки передач
CARD_HOVER = "#3a3a3a"        # наведение
SELECT_COLOR = "#1f538d"      # выбранная карточка (акцент темы dark-blue)
TEXT_COLOR = "#e6e6e6"        # основной текст
MUTED_COLOR = "#9a9a9a"       # второстепенный текст
OK_COLOR = "#4caf72"          # успех
ERROR_COLOR = "#c0554f"       # ошибка

FONT_UI = ("Segoe UI", 12)
FONT_SMALL = ("Segoe UI", 11)
FONT_TITLE = ("Segoe UI", 13, "bold")
FONT_CODE = ("Consolas", 34, "bold")


def format_size(num_bytes: int) -> str:
    """Человекочитаемый размер: '4.2 МБ'."""
    try:
        value = float(num_bytes)
    except (TypeError, ValueError):
        return "0 Б"
    for unit in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if value < 1024 or unit == "ТБ":
            if unit == "Б":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} ТБ"


def format_speed(bytes_per_second: float) -> str:
    """Скорость в МБ/с (для мелких значений — в КБ/с)."""
    try:
        value = float(bytes_per_second)
    except (TypeError, ValueError):
        return "—"
    if value < 1024 * 1024:
        return f"{value / 1024:.0f} КБ/с"
    return f"{value / (1024 * 1024):.1f} МБ/с"


# ------------------------------------------------------------------ устройство

class DeviceCard(ctk.CTkFrame):
    """Карточка найденного в сети устройства: имя и адрес IP:порт."""

    def __init__(self, master, peer, on_select=None) -> None:
        super().__init__(master, fg_color=CARD_COLOR, corner_radius=8,
                         cursor="hand2")
        self.peer = peer
        self.on_select = on_select
        self.selected = False

        self._name = ctk.CTkLabel(
            self, text=peer.name, font=FONT_TITLE, text_color=TEXT_COLOR,
            anchor="w",
        )
        self._name.pack(fill="x", padx=12, pady=(10, 0))

        self._addr = ctk.CTkLabel(
            self, text=f"{peer.ip}:{peer.tcp_port}", font=FONT_SMALL,
            text_color=MUTED_COLOR, anchor="w",
        )
        self._addr.pack(fill="x", padx=12, pady=(0, 10))

        for widget in (self, self._name, self._addr):
            widget.bind("<Button-1>", self._clicked)
            widget.bind("<Enter>", self._hover_on)
            widget.bind("<Leave>", self._hover_off)

    def _clicked(self, _event=None) -> None:
        if self.on_select:
            self.on_select(self.peer)

    def _hover_on(self, _event=None) -> None:
        if not self.selected:
            self.configure(fg_color=CARD_HOVER)

    def _hover_off(self, _event=None) -> None:
        if not self.selected:
            self.configure(fg_color=CARD_COLOR)

    def set_selected(self, selected: bool) -> None:
        self.selected = bool(selected)
        self.configure(fg_color=SELECT_COLOR if self.selected else CARD_COLOR)


# -------------------------------------------------------------- строка передачи

class TransferRow(ctk.CTkFrame):
    """Строка истории передач: имя, адрес, прогресс, скорость, статус, «Открыть папку»."""

    def __init__(self, master, entry: dict) -> None:
        super().__init__(master, fg_color=CARD_COLOR, corner_radius=8)

        self.entry = entry
        self.path = str(entry.get("path") or "")

        direction = entry.get("direction", "in")
        arrow = "↑" if direction == "out" else "↓"
        peer_name = entry.get("peer_name") or entry.get("peer_ip") or ""
        peer_ip = entry.get("peer_ip") or ""
        peer_text = f"{peer_name} ({peer_ip})".strip(" ()")

        header = ctk.CTkFrame(self, fg_color="transparent")
        header.pack(fill="x", padx=12, pady=(8, 2))

        self._title = ctk.CTkLabel(
            header, text=f"{arrow} {entry.get('name', '')}", font=FONT_TITLE,
            text_color=TEXT_COLOR, anchor="w",
        )
        self._title.pack(side="left")

        self._size = ctk.CTkLabel(
            header, text=format_size(entry.get("size", 0)), font=FONT_SMALL,
            text_color=MUTED_COLOR,
        )
        self._size.pack(side="right")

        body = ctk.CTkFrame(self, fg_color="transparent")
        body.pack(fill="x", padx=12, pady=(0, 10))

        self._bar = ctk.CTkProgressBar(body, height=8)
        self._bar.pack(side="left", fill="x", expand=True)
        self._bar.set(0)

        self._percent = ctk.CTkLabel(
            body, text="0%", width=46, font=FONT_SMALL, text_color=TEXT_COLOR,
        )
        self._percent.pack(side="left", padx=(8, 8))

        self._open_btn = ctk.CTkButton(
            body, text="Открыть папку", width=120, height=26, font=FONT_SMALL,
            command=self._open_folder, state="disabled",
        )
        self._open_btn.pack(side="right")

        status_row = ctk.CTkFrame(self, fg_color="transparent")
        status_row.pack(fill="x", padx=12, pady=(0, 8))
        self._status = ctk.CTkLabel(
            status_row, text=entry.get("status_text", "Ожидание"),
            font=FONT_SMALL, text_color=MUTED_COLOR, anchor="w",
        )
        self._status.pack(side="left")
        self._speed = ctk.CTkLabel(
            status_row, text="", font=FONT_SMALL, text_color=MUTED_COLOR, anchor="e",
        )
        self._speed.pack(side="right")
        self._peer = ctk.CTkLabel(
            status_row, text=peer_text, font=FONT_SMALL, text_color=MUTED_COLOR,
        )
        self._peer.pack(side="right", padx=(0, 12))

        self.set_status(entry.get("status_text", "Ожидание"),
                        color=_status_color(entry.get("status", "")))

    # ------------------------------------------------------------- обновление

    def set_progress(self, fraction: float, speed_bytes: float | None = None) -> None:
        fraction = max(0.0, min(1.0, float(fraction)))
        self._bar.set(fraction)
        self._percent.configure(text=f"{int(fraction * 100)}%")
        if speed_bytes is not None:
            self._speed.configure(text=format_speed(speed_bytes))

    def set_status(self, text: str, color: str = MUTED_COLOR) -> None:
        self._status.configure(text=text, text_color=color)
        self.entry["status_text"] = text

    def set_open_path(self, path: str) -> None:
        self.path = str(path or "")
        state = "normal" if self.path else "disabled"
        self._open_btn.configure(state=state)

    # ------------------------------------------------------------- действия

    def _open_folder(self) -> None:
        target = self.path
        if not target:
            return
        path = Path(target)
        try:
            if path.is_dir():
                os.startfile(str(path))  # noqa: S606 — Windows-специфично
            else:
                os.startfile(str(path.parent))
        except Exception:
            pass


def _status_color(status: str) -> str:
    if status in ("completed", "done"):
        return OK_COLOR
    if status in ("failed", "rejected", "error"):
        return ERROR_COLOR
    return MUTED_COLOR
