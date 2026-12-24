"""Сервер-ретранслятор LANShare для режима «С телефона (Код)».

Назначение: телефон открывает веб-страницу в браузере, вводит 6-значный код,
загружает файл на сервер, а десктопное приложение LANShare скачивает файл по
этому же коду. Сервер лёгкий, без базы данных: состояние комнат хранится
в памяти, файлы — во временной папке.

Развёртывание (Railway / внутренний сервер колледжа):
    pip install -r relay/requirements.txt
    python relay/server.py            # либо: uvicorn server:app --host 0.0.0.0 --port 8000

Переменные окружения:
    PORT             — порт (по умолчанию 8000; Railway подставляет свой)
    ROOM_TTL_SECONDS — время жизни комнаты в секундах (по умолчанию 900 = 15 минут)
    MAX_FILE_MB      — максимальный размер одного файла в МБ (по умолчанию 150)

Эндпоинты:
    POST /api/room              — создать комнату, вернуть 6-значный код
    GET  /                      — мобильная веб-страница загрузки
    POST /api/upload/{code}     — загрузить один или несколько файлов в комнату
    GET  /api/status/{code}     — статус комнаты: waiting/ready/expired/not_found
    GET  /api/download/{code}   — забрать файл(ы); после отправки комната закрывается
"""

from __future__ import annotations

import asyncio
import os
import secrets
import tempfile
import time
import zipfile
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, StreamingResponse

# ------------------------------------------------------------------ настройки

ROOM_TTL_SECONDS = int(os.getenv("ROOM_TTL_SECONDS", "900"))   # 15 минут
MAX_FILE_MB = int(os.getenv("MAX_FILE_MB", "150"))
MAX_FILE_BYTES = MAX_FILE_MB * 1024 * 1024
CODE_ATTEMPTS_LIMIT = 5              # максимум неверных вводов кода на одного клиента
CLEANUP_INTERVAL = 60                # период фоновой очистки, сек
EXPIRED_GRACE = 300                  # сколько хранить истёкшую комнату для ответа "expired"
CHUNK_SIZE = 1024 * 1024             # чтение/отдача данных блоками по 1 МБ

BASE_DIR = Path(__file__).parent
TEMP_DIR = Path(tempfile.gettempdir())


# --------------------------------------------------------------------- модель

@dataclass
class Room:
    """Временная комната обмена: код, срок жизни и загруженные файлы."""

    code: str
    created_at: float
    expires_at: float
    status: str = "waiting"                   # waiting | ready | expired
    files: list = field(default_factory=list)  # [{path, filename, size}]
    extra_temp: list = field(default_factory=list)  # временные zip на время отдачи

    @property
    def total_size(self) -> int:
        return sum(int(item.get("size", 0)) for item in self.files)

    def display_name(self) -> str:
        if len(self.files) == 1:
            return self.files[0]["filename"]
        return f"LANShare_{self.code}.zip"


# --------------------------------------------------------------- состояние

ROOMS: dict[str, Room] = {}
FAILED_BY_IP: dict[str, int] = {}
_INDEX_HTML: str | None = None


# ------------------------------------------------------------------ утилиты

def _now() -> float:
    return time.time()


def _is_expired(room: Room) -> bool:
    return _now() > room.expires_at


def _generate_code() -> str:
    """Уникальный 6-значный цифровой код вида 123456."""
    for _ in range(1000):
        code = f"{secrets.randbelow(900000) + 100000}"
        if code not in ROOMS:
            return code
    raise HTTPException(status_code=503, detail="не удалось создать комнату")


def _safe_filename(name: str | None) -> str:
    cleaned = Path(str(name or "").replace("\\", "/")).name.strip()
    if cleaned in ("", ".", ".."):
        return "file"
    return cleaned


def _delete_files(room: Room) -> None:
    for item in room.files:
        try:
            Path(item["path"]).unlink(missing_ok=True)
        except OSError:
            pass
    for path in room.extra_temp:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            pass
    room.extra_temp.clear()


def _close_room(code: str) -> None:
    """Удаляет файлы комнаты и убирает её из памяти."""
    room = ROOMS.pop(code, None)
    if room is not None:
        _delete_files(room)


def _purge_expired() -> None:
    """Удаляет истёкшие комнаты и их файлы (с небольшим запасом для ответа 'expired')."""
    now = _now()
    for code in list(ROOMS.keys()):
        room = ROOMS.get(code)
        if room is None:
            continue
        if now > room.expires_at + EXPIRED_GRACE:
            _close_room(code)


def _register_failed(ip: str) -> None:
    FAILED_BY_IP[ip] = FAILED_BY_IP.get(ip, 0) + 1


def _get_index_html() -> str:
    global _INDEX_HTML
    if _INDEX_HTML is None:
        index_path = BASE_DIR / "index.html"
        try:
            _INDEX_HTML = index_path.read_text(encoding="utf-8")
        except OSError:
            _INDEX_HTML = _FALLBACK_HTML
    return _INDEX_HTML


def _file_stream(path: Path):
    """Отдаёт файл блоками по 1 МБ, не загружая его целиком в память."""
    with open(path, "rb") as fp:
        while True:
            chunk = fp.read(CHUNK_SIZE)
            if not chunk:
                break
            yield chunk


def _build_zip(room: Room) -> Path:
    """Упаковывает несколько файлов комнаты в один zip (без сжатия)."""
    zip_path = TEMP_DIR / f"lanshare_relay_{room.code}_{secrets.token_hex(4)}.zip"
    used: set[str] = set()
    with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_STORED,
                         allowZip64=True) as zf:
        for item in room.files:
            arcname = item["filename"]
            if arcname in used:
                stem, dot, suffix = arcname.rpartition(".")
                index = 1
                while arcname in used:
                    arcname = f"{stem} ({index}).{suffix}" if dot else f"{arcname} ({index})"
                    index += 1
            used.add(arcname)
            zf.write(item["path"], arcname)
    room.extra_temp.append(str(zip_path))
    return zip_path


# --------------------------------------------------------------- приложение

@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Фоновая задача: раз в 60 секунд удаляет просроченные комнаты и файлы."""
    async def _cleanup_loop() -> None:
        while True:
            await asyncio.sleep(CLEANUP_INTERVAL)
            try:
                _purge_expired()
            except Exception:
                pass

    task = asyncio.create_task(_cleanup_loop())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="LANShare Relay", version="1.0", lifespan=lifespan)


@app.post("/api/room")
async def create_room() -> dict:
    """Создаёт комнату с 6-значным кодом и сроком жизни ROOM_TTL_SECONDS."""
    _purge_expired()
    code = _generate_code()
    now = _now()
    ROOMS[code] = Room(code=code, created_at=now, expires_at=now + ROOM_TTL_SECONDS)
    return {"code": code, "expires_in": ROOM_TTL_SECONDS}


@app.get("/", response_class=HTMLResponse)
async def index() -> HTMLResponse:
    """Мобильная страница загрузки файлов на компьютер."""
    return HTMLResponse(_get_index_html())


@app.post("/api/upload/{code}")
async def upload(code: str, request: Request,
                 files: list[UploadFile] = File(...)) -> dict:
    """Проверяет код и лимит размера, сохраняет файлы блоками по 1 МБ."""
    ip = request.client.host if request.client else "unknown"
    room = ROOMS.get(code)

    if room is None or _is_expired(room):
        _register_failed(ip)
        if FAILED_BY_IP.get(ip, 0) > CODE_ATTEMPTS_LIMIT:
            raise HTTPException(status_code=429, detail="слишком много неверных попыток")
        raise HTTPException(status_code=404, detail="комната не найдена или истекла")

    # Достигнутый лимит блокирует дальнейшие неверные попытки, но не мешает
    # ввести правильный код: успешный ввод сбрасывает счётчик ниже.
    if not files:
        raise HTTPException(status_code=400, detail="файлы не выбраны")

    FAILED_BY_IP.pop(ip, None)  # успешный ввод кода сбрасывает счётчик

    saved: list[dict] = []
    try:
        for upload_file in files:
            filename = _safe_filename(upload_file.filename)
            tmp_path = TEMP_DIR / (
                f"lanshare_relay_{code}_{secrets.token_hex(6)}_{filename}")
            size = 0
            with open(tmp_path, "wb") as out:
                while True:
                    chunk = await upload_file.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > MAX_FILE_BYTES:
                        out.close()
                        tmp_path.unlink(missing_ok=True)
                        raise HTTPException(
                            status_code=413,
                            detail=f"файл больше {MAX_FILE_MB} МБ")
                    out.write(chunk)
            if size == 0:
                tmp_path.unlink(missing_ok=True)
                continue
            saved.append({"path": str(tmp_path), "filename": filename, "size": size})
    except HTTPException:
        for item in saved:
            Path(item["path"]).unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001
        for item in saved:
            Path(item["path"]).unlink(missing_ok=True)
        raise HTTPException(status_code=500, detail=f"ошибка сохранения: {exc}") from exc

    if not saved:
        raise HTTPException(status_code=400, detail="файлы пусты")

    room.files.extend(saved)
    room.status = "ready"
    return {
        "status": "ready",
        "count": len(room.files),
        "filename": room.display_name(),
        "size": room.total_size,
    }


@app.get("/api/status/{code}")
async def room_status(code: str) -> dict:
    """Статус комнаты и метаданные файла: waiting/ready/expired/not_found."""
    room = ROOMS.get(code)
    if room is None:
        return {"status": "not_found"}
    if room.status == "expired" or _is_expired(room):
        if room.status != "expired":
            room.status = "expired"
            _delete_files(room)
        return {"status": "expired"}
    if room.status == "ready" and room.files:
        return {
            "status": "ready",
            "filename": room.display_name(),
            "size": room.total_size,
            "count": len(room.files),
        }
    return {"status": "waiting"}


@app.get("/api/download/{code}")
async def download(code: str, background_tasks: BackgroundTasks) -> StreamingResponse:
    """Отдаёт файл (или zip из нескольких файлов) и после отправки закрывает комнату."""
    room = ROOMS.get(code)
    if room is None:
        raise HTTPException(status_code=404, detail="комната не найдена")
    if room.status == "expired" or _is_expired(room):
        raise HTTPException(status_code=410, detail="комната истекла")
    if room.status != "ready" or not room.files:
        raise HTTPException(status_code=409, detail="файл ещё не готов")

    if len(room.files) == 1:
        src = Path(room.files[0]["path"])
        filename = room.files[0]["filename"]
    else:
        src = _build_zip(room)
        filename = f"LANShare_{code}.zip"

    if not src.is_file():
        _close_room(code)
        raise HTTPException(status_code=410, detail="файл больше недоступен")

    size = src.stat().st_size
    background_tasks.add_task(_close_room, code)
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Content-Length": str(size),
    }
    return StreamingResponse(_file_stream(src),
                             media_type="application/octet-stream",
                             headers=headers)


# --------------------------------------------- встроенный резервный шаблон

_FALLBACK_HTML = """<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>LANShare</title></head>
<body style="background:#080808;color:#BFC3C7;font-family:sans-serif;padding:24px">
<h1>LANShare</h1><p>Страница загрузки недоступна. Обратитесь к администратору.</p>
</body></html>"""


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8000)))
