from bot.states import SearchState, MeetState
import asyncio, json, re, csv, aiohttp, logging
from pathlib import Path
import unicodedata
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import CommandStart, Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove,  # ← ДОБАВИЛИ ReplyKeyboardMarkup, KeyboardButton
    InlineKeyboardMarkup, InlineKeyboardButton,
    PhotoSize,                                                # ← ДОБАВИЛИ PhotoSize (если где-то используется)
    FSInputFile, BufferedInputFile,
    
)
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from .db import Session, User, SessionItem, was_session_notified, mark_session_notified
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from sqlalchemy import select, or_, func, desc, UniqueConstraint, and_

from .config import BOT_TOKEN, t, TZ
from .states import ProfileFSM, EditFSM
from .keyboards import (
    lang_kb, main_menu, industries_kb, skip_kb, yes_no_kb,
    lang_inline_kb, lang_inline_kb_current,
    INDUSTRY_SHORT, INDUSTRY_EMOJI,
    kb_profile_entry,                 # ← уже существует благодаря алиасу
    edit_fields_kb,
    search_mode_kb_with_back,
    industries_inline_kb_for_search, admin_panel_kb
    
)
import contextlib
from typing import Any
from .db import Session, init_db, User, Meeting, MeetingStatus, shift_session_time

ADMIN_IDS = {5900107527,339957845,530628329}  # ← впиши свой tg_id (или несколько)
assert BOT_TOKEN, "Укажи BOT_TOKEN в .env"

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
_REMINDERS_TASK: asyncio.Task | None = None

PENDING  = getattr(globals().get("MeetingStatus", object), "pending",  None)
CONFIRM  = getattr(globals().get("MeetingStatus", object), "confirmed", None)
DECLINE  = getattr(globals().get("MeetingStatus", object), "declined",  None)
PENDING_V  = PENDING.value  if PENDING  else "pending"
CONFIRM_V  = CONFIRM.value  if CONFIRM  else "confirmed"
DECLINE_V  = DECLINE.value  if DECLINE  else "declined"

PROGRAMME_STORE = Path(__file__).resolve().parents[1] / "data" / "programme_media.json"
PROGRAMME_STORE.parent.mkdir(parents=True, exist_ok=True)

BASE_DIR = Path(__file__).resolve().parent      # .../rics_bot/bot
ROOT_DIR = Path(__file__).resolve().parents[1]  # .../rics_bot
DATA_CSV_PATH = ROOT_DIR / "users.csv"
MEETINGS_CSV_PATH = ROOT_DIR / "meetings.csv"


IMGUR_PROGRAMME = {
    "ru": [
        "https://imgur.com/a/ux0PDtL",  # День 1 (RU)
        "https://imgur.com/a/45q9MAJ",  # День 2 (RU)
    ],
    "en": [
        "https://imgur.com/a/RpSg0iZ",  # Day 1 (EN)
        "https://imgur.com/a/Ry3c120",  # Day 2 (EN)
    ],
}

class ProgrammeFSM(StatesGroup):
    RU_DAY1 = State()
    RU_DAY2 = State()
    EN_DAY1 = State()
    EN_DAY2 = State()

class HallSessFSM(StatesGroup):
    ADD_DATE = State()
    ADD_START = State()
    ADD_END = State()
    ADD_TITLE_RU = State()
    ADD_TITLE_EN = State()
    ADD_DETAILS_RU = State()   # ← НОВОЕ
    ADD_DETAILS_EN = State() 

class ProgrammeCSVImport(StatesGroup):
    WAIT_RU = State()   # ждём русский CSV
    WAIT_EN = State()   # ждём английский CSV


MENU_TEXTS = [
    "🎤 Спикеры", "📅 Деловая программа", "📸 Фотобанк", "🔍 Найти участников",
    "🗺️ Карта мероприятия", "🖼 Выставка", "👤 Мой профиль",
    "🎤 Speakers", "📅 Programme", "📸 Photo bank", "🔍 Find participants",
    "🗺️ Venue map", "🖼 Expo", "👤 My profile"
]

def kb_hall_admin(venue_code: str, hall_code: str, lang: str) -> InlineKeyboardMarkup:
    add_txt = "➕ Добавить сессию" if lang == "ru" else "➕ Add session"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
    text=add_txt,
    callback_data=f"halladm:add:{venue_code}:{hall_code}"
)]
    ])

def kb_sess_admin(sess_id: int, lang: str) -> InlineKeyboardMarkup:
    edit_txt = "✏️ Править" if lang == "ru" else "✏️ Edit"
    del_txt  = "🗑 Удалить" if lang == "ru" else "🗑 Delete"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=edit_txt, callback_data=f"halladm:edit:{sess_id}")],
        [InlineKeyboardButton(text=del_txt,  callback_data=f"halladm:del:{sess_id}")]
    ])

def _get_forum_tz():
    try:
        return ZoneInfo(TZ)  # например "Europe/Moscow"
    except ZoneInfoNotFoundError:
        # Windows без tzdata: подменяем на фиксированный UTC+3 (для Москвы нет DST)
        if TZ in ("Europe/Moscow", "Europe/Samara", "MSK", "RU-MOSCOW"):
            return timezone(timedelta(hours=3))
        # универсальный фолбэк — UTC
        return timezone.utc

FORUM_TZ = _get_forum_tz()

def _strip_accents(s: str) -> str:
    if not s:
        return ""
    # NFD: разбиваем буквы + диакритики, убираем combining marks
    return "".join(ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn")

def _normalize_spaces(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())

def _norm(s: str) -> str:
    """Нижний регистр, без диакритик, без лишних знаков."""
    s = _strip_accents(_normalize_spaces(s)).lower()
    s = re.sub(r"[^\w\s\-']", " ", s, flags=re.UNICODE)  # оставим буквы/цифры/дефис/апостроф
    s = re.sub(r"\s+", " ", s).strip()
    return s

def _to_iso(dt):
    if not dt:
        return ""
    if isinstance(dt, str):
        return dt
    try:
        # 2025-10-02 12:34:56 → 2025-10-02T12:34:56
        return dt.replace(microsecond=0).isoformat()
    except Exception:
        return str(dt)

def _ru_to_lat_variants(word: str) -> set[str]:
    """
    Генерирует набор латинских вариантов для кириллицы:
    ю -> {yu, iu}, я -> {ya, ia}, ё/йо -> {yo, io}, ж->zh, х->{kh,h}, ц->ts, ч->ch, ш->sh, щ->{shch,sch}, ъ/ь -> ''.
    е в начале слова/после гласной -> ye.
    й -> {y,i}
    """
    if not word:
        return set()
    w = word

    # базовая таблица (по умолчанию)
    base = {
        "а":"a","б":"b","в":"v","г":"g","д":"d","е":"e","ё":"yo","ж":"zh","з":"z","и":"i","й":"y",
        "к":"k","л":"l","м":"m","н":"n","о":"o","п":"p","р":"r","с":"s","т":"t","у":"u","ф":"f",
        "х":"kh","ц":"ts","ч":"ch","ш":"sh","щ":"shch","ъ":"","ы":"y","ь":"","э":"e","ю":"yu","я":"ya",
    }

    w = w.lower()
    # начальная "е" и "е" после гласных — вариант "ye"
    result = set()

    def base_trans(s: str) -> str:
        return "".join(base.get(ch, ch) for ch in s)

    latin = base_trans(w)
    result.add(latin)

    # вариативности:
    # ю: yu/iu; я: ya/ia; ё/йо: yo/io
    result.add(latin.replace("yu", "iu"))
    result.add(latin.replace("ya", "ia"))
    result.add(latin.replace("yo", "io"))

    # х: kh/h
    result.add(latin.replace("kh", "h"))

    # щ: shch/sch
    if "shch" in latin:
        result.add(latin.replace("shch", "sch"))

    # й: y/i (локально)
    result.add(latin.replace("y", "i"))

    # начальная е/Е → ye вариант
    if w and w[0] == "е":
        alt = "ye" + latin[1:]  # e... -> ye...
        result.add(alt)

    # e после гласной → ye
    vowels = set("aeiouy")
    chars = list(latin)
    for i in range(1, len(chars)):
        if chars[i] == "e" and chars[i-1] in vowels:
            alt = latin[:i] + "ye" + latin[i+1:]
            result.add(alt)

    return { _norm(x) for x in result if x }

def _lat_to_ru_variants(word: str) -> set[str]:
    """
    Генерирует набор русских вариантов для латиницы:
    ya/ia -> я; yu/iu -> ю; yo/io -> ё/йо; kh/h -> х; sch/shch -> щ; ch->ч; sh->ш; zh->ж; ts->ц; th->т или з (берём т).
    y/i в конце слога могут давать й/и (упростим до й).
    """
    if not word:
        return set()
    s = _norm(word)

    # сначала длинные последовательности
    pairs = [
        ("shch","щ"), ("sch","щ"),
        ("ch","ч"), ("sh","ш"), ("zh","ж"), ("ts","ц"),
        ("ya","я"), ("ia","я"),
        ("yu","ю"), ("iu","ю"),
        ("yo","ё"), ("io","йо"),  # даём оба варианта
        ("kh","х"),
    ]
    variants = set()

    def apply_pairs(text: str) -> str:
        t = text
        for lat, ru in pairs:
            t = t.replace(lat, ru)
        return t

    base = apply_pairs(s)

    # одиночные
    single = {
        "a":"а","b":"б","c":"к","d":"д","e":"е","f":"ф","g":"г","h":"х","i":"и","j":"дж","k":"к",
        "l":"л","m":"м","n":"н","o":"о","p":"п","q":"к","r":"р","s":"с","t":"т","u":"у","v":"в",
        "w":"в","x":"кс","y":"й","z":"з"
    }
    def single_map(text: str) -> str:
        return "".join(single.get(ch, ch) for ch in text)

    ru1 = single_map(base)
    variants.add(ru1)

    # альтернативы: y -> и
    variants.add(ru1.replace("й", "и"))

    # io → ё (ещё одна интерпретация)
    variants.add(ru1.replace("йо", "ё"))

    # начальная j + гласная → й + гласная (Julia -> Юлия/Йулия)
    if s.startswith("j"):
        variants.add(("й" + ru1[1:]))

    return { _norm(x) for x in variants if x }

def _explode_text_variants(text: str) -> set[str]:
    """
    Все ключи для поиска: оригинал, транслит RU→EN (несколько), EN→RU (несколько),
    а также покомпонентно по словам.
    """
    out = set()
    base = _normalize_spaces(text)
    if not base:
        return out

    base_n = _norm(base)
    out.add(base_n)

    # целиком
    out |= _ru_to_lat_variants(base)
    out |= _lat_to_ru_variants(base)

    # по словам (каждый токен отдельно и в составе)
    parts = base.split()
    for p in parts:
        out.add(_norm(p))
        out |= _ru_to_lat_variants(p)
        out |= _lat_to_ru_variants(p)

    # дополнительные «слепленные» варианты (полезно для фамилий с дефисом)
    out.add(_norm("".join(parts)))

    return {x for x in out if x}

VENUE_CODES = {
    "MANEZH": {"ru": "Манеж", "en": "Manege"},
    "NEWHOLLAND": {"ru": "Новая Голландия", "en": "New Holland"},
}

HALLS_BY_VENUE_RU = {
    "MANEZH": {
        "Импульс": "IMPULSE", "Орбита": "ORBITA", "Резонанс": "REZONANS"
    },
    "NEWHOLLAND": {
        "Контур": "KONTUR", "Синтез": "SYNTEZ", "Мастерство": "MASTERSTVO"
    },
}

# Обратные словари EN→RU (чтобы из англ. подписи получать канон. RU для записи в БД)
HALL_EN2RU = {
    "IMPULSE": "Импульс", "ORBITA": "Орбита", "REZONANS": "Резонанс",
    "CONTOUR": "Контур", "SYNTHESIS": "Синтез", "MASTERY": "Мастерство",
}
VENUE_EN2RU = {"Manege": "Манеж", "New Holland": "Новая Голландия"}

# Кнопка в профиле (добавь в вывод профиля):
def _profile_actions_kb(lang: str) -> InlineKeyboardMarkup:
    edit_text = "✏️ Редактировать профиль" if lang == "ru" else "✏️ Edit profile"
    back_text = "◀️ Назад" if lang == "ru" else "◀️ Back"
    lang_text = "🌐 Язык" if lang == "ru" else "🌐 Language"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=edit_text, callback_data="edit:open")],
        [InlineKeyboardButton(text=lang_text, callback_data="lang:open")],
        [InlineKeyboardButton(text=back_text,  callback_data="back:menu")],
    ])

# В твоём my_profile(...) просто используй reply_markup=_profile_actions_kb(lang)

def _prog_load() -> dict:
    if PROGRAMME_STORE.exists():
        try:
            with open(PROGRAMME_STORE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def _prog_save(data: dict) -> None:
    with open(PROGRAMME_STORE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def _prog_get(lang: str) -> list[str] | None:
    data = _prog_load()
    lst = data.get(lang)
    # ожидаем список из двух file_id: [day1, day2]
    if isinstance(lst, list) and len(lst) == 2 and all(isinstance(x, str) for x in lst):
        return lst
    return None

# ---------- helpers ----------
def tt(lang: str, key: str, default: str) -> str:
    """t() с безопасным дефолтом: если ключа нет — вернуть default."""
    s = t(lang, key)
    if isinstance(s, str) and s.startswith("‼") and s.endswith("‼"):
        return default
    return s

def _fmt_interval_local_msk(st_local: datetime, en_local: datetime) -> str:
    if st_local.date() == en_local.date():
        return f"{st_local:%H:%M} - {en_local:%H:%M}"
    return f"{st_local:%d.%m %H:%M} - {en_local:%d.%m %H:%M}"

_ROOM_EN = {
    "Манеж": "Manege",
    "Новая Голландия": "New Holland",
    "Импульс": "Impulse",
    "Орбита": "Orbita",
    "Резонанс": "Resonance",
    "Контур": "Contour",
    "Синтез": "Synthesis",
    "Мастерство": "Mastery",
}

def _localized_room(room: str, lang: str) -> str:
    if not room:
        return ""
    if lang == "ru":
        return room
    parts = [p.strip() for p in room.split("|")]
    return " | ".join(_ROOM_EN.get(p, p) for p in parts)


def _session_caption(lang: str, sess: SessionItem) -> str:
    # Название на нужном языке
    title = (sess.title_ru or "") if lang == "ru" else (sess.title_en or sess.title_ru or "")
    # Локализуем зал для ENG
    room = _localized_room(sess.room or "—", lang) or "—"

    st = sess.starts_at.astimezone(FORUM_TZ)
    en = sess.ends_at.astimezone(FORUM_TZ)
    interval = _fmt_interval_local_msk(st, en)

    if lang == "ru":
        return (
            "⏰ Напоминание! Через 15 минут начинается:\n"
            f"  <b>Название мероприятия:</b> {title or '—'}\n"
            f"  <b>Время:</b> {interval}\n"
            f"  <b>Зал:</b> {room}"
        )
    else:
        return (
            "⏰ Reminder! Starts in 15 minutes:\n"
            f"  <b>Event:</b> {title or '—'}\n"
            f"  <b>Time:</b> {interval}\n"
            f"  <b>Room:</b> {room}"
        )

def _session_card(lang: str, sess: SessionItem) -> str:
    """Нормальная карточка сессии (для списка/зала). Никаких «Напоминаний»."""
    title = (sess.title_ru or "") if lang == "ru" else (sess.title_en or sess.title_ru or "")
    room  = _localized_room(sess.room or "—", lang) or "—"

    st = sess.starts_at.astimezone(FORUM_TZ)
    en = sess.ends_at.astimezone(FORUM_TZ)
    interval = _fmt_interval_local_msk(st, en)

    # базовый текст карточки
    if lang == "ru":
        base = (
            f"<b>Название:</b> {title or '—'}\n"
            f"<b>Время:</b> {interval}\n"
            f"<b>Зал:</b> {room}"
        )
        extra = (sess.details_ru or "")
    else:
        base = (
            f"<b>Title:</b> {title or '—'}\n"
            f"<b>Time:</b> {interval}\n"
            f"<b>Room:</b> {room}"
        )
        # для EN сначала пробуем EN-текст, иначе подставляем RU
        extra = (sess.details_en or sess.details_ru or "")

    # если есть дополнительный текст (описание/спикеры/модераторы) — добавим ниже
    if extra.strip():
        base += "\n\n" + extra.strip()

    return base

_CYR_RE = re.compile(r"[А-Яа-яЁё]")

def _translit_ru_to_en(s: str) -> str:
    """Простая транслитерация кириллицы в латиницу (ГОСТ-подобно)."""
    table = {
        "А":"A","Б":"B","В":"V","Г":"G","Д":"D","Е":"E","Ё":"Yo","Ж":"Zh","З":"Z","И":"I","Й":"Y",
        "К":"K","Л":"L","М":"M","Н":"N","О":"O","П":"P","Р":"R","С":"S","Т":"T","У":"U","Ф":"F",
        "Х":"Kh","Ц":"Ts","Ч":"Ch","Ш":"Sh","Щ":"Shch","Ъ":"","Ы":"Y","Ь":"","Э":"E","Ю":"Yu","Я":"Ya",
        "а":"a","б":"b","в":"v","г":"g","д":"d","е":"e","ё":"yo","ж":"zh","з":"z","и":"i","й":"y",
        "к":"k","л":"l","м":"m","н":"n","о":"o","п":"p","р":"r","с":"s","т":"t","у":"u","ф":"f",
        "х":"kh","ц":"ts","ч":"ch","ш":"sh","щ":"shch","ъ":"","ы":"y","ь":"","э":"e","ю":"yu","я":"ya",
    }
    return "".join(table.get(ch, ch) for ch in s)

def _label(u: User, viewer_lang: str) -> str:
    nm  = _display_text(u.full_name or "—", viewer_lang)
    pos = _display_text(u.position  or "", viewer_lang)
    comp= _display_text(u.company   or "", viewer_lang)
    base = nm
    if pos:  base += f" — {pos}"
    if comp: base += f", {comp}"
    return base[:64]

def _display_text(text: str | None, viewer_lang: str) -> str:
    """Если интерфейс EN и в тексте есть кириллица — показываем транслитерацию."""
    if not text:
        return "—"
    if viewer_lang == "en" and _CYR_RE.search(text):
        return _translit_ru_to_en(text)
    return text

# === ЕДНЫЙ КАТАЛОГ ОТРАСЛЕЙ (код + подписи RU/EN) ===
INDUSTRY_CATALOG = [
    ("crafts",                 {"ru": "НХП и ремесла", "en": "Traditional crafts"}),
    ("art_industry",           {"ru": "Арт-индустрия", "en": "Art industry"}),
    ("cultural_heritage",      {"ru": "Культурное наследие", "en": "Cultural heritage"}),
    ("leisure_entertainment",  {"ru": "Отдых и развлечение", "en": "Leisure & entertainment"}),
    ("fashion_jewelry",        {"ru": "Мода (включая ювелирное дело)", "en": "Fashion (incl. jewelry)"}),
    ("publishing",             {"ru": "Книжное дело", "en": "Publishing"}),
    ("performing_arts",        {"ru": "Исполнительские искусства", "en": "Performing arts"}),
    ("film_tv",                {"ru": "Кино, телевизионные программы и фильмы", "en": "Film, TV programs & movies"}),
    ("software",               {"ru": "Программное обеспечение", "en": "Software"}),
    ("videogames",             {"ru": "Видеоигры", "en": "Video games"}),
    ("media",                  {"ru": "Медиа и СМИ", "en": "Media & mass media"}),
    ("advertising_pr",         {"ru": "Реклама и пиар", "en": "Advertising & PR"}),
    ("design",                 {"ru": "Дизайн", "en": "Design"}),
    ("architecture_urbanism",  {"ru": "Архитектура и урбанистика", "en": "Architecture & urbanism"}),
    ("gastronomy",             {"ru": "Гастрономия", "en": "Gastronomy"}),
    ("music",                  {"ru": "Музыка", "en": "Music"}),
]

# КОРОТКЕ подписи (для клавиатур)
INDUSTRY_SHORT = {
    "ru": {
        "crafts": "НХП и ремесла",
        "art_industry": "Арт-индустрия",
        "cultural_heritage": "Культурное наследие",
        "leisure_entertainment": "Отдых/развлечения",
        "fashion_jewelry": "Мода (ювелирка)",
        "publishing": "Книжное дело",
        "performing_arts": "Исполнительские",
        "film_tv": "Кино/ТВ",
        "software": "ПО",
        "videogames": "Видеоигры",
        "media": "Медиа и СМ",
        "advertising_pr": "Реклама/пиар",
        "design": "Дизайн",
        "architecture_urbanism": "Архитектура",
        "gastronomy": "Гастрономия",
        "music": "Музыка",
    },
    "en": {
        "crafts": "Traditional crafts",
        "art_industry": "Art industry",
        "cultural_heritage": "Cultural heritage",
        "leisure_entertainment": "Leisure & entertainment",
        "fashion_jewelry": "Fashion & jewelry",
        "publishing": "Publishing",
        "performing_arts": "Performing arts",
        "film_tv": "Film & TV",
        "software": "Software",
        "videogames": "Video games",
        "media": "Media",
        "advertising_pr": "Advertising & PR",
        "design": "Design",
        "architecture_urbanism": "Architecture",
        "gastronomy": "Gastronomy",
        "music": "Music",
    }
}

# Эмодзи
INDUSTRY_EMOJI = {
    "crafts": "🧵",
    "art_industry": "🎨",
    "cultural_heritage": "🏛️",
    "leisure_entertainment": "🎟️",
    "fashion_jewelry": "👗",
    "publishing": "📚",
    "performing_arts": "🎭",
    "film_tv": "🎬",
    "software": "💻",
    "videogames": "🎮",
    "media": "📰",
    "advertising_pr": "📣",
    "design": "🖌️",
    "architecture_urbanism": "🏙️",
    "gastronomy": "🍽️",
    "music": "🎵",
}

# быстрые карты: нормализованное имя -> код
_CODE_BY_NAME: dict[str, str] = {}
# сам код тоже считаем алиасом
for code, _ in INDUSTRY_CATALOG:
    _CODE_BY_NAME[code] = code

# Алиасы (синонимы) к каждому коду — RU/EN, короткие и разговорные формы
INDUSTRY_ALIASES: dict[str, list[str]] = {
    "crafts": [
        "нхп и ремесла", "нхп/ремесла", "ремесла",
        "traditional crafts", "crafts"
    ],
    "art_industry": ["арт-индустрия", "art industry", "art"],
    "cultural_heritage": ["культурное наследие", "наследие", "heritage", "cultural heritage"],
    "leisure_entertainment": [
        "отдых и развлечение", "досуг и развлечения", "развлечения", "досуг",
        "leisure & entertainment", "leisure", "entertainment"
    ],
    "fashion_jewelry": [
        "мода (включая ювелирное дело)", "мода/ювелирка", "мода", "ювелирка",
        "fashion (incl. jewelry)", "fashion & jewelry", "fashion", "jewelry"
    ],
    "publishing": ["книжное дело", "книги", "publishing", "books", "book publishing"],
    "performing_arts": ["исполнительские искусства", "исполнительские", "performing arts"],
    "film_tv": [
        "кино, телевизионные программы и фильмы", "кино и тв", "кино", "тв",
        "film, tv programs & movies", "film & tv", "film", "tv", "movies"
    ],
    "software": [
        "программное обеспечение", "по", "софт", "разработка", "it", "it software",
        "software", "software development", "dev", "development"
    ],
    "videogames": ["видеоигры", "игры", "video games", "games", "game dev"],
    "media": ["медиа и сми", "медиа", "сми", "media & mass media", "media", "mass media", "press"],
    "advertising_pr": ["реклама и пиар", "реклама", "пиар", "pr", "advertising & pr", "advertising"],
    "design": ["дизайн", "design"],
    "architecture_urbanism": [
        "архитектура и урбанистика", "архитектура/урб.", "архитектура", "урбанистика",
        "architecture & urbanism", "architecture", "urbanism"
    ],
    "gastronomy": ["гастрономия", "gastronomy", "food", "culinary"],
    "music": ["музыка", "music"],
}

# Подтягиваем короткие подписи из клавиатур (если импортированы)
try:
    from .keyboards import INDUSTRY_SHORT  # уже импортируется выше по файлу
    for code, names in INDUSTRY_CATALOG:
        # базовые длинные названия
        for lang_key in ("ru", "en"):
            _CODE_BY_NAME[_norm(names[lang_key])] = code
        # короткие подписи
        for lang_key in ("ru", "en"):
            short_title = INDUSTRY_SHORT.get(lang_key, {}).get(code)
            if short_title:
                _CODE_BY_NAME[_norm(short_title)] = code
except Exception:
    # на случай циклического импорта — хотя у нас уже импортировано выше
    pass

# Добавляем все алиасы
for code, variants in INDUSTRY_ALIASES.items():
    for v in variants:
        _CODE_BY_NAME[_norm(v)] = code

def menu_for(user_id: int, lang: str):
    """Главное меню с учётом прав администратора."""
    return main_menu(lang, is_admin=(user_id in ADMIN_IDS))

def industry_code_from_text(text: str | None) -> str | None:
    """Получить код отрасли из произвольного RU/EN текста (или None)."""
    if not text:
        return None
    return _CODE_BY_NAME.get(_norm(text))

def industry_label(code: str | None, lang: str) -> str:
    """Подпись отрасли на языке пользователя. Если код неизвестен — вернём исходный код/прочерк."""
    if not code:
        return "—"
    for c, names in INDUSTRY_CATALOG:
        if c == code:
            return names["en"] if lang == "en" else names["ru"]
    return code


def kb_search_result_for(user_id: int, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=("📅 Назначить" if lang == "ru" else "📅 Meet"),
            callback_data=f"meet:req:{user_id}"
        )]
    ])


def kb_more(offset: int, lang: str) -> InlineKeyboardMarkup:
    more = "Показать ещё" if lang == "ru" else "Show more"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=more, callback_data=f"search:more:{offset}")]
    ])


def kb_meet_actions(lang: str, initiator_id: int) -> InlineKeyboardMarkup:
    acc = "✅ Подтвердить" if lang == "ru" else "✅ Accept"
    dec = "❌ Отклонить" if lang == "ru" else "❌ Decline"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=acc, callback_data=f"meet:accept:{initiator_id}")],
        [InlineKeyboardButton(text=dec, callback_data=f"meet:decline:{initiator_id}")]
    ])





def lang_switch_kb(current: str) -> InlineKeyboardMarkup:
    # текущий язык помечаем точкой для ясности
    ru = "🇷🇺 Русский •" if current == "ru" else "🇷🇺 Русский"
    en = "🇬🇧 English •" if current == "en" else "🇬🇧 English"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=ru, callback_data="lang:sw:ru"),
         InlineKeyboardButton(text=en, callback_data="lang:sw:en")],
        [InlineKeyboardButton(text=("◀️ Back" if current == "en" else "◀️ Назад"),
                              callback_data="back:profile")],
    ])


def kb_users_list(items: list[tuple[int, str]], lang: str, has_more: bool) -> InlineKeyboardMarkup:
    """
    Список участников: items = [(tg_id, label)]
    Кнопки:
      - на каждого человека: callback "user:view:{id}"
      - Показать ещё (если есть)
      - Назад (в выбор режима поиска)
    """
    rows = [[InlineKeyboardButton(text=label, callback_data=f"user:view:{uid}")]
            for uid, label in items]

    if has_more:
        more = "Показать ещё" if lang == "ru" else "Show more"
        rows.append([InlineKeyboardButton(text=more, callback_data="users:more")])

    back = "◀️ Назад" if lang == "ru" else "◀️ Back"
    rows.append([InlineKeyboardButton(text=back, callback_data="search:mode:interest")])

    return InlineKeyboardMarkup(inline_keyboard=rows)

def _find_asset(*rel_parts: str) -> Path | None:
    """
    Ищет файл по стандартным локациям:
      1) <корень проекта>/data/...
      2) <папка с main.py>/data/...
    Возвращает Path, если найден, иначе None.
    """
    here = Path(__file__).resolve()
    project_root = here.parents[1]          # .../rics_bot
    bot_dir      = here.parent              # .../rics_bot/bot

    candidates = [
        project_root.joinpath("data", *rel_parts),
        bot_dir.joinpath("data", *rel_parts),
    ]
    for p in candidates:
        if p.exists():
            return p
    return None

def _find_prog_file(filename: str) -> Path | None:
    candidates = [
        BASE_DIR / filename,          # .../bot/filename.png   ← у тебя так и лежит
        BASE_DIR / "data" / filename, # .../bot/data/filename.png
        ROOT_DIR / "data" / filename, # .../rics_bot/data/filename.png
    ]
    for p in candidates:
        if p.exists():
            return p
    return None

def kb_user_detail(lang: str, user_id: int) -> InlineKeyboardMarkup:
    """
    Кнопки под карточкой конкретного пользователя:
      - Назначить встречу
      - Назад к списку
    """
    meet = "📅 Назначить" if lang == "ru" else "📅 Meet"
    back = "◀️ К списку" if lang == "ru" else "◀️ Back to list"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=meet, callback_data=f"meet:req:{user_id}")],
        [InlineKeyboardButton(text=back, callback_data="users:back")],
    ])


def kb_exit_to_menu(lang: str) -> InlineKeyboardMarkup:
    back = "◀️ Главное меню" if lang == "ru" else "◀️ Main menu"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=back, callback_data="search:back")]
    ])

def reply_main_menu_kb(lang: str) -> ReplyKeyboardMarkup:
    label = "◀️ Главное меню" if lang == "ru" else "◀️ Main menu"
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=label)]],
        resize_keyboard=True,
        one_time_keyboard=False,
        selective=False
    )

def kb_map_venues_reply(lang: str) -> ReplyKeyboardMarkup:
    ru = (lang == "ru")
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🏛️ Манеж")] if ru else [KeyboardButton(text="🏛️ Manege")],
            [KeyboardButton(text="🏝️ Новая Голландия")] if ru else [KeyboardButton(text="🏝️ New Holland")],
            [KeyboardButton(text="◀️ Главное меню")] if ru else [KeyboardButton(text="◀️ Main menu")],
        ],
        resize_keyboard=True
    )

def kb_map_halls_reply(venue_code: str, lang: str) -> ReplyKeyboardMarkup:
    ru = (lang == "ru")
    halls = {
        "MANEZH":      ["Импульс","Орбита","Резонанс"] if ru else ["Impulse","Orbita","Resonance"],
        "NEWHOLLAND":  ["Контур","Синтез","Мастерство"] if ru else ["Contour","Synthesis","Mastery"],
    }.get(venue_code, [])
    rows = [[KeyboardButton(text=f"🏟️ {h}")] for h in halls]
    rows.append([KeyboardButton(text="◀️ К площадкам" if ru else "◀️ Back to venues")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)

PAGE_SIZE = 10  # можно 8–12

def kb_hall_sessions(items: list, lang: str, is_admin: bool,
                     venue_code: str | None, hall_code: str | None,
                     page: int = 0) -> InlineKeyboardMarkup:
    start = page * PAGE_SIZE
    chunk = items[start:start + PAGE_SIZE]

    rows = []
    for it in chunk:
        st_local = it.starts_at.astimezone(FORUM_TZ)
        en_local = it.ends_at.astimezone(FORUM_TZ)

        # 1) дата прохождения сессии
        d = st_local.strftime("%d.%m")          # «08.10»
        # 2) время (как было)
        st = st_local.strftime("%H:%M")
        en = en_local.strftime("%H:%M")

        # 3) название на нужном языке
        title = (it.title_ru or "") if lang == "ru" else (it.title_en or it.title_ru or "")

        # чтобы не упереться в лимиты Telegram (64 символа на кнопку — лучше короче)
        short = title if len(title) <= 42 else (title[:41] + "…")

        # ИТОГОВАЯ подпись: ДАТА ВРЕМЯ — НАЗВАНИЕ
        label = f"{d} {st}–{en} · {short}"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"sess:view:{it.id}")])

    # пагинация
    nav_row = []
    if page > 0:
        prev_txt = "◀️ Назад" if lang == "ru" else "◀️ Prev"
        nav_row.append(InlineKeyboardButton(text=prev_txt, callback_data=f"sess:page:{page-1}"))
    if start + PAGE_SIZE < len(items):
        next_txt = "Дальше ▶️" if lang == "ru" else "Next ▶️"
        nav_row.append(InlineKeyboardButton(text=next_txt, callback_data=f"sess:page:{page+1}"))
    if nav_row:
        rows.append(nav_row)

    if is_admin and venue_code and hall_code:
        add_txt = "➕ Добавить сессию" if lang == "ru" else "➕ Add session"
        rows.append([InlineKeyboardButton(text=add_txt, callback_data=f"halladm:add:{venue_code}:{hall_code}")])

    back_txt = "◀️ К залу" if lang == "ru" else "◀️ Back"
    rows.append([InlineKeyboardButton(text=back_txt, callback_data="sess:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def kb_sess_detail_admin(sess_id: int, lang: str) -> InlineKeyboardMarkup:
    edit_txt = "✏️ Править" if lang == "ru" else "✏️ Edit"
    del_txt  = "🗑 Удалить" if lang == "ru" else "🗑 Delete"
    back_txt = "◀️ К списку" if lang == "ru" else "◀️ Back to list"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=edit_txt, callback_data=f"halladm:edit:{sess_id}")],
        [InlineKeyboardButton(text=del_txt,  callback_data=f"halladm:del:{sess_id}")],
        [InlineKeyboardButton(text=back_txt, callback_data="sess:back")],
    ])

# === ВХОД В КАРТУ ===
@dp.message(F.text.in_(["🗺️ Карта мероприятия", "🗺️ Venue map"]))
async def map_open_reply(m: Message, state: FSMContext):
    await state.clear()
    lang = await u_lang(m.from_user.id)
    await m.answer("Выберите площадку:" if lang == "ru" else "Choose a venue:",
                   reply_markup=kb_map_venues_reply(lang))

@dp.message(F.text.in_(["🏛️ Манеж", "🏛️ Manege"]))
async def map_pick_manege(m: Message, state: FSMContext):
    await state.update_data(current_venue="MANEZH")
    lang = await u_lang(m.from_user.id)
    await m.answer("Выберите зал:" if lang == "ru" else "Choose a hall:",
                   reply_markup=kb_map_halls_reply("MANEZH", lang))

@dp.message(F.text.in_(["🏝️ Новая Голландия", "🏝️ New Holland"]))
async def map_pick_nh(m: Message, state: FSMContext):
    await state.update_data(current_venue="NEWHOLLAND")
    lang = await u_lang(m.from_user.id)
    await m.answer("Выберите зал:" if lang == "ru" else "Choose a hall:",
                   reply_markup=kb_map_halls_reply("NEWHOLLAND", lang))

@dp.message(Command("dedupe_sessions"))
async def dedupe_sessions(m: Message):
    if m.from_user.id not in ADMIN_IDS:
        return
    from sqlalchemy import select
    async with Session() as s:
        rows = (await s.execute(select(SessionItem))).scalars().all()
        # группируем по (starts_at, ends_at, room)
        keymap = {}
        for r in rows:
            key = (r.starts_at, r.ends_at, r.room)
            keymap.setdefault(key, []).append(r)
        to_delete = []
        for key, lst in keymap.items():
            if len(lst) > 1:
                lst.sort(key=lambda x: x.id)
                keep = lst[0]
                to_delete += [x for x in lst[1:]]
        for x in to_delete:
            await s.delete(x)
        await s.commit()
    await m.answer(f"✅ Дублей удалено: {len(to_delete)}")

# === ВЫБОР ЗАЛА (один общий хендлер) ===
@dp.message(F.text.regexp(r"^🏟️ "))
async def map_pick_hall_reply(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    data = await state.get_data()
    venue_code = data.get("current_venue")  # MANEZH / NEWHOLLAND

    hall_label = m.text.replace("🏟️ ", "", 1).strip()
    # Определим канонический RU для записи/поиска
    if lang == "en":
        hall_ru = HALL_EN2RU.get(hall_label.title(), hall_label)
        venue_ru = VENUE_EN2RU.get(VENUE_CODES.get(venue_code, {}).get("en",""), VENUE_CODES.get(venue_code, {}).get("ru",""))
    else:
        hall_ru = hall_label
        venue_ru = VENUE_CODES.get(venue_code, {}).get("ru","")

    room_ru = f"{venue_ru} | {hall_ru}"

    # Сохраним в FSM — пригодится для добавления
    await state.update_data(current_hall=hall_ru)

    # Текст и (если админ) инлайн-кнопка «Добавить»
    text = (f"Зал: {hall_label}\n\n" if lang=="en" else f"Зал: {hall_ru}\n\n")
    text += ("Идёт загрузка сессий..." if lang=="en" else "Идёт загрузка сессий...")

    # одна карточка с админ-кнопкой (если админ)
    markup = None
    if m.from_user.id in ADMIN_IDS:
        # определим код зала
        hall_code = HALLS_BY_VENUE_RU.get(venue_code, {}).get(hall_ru)
        if hall_code:
            markup = kb_hall_admin(venue_code, hall_code, lang)

    await m.answer(text, reply_markup=markup)

    # Подтянем сессии по этому залу и выведем отдельными сообщениями
    async with Session() as s:
        from sqlalchemy import select
        q = (
    select(SessionItem)
    .where(SessionItem.room == room_ru, SessionItem.status == "manual")
    .order_by(SessionItem.starts_at.asc())
)

        items = (await s.execute(q)).scalars().all()

    if not items:
        await m.answer("Пока нет сессий." if lang=="ru" else "No sessions yet.")
        return

    # запомним в FSM, чтобы уметь восстановить список по «Назад»
    hall_code = HALLS_BY_VENUE_RU.get(venue_code, {}).get(hall_ru)
    await state.update_data(list_room=room_ru, list_items=[it.id for it in items],
                            list_venue_code=venue_code, list_hall_code=hall_code)

    # одно сообщение со списком-кнопками
    head = f"Зал: {hall_ru}\nВыберите сессию:" if lang=="ru" else f"Hall: {hall_label}\nChoose a session:"
    kb = kb_hall_sessions(items, lang, m.from_user.id in ADMIN_IDS, venue_code, hall_code)
    await m.answer(head, reply_markup=kb)


MONTHS_RU = {"января":1,"февраля":2,"марта":3,"апреля":4,"мая":5,"июня":6,
             "июля":7,"августа":8,"сентября":9,"октября":10,"ноября":11,"декабря":12}
MONTHS_EN = {"january":1,"february":2,"march":3,"april":4,"may":5,"june":6,
             "july":7,"august":8,"september":9,"october":10,"november":11,"december":12}

@dp.message(HallSessFSM.ADD_DATE)
async def halladm_add_date(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    txt = (m.text or "").strip().lower()
    import re
    mo = re.match(r"^(\d{1,2})\s+([A-Za-zА-Яа-яЁё]+)$", txt)
    if not mo:
        await m.answer("Формат даты: «8 октября» / «8 October»." if lang=="ru" else "Use: «8 October».")
        return
    day = int(mo.group(1))
    mon = mo.group(2)
    month = MONTHS_RU.get(mon) or MONTHS_EN.get(mon)
    if not month:
        await m.answer("Не понял месяц. Попробуйте ещё раз." if lang=="ru" else "Unknown month, try again.")
        return
    year = datetime.now(tz=FORUM_TZ).year
    await state.update_data(add_day=day, add_month=month, add_year=year)
    await state.set_state(HallSessFSM.ADD_START)
    await m.answer("Время начала (HH:MM):" if lang=="ru" else "Start time (HH:MM):")

@dp.message(HallSessFSM.ADD_START)
async def halladm_add_start_time(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    t = (m.text or "").strip()
    if not re.match(r"^\d{2}:\d{2}$", t):
        await m.answer("Формат времени: 13:00" if lang=="ru" else "Time format: 13:00")
        return
    await state.update_data(add_start=t)
    await state.set_state(HallSessFSM.ADD_END)
    await m.answer("Время конца (HH:MM):" if lang=="ru" else "End time (HH:MM):")

# Шаг 3/5: время конца
@dp.message(HallSessFSM.ADD_END)
async def halladm_add_end_time(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    t = (m.text or "").strip()
    if not re.match(r"^\d{2}:\d{2}$", t):
        await m.answer("Формат времени: 14:30" if lang == "ru" else "Time format: 14:30")
        return

    await state.update_data(add_end=t)
    await state.set_state(HallSessFSM.ADD_TITLE_RU)
    await m.answer("Название (РУ):" if lang == "ru" else "Title (RU):")

# Шаг 4/5: название RU → спрашиваем EN
@dp.message(HallSessFSM.ADD_TITLE_RU)
async def halladm_add_title_ru(m: Message, state: FSMContext):
    await state.update_data(add_title_ru=(m.text or "").strip())
    await state.set_state(HallSessFSM.ADD_TITLE_EN)
    lang = await u_lang(m.from_user.id)
    await m.answer("Название (EN), либо «-» чтобы скопировать RU:" if lang == "ru"
                   else "Title (EN) or '-' to copy RU:")

@dp.message(HallSessFSM.ADD_END)
async def halladm_add_end_time(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    t = (m.text or "").strip()
    if not re.match(r"^\d{2}:\d{2}$", t):
        await m.answer("Формат времени: 14:30" if lang=="ru" else "Time format: 14:30")
        return
    await state.update_data(add_end=t)
    await state.set_state(HallSessFSM.ADD_TITLE_RU)
    await m.answer("Название (РУ):" if lang=="ru" else "Title (RU):")

@dp.message(HallSessFSM.ADD_TITLE_RU)
async def halladm_add_title_ru(m: Message, state: FSMContext):
    await state.update_data(add_title_ru=(m.text or "").strip())
    await state.set_state(HallSessFSM.ADD_TITLE_EN)
    lang = await u_lang(m.from_user.id)
    await m.answer("Название (EN), либо «-» чтобы скопировать RU:" if lang=="ru" else "Title (EN) or «-» to copy RU:")

@dp.message(HallSessFSM.ADD_TITLE_EN)
async def halladm_add_title_en(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    title_en = (m.text or "").strip()
    data = await state.get_data()
    title_ru = (data.get("add_title_ru") or "").strip()
    if title_en == "-":
        title_en = title_ru

    await state.update_data(add_title_en=title_en)
    await state.set_state(HallSessFSM.ADD_DETAILS_RU)
    await m.answer(
        "Опционально: описание/спикеры/модераторы (РУ) — одним блоком. "
        "Можно несколько строк. Если пропустить — напишите «-»."
        if lang == "ru" else
        "Optional: description/speakers/moderators (RU) — one block, multi-line allowed. "
        "Send «-» to skip."
    )

@dp.message(HallSessFSM.ADD_DETAILS_RU)
async def halladm_add_details_ru(m: Message, state: FSMContext):
    txt = (m.text or "").strip()
    if txt == "-":
        txt = ""
    await state.update_data(add_details_ru=txt)

    lang = await u_lang(m.from_user.id)
    await state.set_state(HallSessFSM.ADD_DETAILS_EN)
    await m.answer(
        "Опционально: описание/спикеры/модераторы (EN). «-» — пропустить."
        if lang == "ru" else
        "Optional: description/speakers/moderators (EN). Send «-» to skip."
    )

@dp.message(HallSessFSM.ADD_DETAILS_EN)
async def halladm_add_details_en(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    txt_en = (m.text or "").strip()
    if txt_en == "-":
        txt_en = ""

    data = await state.get_data()

    # всё, что мы собирали ранее:
    venue_code = data["add_venue"]
    hall_code  = data["add_hall"]
    day, mon, year = data["add_day"], data["add_month"], data["add_year"]
    st_s, en_s = data["add_start"], data["add_end"]
    title_ru   = (data.get("add_title_ru") or "").strip()
    title_en   = (data.get("add_title_en") or "").strip()
    details_ru = (data.get("add_details_ru") or "").strip()
    details_en = txt_en

    # room в каноническом RU
    venue_ru = VENUE_CODES[venue_code]["ru"]
    hall_ru  = HALL_EN2RU.get(hall_code, hall_code) if hall_code.isupper() else hall_code
    if hall_ru.upper() == hall_ru:
        hall_ru = HALL_EN2RU.get(hall_ru, hall_ru)
    room_ru = f"{venue_ru} | {hall_ru}"

    st_local = datetime(year, mon, day, int(st_s[:2]), int(st_s[3:5]), tzinfo=FORUM_TZ)
    en_local = datetime(year, mon, day, int(en_s[:2]), int(en_s[3:5]), tzinfo=FORUM_TZ)
    st_utc = st_local.astimezone(timezone.utc).replace(microsecond=0)
    en_utc = en_local.astimezone(timezone.utc).replace(microsecond=0)

    async with Session() as s:
        item = SessionItem(
            day       = st_local.date(),
            room      = room_ru,
            title_ru  = title_ru,
            title_en  = title_en,
            details_ru = details_ru or None,
            details_en = details_en or None,
            starts_at = st_utc,
            ends_at   = en_utc,
            status    = "manual",
            updated_at= datetime.now(tz=timezone.utc),
        )
        s.add(item)
        await s.commit()
        sid = item.id

    await state.clear()
    await m.answer("✅ Добавлено." if lang=="ru" else "✅ Added.")
    # показать карточку с админ-кнопками
    card = _session_card(lang, item)
    await m.answer(card, reply_markup=kb_sess_admin(sid, lang))

@dp.callback_query(F.data.startswith("halladm:del:"))
async def halladm_delete(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        return
    sid = int(cb.data.split(":")[2])
    async with Session() as s:
        obj = await s.get(SessionItem, sid)
        if obj:
            await s.delete(obj)
            await s.commit()
    await cb.message.edit_text("🗑 Удалено.")
    await safe_cb_answer(cb)

# === НАЗАД К ПЛОЩАДКАМ / ВЫХОД В МЕНЮ ===
@dp.message(F.text.in_(["◀️ К площадкам", "◀️ Back to venues"]))
async def map_back_to_venues_reply(m: Message):
    lang = await u_lang(m.from_user.id)
    await m.answer("Выберите площадку:" if lang == "ru" else "Choose a venue:",
                   reply_markup=kb_map_venues_reply(lang))

@dp.message(F.text.in_(["◀️ Главное меню", "◀️ Main menu"]))
async def exit_to_main_menu_reply(m: Message):
    lang = await u_lang(m.from_user.id)
    await m.answer(main_menu_intro_business(lang), reply_markup=main_menu(lang, is_admin=(m.from_user.id in ADMIN_IDS)))

def search_intro_text(lang: str) -> str:
    if lang == "en":
        return (
            "<b>Networking Zone</b>\n"
            "This section is designed for executives and professionals in the creative industries "
            "to build professional contacts, exchange expertise, and explore partnership opportunities.\n\n"
            "<b>How to use:</b>\n"
            "• <b>By interests</b> — select a creative industry field and view participants working in that area.\n"
            "• <b>By name/company</b> — find a specific person or organization.\n\n"
            "Use this tool to establish valuable connections and foster collaborative projects during the forum."
        )
    return (
        "<b>Зона нетворкинга</b>\n"
        "Раздел предназначен для руководителей и специалистов креативных индустрий, "
        "чтобы выстраивать профессиональные контакты, обмениваться экспертизой и находить возможности для партнёрства.\n\n"
        "<b>Как пользоваться:</b>\n"
        "• <b>По интересам</b> — выберите сферу креативных индустрий и просмотрите участников, работающих в этом направлении.\n"
        "• <b>По имени/компании</b> — найдите конкретного человека или организацию.\n\n"
        "Используйте этот инструмент для установления полезных связей и развития совместных проектов на форуме."
    )

def main_menu_intro_business(lang: str) -> str:
    if lang == "en":
        return (
    "<b>Main menu</b>\n"
    "Your working console at the conference. Choose a section:\n\n"
    "• 👤 <b>Profile</b> — complete your data to be discoverable.\n"
    "• 🔍 <b>Find participants</b> — connect by interests or precise query.\n"
    "• 📅 <b>Programme</b> — check the schedule and plan your time.\n"
    "• 📸 <b>Photo bank</b> — official photos and materials (before & after the conference).\n"
    "• 🗺️ <b>Map</b> — navigate the venue.\n"
    "• 🖼️ <b>Exhibition</b> — key exhibitors and booths."
)
    return (
    "<b>Главное меню</b>\n"
    "Это ваш рабочий стол на конференции. Выберите раздел:\n\n"
    "• 👤 <b>Профиль</b> — заполните данные, чтобы вас было проще найти.\n"
    "• 🔍 <b>Найти участников</b> — подбирайте контакты по интересам или точному запросу.\n"
    "• 📅 <b>Деловая программа</b> — смотрите расписание и планируйте участие.\n"
    "• 📸 <b>Фотобанк</b> — официальные фото и материалы (до и после мероприятия).\n"
    "• 🗺️ <b>Карта</b> — ориентируйтесь на площадке.\n"
    "• 🖼️ <b>Выставка</b> — ключевые экспоненты и стенды."
)


# ——— Валидация ФО ———
_NAME_PART_RE = re.compile(r"^[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё\-']{1,}$")

def _normalize_spaces(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())

def validate_full_name_3parts(text: str) -> tuple[bool, str]:
    """
    Требуем минимум 3 части (мя Фамилия Отчество).
    Разрешаем буквы латиницы/кириллицы, дефис и апостроф.
    Возвращаем (ok, cleaned_text).
    """
    s = _normalize_spaces(text)
    parts = s.replace("’", "'").split(" ")
    # фильтруем пустые (на случай нескольких пробелов)
    parts = [p for p in parts if p]

    if len(parts) < 3:
        return False, s

    # проверяем первые три части (остальные игнорируем)
    for p in parts[:3]:
        if not _NAME_PART_RE.match(p):
            return False, s

    # Нормализуем регистр: ванов ван ванович / John Michael Smith
    norm3 = [p[:1].upper() + p[1:].lower() for p in parts[:3]]
    tail = parts[3:]
    cleaned = " ".join(norm3 + tail)
    return True, cleaned

@dp.message(Command("enable_notices"))
async def _enable_notices(m: Message):
    async with Session() as s:
        u = await s.get(User, m.from_user.id)
        if not u:
            u = User(tg_id=m.from_user.id, lang="ru")
        u.notify_enabled = True
        await s.merge(u); await s.commit()
    await m.answer("✅ Уведомления включены.")

@dp.message(Command("disable_notices"))
async def _disable_notices(m: Message):
    async with Session() as s:
        u = await s.get(User, m.from_user.id)
        if not u:
            u = User(tg_id=m.from_user.id, lang="ru")
        u.notify_enabled = False
        await s.merge(u); await s.commit()
    await m.answer("⛔️ Уведомления выключены.")

@dp.message(Command("debug_remind_now"))
async def debug_remind_now(m: Message):
    n_before = datetime.now(tz=timezone.utc)  # было now_utc — из-за этого n_before оставался неопределённым
    await send_due_programme_reminders()
    await m.answer(
        f"OK, проверил окно напоминаний на {n_before:%H:%M:%S}Z. Смотри, пришло ли сообщение."
    )

@dp.message(F.text.in_(["📸 Фотобанк", "📸 Photo bank"]))
async def show_photobank(m: Message):
    lang = await u_lang(m.from_user.id)

    # Когда будет готова ссылка на Яндекс.Диск — просто подставь сюда URL:
    PHOTO_BANK_URL = None  # например: "https://disk.yandex.ru/d/XXXXXXXXXXXXXX"

    if lang == "en":
        text = (
            "<b>📸 Photo bank</b>\n\n"
            "Here you will find a Yandex Disk folder with official photos and materials "
            "from the event — before and after the conference.\n\n"
            "The link will appear here once the photos are processed and uploaded."
        )
        if PHOTO_BANK_URL:
            text += f"\n\nLink: {PHOTO_BANK_URL}"
    else:
        text = (
            "<b>📸 Фотобанк</b>\n\n"
            "Здесь будет размещена ссылка на Яндекс-Диск с официальными фотографиями и материалами "
            "мероприятия — до и после Конференции.\n\n"
            "Ссылка появится в этом разделе сразу после обработки и загрузки фотографий."
        )
        if PHOTO_BANK_URL:
            text += f"\n\nСсылка: {PHOTO_BANK_URL}"

    await m.answer(text, disable_web_page_preview=True)

@dp.message(Command("seed_session_1m"))
async def seed_session_1m(m: Message):
    """Создаёт тестовую сессию, которая начнётся через 1 минуту от текущего момента (UTC)."""
    if m.from_user.id not in {5900107527}:  # ← поставь свой tg_id
        return

    now_utc = datetime.now(tz=timezone.utc)
    starts_at = now_utc + timedelta(minutes=1)
    ends_at   = starts_at + timedelta(minutes=45)

    async with Session() as s:
        sess = SessionItem(
            day = starts_at.astimezone(FORUM_TZ).date(),  # если поле day у тебя используется
            title_ru = 'Круглый стол "***" (тест)',
            title_en = 'Round table "***" (test)',
            room = "Центральный зал, 1 этаж, Манеж",
            starts_at = starts_at,
            ends_at = ends_at,
            status = "scheduled",
            updated_at = now_utc,
        )
        s.add(sess)
        await s.commit()
        sid = sess.id

    await m.answer(f"✅ Тест-сессия создана: id={sid}, старт через ~1 минуту.")

async def safe_cb_answer(cb: CallbackQuery, note: str | None = None, show_alert: bool = False):
    try:
        await cb.answer(note or "", show_alert=show_alert)
    except TelegramBadRequest:
        pass
    except Exception:
        logging.exception("cb.answer failed")

# === START: обработчик нажатия "Добавить сессию" (только для админов) ===
@dp.callback_query(F.data.startswith("halladm:add:"))
async def halladm_add(cb: CallbackQuery, state: FSMContext):
    # доступ только админам
    if cb.from_user.id not in ADMIN_IDS:
        await safe_cb_answer(cb)
        return

    # halladm:add:MANEZH:IMPULSE  -> venue_code = MANEZH, hall_code = IMPULSE
    _, _, venue_code, hall_code = cb.data.split(":", 3)

    await state.clear()
    await state.set_state(HallSessFSM.ADD_DATE)
    await state.update_data(add_venue=venue_code, add_hall=hall_code)

    lang = await u_lang(cb.from_user.id)
    await safe_cb_answer(cb)
    await cb.message.answer(
        "Дата (например: «8 октября»). Далее бот спросит время и названия."
        if lang == "ru"
        else "Date (e.g. «8 October»). Then I'll ask for time and titles."
    )
# === END: обработчик "Добавить сессию" ===

@dp.callback_query(F.data == "admin:prog:import")
async def admin_prog_import(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        return
    lang = await u_lang(cb.from_user.id)
    await state.clear()
    await state.set_state(ProgrammeCSVImport.WAIT_RU)
    msg_ru = (
        "Шаг 1/2.\n"
        "Пришлите CSV (РУССКИЙ) с колонками:\n"
        "date,venue,hall,start,end,title,type\n\n"
        "Дата: «8 октября», время: «13:00».\n"
        "Сразу после этого бот попросит EN-файл."
    )
    msg_en = (
        "Step 1/2.\n"
        "Send the CSV (RUSSIAN) with columns:\n"
        "date,venue,hall,start,end,title,type\n\n"
        "Date like «8 октября», time like «13:00».\n"
        "Then you’ll be asked for the EN file."
    )
    await cb.message.edit_text(msg_ru if lang == "ru" else msg_en)
    await safe_cb_answer(cb)

async def _create_meeting_and_notify(initiator_id: int, target_id: int, place: str) -> tuple[bool, str]:
    """Создаёт встречу и шлёт адресату карточку инициатора (с фото, если есть)."""

    # 1) сохраняем встречу (pending)
    async with Session() as s:
        mtg = Meeting(
            initiator_user_id=initiator_id,
            target_user_id=target_id,
            place_text=place,
            status=MeetingStatus.pending.value,
        )
        s.add(mtg)
        await s.commit()
        await export_meetings_csv()

    # 2) карточка инициатора для адресата (RU/EN)
    tgt_lang = await u_lang(target_id)
    async with Session() as s:
        initiator = await s.get(User, initiator_id)

    if tgt_lang == "ru":
        caption = (
            "Вам запросили встречу:\n\n"
            f"<b>ФИО:</b> {initiator.full_name or '—'}\n"
            f"<b>Должность:</b> {initiator.position or '—'}\n"
            f"<b>Организация:</b> {initiator.company or '—'}\n"
            f"<b>Сфера деятельности:</b> {initiator.industry or '—'}\n"
            f"<b>Место/время:</b> «{(place or '—').strip()}»"
        )
    else:
        caption = (
            "You’ve got a meeting request:\n\n"
            f"<b>Name:</b> {initiator.full_name or '—'}\n"
            f"<b>Title:</b> {initiator.position or '—'}\n"
            f"<b>Company:</b> {initiator.company or '—'}\n"
            f"<b>Industry:</b> {initiator.industry or '—'}\n"
            f"<b>Place/Time:</b> {(place or '—').strip()}"
        )

    try:
        if getattr(initiator, "photo_file_id", None):
            await bot.send_photo(
                chat_id=target_id,
                photo=initiator.photo_file_id,
                caption=caption,
                reply_markup=kb_meet_actions(tgt_lang, initiator_id=initiator_id),
            )
        else:
            await bot.send_message(
                chat_id=target_id,
                text=caption,
                reply_markup=kb_meet_actions(tgt_lang, initiator_id=initiator_id),
            )
        ok = "Запрос отправлен. Статус: в ожидании." if tgt_lang == "ru" else "Request sent. Status: pending."
        return True, ok

    except TelegramForbiddenError:
        me = await bot.get_me()
        return False, f"Адресат не запустил бота. Попросите открыть: https://t.me/{me.username}"
    except TelegramRetryAfter as e:
        return False, f"Rate limit Telegram (retry_after={int(e.retry_after)}s)."
    except TelegramBadRequest as e:
        return False, f"Не удалось отправить адресату: {e}"
    except Exception as e:
        return False, f"Не удалось отправить адресату: {e}"
    
async def _fetch_bytes(url: str) -> bytes | None:
    """
    Качает изображение.
    - Если сразу i.imgur.com/*.jpg|png|webp — качаем напрямую.
    - Иначе тянем HTML и берём <meta property="og:image" ...> (даже для альбомов).
    """
    try:
        async with aiohttp.ClientSession() as sess:
            # прямой линк на картинку?
            if re.search(r"i\.imgur\.com/.+\.(jpe?g|png|webp|gif)$", url, re.I):
                async with sess.get(url, timeout=20) as r:
                    if r.status == 200:
                        return await r.read()

            # страница/альбом — извлекаем og:image
            async with sess.get(url, timeout=20) as r:
                if r.status != 200:
                    return None
                html = await r.text()

            m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
            if not m:
                return None
            direct = m.group(1)

            async with aiohttp.ClientSession() as sess2:
                async with sess2.get(direct, timeout=20) as r2:
                    if r2.status == 200:
                        return await r2.read()
    except Exception:
        return None
    return None


@dp.message(ProgrammeCSVImport.WAIT_RU, F.document)
async def admin_prog_import_ru(m: Message, state: FSMContext):
    if m.from_user.id not in ADMIN_IDS:
        return

    # читаем файл
    fid = m.document.file_id
    f = await bot.get_file(fid)
    file = await bot.download_file(f.file_path)
    data = file.read().decode("utf-8-sig").strip()

    import csv, io, re
    from sqlalchemy import select, delete  # delete — чтобы стереть старый csv-набор

    reader = csv.DictReader(io.StringIO(data))
    required = {"date","venue","hall","start","end","title","type"}
    if set(x.strip() for x in (reader.fieldnames or [])) != required:
        await m.answer("❌ Неверные колонки RU-CSV. Должно быть: date,venue,hall,start,end,title,type")
        return

    MONTHS = {
        "января":1,"февраля":2,"марта":3,"апреля":4,"мая":5,"июня":6,
        "июля":7,"августа":8,"сентября":9,"октября":10,"ноября":11,"декабря":12
    }
    year = datetime.now(tz=FORUM_TZ).year

    added, skipped = 0, 0
    ru_index: list[tuple[str,str,str,str,int]] = []

    async with Session() as s:
        # ❶ Полностью очищаем прошлый набор, пришедший из CSV
        await s.execute(delete(SessionItem).where(SessionItem.status == "csv"))
        await s.commit()

        # ❷ Загружаем новый набор
        for row in reader:
            try:
                date_raw = (row["date"] or "").strip().lower()
                mobj = re.match(r"(\d{1,2})\s+([а-яё]+)", date_raw)
                if not mobj or mobj.group(2) not in MONTHS:
                    skipped += 1
                    continue
                day = int(mobj.group(1))
                month = MONTHS[mobj.group(2)]

                st_local = datetime(year, month, day,
                                    int(row["start"][:2]), int(row["start"][3:5]),
                                    tzinfo=FORUM_TZ)
                en_local = datetime(year, month, day,
                                    int(row["end"][:2]), int(row["end"][3:5]),
                                    tzinfo=FORUM_TZ)

                st_utc = st_local.astimezone(timezone.utc).replace(microsecond=0)
                en_utc = en_local.astimezone(timezone.utc).replace(microsecond=0)

                venue = (row["venue"] or "").strip()
                hall  = (row["hall"]  or "").strip()
                room  = f"{venue} | {hall}" if hall else venue

                item = SessionItem(
                    day       = st_local.date(),
                    room      = room,
                    title_ru  = (row["title"] or "").strip(),
                    title_en  = None,
                    starts_at = st_utc,
                    ends_at   = en_utc,
                    status    = "csv",  # ← набор из CSV помечаем как csv
                    updated_at= datetime.now(tz=timezone.utc),
                )
                s.add(item)
                await s.flush()

                ru_index.append((
                    st_local.date().isoformat(),
                    st_utc.isoformat(),
                    en_utc.isoformat(),
                    room,
                    item.id
                ))
                added += 1
            except Exception:
                skipped += 1

        await s.commit()

    # Сохраняем индекс для шага EN и просим английский файл
    await state.update_data(ru_index=ru_index)
    await state.set_state(ProgrammeCSVImport.WAIT_EN)
    await m.answer(
        f"✅ RU-CSV импортирован: добавлено {added} (пропущено {skipped}).\n"
        "Шаг 2/2: пришлите CSV (EN) с такими же колонками, где поле title — английское название."
    )



@dp.message(ProgrammeCSVImport.WAIT_EN, F.document)
async def admin_prog_import_en(m: Message, state: FSMContext):
    if m.from_user.id not in ADMIN_IDS:
        return

    # читаем файл
    fid = m.document.file_id
    f = await bot.get_file(fid)
    file = await bot.download_file(f.file_path)
    data = file.read().decode("utf-8-sig").strip()

    import csv, io, re
    reader = csv.DictReader(io.StringIO(data))
    required = {"date","venue","hall","start","end","title","type"}
    if set(x.strip() for x in (reader.fieldnames or [])) != required:
        await m.answer("❌ Неверные колонки EN-CSV. Должно быть: date,venue,hall,start,end,title,type")
        return

    # ✅ поддерживаем RU и EN месяцы
    MONTHS_RU = {
        "января":1,"февраля":2,"марта":3,"апреля":4,"мая":5,"июня":6,
        "июля":7,"августа":8,"сентября":9,"октября":10,"ноября":11,"декабря":12
    }
    MONTHS_EN = {
        "january":1,"february":2,"march":3,"april":4,"may":5,"june":6,
        "july":7,"august":8,"september":9,"october":10,"november":11,"december":12,
        "jan":1,"feb":2,"mar":3,"apr":4,"jun":6,"jul":7,"aug":8,"sep":9,"oct":10,"nov":11,"dec":12,
    }
    year = datetime.now(tz=FORUM_TZ).year

    data_ru = await state.get_data()
    ru_index: list[tuple[str,str,str,str,int]] = data_ru.get("ru_index", [])

    # ключ сопоставления: дата + start_utc + end_utc (без room)
    ru_map = {(d, st, en): sid for (d, st, en, room, sid) in ru_index}

    updated, skipped = 0, 0
    async with Session() as s:
        for row in reader:
            try:
                date_raw = (row["date"] or "").strip().lower()

                # ✅ регэксп допускает и латиницу, и кириллицу
                mobj = re.match(r"^(\d{1,2})\s+([A-Za-zА-Яа-яЁё]+)$", date_raw)
                if not mobj:
                    skipped += 1
                    continue

                day = int(mobj.group(1))
                mon_name = mobj.group(2).lower()

                # ✅ выбираем месяц из RU или EN словарей
                if mon_name in MONTHS_RU:
                    month = MONTHS_RU[mon_name]
                elif mon_name in MONTHS_EN:
                    month = MONTHS_EN[mon_name]
                else:
                    skipped += 1
                    continue

                st_local = datetime(
                    year, month, day,
                    int(row["start"][:2]), int(row["start"][3:5]),
                    tzinfo=FORUM_TZ
                )
                en_local = datetime(
                    year, month, day,
                    int(row["end"][:2]), int(row["end"][3:5]),
                    tzinfo=FORUM_TZ
                )
                st_utc = st_local.astimezone(timezone.utc).replace(microsecond=0)
                en_utc = en_local.astimezone(timezone.utc).replace(microsecond=0)

                title_en = (row["title"] or "").strip()

                key = (st_local.date().isoformat(), st_utc.isoformat(), en_utc.isoformat())
                sid = ru_map.get(key)
                if not sid:
                    skipped += 1
                    continue

                item = await s.get(SessionItem, sid)
                if item:
                    item.title_en = title_en
                    item.updated_at = datetime.now(tz=timezone.utc)
                    await s.merge(item)
                    updated += 1
            except Exception:
                skipped += 1

        await s.commit()

    await state.clear()
    await m.answer(f"✅ EN-CSV обработан. Обновлено {updated}. Пропущено {skipped}. Импорт завершён.")




async def send_due_programme_reminders():
    now_utc = datetime.now(tz=timezone.utc)
    # Окно ±30 сек вокруг точки T+15m — чтобы не пропускать при сдвигах/лаге
    # СДЕЛАТЬ ВРЕМЕННО ДЛЯ ТЕСТА (1 мин):
    in15_start = now_utc + timedelta(minutes=15) - timedelta(seconds=30)
    in15_end = now_utc + timedelta(minutes=15) + timedelta(seconds=30)

    async with Session() as s:
        # Берём только сессии со временем и НЕ отменённые/завершённые
        q = (
            select(SessionItem)
            .where(
                SessionItem.starts_at.is_not(None),
                SessionItem.ends_at.is_not(None),
                SessionItem.status.in_(["scheduled", "delayed"]),  # не шлём для cancelled/done
                SessionItem.starts_at >= in15_start,
                SessionItem.starts_at <= in15_end,
            )
            .order_by(SessionItem.starts_at.asc())
        )
        sessions = (await s.execute(q)).scalars().all()

        if not sessions:
            return

        # список пользователей с включёнными уведомлениями
        uq = select(User).where(User.notify_enabled == True)
        users = (await s.execute(uq)).scalars().all()

        for sess in sessions:
            # анти-дубликаты на уровне сессии
            if await was_session_notified(sess.id, "15m"):
                continue

            for u in users:
                try:
                    text = _session_caption(u.lang or "ru", sess)
                    await bot.send_message(u.tg_id, text)
                except TelegramForbiddenError:
                    # пользователь запретил боту писать — пропускаем
                    pass
                except Exception:
                    # не роняем цикл из-за единичных ошибок доставки
                    pass

            await mark_session_notified(sess.id, "15m")



async def _programme_reminders_loop():
    """Фоновая задача: раз в 30 сек проверяем окно напоминаний."""
    while True:
        try:
            # Для теста держим окно 1 минута, в проде поменяете на 15
            await send_due_programme_reminders()
        except Exception:
            logging.exception("reminders loop failed")
        await asyncio.sleep(30)

@dp.startup()
async def _on_startup():
    """Стартуем фоновую задачу при запуске бота."""
    global _REMINDERS_TASK
    if _REMINDERS_TASK is None or _REMINDERS_TASK.done():
        _REMINDERS_TASK = asyncio.create_task(_programme_reminders_loop())

@dp.shutdown()
async def _on_shutdown():
    """Аккуратно гасим фоновую задачу при остановке бота."""
    global _REMINDERS_TASK
    if _REMINDERS_TASK:
        _REMINDERS_TASK.cancel()
        try:
            await _REMINDERS_TASK
        except asyncio.CancelledError:
            pass
        _REMINDERS_TASK = None

async def _imgur_direct(url: str) -> str | None:
    """
    Возвращает прямой i.imgur.com/....jpg для альбома/страницы.
    Если уже прямой линк - вернёт как есть.
    """
    # уже прямой?
    if re.match(r"^https?://i\.imgur\.com/[^.]+\.(?:jpe?g|png|webp|gif)$", url, re.I):
        return url

    headers = {"User-Agent": "Mozilla/5.0", "Accept": "text/html"}
    try:
        async with aiohttp.ClientSession(headers=headers) as s:
            async with s.get(url, timeout=20) as r:
                if r.status != 200:
                    return None
                html = await r.text()
    except Exception:
        return None

    # достаём og:image
    m = re.search(r'property=["\']og:image["\'][^>]+content=["\']([^"\']+)', html, re.I)
    if not m:
        m = re.search(r'property=["\']og:image:secure_url["\'][^>]+content=["\']([^"\']+)', html, re.I)
    if not m:
        return None

    direct = m.group(1)
    # нормализуем: убираем параметры, принудительно .jpg (телеге так удобнее)
    p = urlparse(direct)
    base = p.path.rsplit('/', 1)[-1]           # например abcDEF.jpg или abcDEF.jpeg
    base = re.sub(r'\.(?:png|webp|gif)$', '.jpg', base, flags=re.I)
    if not re.search(r'\.(?:jpe?g)$', base, re.I):
        base += '.jpg'
    return f"https://i.imgur.com/{base}"

async def _send_imgur_photo(chat_id: int, url: str, caption: str, fname: str) -> None:
    """
    Пытаемся отправить как фото. Если не удалось — шлём просто ссылку (без тех. пояснений).
    """
    data = await _fetch_bytes(url)
    if data:
        await bot.send_photo(chat_id, BufferedInputFile(data, filename=fname), caption=caption)
    else:
        # fallback — просто ссылка в текст
        await bot.send_message(chat_id, f"{caption}\n{url}")

async def find_users_by_name_or_company(query: str, limit: int = 30) -> list[User]:
    """
    Универсальный поиск по имени/компании с RU<->EN транслитерацией.
    Работает на любой БД (в т.ч. SQLite) за счёт питон-фильтра.
    Делает мягкий SQL-предотбор (если получится), иначе полное сканирование.
    """
    q = _normalize_spaces(query)
    if not q:
        return []

    # Варианты запроса (нормализованные)
    needles = _explode_text_variants(q) or {_norm(q)}

    # --- Попробуем мягкий предотбор: если БД даст хоть что-то, возьмём; иначе упадём в полный скан ---
    candidates: list[User] = []
    try:
        ilikes = []
        for v in needles:
            ilikes.append(User.full_name.ilike(f"%{v}%"))
            ilikes.append(User.company.ilike(f"%{v}%"))

        async with Session() as s:
            # берём с запасом; но если SQLite не умеет кириллицу в ILIKE — результат может быть пустым
            candidates = (await s.execute(
                select(User).where(or_(*ilikes)).limit(limit * 10)
            )).scalars().all()
    except Exception:
        candidates = []

    # Если предотбор ничего не дал — делаем полный скан (объём у нас небольшой)
    if not candidates:
        async with Session() as s:
            candidates = (await s.execute(select(User))).scalars().all()

    # --- Питон-фильтр и скоринг ---
    scored = []
    for u in candidates:
        field_keys = set()
        if u.full_name:
            field_keys |= _explode_text_variants(u.full_name)
        if u.company:
            field_keys |= _explode_text_variants(u.company)

        best_score = 0
        for needle in needles:
            for key in field_keys:
                if needle in key:
                    score = len(needle)
                    if key.startswith(needle):
                        score += 3
                    if key == needle:
                        score += 2
                    if score > best_score:
                        best_score = score

        if best_score > 0:
            scored.append((best_score, u))

    scored.sort(key=lambda t: t[0], reverse=True)
    return [u for _, u in scored[:limit]]

async def export_users_csv():
    """Готовит users.csv (UTF-8 BOM), колонки выровнены, строки отсортированы."""
    rows = []
    async with Session() as s:
        result = await s.execute(select(User))
        users = result.scalars().all()
        for u in users:
            rows.append({
                "tg_id": u.tg_id,
                "lang": u.lang,
                "full_name": u.full_name,
                "company": u.company,
                "position": u.position,
                "industry": u.industry,
                "country": getattr(u, "country", None),
                "photo_file_id": u.photo_file_id,
                "notify_enabled": int(bool(u.notify_enabled)),
                "created_at": _to_iso(getattr(u, "created_at", None)),
                "updated_at": _to_iso(getattr(u, "updated_at", None)),
            })

    # сортировка: сначала по created_at (пустые в конец), затем по tg_id
    def _sort_key(r):
        return (r["created_at"] == "", r["created_at"], r["tg_id"])
    rows.sort(key=_sort_key)

    fieldnames = [
        "tg_id","lang","full_name","company","position","industry","country",
        "photo_file_id","notify_enabled","created_at","updated_at"
    ]

    with open(DATA_CSV_PATH, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL)
        w.writeheader()
        for r in rows:
            w.writerow(r)


async def export_meetings_csv():
    """
    meetings.csv в UTF-8 BOM.
    Теперь добавляем человеко-читаемые поля:
      - initiator   (ФИО [+ компания])
      - target      (ФИО [+ компания])
    Оставляем и исходные *_user_id для трассировки.
    """
    rows = []

    async with Session() as s:
        meetings = (await s.execute(select(Meeting))).scalars().all()

        # заранее вытащим всех пользователей, участвующих во встречах
        uids = {m.initiator_user_id for m in meetings} | {m.target_user_id for m in meetings}
        users = (await s.execute(select(User).where(User.tg_id.in_(list(uids))))).scalars().all()
        users_by_id = {u.tg_id: u for u in users}

    def user_label(uid: int) -> str:
        """Формируем подпись: ФИО [+ компания]. Если нет данных — возвращаем сам id."""
        u = users_by_id.get(uid)
        if not u:
            return str(uid)
        name = (u.full_name or "").strip()
        comp = (u.company or "").strip()
        if name and comp:
            return f"{name} ({comp})"
        return name or str(uid)

    for m in meetings:
        rows.append({
            "id": m.id,
            "initiator": user_label(m.initiator_user_id),   # ← имя инициатора
            "target":    user_label(m.target_user_id),      # ← имя адресата
            "initiator_user_id": m.initiator_user_id,       # ← оставляем и id
            "target_user_id":    m.target_user_id,
            "place_text": (m.place_text or "").strip(),
            "starts_at_utc": _to_iso(getattr(m, "starts_at_utc", None)),
            "ends_at_utc":   _to_iso(getattr(m, "ends_at_utc", None)),
            "status": m.status,
            "created_at": _to_iso(getattr(m, "created_at", None)),
        })

    # сортировка: по created_at (пустые в конец), потом по id
    def _sort_key(r):
        return (r["created_at"] == "", r["created_at"], r["id"])
    rows.sort(key=_sort_key)

    fieldnames = [
        "id",
        "initiator", "target",             # новые колонки
        "initiator_user_id", "target_user_id",
        "place_text", "starts_at_utc", "ends_at_utc",
        "status", "created_at",
    ]

    with open(MEETINGS_CSV_PATH, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, quoting=csv.QUOTE_ALL)
        w.writeheader()
        for r in rows:
            w.writerow(r)

async def _save_user_field(user_id: int, field: str, value: str):
    async with Session() as s:
        u = await s.get(User, user_id)
        if not u:
            u = User(tg_id=user_id, lang="ru")
            await s.merge(u)
            await s.flush()
        limits = {"name": 200, "company": 200, "position": 200, "industry": 120, "country": 120}
        val = (value or "").strip()[:limits.get(field, 200)]
        if field == "name":
            u.full_name = val
        elif field == "company":
            u.company = val
        elif field == "position":
            u.position = val
        elif field == "industry":
            u.industry = val
        elif field == "country":
            setattr(u, "country", val)
        await s.merge(u)
        await s.commit()
        await export_users_csv()

# открыть админку кнопкой из reply-меню
@dp.message(F.text.in_(["⚙️ Админ-панель", "⚙️ Admin panel"]))
async def open_admin_panel(m: Message):
    if m.from_user.id not in ADMIN_IDS:
        return
    lang = await u_lang(m.from_user.id)
    text = "Добро пожаловать в админ-панель." if lang == "ru" else "Welcome to the admin panel."
    await m.answer(text, reply_markup=admin_panel_kb(lang))

# или /admin
from aiogram.filters import Command
@dp.message(Command("admin"))
async def cmd_admin(m: Message):
    if m.from_user.id not in ADMIN_IDS:
        return
    lang = await u_lang(m.from_user.id)
    await m.answer("Админ-панель." if lang == "ru" else "Admin panel.", reply_markup=admin_panel_kb(lang))

# === сам хендлер
@dp.message(F.text.in_(["📅 Деловая программа", "📅 Programme"]))
async def show_programme(m: Message):
    lang = await u_lang(m.from_user.id)
    is_en = (lang == "en")

    # 1) пробуем взять из JSON (file_id’ы, если админ уже закинул через /set_programme)
    files = _prog_get("en" if is_en else "ru")

    header = ("📅 Conference Programme\nOctober 8–9, Saint Petersburg"
          if is_en
          else "Деловая программа Конференции\n8–9 октября, Санкт-Петербург")
    await m.answer(header)

    cap1 = "Day 1️⃣ — Oct 8" if is_en else "День 1️⃣ — 8 октября"
    cap2 = "Day 2️⃣ — Oct 9" if is_en else "День 2️⃣ — 9 октября"

    if files:
        # всегда сработает, если /set_programme уже делали
        await m.answer_photo(files[0], caption=cap1)
        await m.answer_photo(files[1], caption=cap2)
        return

    # 2) fallback: локальные картинки по именам
    f1 = _find_prog_file("programme_day1_en.png" if is_en else "programme_day1_ru.png")
    f2 = _find_prog_file("programme_day2_en.png" if is_en else "programme_day2_ru.png")

    sent = False
    if f1:
        await m.answer_photo(FSInputFile(str(f1)), caption=cap1)
        sent = True
    if f2:
        await m.answer_photo(FSInputFile(str(f2)), caption=cap2)
        sent = True

    if not sent:
        # ничего не нашли — кратко и без тех. простыней
        await m.answer("Programme will be available here soon." if is_en else "Скоро здесь появится программа.")
@dp.message(Command("set_programme"))
async def set_programme_start(m: Message, state: FSMContext):
    if m.from_user.id not in ADMIN_IDS:
        return
    await state.set_state(ProgrammeFSM.RU_DAY1)
    await m.answer(
        "Загрузите <b>фото День 1 (РУ)</b> как изображение.\n"
        "После этого пришлите <b>День 2 (РУ)</b>, затем две фотки для EN."
    )

@dp.message(ProgrammeFSM.RU_DAY1, F.photo)
async def set_prog_ru1(m: Message, state: FSMContext):
    if m.from_user.id not in ADMIN_IDS:
        return
    file_id = m.photo[-1].file_id
    await state.update_data(ru1=file_id)
    await state.set_state(ProgrammeFSM.RU_DAY2)
    await m.answer("Принято. Теперь пришлите <b>фото День 2 (РУ)</b>.")

@dp.message(ProgrammeFSM.RU_DAY2, F.photo)
async def set_prog_ru2(m: Message, state: FSMContext):
    if m.from_user.id not in ADMIN_IDS:
        return
    file_id = m.photo[-1].file_id
    await state.update_data(ru2=file_id)
    await state.set_state(ProgrammeFSM.EN_DAY1)
    await m.answer("Отлично. Теперь пришлите <b>фото Day 1 (EN)</b>.")

@dp.message(ProgrammeFSM.EN_DAY1, F.photo)
async def set_prog_en1(m: Message, state: FSMContext):
    if m.from_user.id not in ADMIN_IDS:
        return
    file_id = m.photo[-1].file_id
    await state.update_data(en1=file_id)
    await state.set_state(ProgrammeFSM.EN_DAY2)
    await m.answer("Есть. Теперь пришлите <b>фото Day 2 (EN)</b>.")

@dp.message(ProgrammeFSM.EN_DAY2, F.photo)
async def set_prog_en2(m: Message, state: FSMContext):
    if m.from_user.id not in ADMIN_IDS:
        return
    file_id = m.photo[-1].file_id
    data = await state.get_data()

    store = _prog_load()
    store["ru"] = [data["ru1"], data["ru2"]]
    store["en"] = [data["en1"], file_id]
    _prog_save(store)

    await state.clear()
    await m.answer("Готово ✅\nКнопка «Деловая программа» теперь шлёт эти фото.")


async def my_meetings(m: Message):
    lang = await u_lang(m.from_user.id)

    async with Session() as s:
        mine_out = (await s.execute(
            select(Meeting).where(Meeting.initiator_user_id == m.from_user.id).order_by(Meeting.id.desc()).limit(10)
        )).scalars().all()
        mine_in = (await s.execute(
            select(Meeting).where(Meeting.target_user_id == m.from_user.id).order_by(Meeting.id.desc()).limit(10)
        )).scalars().all()

    def line(x):
        if x.initiator_user_id == m.from_user.id:
            return f"#{x.id} →{x.target_user_id} [{x.status}] {getattr(x,'place_text','') or ''}"
        return f"#{x.id} {x.initiator_user_id}→ [{x.status}] {getattr(x,'place_text','') or ''}"

    txt = []
    txt.append("Исходящие:\n" if lang == "ru" else "Outgoing:\n")
    txt += [line(x) for x in mine_out] or ["—"]
    txt.append("\nВходящие:\n" if lang == "ru" else "\nIncoming:\n")
    txt += [line(x) for x in mine_in] or ["—"]
    await m.answer("\n".join(txt))


async def get_or_create_user(tg_id: int) -> User:
    async with Session() as s:
        u = await s.get(User, tg_id)
        if not u:
            u = User(tg_id=tg_id, lang="ru")
            await s.merge(u)
            await s.commit()
            await export_users_csv()
        return u



async def set_user_lang(tg_id: int, lang: str):
    async with Session() as s:
        u = await s.get(User, tg_id)
        if not u:
            u = User(tg_id=tg_id)
        u.lang = "ru" if lang.lower().startswith("ru") else "en"
        await s.merge(u)
        await s.commit()
        await export_users_csv()

async def notify_subscribers(item: Any, text_ru: str, text_en: str):
    try:
        # локальный импорт, чтобы не падать при импорте модуля
        from .db import SessionSubscription
    except Exception:
        # если модели ещё нет — молча выходим (no-op)
        return

    async with Session() as s:
        subs = (await s.execute(
            select(SessionSubscription).where(SessionSubscription.session_id == item.id)
        )).scalars().all()

    for sub in subs:
        lang = await u_lang(sub.tg_id)
        try:
            await bot.send_message(sub.tg_id, text_ru if lang == "ru" else text_en)
        except Exception:
            pass

async def u_lang(tg_id: int) -> str:
    async with Session() as s:
        u = await s.get(User, tg_id)
        return (u.lang if u else "ru")

# Картинка для главного меню (путь можно поменять под себя)
HERO_IMAGE_PATH = Path(__file__).parent / "menu_hero_rics.png"

async def send_main_menu_with_hero(m: Message, user_id: int, lang: str):
    """
    Отправляет главное меню: если картинка есть — как фото с подписью,
    если нет — просто текстом. Ничего не ломает.
    """
    caption = main_menu_intro_business(lang)
    kb = menu_for(user_id, lang)
    if HERO_IMAGE_PATH.exists():
        await m.answer_photo(
            FSInputFile(str(HERO_IMAGE_PATH)),
            caption=caption,
            reply_markup=kb
        )
    else:
        await m.answer(caption, reply_markup=kb)

@dp.message(Command("dbg_meetings"))
async def dbg_meetings(m: Message):
    async with Session() as s:
        all_cnt = (await s.execute(select(func.count(Meeting.id)))).scalar_one()
        pending = (await s.execute(select(func.count(Meeting.id)).where(Meeting.status == MeetingStatus.pending.value))).scalar_one()
        confirmed = (await s.execute(select(func.count(Meeting.id)).where(Meeting.status == MeetingStatus.confirmed.value))).scalar_one()
        declined = (await s.execute(select(func.count(Meeting.id)).where(Meeting.status == MeetingStatus.declined.value))).scalar_one()
        # последние 10
        last10 = (await s.execute(select(Meeting).order_by(Meeting.id.desc()).limit(10))).scalars().all()

    lines = [f"Всего встреч: {all_cnt} | pending={pending} | confirmed={confirmed} | declined={declined}", "Последние 10:"]
    lines += [f"- #{m.id} {m.initiator_user_id}→{m.target_user_id} [{m.status}] {m.place_text or ''}" for m in last10]
    await m.answer("\n".join(lines))


@dp.message(Command("reset"))
async def reset_profile(m: Message, state: FSMContext):
    await state.clear()
    async with Session() as s:
        u = await s.get(User, m.from_user.id)
        if not u:
            u = User(tg_id=m.from_user.id, lang="ru")
        # «обнуляем» профиль
        u.full_name = None
        u.company = None
        u.position = None
        u.industry = None
        setattr(u, "country", None)
        u.photo_file_id = None
        u.notify_enabled = False
        await s.merge(u)
        await s.commit()
        await export_users_csv()

    # запускаем онбординг с выбора языка
    await state.set_state(ProfileFSM.LANGUAGE)
    await m.answer(
        "Для начала работы выберите язык / Please select your language.",
        reply_markup=lang_inline_kb()
    )

# ---------- /start & профиль ----------
@dp.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()

    # есть ли пользователь и заполнен ли профиль?
    async with Session() as s:
        u = await s.get(User, m.from_user.id)

    if u and (u.full_name and u.full_name.strip()):
        # Профиль уже создан -> сразу меню
        lang = u.lang or "ru"
        await send_main_menu_with_hero(m, m.from_user.id, lang)
        return

    # --- онбординг ---
    await get_or_create_user(m.from_user.id)
    await state.set_state(ProfileFSM.LANGUAGE)
    await m.answer(
        "Для начала работы выберите язык / Please select your language.",
        reply_markup=lang_inline_kb()
    )

@dp.message(F.text.in_(["◀️ Главное меню", "◀️ Main menu"]))
async def exit_to_main_menu(m: Message, state: FSMContext):
    await state.clear()
    # Берём язык пользователя, если есть
    async with Session() as s:
        u = await s.get(User, m.from_user.id)
    lang = (u.lang if u and u.lang else "ru")
    await send_main_menu_with_hero(m, m.from_user.id, lang)


@dp.message(ProfileFSM.LANGUAGE, F.text.in_(["Русский", "English"]))
async def choose_lang_text(m: Message, state: FSMContext):
    lang = "ru" if m.text == "Русский" else "en"
    await set_user_lang(m.from_user.id, lang)
    await state.set_state(ProfileFSM.NAME)
    await m.answer(t(lang, "profile.ask_name"), reply_markup=ReplyKeyboardRemove())

# Команда /language — альтернативный быстрый вход
@dp.message(Command("language"))
async def cmd_language(m: Message):
    current = await u_lang(m.from_user.id)
    text = "Выберите язык интерфейса:" if current == "ru" else "Choose interface language:"
    await m.answer(text, reply_markup=lang_inline_kb_current(current))

# 📊 Статистика
@dp.callback_query(F.data == "admin:stats")
async def admin_stats(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        return
    lang = await u_lang(cb.from_user.id)
    # собираем краткую статистику
    async with Session() as s:
        users_cnt = (await s.execute(select(func.count(User.tg_id)))).scalar_one()
        meets_total = (await s.execute(select(func.count(Meeting.id)))).scalar_one()
        pending = (await s.execute(select(func.count(Meeting.id)).where(Meeting.status == MeetingStatus.pending.value))).scalar_one()
        confirmed = (await s.execute(select(func.count(Meeting.id)).where(Meeting.status == MeetingStatus.confirmed.value))).scalar_one()
        declined = (await s.execute(select(func.count(Meeting.id)).where(Meeting.status == MeetingStatus.declined.value))).scalar_one()

    if lang == "ru":
        text = (f"<b>Статистика</b>\n"
                f"Пользователей: {users_cnt}\n"
                f"Встреч всего: {meets_total}\n"
                f"— в ожидании: {pending}\n"
                f"— подтверждено: {confirmed}\n"
                f"— отклонено: {declined}")
    else:
        text = (f"<b>Statistics</b>\n"
                f"Users: {users_cnt}\n"
                f"Meetings total: {meets_total}\n"
                f"— pending: {pending}\n"
                f"— confirmed: {confirmed}\n"
                f"— declined: {declined}")
    await cb.message.answer(text, reply_markup=admin_panel_kb(lang))
    await cb.answer()

# 📁 Выгрузить users.csv
@dp.callback_query(F.data == "admin:export_users")
async def admin_export_users(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        return

    # 1) мгновенно подтверждаем колбэк (чтобы не истёк таймаут)
    await safe_cb_answer(cb, "Готовлю users.csv…")

    # 2) готовим файл и отправляем
    await export_users_csv()
    await bot.send_document(
        cb.from_user.id,
        FSInputFile(str(DATA_CSV_PATH), filename="users.csv")
    )
    # 3) вторично отвечать cb.answer не нужно — уже ответили выше


# 📁 Выгрузить meetings.csv
@dp.callback_query(F.data == "admin:export_meetings")
async def admin_export_meetings(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        return

    # 1) мгновенное подтверждение
    await safe_cb_answer(cb, "Готовлю meetings.csv…")

    # 2) готовим файл и отправляем
    await export_meetings_csv()
    await bot.send_document(
        cb.from_user.id,
        FSInputFile(str(MEETINGS_CSV_PATH), filename="meetings.csv")
    )


# 🖼 Деловая программа (фото) — запускаем уже готовый мастер /set_programme
@dp.callback_query(F.data == "admin:programme")
async def admin_programme(cb: CallbackQuery, state: FSMContext):
    if cb.from_user.id not in ADMIN_IDS:
        return
    await state.set_state(ProgrammeFSM.RU_DAY1)
    await cb.message.answer(
        "Загрузите <b>фото День 1 (РУ)</b> как изображение.\n"
        "После этого пришлите <b>День 2 (РУ)</b>, затем две фотки для EN."
    )
    await cb.answer()

# ◀️ Назад
@dp.callback_query(F.data == "admin:back")
async def admin_back(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        return
    lang = await u_lang(cb.from_user.id)
    await cb.message.answer(main_menu_intro_business(lang), reply_markup=main_menu(lang))
    await cb.answer()




@dp.callback_query(F.data == "edit:field:photo")
async def edit_photo_open(cb: CallbackQuery, state: FSMContext):
    lang = await u_lang(cb.from_user.id)
    await state.set_state(EditFSM.PHOTO)

    if lang == "ru":
        text = "<b>Пришлите новое фото</b>\n(или нажмите «Пропустить»)"
        skip_label = "Пропустить"
    else:
        text = "<b>Send a new photo</b>\n(or tap “Skip”)"
        skip_label = "Skip"

    await cb.message.answer(text, reply_markup=skip_kb(skip_label))
    await cb.answer()


@dp.callback_query(F.data == "users:more")
async def users_more(cb: CallbackQuery, state: FSMContext):
    lang = await u_lang(cb.from_user.id)
    data = await state.get_data()
    ids: list[int] = data.get("interest_ids") or []
    offset: int = int(data.get("interest_offset") or 0)

    PAGE = 10
    next_ids = ids[offset: offset + PAGE]
    if not next_ids:
        await safe_cb_answer(cb, ("Больше нет" if lang == "ru" else "No more"), show_alert=False)
        return

    async with Session() as s:
        rows = (await s.execute(select(User).where(User.tg_id.in_(next_ids)))).scalars().all()

    items = [(u.tg_id, _label(u, lang)) for u in rows]
    new_offset = offset + len(next_ids)
    has_more = new_offset < len(ids)

    await cb.message.answer(
        (f"Продолжаем список:" if lang == "ru" else "More results:"),
        reply_markup=kb_users_list(items, lang, has_more)
    )
    await state.update_data(interest_offset=new_offset)
    await safe_cb_answer(cb)

@dp.callback_query(F.data.startswith("sess:page:"))
async def sess_page(cb: CallbackQuery, state: FSMContext):
    lang = await u_lang(cb.from_user.id)
    data = await state.get_data()
    ids = data.get("list_items") or []
    page = int(cb.data.split(":")[2])

    if not ids:
        await cb.answer("Нет списка", show_alert=True)
        return

    # достаём объекты по id
    async with Session() as s:
        from sqlalchemy import select
        items = (await s.execute(select(SessionItem).where(SessionItem.id.in_(ids)).order_by(SessionItem.starts_at))).scalars().all()

    # заголовок
    room_ru = data.get("list_room", "")
    hall_ru = room_ru.split("|", 1)[1].strip() if "|" in room_ru else room_ru
    hall_en = _ROOM_EN.get(hall_ru, hall_ru)
    head = f"Зал: {hall_ru}\nВыберите сессию:" if lang=="ru" else f"Hall: {hall_en}\nChoose a session:"

    kb = kb_hall_sessions(items, lang, cb.from_user.id in ADMIN_IDS,
                          data.get("list_venue_code"), data.get("list_hall_code"), page=page)

    await cb.message.edit_text(head, reply_markup=kb)
    data["list_page"] = page
    await state.update_data(**data)
    await safe_cb_answer(cb)

@dp.callback_query(F.data.startswith("sess:view:"))
async def sess_view(cb: CallbackQuery, state: FSMContext):
    sid = int(cb.data.split(":")[2])
    lang = await u_lang(cb.from_user.id)

    async with Session() as s:
        sess = await s.get(SessionItem, sid)

    if not sess:
        await cb.answer("Сессия не найдена", show_alert=True)
        return

    text = _session_card(lang, sess)  # обычная карточка, НЕ пуш
    rm = kb_sess_detail_admin(sess.id, lang) if cb.from_user.id in ADMIN_IDS else InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=("◀️ К списку" if lang=="ru" else "◀️ Back to list"),
                                               callback_data="sess:back")]]
    )
    await cb.message.edit_text(text, reply_markup=rm)
    await safe_cb_answer(cb)

@dp.callback_query(F.data == "sess:back")
async def sess_back(cb: CallbackQuery, state: FSMContext):
    lang = await u_lang(cb.from_user.id)
    data = await state.get_data()
    room_ru = data.get("list_room")
    ids = data.get("list_items") or []
    venue_code = data.get("list_venue_code")
    hall_code  = data.get("list_hall_code")

    if not room_ru or not ids:
        await cb.answer("Нет списка", show_alert=True)
        return

    async with Session() as s:
        from sqlalchemy import select
        items = (await s.execute(select(SessionItem).where(SessionItem.id.in_(ids)).order_by(SessionItem.starts_at))).scalars().all()

    # восстановим заголовок
    hall_ru = room_ru.split("|", 1)[1].strip() if "|" in room_ru else room_ru
    hall_en = _ROOM_EN.get(hall_ru, hall_ru)
    head = f"Зал: {hall_ru}\nВыберите сессию:" if lang=="ru" else f"Hall: {hall_en}\nChoose a session:"

    kb = kb_hall_sessions(items, lang, cb.from_user.id in ADMIN_IDS, venue_code, hall_code)
    await cb.message.edit_text(head, reply_markup=kb)
    await safe_cb_answer(cb)


@dp.callback_query(F.data.regexp(r"^ses:shift:(\d+):([+\-]\d+)$"))
async def cb_shift(cb: CallbackQuery):
    session_id = int(cb.data.split(":")[2])
    delta = int(cb.data.split(":")[3])
    try:
        item = await shift_session_time(session_id, delta, cb.from_user.id)
    except ValueError as e:
        await cb.answer(str(e), show_alert=True)
        return

    lang = await u_lang(cb.from_user.id)
    msg = ("Время сессии обновлено." if lang=="ru" else "Session time updated.")
    await cb.message.edit_reply_markup(reply_markup=admin_session_kb(lang, session_id))
    await cb.answer(msg)

    # уведомления подписчикам
    ru = f"⏱ Изменение времени: «{item.title_ru}» теперь {item.starts_at:%H:%M}–{item.ends_at:%H:%M} (зал {item.room})."
    en = f"⏱ Time updated: “{item.title_en}” now {item.starts_at:%H:%M}–{item.ends_at:%H:%M} (room {item.room})."
    await notify_subscribers(item, ru, en)

def admin_session_kb(lang: str, session_id: int) -> InlineKeyboardMarkup:
    """Клавиатура админ-управления одной сессией: сдвиг времени."""
    # набор шагов — можешь подправить под себя
    steps = [-30, -15, -5, 5, 15, 30]
    labels = []
    for d in steps:
        if d < 0:
            labels.append(f"{d}m")
        else:
            labels.append(f"+{d}m")

    # компактная раскладка в 2 ряда
    row1 = [InlineKeyboardButton(text=labels[i], callback_data=f"ses:shift:{session_id}:{steps[i]}") for i in range(0, 3)]
    row2 = [InlineKeyboardButton(text=labels[i], callback_data=f"ses:shift:{session_id}:{steps[i]}") for i in range(3, 6)]

    back = "◀️ Назад" if lang == "ru" else "◀️ Back"
    return InlineKeyboardMarkup(inline_keyboard=[
        row1,
        row2,
        [InlineKeyboardButton(text=back, callback_data="admin:back")]
    ])


@dp.callback_query(F.data == "users:back")
async def users_back(cb: CallbackQuery, state: FSMContext):
    lang = await u_lang(cb.from_user.id)
    data = await state.get_data()
    ids: list[int] = data.get("interest_ids") or []
    offset: int = int(data.get("interest_offset") or 0)
    code = data.get("interest_code")
    title_name = industry_label(code, lang) if code else ("Интерес" if lang == "ru" else "Interest")

    PAGE = 10
    start = max(0, offset - PAGE)
    slice_ids = ids[start:offset] or ids[:min(len(ids), PAGE)]

    async with Session() as s:
        rows = (await s.execute(select(User).where(User.tg_id.in_(slice_ids)))).scalars().all()

    items = [(u.tg_id, _label(u, lang)) for u in rows]
    has_more = offset < len(ids)

    title = f"Направление: {title_name}\nВыберите участника:" if lang == "ru" else f"Interest: {title_name}\nPick a participant:"
    await cb.message.answer(title, reply_markup=kb_users_list(items, lang, has_more))
    await safe_cb_answer(cb)



@dp.callback_query(F.data.regexp(r"^user:view:(\d+)$"))
async def user_view(cb: CallbackQuery, state: FSMContext):
    lang = await u_lang(cb.from_user.id)
    target_id = int(cb.data.split(":")[-1])

    async with Session() as s:
        u = await s.get(User, target_id)
    if not u:
        await safe_cb_answer(cb, ("Пользователь не найден" if lang == "ru" else "User not found"), show_alert=True)
        return

    ind_code = industry_code_from_text(u.industry)
    ind_label = industry_label(ind_code, lang)

    name_txt = _display_text(u.full_name, lang)
    pos_txt  = _display_text(u.position,  lang)
    comp_txt = _display_text(u.company,   lang)

    caption = (
    "Информация об участнике:\n"
    f"<b>ФИО:</b> {name_txt or '—'}\n"
    f"<b>Должность:</b> {pos_txt or '—'}\n"
    f"<b>Организация:</b> {comp_txt or '—'}\n"
    f"<b>Сфера деятельности:</b> {ind_label}\n"
) if lang == "ru" else (
    "Participant info:\n"
    f"<b>Name:</b> {name_txt or '—'}\n"
    f"<b>Title:</b> {pos_txt or '—'}\n"
    f"<b>Company:</b> {comp_txt or '—'}\n"
    f"<b>Industry:</b> {ind_label}\n"
)

    if u.photo_file_id:
        await cb.message.answer_photo(u.photo_file_id, caption=caption, reply_markup=kb_user_detail(lang, target_id))
    else:
        await cb.message.answer(caption, reply_markup=kb_user_detail(lang, target_id))
    await safe_cb_answer(cb)


@dp.callback_query(F.data.regexp(r"^lang:(ru|en)$"))
async def choose_lang_cb(cb: CallbackQuery, state: FSMContext):
    lang = cb.data.split(":")[1]
    await set_user_lang(cb.from_user.id, lang)
    await state.set_state(ProfileFSM.NAME)

    text = (
        "Отлично! Давайте создадим ваш профиль. Это займёт всего пару минут.\n\n<b>Как вас зовут (ФИО)?</b>"
        if lang == "ru"
        else "Great! Let's create your profile. It will only take a couple of minutes.\n\n<b>What is your full name?</b>"
    )
    await cb.message.answer(text, reply_markup=ReplyKeyboardRemove())
    await safe_cb_answer(cb)


# ===== 1) Шаг ввода деталей встречи («Место, 15:00») =====
@dp.message(MeetState.wait_details, F.text & ~F.via_bot & ~F.photo & ~F.document)
async def meet_req_details(m: Message, state: FSMContext):
    data = await state.get_data()
    target_id = data.get("meet_target_id")  # этот ключ мы сохраняем в meet_request
    if not target_id:
        await m.answer("Кому назначать встречу не понятно. Начните заново /start.")
        await state.clear()
        return

    # Парсим формат: «Место, 15:00»
    s = (m.text or "").strip(" «»\"'")
    mobj = re.match(r"^(?P<place>.+?),\s*(?P<time>\d{1,2}:\d{2})$", s)
    if not mobj:
        lang = await u_lang(m.from_user.id)
        await m.answer("Нужно в формате «Место, 15:00»" if lang == "ru" else 'Use format "Place, 15:00"')
        return

    place = mobj.group("place")
    time_ = mobj.group("time")
    place_full = f"«{place}», {time_}"

    # Создаём запись и шлём карточку инициатора адресату (с фото, если есть)
    delivered, info = await _create_meeting_and_notify(
        initiator_id=m.from_user.id,
        target_id=target_id,
        place=place_full,
    )
    # Сообщение инициатору о результате доставки
    await m.answer(info)
    await state.clear()

# ---------- Поиск участников ----------
PAGE = 5

# ---------- Поиск участников: кнопка меню ----------
@dp.message(F.text.in_(["🔍 Найти участников", "🔍 Find participants"]))
async def search_entry(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    await state.update_data(search_mode=None, search_q=None, search_offset=0)
    await m.answer(search_intro_text(lang), reply_markup=search_mode_kb_with_back(lang))


@dp.message(ProfileFSM.NAME, F.text.len() > 1)
async def set_name(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)

    ok, cleaned = validate_full_name_3parts(m.text)

    if not ok:
        if lang == "ru":
            msg = (
                "<b>Пожалуйста, укажите ФИО полностью</b>\n"
                "Нужно ввести <i>Имя Фамилию Отчество</i> (минимум три слова). "
                "Допустимы буквы, дефис и апостроф.\n\n"
                "Пример: <code>Иванов ван ванович</code>"
            )
        else:
            msg = (
                "<b>Please enter your full name</b>\n"
                "We require <i>First Last Middle</i> (at least three words). "
                "Letters, hyphen and apostrophe are allowed.\n\n"
                "Example: <code>John Michael Smith</code>"
            )
        await m.answer(msg)
        return  # остаёмся в состоянии ввода ФО

    # сохраняем корректное ФО
    async with Session() as s:
        u = await s.get(User, m.from_user.id)
        if not u:
            u = User(tg_id=m.from_user.id, lang=lang)
        u.full_name = cleaned[:200]
        await s.merge(u)
        await s.commit()
        await export_users_csv()

    await state.set_state(ProfileFSM.COMPANY)
    text = (
        "<b>Компания</b>\n<i>Если вы самозанятый/физическое лицо — укажите СЗ/ФЛ.</i>"
        if lang == "ru" else
        "<b>Company</b>\n<i>If you are self-employed/an individual — type SE.</i>"
    )
    await m.answer(text, reply_markup=ReplyKeyboardRemove())

@dp.message(ProfileFSM.COMPANY, F.text.len() > 0)
async def set_company(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    async with Session() as s:
        u = await s.get(User, m.from_user.id)
        if not u:
            u = User(tg_id=m.from_user.id, lang=lang)
        u.company = m.text.strip()[:200]
        await s.merge(u)
        await s.commit()
        await export_users_csv()
    await state.set_state(ProfileFSM.POSITION)
    await m.answer("<b><i>Должность</i></b>" if lang == "ru" else "<b><i>Job Title</i></b>",
                   reply_markup=ReplyKeyboardRemove())


@dp.message(ProfileFSM.POSITION, F.text.len() > 0)
async def set_position(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    async with Session() as s:
        u = await s.get(User, m.from_user.id)
        if not u:
            u = User(tg_id=m.from_user.id, lang=lang)
        u.position = m.text.strip()[:200]
        await s.merge(u)
        await s.commit()
        await export_users_csv()
    await state.set_state(ProfileFSM.COUNTRY)
    await m.answer("<b><i>Страна</i></b>" if lang == "ru" else "<b><i>Country</i></b>",
                   reply_markup=ReplyKeyboardRemove())


@dp.message(ProfileFSM.COUNTRY, F.text.len() > 0)
async def set_country(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    async with Session() as s:
        u = await s.get(User, m.from_user.id)
        if not u:
            u = User(tg_id=m.from_user.id, lang=lang)
        u.country = m.text.strip()[:120]
        await s.merge(u)
        await s.commit()
        await export_users_csv()
    await state.set_state(ProfileFSM.INDUSTRY)
    text = (
        "<b>Выберите вашу креативную индустрию</b>\n<i>Если нет подходящего варианта — впишите свой.</i>"
        if lang == "ru" else
        "<b>Select your creative industry</b>\n<i>If none fits — type your own.</i>"
    )
    await m.answer(text, reply_markup=industries_kb(lang))



@dp.message(ProfileFSM.INDUSTRY, F.text)
async def set_industry(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)

    # нормализуем ввод -> получаем код отрасли (или None)
    code = industry_code_from_text(m.text)
    value_to_store = code or (m.text or "").strip()[:120]

    async with Session() as s:
        u = await s.get(User, m.from_user.id)
        if not u:
            u = User(tg_id=m.from_user.id, lang=lang)
        # ВАЖНО: сохраняем нормализованное значение
        u.industry = value_to_store
        await s.merge(u)
        await s.commit()
        await export_users_csv()

    await state.set_state(ProfileFSM.PHOTO)
    if lang == "ru":
        await m.answer("<b>Отлично! Теперь загрузите ваше фото</b>\n(можно пропустить)",
                       reply_markup=skip_kb("Пропустить"))
    else:
        await m.answer("<b>Great! Now upload your photo</b>\n(you can skip)",
                       reply_markup=skip_kb("Skip"))


@dp.message(EditFSM.PHOTO, F.photo)
async def edit_photo_save(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    photo = m.photo[-1]
    async with Session() as s:
        u = await s.get(User, m.from_user.id)
        if not u:
            u = User(tg_id=m.from_user.id, lang=lang)
        u.photo_file_id = photo.file_id
        await s.merge(u)
        await s.commit()
        await export_users_csv()

    await state.clear()
    await m.answer("Фото обновлено ✅" if lang == "ru" else "Photo updated ✅")
    await my_profile(m)  # у тебя уже есть показ профиля после изменений

@dp.message(EditFSM.PHOTO, F.text)
async def edit_photo_skip(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    txt = (m.text or "").strip().lower()
    skip_tokens = {"skip", "пропустить", (t(lang, "common.skip") or "").lower()}
    if txt not in skip_tokens:
        # повторим просьбу прислать фото/или Пропустить
        if lang == "ru":
            await m.answer("Пришлите фото или нажмите «Пропустить».")
        else:
            await m.answer("Send a photo or tap “Skip”.")
        return

    await state.clear()
    await m.answer("Ок, фото оставлено без изменений." if lang == "ru" else "Okay, photo left unchanged.")
    await my_profile(m)

# === ПРОФИЛЬ: кнопка "👤 Мой профиль" ===
@dp.message(F.text.in_(["👤 Мой профиль", "👤 My profile"]))
async def my_profile(m: Message):
    lang = await u_lang(m.from_user.id)
    async with Session() as s:
        u = await s.get(User, m.from_user.id)

    if not u:
        await m.answer("Профиль не найден, начните с /start")
        return

    caption = t(
        lang, "profile.view",
        name=u.full_name or "—",
        company=u.company or "—",
        position=u.position or "—",
        country=getattr(u, "country", None) or "—",
        industry=u.industry or "—"
    )

    if u.photo_file_id:
        await m.answer_photo(u.photo_file_id, caption=caption, reply_markup=kb_profile_entry(lang))
    else:
        await m.answer(caption, reply_markup=kb_profile_entry(lang))

@dp.message(ProfileFSM.PHOTO, F.photo)
async def set_photo(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    photo: PhotoSize = m.photo[-1]
    async with Session() as s:
        u = await s.get(User, m.from_user.id)
        if not u:
            u = User(tg_id=m.from_user.id, lang=lang)
        u.photo_file_id = photo.file_id
        await s.merge(u)
        await s.commit()
        await export_users_csv()
    await state.set_state(ProfileFSM.NOTIFY)
    if lang == "ru":
        await m.answer("<b>Присылать напоминания за 15 минут до сессий?</b>",
                       reply_markup=yes_no_kb("✅ Включить уведомления", "❌ Выключить уведомления"))
    else:
        await m.answer("<b>Send reminders 15 minutes before the sessions?</b>",
                       reply_markup=yes_no_kb("✅ Enable notifications", "❌ Disable notifications"))



@dp.message(ProfileFSM.PHOTO, F.text)
async def skip_photo(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    txt = (m.text or "").strip().lower()

    skip_tokens = {"skip", "пропустить", (t(lang, "common.skip") or "").lower()}

    if txt in skip_tokens:
        await state.set_state(ProfileFSM.NOTIFY)

        if lang == "ru":
            text = "<b>Присылать напоминания за 15 минут до сессий?</b>"
            yes, no = "✅ Включить уведомления", "❌ Выключить уведомления"
        else:
            text = "<b>Send reminders 15 minutes before the sessions?</b>"
            yes, no = "✅ Enable notifications", "❌ Disable notifications"

        await m.answer(text, reply_markup=yes_no_kb(yes, no))
        return

    if lang == "ru":
        text = "<b>Отлично! Теперь загрузите ваше фото</b>\n(можно нажать «Пропустить»)"
        skip_label = t(lang, "common.skip") or "Пропустить"
    else:
        text = "<b>Great! Now upload your photo</b>\n(you can tap “Skip”)"
        skip_label = "Skip"

    await m.answer(text, reply_markup=skip_kb(skip_label))



@dp.message(
    ProfileFSM.NOTIFY,
    F.text.in_(["✅ Включить уведомления", "❌ Выключить уведомления",
                "✅ Enable notifications", "❌ Disable notifications"])
)
async def set_notify(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    enable = m.text.startswith("✅")

    async with Session() as s:
        u = await s.get(User, m.from_user.id)
        if not u:
            u = User(tg_id=m.from_user.id, lang=lang)
        u.notify_enabled = bool(enable)
        await s.merge(u)
        await s.commit()
        await export_users_csv()

    await state.clear()

    done_text = tt(lang, "profile.done", "<b>Профиль создан!</b>" if lang == "ru" else "<b>Profile created!</b>")
    await m.answer(done_text)

    # Картинка-заставка главного меню (лежит в bot/menu_hero_rics.png)
    from pathlib import Path
    from aiogram.types import FSInputFile

    hero_path = Path(__file__).resolve().parent / "menu_hero_rics.png"
    if hero_path.exists():
        await m.answer_photo(
            FSInputFile(str(hero_path)),
            caption=main_menu_intro_business(lang),   # наш «деловой» текст
            reply_markup=main_menu(lang)              # клавиатура главного меню
        )
    else:
        # запасной вариант, если файла нет
        await m.answer(main_menu_intro_business(lang), reply_markup=main_menu(lang))

# 🔎 Вход в поиск (кнопка из главного меню)
@dp.message(F.text.in_(["🔍 Найти участников", "🔍 Find participants"]))
async def search_entry(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    await state.update_data(search_mode=None, search_q=None, search_offset=0)
    # важно: показываем ИМЕННО inline-клавиатуру с callback_data
    await m.answer(search_intro_text(lang), reply_markup=search_mode_kb_with_back(lang))

# 👀 Режим "По интересам" (inline)
@dp.callback_query(F.data == "search:mode:interest")
async def search_mode_interest(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)  # быстро отвечаем, чтобы не было "query is too old"
    lang = await u_lang(cb.from_user.id)
    await state.update_data(search_mode="interest", search_q=None, search_offset=0)
    title = "Выберите сферу креативных индустрий:" if lang == "ru" else "Choose a creative industry:"
    await cb.message.answer(title, reply_markup=industries_inline_kb_for_search(lang))

# выбор конкретной отрасли (inline список отраслей -> участники)
@dp.callback_query(F.data.regexp(r"^interest:pick:([a-z0-9_]+)$"))
async def interest_pick(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    lang = await u_lang(cb.from_user.id)
    code = cb.data.split(":", 2)[-1]

    async with Session() as s:
        stmt = select(User).where(
            User.tg_id != cb.from_user.id,
            User.industry.is_not(None),
            User.industry != ""
        )
        users = (await s.execute(stmt)).scalars().all()

    matched = [u for u in users if industry_code_from_text(u.industry) == code]
    if not matched:
        await cb.message.answer("Ничего не найдено. Попробуйте другой запрос." if lang == "ru" else "No results. Try another query.")
        return

    PAGE = 10
    page = matched[:PAGE]
    items = [(u.tg_id, _label(u, lang)) for u in page]
    has_more = len(matched) > PAGE

    await state.update_data(
        search_mode="interest",
        interest_code=code,
        interest_ids=[u.tg_id for u in matched],
        interest_offset=len(page),
    )
    title = f"Направление: {industry_label(code, lang)}\nВыберите участника:" if lang == "ru" else f"Interest: {industry_label(code, lang)}\nPick a participant:"
    await cb.message.answer(title, reply_markup=kb_users_list(items, lang, has_more))

# 📝 Режим "По имени/компании" (inline)
@dp.callback_query(F.data == "search:mode:text")
async def on_search_mode_text(c: CallbackQuery, state: FSMContext):
    await state.set_state(SearchState.text)
    await state.update_data(search_mode="text")
    lang = await u_lang(c.from_user.id)
    await c.message.answer("Введите имя или компанию." if lang == "ru" else "Enter a name or company.")
    await c.answer()

# ◀️ Назад из поиска (inline)
@dp.callback_query(F.data == "search:back")
async def search_back(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    lang = await u_lang(cb.from_user.id)
    await state.clear()
    await cb.message.answer(t(lang, "menu.title"), reply_markup=main_menu(lang))




async def _save_and_back(m: Message, field: str, value: str):
    async with Session() as s:
        u = await s.get(User, m.from_user.id)
        if not u:
            u = User(tg_id=m.from_user.id, lang=await u_lang(m.from_user.id))
        setattr(u, field, (value or "").strip()[:200])
        await s.merge(u)
        await s.commit()
        await export_users_csv()

    lang = await u_lang(m.from_user.id)
    await m.answer(t(lang, "edit.saved"))
    await my_profile(m)


@dp.message(EditFSM.NAME, F.text.len() > 1)
async def edit_name(m: Message, state: FSMContext):
    await state.clear()
    await _save_and_back(m, "full_name", m.text)


@dp.message(EditFSM.COMPANY, F.text.len() > 0)
async def edit_company(m: Message, state: FSMContext):
    await state.clear()
    await _save_and_back(m, "company", m.text)


@dp.message(EditFSM.POSITION, F.text.len() > 0)
async def edit_position(m: Message, state: FSMContext):
    await state.clear()
    await _save_and_back(m, "position", m.text)


@dp.message(EditFSM.COUNTRY, F.text.len() > 0)
async def edit_country(m: Message, state: FSMContext):
    await state.clear()
    await _save_and_back(m, "country", m.text)


@dp.message(EditFSM.INDUSTRY)
async def edit_industry(m: Message, state: FSMContext):
    # нормализация -> код отрасли (или сырой текст)
    code = industry_code_from_text(m.text)
    value_to_store = code or (m.text or "").strip()[:120]

    await state.clear()
    await _save_and_back(m, "industry", value_to_store)

@dp.message(Command("dbg_users"))
async def dbg_users(m: Message):
    async with Session() as s:
        rows = (await s.execute(select(User))).scalars().all()
    text = ["Всего пользователей: " + str(len(rows))]
    for u in rows[:20]:
        text.append(f"- {u.tg_id}: name='{u.full_name}', company='{u.company}', industry='{u.industry}'")
    await m.answer("\n".join(text))

@dp.message(Command("dbg_me"))
async def dbg_me(m: Message):
    async with Session() as s:
        u = await s.get(User, m.from_user.id)
    if not u:
        await m.answer("В БД нет текущего пользователя")
        return
    await m.answer(
        "Мой профиль:\n"
        f"lang={u.lang}\nname={u.full_name}\ncompany={u.company}\n"
        f"position={u.position}\ncountry={u.country}\nindustry={u.industry}\nnotify={u.notify_enabled}"
    )

@dp.message(Command("fix_industries"))
async def fix_industries(m: Message):
    async with Session() as s:
        rows = (await s.execute(select(User))).scalars().all()
        changed = 0
        for u in rows:
            code = industry_code_from_text(u.industry)
            if code and u.industry != code:
                u.industry = code
                await s.merge(u)
                changed += 1
        if changed:
            await s.commit()
            await export_users_csv()
    await m.answer(f"Готово. Обновлено записей: {changed}.")

@dp.message(SearchState.text, F.text & ~F.via_bot & ~F.photo & ~F.document)
async def search_text_mode(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    q = (m.text or "").strip()
    if not q:
        lang = await u_lang(m.from_user.id)
        await m.answer("Введите имя или компанию." if lang == "ru" else "Enter a name or company.")
        return
    users = await find_users_by_name_or_company(q, limit=20)
    if not users:
        lang = await u_lang(m.from_user.id)
        await m.answer("Ничего не найдено. Попробуйте точнее." if lang == "ru" else "No matches. Try refining your query.")
        return

    PAGE = 10
    show = users[:PAGE]
    has_more = len(users) > PAGE

    # Сохраняем ids для "Показать ещё"
    await state.update_data(
        search_mode="text",
        search_q=q,
        text_result_ids=[u.tg_id for u in users],
        search_offset=PAGE,
    )

    # Карточки с кнопкой "📅 Назначить"
    for u in show:
        ind_code = industry_code_from_text(u.industry)
        ind_label = industry_label(ind_code, lang)
        name_txt = _display_text(u.full_name, lang)
        pos_txt  = _display_text(u.position,  lang)
        comp_txt = _display_text(u.company,   lang)

        caption = (
            f"<b>{name_txt or '—'}</b>\n"
            f"{comp_txt or '—'}\n"
            f"{pos_txt or '—'}\n"
            f"{ind_label}"
        )

        if getattr(u, "photo_file_id", None):
            await m.answer_photo(
                u.photo_file_id,
                caption=caption,
                reply_markup=kb_search_result_for(u.tg_id, lang),
            )
        else:
            await m.answer(
                caption,
                reply_markup=kb_search_result_for(u.tg_id, lang),
            )

    # Кнопка "Показать ещё" или выход в меню
    if has_more:
        await m.answer(
            tt(lang, "search.more", "Показать ещё" if lang == "ru" else "Show more"),
            reply_markup=kb_more(PAGE, lang),
        )
    else:
        await m.answer(
            "Ниже есть кнопка для выхода в меню" if lang == "ru" else "Use the button below to go back to the menu",
            reply_markup=reply_main_menu_kb(lang),
        )


@dp.callback_query(F.data == "edit:open")
async def edit_open(cb: CallbackQuery, state: FSMContext):
    lang = await u_lang(cb.from_user.id)
    await cb.message.answer(
        "Выберите, что редактировать:" if lang == "ru" else "Choose a field to edit:",
        reply_markup=edit_fields_kb(lang)   # ← именно эта функция
    )
    await cb.answer()

@dp.callback_query(F.data == "back:profile")
async def back_profile(cb: CallbackQuery, state: FSMContext):
    await my_profile(cb.message)  # показать профиль
    await cb.answer()

@dp.callback_query(F.data == "back:menu")
async def back_menu(cb: CallbackQuery, state: FSMContext):
    lang = await u_lang(cb.from_user.id)
    await state.clear()
    await cb.message.answer(
    t(lang, "menu.title"),
    reply_markup=menu_for(cb.from_user.id, lang)
)
    await cb.answer()

@dp.callback_query(F.data == "search:back")
async def search_back(cb: CallbackQuery, state: FSMContext):
    lang = await u_lang(cb.from_user.id)
    await state.clear()
    await cb.message.answer(t(lang, "menu.title"), reply_markup=main_menu(lang))
    await cb.answer()

@dp.callback_query(F.data.regexp(r"^interest:pick:([a-z0-9_]+)$"))
async def interest_pick(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    lang = await u_lang(cb.from_user.id)
    code = cb.data.split(":", 2)[-1]  # канонический код индустрии
    chosen_title = industry_label(code, lang)

    # все пользователи (кроме автора) с этой индустрией (RU/EN сопоставляем по коду)
    async with Session() as s:
        stmt = select(User).where(
            User.tg_id != cb.from_user.id,
            User.industry.is_not(None),
            User.industry != ""
        )
        users = (await s.execute(stmt)).scalars().all()

    matched = [u for u in users if industry_code_from_text(u.industry) == code]
    if not matched:
        await cb.message.answer("Ничего не найдено. Попробуйте другой запрос." if lang == "ru" else "No results. Try another query.")
        await safe_cb_answer(cb); return

    PAGE = 10
    page = matched[:PAGE]
    rest_count = max(0, len(matched) - PAGE)

    # используем глобальный _label(u, lang)
    items = [(u.tg_id, _label(u, lang)) for u in page]
    has_more = rest_count > 0

    await state.update_data(
        search_mode="interest",
        interest_code=code,
        interest_ids=[u.tg_id for u in matched],
        interest_offset=len(page),
    )

    title = f"Направление: {chosen_title}\nВыберите участника:" if lang == "ru" else f"Interest: {chosen_title}\nPick a participant:"
    await cb.message.answer(title, reply_markup=kb_users_list(items, lang, has_more))
    await safe_cb_answer(cb)



@dp.callback_query(F.data == "lang:open")
async def open_lang_switch(cb: CallbackQuery):
    await safe_cb_answer(cb)
    lang = await u_lang(cb.from_user.id)
    title = "Choose your language:" if lang == "en" else "Выберите язык:"
    await cb.message.answer(title, reply_markup=lang_switch_kb(lang))
    await safe_cb_answer(cb)


@dp.callback_query(F.data.regexp(r"^lang:sw:(ru|en)$"))
async def switch_lang(cb: CallbackQuery):
    await safe_cb_answer(cb)  # ← сразу
    new_lang = cb.data.split(":")[-1]
    await set_user_lang(cb.from_user.id, new_lang)

    async with Session() as s:
        u = await s.get(User, cb.from_user.id)

    lang = await u_lang(cb.from_user.id)
    caption = t(
        lang, "profile.view",
        name=u.full_name or "—",
        company=u.company or "—",
        position=u.position or "—",
        country=getattr(u, "country", None) or "—",
        industry=u.industry or "—"
    )

    note = "Language changed ✅" if lang == "en" else "Язык изменён ✅"
    await safe_cb_answer(cb, note)  # ← безопасный «тост»

    if u.photo_file_id:
        await cb.message.answer_photo(u.photo_file_id, caption=caption,
        reply_markup=kb_profile_entry(lang))
    else:
        await cb.message.answer(caption, reply_markup=kb_profile_entry(lang))

@dp.callback_query(F.data == "back:profile")
async def back_to_profile(cb: CallbackQuery):
    lang = await u_lang(cb.from_user.id)
    async with Session() as s:
        u = await s.get(User, cb.from_user.id)
    if u:
        caption = t(
            lang, "profile.view",
            name=u.full_name or "—",
            company=u.company or "—",
            position=u.position or "—",
            country=getattr(u, "country", None) or "—",
            industry=u.industry or "—"
        )
        if u.photo_file_id:
            await cb.message.answer_photo(u.photo_file_id, caption=caption,
                                          reply_markup=kb_profile_entry(lang))
        else:
            await cb.message.answer(caption, reply_markup=kb_profile_entry(lang))
    else:
        await cb.message.answer(t(lang, "menu.intro_expo"), reply_markup=main_menu(lang))
    await safe_cb_answer(cb)


@dp.callback_query(F.data == "back:menu")
async def back_to_main_menu(cb: CallbackQuery):
    lang = await u_lang(cb.from_user.id)
    await cb.message.answer(main_menu_intro_business(lang), reply_markup=main_menu(lang))
    await safe_cb_answer(cb)





@dp.callback_query(F.data.regexp(r"^edit:field:(name|company|position|country|industry|photo)$"))
async def edit_choose_field(cb: CallbackQuery, state: FSMContext):
    lang = await u_lang(cb.from_user.id)
    field = cb.data.split(":")[-1]

    # Фото — без отдельного FSM-состояния: ставим флаг и ждём фото/«Пропустить»
    if field == "photo":
        await state.update_data(edit_photo=True)
        prompt = ("Загрузите новое фото (или нажмите «Пропустить»)" if lang == "ru"
                  else "Upload a new photo (or tap “Skip”)")
        await cb.message.answer(prompt, reply_markup=skip_kb(t(lang, "common.skip") or ("Пропустить" if lang=="ru" else "Skip")))
        await safe_cb_answer(cb)
        return

    # ндустрия — оставляем прежнее состояние, но показываем выбор кнопками
    if field == "industry":
        await state.set_state(EditFSM.INDUSTRY)
        text = ("Выберите индустрию\nЕсли нет подходящего варианта — впишите свой."
                if lang == "ru" else
                "Choose an industry\nIf none fits — type your own.")
        await cb.message.answer(text, reply_markup=industries_kb(lang))
        await safe_cb_answer(cb)
        return

    # Остальные поля — как раньше
    mapping = {
        "name": (EditFSM.NAME,       "edit.ask_name"),
        "company": (EditFSM.COMPANY, "edit.ask_company"),
        "position": (EditFSM.POSITION, "edit.ask_position"),
        "country": (EditFSM.COUNTRY, "edit.ask_country"),
    }
    st, key = mapping[field]
    await state.set_state(st)
    await cb.message.answer(t(lang, key), reply_markup=ReplyKeyboardRemove())
    await safe_cb_answer(cb)


# Назад из редактирования -> показать профиль снова
@dp.callback_query(F.data == "edit:back")
async def edit_back(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    lang = await u_lang(cb.from_user.id)
    await state.clear()

    async with Session() as s:
        u = await s.get(User, cb.from_user.id)
    if u:
        caption = t(
            lang, "profile.view",
            name=u.full_name or "—",
            company=u.company or "—",
            position=u.position or "—",
            country=(getattr(u, "country", None) or "—"),
            industry=u.industry or "—"
        )
        if u.photo_file_id:
            await cb.message.answer_photo(u.photo_file_id, caption=caption,
                                          reply_markup=kb_profile_entry(lang))
        else:
            await cb.message.answer(caption, reply_markup=kb_profile_entry(lang))
    else:
        await cb.message.answer(t(lang, "menu.intro_expo"), reply_markup=main_menu(lang))
    await safe_cb_answer(cb)


@dp.callback_query(F.data.regexp(r"^search:more:(\d+)$"))
async def search_more(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)  # ← сразу отвечаем
    lang = await u_lang(cb.from_user.id)
    data = await state.get_data()

    mode = data.get("search_mode") or "text"
    offset = int(cb.data.split(":")[-1])

    if mode == "interest":
        ids: list[int] = data.get("interest_ids") or []
        if not ids:
            await cb.message.answer("Нет результатов" if lang == "ru" else "No results")
            return

        page_ids = ids[:PAGE]
        rest_ids = ids[PAGE:]

        async with Session() as s:
            rows = (await s.execute(select(User).where(User.tg_id.in_(page_ids)))).scalars().all()

        for u in rows:
            ind_code = industry_code_from_text(u.industry)
            ind_label = industry_label(ind_code, lang)
            name_txt = _display_text(u.full_name, lang)
            pos_txt  = _display_text(u.position,  lang)
            comp_txt = _display_text(u.company,   lang)

            card = (
                f"<b>{name_txt or '—'}</b>\n"
                f"{comp_txt or '—'}\n"
                f"{pos_txt or '—'}\n"
                f"{ind_label}"
            )
            await cb.message.answer(card, reply_markup=kb_search_result_for(u.tg_id, lang))

        await state.update_data(interest_ids=rest_ids, search_offset=offset + PAGE)

        if rest_ids:
            await cb.message.answer(
                tt(lang, "search.more", "Показать ещё" if lang == "ru" else "Show more"),
                reply_markup=kb_more(offset + PAGE, lang)
            )
        else:
            hint = "Ниже есть кнопка для выхода в меню" if lang == "ru" else "Use the button below to go back to the menu"
            await cb.message.answer(hint, reply_markup=reply_main_menu_kb(lang))
        return

    # режим text
    q = data.get("search_q") or ""
    async with Session() as s:
        stmt = (
            select(User)
            .where(
                or_(User.full_name.like(f"%{q}%"), User.company.like(f"%{q}%")),
                User.tg_id != cb.from_user.id
            )
            .limit(PAGE + 1)
            .offset(offset)
        )
        rows = (await s.execute(stmt)).scalars().all()

    if not rows:
        hint = "Ниже есть кнопка для выхода в меню" if lang == "ru" else "Use the button below to go back to the menu"
        await cb.message.answer(hint, reply_markup=reply_main_menu_kb(lang))
        return

    show = rows[:PAGE]
    has_more = len(rows) > PAGE

    for u in show:
        ind_code = industry_code_from_text(u.industry)
        ind_label = industry_label(ind_code, lang)
        name_txt = _display_text(u.full_name, lang)
        pos_txt  = _display_text(u.position,  lang)
        comp_txt = _display_text(u.company,   lang)

        card = (
            f"<b>{name_txt or '—'}</b>\n"
            f"{comp_txt or '—'}\n"
            f"{pos_txt or '—'}\n"
            f"{ind_label}"
        )
        await cb.message.answer(card, reply_markup=kb_search_result_for(u.tg_id, lang))

    if has_more:
        await cb.message.answer(
            tt(lang, "search.more", "Показать ещё" if lang == "ru" else "Show more"),
            reply_markup=kb_more(offset + PAGE, lang)
        )
    else:
        hint = "Ниже есть кнопка для выхода в меню" if lang == "ru" else "Use the button below to go back to the menu"
        await cb.message.answer(hint, reply_markup=reply_main_menu_kb(lang))

    await state.update_data(search_offset=offset + PAGE)


# ---------- Назначение встречи ----------
@dp.callback_query(F.data.regexp(r"^meet:req:(\d+)$"))
async def meet_request(cb: CallbackQuery, state: FSMContext):
    initiator_id = cb.from_user.id
    target_id = int(cb.data.split(":")[-1])
    lang = await u_lang(initiator_id)

    # включаем состояние и запоминаем, кому шлём запрос
    await state.set_state(MeetState.wait_details)
    await state.update_data(meet_target_id=target_id)

    prompt = (
        "Напишите, пожалуйста, <b>место и время</b> встречи.\n"
        "Например: «Зона нетворкинга, 15:30»"
        if lang == "ru" else
        "Please type the <b>place and time</b> for the meeting.\n"
        "E.g.: “Networking zone, 3:30 PM”."
    )
    await cb.message.answer(prompt)
    await cb.answer()

# ===== 2) Утилита поиска последней ожидающей встречи (pending) =====
async def _get_latest_pending_meeting(initiator_id: int, target_id: int) -> Meeting | None:
    async with Session() as s:
        q = (
            select(Meeting)
            .where(
                Meeting.initiator_user_id == initiator_id,
                Meeting.target_user_id == target_id,
                Meeting.status == MeetingStatus.pending.value,
            )
            .order_by(Meeting.id.desc())
            .limit(1)
        )
        return (await s.execute(q)).scalars().first()

def _brief_user(u: User, lang: str) -> str:
    """Короткая строка с человеком: Имя — Должность, Компания."""
    name = (u.full_name or "—")
    pos  = (u.position  or "")
    comp = (u.company   or "")
    sep1 = " — " if pos else ""
    sep2 = ", " if comp else ""
    return f"{name}{sep1}{pos}{sep2}{comp}"

# ===== 3) Подтверждение / отклонение =====
@dp.callback_query(F.data.regexp(r"^meet:accept:(\d+)$"))
async def meet_accept(cb: CallbackQuery):
    initiator_id = int(cb.data.split(":")[-1])
    target_id = cb.from_user.id
    lang_tgt = await u_lang(target_id)

    mtg = await _get_latest_pending_meeting(initiator_id, target_id)
    if not mtg:
        await cb.answer("Заявки не найдено." if lang_tgt == "ru" else "No pending request.", show_alert=True)
        return

    async with Session() as s:
        mtg.status = MeetingStatus.confirmed.value
        await s.merge(mtg)
        await s.commit()
    try:
        await export_meetings_csv()
    except Exception:
        pass

    # Снимаем кнопки под карточкой
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    # Уведомляем инициатора: кто подтвердил и где/когда
    lang_ini = await u_lang(initiator_id)
    who = (cb.from_user.full_name or ("@" + cb.from_user.username)) if cb.from_user else ""
    text_ru = f"✅ {who} подтвердил встречу.\nМесто/время: {mtg.place_text}"
    text_en = f"✅ {who} accepted your meeting.\nPlace/Time: {mtg.place_text}"
    try:
        await bot.send_message(initiator_id, text_ru if lang_ini == "ru" else text_en)
    except Exception:
        pass

    await cb.answer("Встреча подтверждена ✅" if lang_tgt == "ru" else "Accepted ✅")

@dp.callback_query(F.data.regexp(r"^meet:decline:(\d+)$"))
async def meet_decline(cb: CallbackQuery):
    initiator_id = int(cb.data.split(":")[-1])
    target_id = cb.from_user.id
    lang_tgt = await u_lang(target_id)

    mtg = await _get_latest_pending_meeting(initiator_id, target_id)
    if not mtg:
        await cb.answer("Заявки не найдено." if lang_tgt == "ru" else "No pending request.", show_alert=True)
        return

    async with Session() as s:
        mtg.status = MeetingStatus.declined.value
        await s.merge(mtg)
        await s.commit()
    try:
        await export_meetings_csv()
    except Exception:
        pass

    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    lang_ini = await u_lang(initiator_id)
    who = (cb.from_user.full_name or ("@" + cb.from_user.username)) if cb.from_user else ""
    text_ru = f"❌ {who} отклонил встречу.\nМесто/время: {mtg.place_text}"
    text_en = f"❌ {who} declined your meeting.\nPlace/Time: {mtg.place_text}"
    try:
        await bot.send_message(initiator_id, text_ru if lang_ini == "ru" else text_en)
    except Exception:
        pass

    await cb.answer("Заявка отклонена ❌" if lang_tgt == "ru" else "Declined ❌")

@dp.callback_query(flags={"block": False})
async def _auto_ack_all_callbacks(cb: CallbackQuery):
    # Мгновенно подтверждаем любой callback, чтобы Telegram не «гасил» кнопки.
    await safe_cb_answer(cb)



# ---------- Заглушки разделов ----------
@dp.message(F.text.in_([
    "🎤 Спикеры", "📅 Деловая программа",
    "🔍 Найти участников", "🖼 Выставка",
    "👤 Мой профиль",
    "🎤 Speakers", 
    "🔍 Find participants", "🖼 Expo",
    "👤 My profile",
]))
async def placeholders(m: Message):
    lang = await u_lang(m.from_user.id)
    await m.answer(t(lang, "common.in_dev"))

@dp.message(
    StateFilter(None),  # ловим только когда НЕТ активного FSM-состояния
    ~F.text.in_(MENU_TEXTS) &
    ~F.text.in_(["👀 По интересам", "👀 By interests", "📝 По имени/компании", "📝 By name/company"]) &
    F.text & ~F.via_bot & ~F.photo & ~F.document,
    flags={"block": False}
)
async def handle_free_text(m: Message, state: FSMContext):
    lang = await u_lang(m.from_user.id)
    # здесь можно направлять пользователя в поиск или показывать подсказку
    await m.answer(
        t(lang, "common.in_dev"),  # или свой текст
        reply_markup=reply_main_menu_kb(lang)
    )



@dp.callback_query(F.data == "search:mode:text")
async def search_mode_text(cb: CallbackQuery, state: FSMContext):
    await safe_cb_answer(cb)
    lang = await u_lang(cb.from_user.id)
    # FIX: обязательно ставим состояние
    await state.set_state(SearchState.text)
    await state.update_data(search_mode="text", search_q=None, search_offset=0)
    await cb.message.answer(t(lang, "search.by_text_prompt"), reply_markup=ReplyKeyboardRemove())
    await safe_cb_answer(cb)   


# УНИКАЛЬНЫЙ префикс, чтобы старыe хендлеры не конфликтовали
VENUE_HALLS = {
    "MANEZH": ["Орбита", "Резонанс"],
    "NEWHOLLAND": ["Контур", "Синтез", "Мастерство"],
}

def _kb_venues(lang: str) -> InlineKeyboardMarkup:
    ru = (lang == "ru")
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("ЦВЗ «Манеж»" if ru else "Manege"),
                              callback_data="venue:pick:MANEZH")],
        [InlineKeyboardButton(text=("Новая Голландия: Дом 12" if ru else "New Holland: House 12"),
                              callback_data="venue:pick:NEWHOLLAND")],
    ])

def _kb_halls(venue_key: str, lang: str) -> InlineKeyboardMarkup:
    ru = (lang == "ru")
    rows = [[InlineKeyboardButton(text=h, callback_data=f"venue:hall:{venue_key}:{h}")]
            for h in VENUE_HALLS.get(venue_key, [])]
    rows.append([InlineKeyboardButton(text=("◀️ Площадки" if ru else "◀️ Venues"),
                                      callback_data="venue:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def kb_map_venues(lang: str) -> InlineKeyboardMarkup:
    manege = "ЦВЗ «Манеж»" if lang == "ru" else "Manege"
    nh     = "Новая Голландия: Дом 12" if lang == "ru" else "New Holland: Dom 12"
    back   = "◀️ Главное меню" if lang == "ru" else "◀️ Main menu"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=manege, callback_data="map:venue:MANEZH")],
        [InlineKeyboardButton(text=nh,     callback_data="map:venue:NEWHOLLAND")],
        [InlineKeyboardButton(text=back,   callback_data="back:menu")],
    ])

@dp.message(F.text.in_(["🗺️ Карта мероприятия", "🗺️ Venue map"]))
async def map_open(m: Message, state: FSMContext):
    await state.clear()  # важно: чтобы не были активны WAIT_* и т.д.
    lang = await u_lang(m.from_user.id)
    text = "Выберите площадку:" if lang == "ru" else "Choose a venue:"
    await m.answer(text, reply_markup=kb_map_venues(lang))

# 2) Клик по площадке → залы (блокируем всплытие)
@dp.callback_query(F.data.startswith("vmap:pick:"), flags={"block": True})
async def v2_pick(cb: CallbackQuery):
    await cb.answer()
    try:
        lang = await u_lang(cb.from_user.id)
    except Exception:
        lang = "ru"
    venue_key = cb.data.split(":")[2]
    await cb.message.edit_text("Выберите зал:" if lang == "ru" else "Choose the hall:",
                               reply_markup=_kb_halls(venue_key, lang))

# 3) Клик по залу → пока просто подтверждение + назад (блокируем всплытие)
@dp.callback_query(F.data.startswith("vmap:hall:"), flags={"block": True})
async def v2_back(cb: CallbackQuery):
    await cb.answer()
    try:
        lang = await u_lang(cb.from_user.id)
    except Exception:
        lang = "ru"
    _, _, venue_key, hall = cb.data.split(":", 3)
    back = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("◀️ Залы" if lang == "ru" else "◀️ Halls"),
                              callback_data=f"venue:pick:{venue_key}")]
    ])
    await cb.message.edit_text(
        (f"Площадка: {venue_key}\nЗал: {hall}\n\n(Здесь позже покажем сессии.)"
         if lang == "ru" else
         f"Venue: {venue_key}\nHall: {hall}\n\n(Sessions will appear here.)"),
        reply_markup=back
    )

# 4) Назад к площадкам
@dp.callback_query(F.data == "vmap:back", flags={"block": True})
async def v2_back(cb: CallbackQuery):
    await cb.answer()
    try:
        lang = await u_lang(cb.from_user.id)
    except Exception:
        lang = "ru"
    await cb.message.edit_text("Выберите площадку:" if lang == "ru" else "Choose the venue:",
                               reply_markup=_kb_venues(lang))

@dp.message(Command("map"), flags={"block": True})
async def v2_map_cmd(m: Message):
    # не полагаемся на v2_map_entry (могут быть дубликаты или её нет в этом файле)
    try:
        lang = await u_lang(m.from_user.id)
    except Exception:
        lang = "ru"
    await m.answer(
        "Выберите площадку:" if lang == "ru" else "Choose the venue:",
        reply_markup=_kb_venues(lang)
    )


@dp.callback_query(F.data.startswith("map:venue:"))
async def map_pick_venue(cb: CallbackQuery):
    venue = cb.data.split(":")[2]  # MANEZH / NEWHOLLAND
    lang = await u_lang(cb.from_user.id)
    text = "Выберите зал:" if lang == "ru" else "Choose a hall:"
    await cb.message.edit_text(text, reply_markup=kb_map_halls(venue, lang))
    await safe_cb_answer(cb)

def kb_map_halls(venue: str, lang: str) -> InlineKeyboardMarkup:
    # Пример: для Манежа — Импульс/Орбита/Резонанс
    halls = {
        "MANEZH":      [("Импульс","IMPULSE"), ("Орбита","ORBITA"), ("Резонанс","REZONANS")],
        "NEWHOLLAND":  [("Контур","KONTUR"), ("Синтез","SYNTEZ"), ("Мастерство","MASTERSTVO")],
    }
    def loc(name_ru):
        mapping = {
            "Импульс":"Impulse","Орбита":"Orbita","Резонанс":"Resonance",
            "Контур":"Contour","Синтез":"Synthesis","Мастерство":"Mastery",
        }
        return name_ru if lang=="ru" else mapping.get(name_ru, name_ru)

    rows = [[InlineKeyboardButton(text=loc(ru), callback_data=f"map:hall:{venue}:{code}")]
            for (ru, code) in halls.get(venue, [])]
    back = "◀️ Назад" if lang=="ru" else "◀️ Back"
    rows.append([InlineKeyboardButton(text=back, callback_data=f"map:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

@dp.callback_query(F.data.startswith("map:hall:"))
async def map_pick_hall(cb: CallbackQuery):
    _, _, venue, hall = cb.data.split(":")  # map:hall:VENUE:CODE
    lang = await u_lang(cb.from_user.id)
    # здесь показываешь схему/фото/текст для выбранного зала
    text = f"Площадка: {venue}, зал: {hall}" if lang=="ru" else f"Venue: {venue}, hall: {hall}"
    await cb.message.edit_text(text, reply_markup=kb_map_hall_actions(venue, hall, lang))
    await safe_cb_answer(cb)

def kb_map_hall_actions(venue: str, hall: str, lang: str) -> InlineKeyboardMarkup:
    back = "◀️ К залам" if lang=="ru" else "◀️ Back to halls"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=back, callback_data=f"map:venue:{venue}")]
    ])

@dp.callback_query(F.data == "map:back")
async def map_back_to_venues(cb: CallbackQuery):
    lang = await u_lang(cb.from_user.id)
    text = "Выберите площадку:" if lang == "ru" else "Choose a venue:"
    await cb.message.edit_text(text, reply_markup=kb_map_venues(lang))
    await safe_cb_answer(cb)

# --- ТОЧКА ВХОДА ПРИЛОЖЕНИЯ ---

async def main():
    # важно: тут уже есть активный event loop
    await init_db()

    # запускаем фоновые напоминания
    global _REMINDERS_TASK
   

    try:
        await dp.start_polling(bot)
    finally:
        # корректно гасим фоновую задачу
        if _REMINDERS_TASK:
            _REMINDERS_TASK.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await _REMINDERS_TASK

if __name__ == "__main__":
    asyncio.run(main())
