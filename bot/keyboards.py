from aiogram.types import (
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardRemove,
)
# ---------- Инлайн-клавиатуры ----------

def lang_inline_kb() -> InlineKeyboardMarkup:
    """Выбор языка с флагами."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🇷🇺 Русский", callback_data="lang:ru"),
            InlineKeyboardButton(text="🇬🇧 English", callback_data="lang:en"),
        ]
    ])


def kb_profile(lang: str) -> InlineKeyboardMarkup:
    edit_text = "✏️ Edit profile" if lang == "en" else "✏️ Редактировать профиль"
    back_text = "◀️ Back" if lang == "en" else "◀️ Назад"

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=edit_text, callback_data="edit:open")],
        [InlineKeyboardButton(text=back_text,  callback_data="back:menu")],
    ])


def edit_fields_kb(lang: str) -> InlineKeyboardMarkup:
    if lang == "en":
        rows = [
            ("👤 Name",       "name"),
            ("🏢 Company",    "company"),
            ("💼 Job title",  "position"),
            ("🌍 Country",    "country"),
            ("🎯 Industry",   "industry"),
        ]
        btn_photo  = "🖼 Photo"
        btn_back   = "◀️ Back to profile"
    else:
        rows = [
            ("👤 Имя",        "name"),
            ("🏢 Компания",   "company"),
            ("💼 Должность",  "position"),
            ("🌍 Страна",     "country"),
            ("🎯 Индустрия",  "industry"),
        ]
        btn_photo  = "🖼 Фото"
        btn_back   = "◀️ Назад к профилю"

    keyboard = [
        [InlineKeyboardButton(text=rows[0][0], callback_data=f"edit:field:{rows[0][1]}"),
         InlineKeyboardButton(text=rows[1][0], callback_data=f"edit:field:{rows[1][1]}")],
        [InlineKeyboardButton(text=rows[2][0], callback_data=f"edit:field:{rows[2][1]}"),
         InlineKeyboardButton(text=rows[3][0], callback_data=f"edit:field:{rows[3][1]}")],
        [InlineKeyboardButton(text=rows[4][0], callback_data=f"edit:field:{rows[4][1]}")],
        [InlineKeyboardButton(text=btn_photo,  callback_data="edit:field:photo")],
        [InlineKeyboardButton(text=btn_back,   callback_data="back:profile")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def search_results_kb(user_ids: list[int], lang: str, offset: int, has_more: bool) -> InlineKeyboardMarkup:
    """Кнопки под результатами поиска участников."""
    # Одна кнопка «назначить» на каждого найденного пользователя (столбиком)
    meet_text = "📅 Назначить" if lang == "ru" else "📅 Meet"
    rows = [[InlineKeyboardButton(text=meet_text, callback_data=f"meet:req:{uid}")]
            for uid in user_ids]

    # Кнопка «Показать ещё»
    if has_more:
        more_text = "Показать ещё" if lang == "ru" else "Show more"
        rows.append([InlineKeyboardButton(text=more_text, callback_data=f"search:more:{offset}")])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def meet_action_kb(lang: str, initiator_id: int) -> InlineKeyboardMarkup:
    """Кнопки для адресата встречи: принять / отклонить."""
    accept  = "✅ Accept"  if lang == "en" else "✅ Подтвердить"
    decline = "❌ Decline" if lang == "en" else "❌ Отклонить"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=accept,  callback_data=f"meet:accept:{initiator_id}")],
        [InlineKeyboardButton(text=decline, callback_data=f"meet:decline:{initiator_id}")],
    ])


# ---------- Reply-клавиатуры ----------

def lang_kb() -> ReplyKeyboardMarkup:
    """Reply-выбор языка (если потребуется)."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="Русский"), KeyboardButton(text="English")]],
        resize_keyboard=True,
        one_time_keyboard=True,
        input_field_placeholder=None,
    )



def skip_kb(text: str) -> ReplyKeyboardMarkup:
    """Кнопка «Пропустить» / «Skip»."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=text)]],
        resize_keyboard=True,
        one_time_keyboard=True,
        input_field_placeholder=None,
    )


def yes_no_kb(yes: str, no: str) -> ReplyKeyboardMarkup:
    """Кнопки Да/Нет (Enable/Disable)."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=yes), KeyboardButton(text=no)]],
        resize_keyboard=True,
        one_time_keyboard=True,
        input_field_placeholder=None,
    )


def industries_kb(lang: str) -> ReplyKeyboardMarkup:
    """
    Регистрация: выбор индустрии (reply-клавиатура).
    Делаем ШИРОКИЕ кнопки — по 2 в ряд, короткие подписи + эмодзи.
    Список INDUSTRY_CATALOG берётся из этого же файла (совпадает с main.py).
    """
    labels: list[str] = []
    short = INDUSTRY_SHORT["en" if lang == "en" else "ru"]

    for code, names in INDUSTRY_CATALOG:
        # короткое название с запасным вариантом (если чего-то не найдётся)
        title = short.get(code, names["en" if lang == "en" else "ru"])
        emoji = INDUSTRY_EMOJI.get(code, "")
        labels.append(f"{emoji} {title}" if emoji else title)

    # Раскладка: по 2 кнопки в ряд
    rows, row = [], []
    for i, label in enumerate(labels, 1):
        row.append(KeyboardButton(text=label))
        if i % 2 == 0:
            rows.append(row); row = []
    if row:
        rows.append(row)

    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def search_mode_kb_with_back(lang: str) -> InlineKeyboardMarkup:
    interest = "👀 По интересам" if lang == "ru" else "👀 By interests"
    text = "📝 По имени/компании" if lang == "ru" else "📝 By name/company"
    back = "◀️ Назад" if lang == "ru" else "◀️ Back"

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=interest, callback_data="search:mode:interest")],
        [InlineKeyboardButton(text=text, callback_data="search:mode:text")],
        [InlineKeyboardButton(text=back, callback_data="search:back")],
    ])


# Единый список индустрий (RU/EN совпадает с main.py)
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

# Короткие подписи (для клавиатур)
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
        "media": "Медиа и СМИ",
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

def industries_inline_kb_for_search(lang: str) -> InlineKeyboardMarkup:
    """
    Нетворкинг: выбор индустрии (inline).
    Короткие подписи + эмодзи, раскладка по 2 в ряд.
    """
    short = INDUSTRY_SHORT["en" if lang == "en" else "ru"]

    # Собираем кнопки (label берём из коротких подписей, fallback — полное Имя)
    buttons: list[InlineKeyboardButton] = []
    for code, names in INDUSTRY_CATALOG:
        label = short.get(code, names["en" if lang == "en" else "ru"])
        emoji = INDUSTRY_EMOJI.get(code, "")
        text = f"{emoji} {label}" if emoji else label
        buttons.append(
            InlineKeyboardButton(text=text, callback_data=f"interest:pick:{code}")
        )

    # 2 кнопки в ряд
    rows: list[list[InlineKeyboardButton]] = [
        buttons[i:i + 2] for i in range(0, len(buttons), 2)
    ]

    # Кнопка «Назад»
    back = "◀️ Назад" if lang == "ru" else "◀️ Back"
    rows.append([InlineKeyboardButton(text=back, callback_data="search:back")])

    return InlineKeyboardMarkup(inline_keyboard=rows)

def kb_profile_edit(lang: str) -> InlineKeyboardMarkup:
    edit_text = "✏️ Редактировать профиль" if lang == "ru" else "✏️ Edit profile"
    back_text = "◀️ Назад" if lang == "ru" else "◀️ Back"
    lang_text = "🌐 Язык" if lang == "ru" else "🌐 Language"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=edit_text, callback_data="edit:open")],
        [InlineKeyboardButton(text=lang_text, callback_data="lang:open")],
        [InlineKeyboardButton(text=back_text,  callback_data="back:menu")],
    ])
    

kb_profile_entry = kb_profile_edit

def lang_inline_kb_current(current: str) -> InlineKeyboardMarkup:
    ru = "🇷🇺 Русский" + (" ✓" if current == "ru" else "")
    en = "🇬🇧 English" + (" ✓" if current == "en" else "")
    return InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text=ru, callback_data="lang:sw:ru")],
    [InlineKeyboardButton(text=en, callback_data="lang:sw:en")],
])

def main_menu(lang: str, is_admin: bool = False) -> ReplyKeyboardMarkup:
    """Главное меню. Для админа добавляем кнопку ⚙️ Админ-панель."""
    if lang == "en":
        rows = [
            ["👤 My profile", "📅 Programme"],
            ["🔍 Find participants", "🗺️ Venue map"],
            ["📸 Photo bank", "🖼 Expo"],
        ]
        if is_admin:
            rows.append(["⚙️ Admin panel"])
    else:
        rows = [
            ["👤 Мой профиль", "📅 Деловая программа"],
            ["🔍 Найти участников", "🗺️ Карта мероприятия"],
            ["📸 Фотобанк", "🖼 Выставка"],
        ]
        if is_admin:
            rows.append(["⚙️ Админ-панель"])

    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=t) for t in row] for row in rows],
        resize_keyboard=True,
    )


# bot/keyboards.py (куда-нибудь рядом с другими inline-клавиатурами)

def admin_panel_kb(lang: str) -> InlineKeyboardMarkup:
    # подписи на двух языках
    txt_stats      = "📊 Статистика" if lang == "ru" else "📊 Statistics"
    txt_export_u   = "📁 Экспорт users.csv" if lang == "ru" else "📁 Export users.csv"
    txt_export_m   = "📁 Экспорт meetings.csv" if lang == "ru" else "📁 Export meetings.csv"
    txt_import_csv = "📥 Импорт программы (CSV)" if lang == "ru" else "📥 Import programme (CSV)"
    txt_programme  = "🖼 Деловая программа (фото)" if lang == "ru" else "🖼 Programme (images)"
    txt_back       = "◀️ Назад" if lang == "ru" else "◀️ Back"

    kb = [
        [InlineKeyboardButton(text=txt_stats,    callback_data="admin:stats")],
        [InlineKeyboardButton(text=txt_export_u, callback_data="admin:export_users")],
        [InlineKeyboardButton(text=txt_export_m, callback_data="admin:export_meetings")],
        # ВАЖНО: эта строка гарантирует кнопку для обоих языков
        [InlineKeyboardButton(text=txt_import_csv, callback_data="admin:prog:import")],
        [InlineKeyboardButton(text=txt_programme,  callback_data="admin:programme")],
        [InlineKeyboardButton(text=txt_back,       callback_data="admin:back")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=kb)

