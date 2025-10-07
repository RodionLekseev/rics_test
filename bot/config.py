import os, json
from dotenv import load_dotenv
from pathlib import Path

# РіСЂСѓР·РёРј .env РёР· РєРѕСЂРЅСЏ РїСЂРѕРµРєС‚Р°
ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

ROOT = Path(__file__).resolve().parents[1]
# СЃРЅР°С‡Р°Р»Р° .env, РµСЃР»Рё РµРіРѕ РЅРµС‚ вЂ” .env.example.txt
if not load_dotenv(ROOT / ".env"):
    load_dotenv(ROOT / ".env.example.txt")

BOT_TOKEN = os.getenv("BOT_TOKEN")
TZ = os.getenv("TZ", "Europe/Moscow")
ADMINS = [5900107527]

# Р»РѕРєР°Р»РёР·Р°С†РёСЏ
_LOCALES = {}
for lang in ("ru", "en"):
    p = Path(__file__).with_name("locales") / f"{lang}.json"
    _LOCALES[lang] = json.loads(p.read_text(encoding="utf-8"))

def t(lang: str, key: str, **kwargs) -> str:
    s = _LOCALES.get(lang, _LOCALES["ru"]).get(key, f"вЂј{key}вЂј")
    try:
        return s.format(**kwargs)
    except Exception:
        return s



