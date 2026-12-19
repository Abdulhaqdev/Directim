"""Eski suhbatlardagi rasmlarni Instagram'dan topib, navbatga qo'yadi (server ularni bir necha daqiqada yuklab oladi).

Ishlatish (server papkasida): .venv/bin/python -m scripts.restore_images
Qayta ishga tushirsa bo'ladi: rasmi bor xabarlarga tegmaydi."""
import asyncio

from app.db import DB
from app.instagram import Instagram
from app.media import restore_old_images
from app.settings import env


async def main() -> None:
    db = DB(env.db_path)
    for acc in db.list_accounts():
        if not (acc.get("ig_token") and acc.get("ig_user_id")):
            continue
        ig = Instagram(acc["ig_token"], acc["ig_user_id"], env.ig_api_version)
        try:
            print(f"{acc['name']}: {await restore_old_images(db, acc, ig)} ta rasm topildi")
        except Exception as e:  # noqa: BLE001
            print(f"{acc['name']}: xato — {e}")
        finally:
            await ig.aclose()


if __name__ == "__main__":
    asyncio.run(main())
