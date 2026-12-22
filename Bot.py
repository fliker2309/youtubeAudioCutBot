import os
import re
import asyncio
import math
import subprocess
import shutil
import time
from pathlib import Path
from urllib.parse import urlsplit
import yaml
import logging
from logging.handlers import RotatingFileHandler
from concurrent.futures import ThreadPoolExecutor
import uuid

from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.types import FSInputFile
import yt_dlp


# Журнал ограничен по размеру, старые записи сохраняются в резервных файлах.
BASE_DIR = Path(__file__).parent
LOG_FILE = BASE_DIR / "bot.log"
_log_fmt = '%(asctime)s - %(levelname)s - %(message)s'
_handler = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
_handler.setFormatter(logging.Formatter(_log_fmt))
logging.root.addHandler(_handler)
logging.root.setLevel(logging.INFO)
logger = logging.getLogger(__name__)

# --- Конфиг ---
config_path = Path(__file__).parent / "config.yaml"
if not config_path.exists():
    raise FileNotFoundError("Файл config.yaml не найден")
with open(config_path, encoding="utf-8") as f:
    cfg = yaml.safe_load(f)

TOKEN = cfg.get("telegram_token")
if not isinstance(TOKEN, str) or not TOKEN.strip():
    raise ValueError("В config.yaml не задан telegram_token")
SEGMENT_MS = int(cfg.get("segment_length_ms", 10 * 60 * 1000))
if SEGMENT_MS <= 0:
    raise ValueError("segment_length_ms должен быть положительным числом")
SEGMENT_S = SEGMENT_MS / 1000
try:
    SPEED_OPTIONS = [float(value) for value in cfg.get("speed_options", [1.0, 1.25, 1.5, 1.75, 2.0])]
except (TypeError, ValueError) as exc:
    raise ValueError("speed_options должен содержать числа") from exc
if not SPEED_OPTIONS or any(not math.isfinite(v) or not 0.5 <= v <= 2.0 for v in SPEED_OPTIONS):
    raise ValueError("Все значения speed_options должны находиться в диапазоне от 0.5 до 2.0")
if len(set(SPEED_OPTIONS)) != len(SPEED_OPTIONS):
    raise ValueError("В speed_options не должно быть повторяющихся значений")
TMP_DIR = BASE_DIR / "tmp"
# YouTube: клиенты без PO Token (см. PO Token Guide). Можно переопределить в config.yaml
DEFAULT_YOUTUBE_PLAYER_CLIENTS = ['mweb', 'android', 'ios', 'web']
YOUTUBE_PLAYER_CLIENTS = cfg.get("youtube_player_clients") or DEFAULT_YOUTUBE_PLAYER_CLIENTS

bot = Bot(token=TOKEN)
dp = Dispatcher()
executor = ThreadPoolExecutor(max_workers=2)

# --- Очереди и состояния ---
task_queue: asyncio.Queue[tuple[str, int, int, float]] = asyncio.Queue(maxsize=10)
# task_id -> (chat_id, URL, ID исходного сообщения, ID сообщения с кнопками, user_id)
pending_videos: dict[str, tuple[int, str, int, int, int]] = {}
active_tasks: int = 0
MAX_PENDING_PER_CHAT = 10
DOWNLOAD_PROGRESS_INTERVAL = 10.0  # Не чаще одного обновления шкалы за 10 секунд

def sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/*?:<>|"]', "-", name).strip(" .")
    return cleaned[:150] or "audio"

def is_youtube_url_message(text: str | None) -> bool:
    """Проверяет, что в сообщении есть ссылка именно на YouTube."""
    if not text:
        return False
    candidates = re.findall(
        r"https?://[^\s<>]+|(?:www\.)?(?:youtube\.com|youtu\.be)/[^\s<>]+",
        text,
        flags=re.IGNORECASE,
    )
    for candidate in candidates:
        candidate = candidate.rstrip(".,!?;:)]}")
        try:
            parsed = urlsplit(candidate if "://" in candidate else f"https://{candidate}")
        except ValueError:
            continue
        host = (parsed.hostname or "").lower().rstrip(".")
        if host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com"):
            return True
    return False

def cleanup_work_dir(work_dir: Path) -> None:
    """Удаляет папку задачи со всем содержимым."""
    if not work_dir or not work_dir.exists():
        return
    try:
        shutil.rmtree(work_dir, ignore_errors=True)
        logger.info(f"Удалена папка задачи: {work_dir}")
    except Exception as e:
        logger.warning(f"Не удалось удалить папку {work_dir}: {e}")

def speed_keyboard(task_id: str) -> types.InlineKeyboardMarkup:
    rows, row = [], []
    for i, speed in enumerate(SPEED_OPTIONS, 1):
        row.append(types.InlineKeyboardButton(text=f"{speed}×", callback_data=f"speed:{task_id}:{speed}"))
        if i % 2 == 0:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return types.InlineKeyboardMarkup(inline_keyboard=rows)

@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    logger.info(f"Получена команда /start от пользователя {message.from_user.id}")
    await message.answer("Привет! Пришли ссылку на YouTube, выбери скорость — я поставлю задачу в очередь.")

@dp.message(lambda m: is_youtube_url_message(m.text))
async def handle_link(message: types.Message):
    if not message.from_user:
        return
    chat_id = message.chat.id
    pending_count = sum(1 for item in pending_videos.values() if item[0] == chat_id)
    if pending_count >= MAX_PENDING_PER_CHAT:
        await message.answer("Слишком много ссылок ожидают выбора скорости. Сначала выбери скорость для предыдущих ссылок.")
        return
    logger.info("Получена ссылка от пользователя %s: %s...", message.from_user.id, message.text[:50])
    task_id = uuid.uuid4().hex[:12]
    speed_msg = await message.answer("Ссылка ожидает обработки. Выбери скорость:", reply_markup=speed_keyboard(task_id))
    pending_videos[task_id] = (chat_id, message.text.strip(), message.message_id, speed_msg.message_id, message.from_user.id)
    logger.info("Ссылка %s добавлена в список ожидающих для чата %s", task_id, chat_id)

@dp.callback_query(lambda c: bool(c.data) and c.data.startswith("speed:"))
async def handle_speed(cb: types.CallbackQuery):
    if not cb.message or not cb.from_user:
        await cb.answer("Не удалось определить сообщение с выбором скорости.", show_alert=True)
        return
    try:
        _, task_id, speed_text = cb.data.split(":", 2)
        speed = float(speed_text)
    except (AttributeError, TypeError, ValueError):
        await cb.answer("Некорректные данные кнопки. Отправь ссылку ещё раз.", show_alert=True)
        return
    pending = pending_videos.get(task_id)
    if pending is None:
        await cb.answer("Эта ссылка уже добавлена в очередь или устарела.", show_alert=True)
        return
    chat_id, url, orig_msg_id, speed_msg_id, owner_id = pending
    if (cb.message.chat.id != chat_id or cb.message.message_id != speed_msg_id or cb.from_user.id != owner_id):
        await cb.answer("Эта кнопка относится к другой задаче.", show_alert=True)
        return
    if speed not in SPEED_OPTIONS:
        await cb.answer("Такой вариант скорости не предусмотрен.", show_alert=True)
        return
    tasks_ahead = task_queue.qsize() + active_tasks
    try:
        task_queue.put_nowait((url, chat_id, orig_msg_id, speed))
    except asyncio.QueueFull:
        await cb.answer("Очередь переполнена. Попробуй выбрать скорость чуть позже.", show_alert=True)
        return
    pending_videos.pop(task_id, None)
    logger.info("Задача %s добавлена в очередь: speed=%s, chat_id=%s", task_id, speed, chat_id)
    await cb.answer("Задача добавлена в очередь.")
    await cb.message.answer(f"Задача на {speed}× принята. Перед ней задач: {tasks_ahead}.")
    try:
        await bot.delete_message(chat_id=chat_id, message_id=speed_msg_id)
    except Exception:
        logger.warning("Не удалось удалить сообщение с кнопками для задачи %s", task_id, exc_info=True)

def _user_friendly_download_error(exc: Exception) -> str:
    """Превращает ошибку yt-dlp в понятное сообщение для пользователя."""
    err = str(exc).lower()
    if "403" in err or "forbidden" in err:
        return (
            "❌ Доступ к видео запрещён (403).\n\n"
            "Часто помогает добавление cookies в config.yaml:\n"
            "• youtube_cookiefile: \"cookies.txt\"\n"
            "или\n"
            "• youtube_cookies_from_browser: \"firefox\"\n\n"
            "Подробнее: https://github.com/yt-dlp/yt-dlp/wiki/Extractors#exporting-youtube-cookies"
        )
    if "geographic" in err or "not available in your country" in err or "region" in err or "blocked" in err:
        return "❌ Видео недоступно в вашем регионе. Использование VPN или cookies может помочь."
    if "drm" in err or "protected" in err or "encrypted" in err:
        return "❌ Видео защищено DRM — скачать нельзя."
    if "age" in err or "sign in" in err or "login" in err or "restricted" in err:
        return "❌ Нужна авторизация (cookies с залогиненным YouTube) или видео только для взрослых."
    if "private" in err or "unavailable" in err:
        return "❌ Видео недоступно (приватное, удалено или ограничено)."
    return f"❌ Не удалось загрузить видео:\n{exc}"


async def task_worker():
    global active_tasks
    logger.info("Рабочий обработчик очереди запущен")
    while True:
        url, chat_id, orig_msg_id, speed = await task_queue.get()
        active_tasks += 1
        work_dir = TMP_DIR / uuid.uuid4().hex[:12]
        status_message: types.Message | None = None
        try:
            work_dir.mkdir(parents=True, exist_ok=True)
            status_message = await bot.send_message(
                chat_id=chat_id,
                text="⏳ Задача запущена. Готовлюсь к загрузке аудио...",
            )
            logger.info("Начинаем задачу: chat_id=%s, speed=%s, URL=%s...", chat_id, speed, url[:50])
            await process_video(url, chat_id, orig_msg_id, speed, work_dir, status_message)
            logger.info("Задача успешно завершена для чата %s", chat_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Ошибка обработки видео %s", url)
            msg = str(exc).strip()
            error_msg = msg if msg.startswith("❌") else f"❌ Ошибка при обработке видео:\n{msg}"
            try:
                if status_message is not None:
                    await status_message.edit_text(error_msg)
                else:
                    await bot.send_message(chat_id=chat_id, text=error_msg)
            except Exception:
                logger.exception("Не удалось обновить сообщение об ошибке в чате %s", chat_id)
                try:
                    await bot.send_message(chat_id=chat_id, text=error_msg)
                except Exception:
                    logger.exception("Не удалось отправить резервное сообщение об ошибке в чат %s", chat_id)
        finally:
            task_queue.task_done()
            active_tasks -= 1
            cleanup_work_dir(work_dir)


def process_segment(input_file: str, start: float, duration: float, filter_str: str, output_file: str):
    """Обработка одного сегмента аудио"""
    cmd = [
        'ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y',
        '-ss', str(start), '-t', str(duration), '-i', input_file,
        '-vn', '-filter:a', filter_str, '-c:a', 'libmp3lame', '-b:a', '96k',
        output_file,
    ]
    try:
        return subprocess.run(cmd, check=True, capture_output=True, text=True, encoding='utf-8', errors='ignore', timeout=900)
    except UnicodeDecodeError:
        # Если UTF-8 не работает, используем бинарный режим
        return subprocess.run(cmd, check=True, capture_output=True)


async def process_video(
    video_url: str,
    chat_id: int,
    orig_msg_id: int,
    speed: float,
    work_dir: Path,
    status_message: types.Message,
):
    logger.info("process_video вызвана: URL=%s..., chat_id=%s, speed=%s", video_url[:50], chat_id, speed)
    loop = asyncio.get_running_loop()
    last_status_text: str | None = None
    last_status_update_at = 0.0

    async def update_status(text: str, force: bool = False) -> None:
        """Обновляет одно сообщение, ограничивая частоту обращений к Telegram."""
        nonlocal last_status_text, last_status_update_at
        if text == last_status_text:
            return
        now = loop.time()
        if not force and now - last_status_update_at < 1.0:
            return
        try:
            await status_message.edit_text(text)
            last_status_text = text
            last_status_update_at = loop.time()
        except Exception as exc:
            # Ошибка обновления шкалы не должна останавливать загрузку или обработку.
            logger.warning("Не удалось обновить сообщение о ходе задачи: %s", exc)

    def make_progress_bar(completed: int, total: int, width: int = 10) -> str:
        percent = max(0, min(100, completed / total * 100)) if total else 0
        filled = round(width * percent / 100)
        bar = "█" * filled + "░" * (width - filled)
        return f"{bar} {percent:.0f}%"

    def format_bytes(value: float | int | None) -> str:
        if value is None:
            return "неизвестно"
        try:
            amount = max(0.0, float(value))
        except (TypeError, ValueError):
            return "неизвестно"
        for unit in ("Б", "КиБ", "МиБ", "ГиБ", "ТиБ"):
            if amount < 1024 or unit == "ТиБ":
                return f"{amount:.1f} {unit}"
            amount /= 1024
        return f"{amount:.1f} ТиБ"

    def render_download_progress(data: dict[str, object]) -> str:
        downloaded = data.get("downloaded_bytes")
        total = data.get("total_bytes") or data.get("total_bytes_estimate")
        try:
            downloaded_value = float(downloaded or 0)
        except (TypeError, ValueError):
            downloaded_value = 0.0

        lines = ["⬇️ Загружаю аудио с YouTube"]
        try:
            total_value = float(total) if total is not None else 0.0
        except (TypeError, ValueError):
            total_value = 0.0

        if total_value > 0:
            percent = max(0.0, min(100.0, downloaded_value / total_value * 100))
            lines.append(make_progress_bar(int(percent), 100))
            lines.append(f"{format_bytes(downloaded_value)} из {format_bytes(total_value)}")
        else:
            lines.append(f"Получено: {format_bytes(downloaded_value)}")

        try:
            speed_value = float(data.get("speed") or 0)
        except (TypeError, ValueError):
            speed_value = 0.0
        if speed_value > 0:
            lines.append(f"Скорость: {format_bytes(speed_value)}/с")

        try:
            eta_value = float(data.get("eta"))
        except (TypeError, ValueError):
            eta_value = -1
        if eta_value >= 0:
            eta_seconds = int(eta_value)
            minutes, seconds = divmod(eta_seconds, 60)
            eta_text = f"{minutes} мин. {seconds} сек." if minutes else f"{seconds} сек."
            lines.append(f"Осталось примерно: {eta_text}")

        return "\n".join(lines)

    progress_queue: asyncio.Queue[dict[str, object]] = asyncio.Queue(maxsize=1)

    def store_latest_progress(data: dict[str, object]) -> None:
        """Оставляет только самые свежие данные, чтобы не накапливать очередь из потока."""
        if progress_queue.full():
            try:
                progress_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        progress_queue.put_nowait(data)

    last_progress_callback_at = 0.0

    def progress_hook(data: dict) -> None:
        """Передаёт сведения о загрузке в asyncio не чаще одного раза за 10 секунд."""
        nonlocal last_progress_callback_at
        state = data.get("status")
        if state not in {"downloading", "finished"}:
            return

        now = time.monotonic()
        if now - last_progress_callback_at < DOWNLOAD_PROGRESS_INTERVAL:
            return
        last_progress_callback_at = now

        progress_data = {
            "status": state,
            "downloaded_bytes": data.get("downloaded_bytes"),
            "total_bytes": data.get("total_bytes"),
            "total_bytes_estimate": data.get("total_bytes_estimate"),
            "speed": data.get("speed"),
            "eta": data.get("eta"),
        }
        try:
            loop.call_soon_threadsafe(store_latest_progress, progress_data)
        except RuntimeError:
            logger.debug("Цикл asyncio уже закрывается; обновление прогресса пропущено")

    async def update_download_progress() -> None:
        """Показывает только те обновления, которые уже прошли ограничение частоты."""
        while True:
            latest = await progress_queue.get()
            await update_status(render_download_progress(latest))

    def blocking_download():
        try:
            logger.info("Начинаем загрузку видео: %s...", video_url[:50])
            filename_template = str(work_dir / "input.%(ext)s")
            logger.info("Шаблон имени файла: %s", filename_template)

            opts = {
                "format": "bestaudio/best",
                "outtmpl": filename_template,
                "quiet": True,
                "no-playlist": True,
                "noprogress": True,
                "progress_hooks": [progress_hook],
                "retries": 5,
                "fragment_retries": 5,
                "file_access_retries": 5,
                "sleep_interval": 1,
                "max_sleep_interval": 5,
                "ignoreerrors": False,
                "no_warnings": False,
                # Один поток загрузки фрагментов — стабильнее, меньше шанс блокировки.
                "concurrent_fragment_downloads": 1,
                "extractor_args": {
                    "youtube": {
                        "player_client": YOUTUBE_PLAYER_CLIENTS,
                    }
                },
                "http_headers": {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                },
                "socket_timeout": 30,
            }

            # Если задан PO Token (см. issue 12482/PO Token Guide) — используем.
            youtube_po_token = cfg.get("youtube_po_token")
            if youtube_po_token:
                opts["extractor_args"]["youtube"]["po_token"] = [str(youtube_po_token)]

            # Включение форматов без PO Token может привести к 403.
            if cfg.get("youtube_formats_missing_pot"):
                opts["extractor_args"]["youtube"]["formats"] = ["missing_pot"]

            cookiefile = cfg.get("youtube_cookiefile")
            if cookiefile:
                opts["cookiefile"] = str(cookiefile)

            cookies_from_browser = cfg.get("youtube_cookies_from_browser")
            if cookies_from_browser:
                opts["cookiesfrombrowser"] = cookies_from_browser

            with yt_dlp.YoutubeDL(opts) as ydl:
                logger.info("Создан экземпляр YoutubeDL, начинаем извлечение информации...")
                info = ydl.extract_info(video_url, download=True)
                logger.info("Информация о видео извлечена, проверяем результат...")
                if not info:
                    raise RuntimeError("Не удалось получить информацию о видео")
                title = info.get("title", "audio")
                safe_title = sanitize_filename(title)
                logger.info("Название видео: %s", title)
                path = ydl.prepare_filename(info)
                logger.info("Путь к файлу: %s", path)
                if not path or not os.path.exists(path):
                    raise RuntimeError("Файл не был загружен")
                logger.info("Файл успешно загружен: %s", path)
                return path, safe_title
        except UnicodeDecodeError as exc:
            logger.exception("Ошибка кодировки при загрузке видео %s", video_url)
            raise RuntimeError(f"Ошибка кодировки при загрузке видео: {exc}") from exc
        except Exception as exc:
            logger.exception("Ошибка загрузки видео %s", video_url)
            raise RuntimeError(_user_friendly_download_error(exc)) from exc

    await update_status("⏳ Подключаюсь к YouTube и получаю сведения о видео...")
    progress_task = asyncio.create_task(update_download_progress(), name="youtube-download-progress")
    try:
        logger.info("Запускаем загрузку в отдельном потоке...")
        input_file, title_safe = await loop.run_in_executor(executor, blocking_download)
    finally:
        progress_task.cancel()
        try:
            await progress_task
        except asyncio.CancelledError:
            pass

    logger.info("Загрузка завершена: %s", input_file)
    await update_status("✅ Аудио загружено.\n⏳ Определяю длительность и готовлю фрагменты...")

    def get_duration(path: str) -> float:
        cmd = [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", path,
        ]
        try:
            return float(subprocess.check_output(
                cmd, encoding="utf-8", errors="ignore", timeout=30
            ))
        except UnicodeDecodeError:
            result = subprocess.check_output(cmd, timeout=30)
            return float(result.decode("utf-8", errors="ignore").strip())

    logger.info("Получаем длительность видео...")
    duration = await loop.run_in_executor(executor, lambda: get_duration(input_file))
    if not math.isfinite(duration) or duration <= 0:
        raise RuntimeError("Не удалось определить длительность загруженного аудио")
    logger.info("Длительность видео: %s секунд", duration)

    segment_in_s = SEGMENT_S * speed
    total_segments = math.ceil(duration / segment_in_s)
    logger.info("Будет создано %s сегментов по %s секунд каждый", total_segments, segment_in_s)

    def atempo_filter(value: float) -> str:
        parts = []
        while value > 2.0:
            parts.append("atempo=2.0")
            value /= 2.0
        parts.append(f"atempo={value:.2f}")
        return ",".join(parts)

    filter_str = atempo_filter(speed)
    logger.info("Начинаем обработку сегментов...")
    await update_status(
        "⚙️ Начинаю нарезку аудио.\n"
        f"Всего фрагментов: {total_segments}."
    )

    failed_segments = 0
    sent_segments = 0
    for i in range(total_segments):
        start = i * segment_in_s
        segment_num = f"{i + 1:02d}"
        out_path = work_dir / f"{segment_num}__{title_safe}.mp3"

        await update_status(
            "⚙️ Обработка и отправка аудио\n"
            f"{make_progress_bar(sent_segments, total_segments)}\n"
            f"Обрабатываю фрагмент {i + 1}/{total_segments}..."
        )
        logger.info("Обрабатываем сегмент %s/%s: %s", i + 1, total_segments, out_path.name)

        try:
            await loop.run_in_executor(
                executor,
                process_segment,
                input_file,
                start,
                segment_in_s,
                filter_str,
                str(out_path),
            )
            await update_status(
                "📤 Отправляю аудио в Telegram\n"
                f"{make_progress_bar(sent_segments, total_segments)}\n"
                f"Отправляю фрагмент {i + 1}/{total_segments}..."
            )
            await bot.send_audio(chat_id=chat_id, audio=FSInputFile(str(out_path)))
            sent_segments += 1
            logger.info("Сегмент %s отправлен в чат %s", i + 1, chat_id)
        except subprocess.CalledProcessError as exc:
            logger.error("Ошибка обработки сегмента %s: %s", i + 1, exc)
            failed_segments += 1
            await update_status(
                f"⚠️ Не удалось обработать фрагмент {i + 1}/{total_segments}. Продолжаю..."
            )
            continue
        except UnicodeDecodeError as exc:
            logger.error("Ошибка кодировки при обработке сегмента %s: %s", i + 1, exc)
            failed_segments += 1
            await update_status(
                f"⚠️ Ошибка кодировки фрагмента {i + 1}/{total_segments}. Продолжаю..."
            )
            continue
        except Exception as exc:
            logger.exception("Ошибка отправки или обработки сегмента %s: %s", i + 1, exc)
            raise
        finally:
            if out_path.exists():
                try:
                    out_path.unlink()
                except Exception as exc:
                    logger.error("Не удалось удалить сегмент %s: %s", out_path, exc)

    if failed_segments == 0:
        await update_status(
            "✅ Готово!\n"
            f"Успешно отправлено фрагментов: {sent_segments}/{total_segments}.",
            force=True,
        )
    else:
        await update_status(
            "⚠️ Обработка завершена с ошибками.\n"
            f"Успешно отправлено: {sent_segments}/{total_segments}.\n"
            f"Не удалось обработать: {failed_segments}.",
            force=True,
        )

    # Папку work_dir удалит task_worker в finally.

def check_dependencies():
    """Проверяет наличие необходимых системных зависимостей"""
    try:
        subprocess.run(['ffmpeg', '-version'], capture_output=True, check=True, encoding='utf-8', errors='ignore', timeout=10)
        subprocess.run(['ffprobe', '-version'], capture_output=True, check=True, encoding='utf-8', errors='ignore', timeout=10)
    except (subprocess.CalledProcessError, FileNotFoundError):
        raise RuntimeError("ffmpeg и ffprobe должны быть установлены в системе")





async def main():
    logger.info("Запуск бота...")
    # Проверяем зависимости
    logger.info("Проверяем системные зависимости...")
    check_dependencies()
    logger.info("Зависимости проверены успешно")
    
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    logger.info("Проверяем временную папку задач...")
    for stale in TMP_DIR.iterdir():
        if stale.is_dir():
            cleanup_work_dir(stale)
    
    # Один рабочий обработчик сохраняет последовательную отправку фрагментов.
    logger.info("Запускаем обработчик очереди...")
    worker_task = asyncio.create_task(task_worker(), name="audio-task-worker")
    try:
        logger.info("Начинаем polling...")
        await dp.start_polling(bot, skip_updates=True)
    finally:
        # Не прерываем FFmpeg и отправку файлов посреди принятой задачи.
        logger.info("Ожидаем завершения принятых задач...")
        await task_queue.join()
        worker_task.cancel()
        try:
            await worker_task
        except asyncio.CancelledError:
            pass
        executor.shutdown(wait=False, cancel_futures=True)
        logger.info("Бот остановлен")


if __name__ == '__main__':
    asyncio.run(main())
