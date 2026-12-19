"""Davriy fon vazifalari. Har biri alohida yuradi: bittasining xatosi yoki sekinligi qolganlariga ta'sir qilmaydi."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Awaitable, Callable

log = logging.getLogger("jobs")


@dataclass
class Job:
    name: str
    every: float                           # soniya: tugagandan keyingi tanaffus (vazifa o'zi bilan ustma-ust tushmaydi)
    run: Callable[[], Awaitable[object]]
    delay: float = 0                       # birinchi ishga tushishdan oldin kutish


async def run_job(job: Job) -> None:
    await asyncio.sleep(job.delay)
    while True:
        try:
            await job.run()
        except Exception:  # noqa: BLE001
            log.exception("Fon vazifasida xato: %s", job.name)
        await asyncio.sleep(job.every)
