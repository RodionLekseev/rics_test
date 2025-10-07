import asyncio
from sqlalchemy import text
from bot.db import Session  # тот же Session, что использует бот

async def run():
    async with Session() as s:
        for sql in (
            "ALTER TABLE sessions ADD COLUMN details_ru TEXT",
            "ALTER TABLE sessions ADD COLUMN details_en TEXT",
        ):
            try:
                await s.execute(text(sql))
                print(f"OK: {sql}")
            except Exception as e:
                print(f"SKIP: {sql} -> {e}")
        await s.commit()

if __name__ == "__main__":
    asyncio.run(run())