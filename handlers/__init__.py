"""Регистрация всех aiogram-роутеров в правильном порядке."""
from aiogram import Dispatcher

from assignments import router as assignments_router
from handlers import (
    autopilot, checklists, common, maxpost, people, schedules, teams,
)


def setup_routers(dp: Dispatcher):
    common.router.include_router(people.router)
    common.router.include_router(teams.router)
    common.router.include_router(schedules.router)
    common.router.include_router(checklists.router)
    common.router.include_router(autopilot.router)
    common.router.include_router(maxpost.router)
    common.router.include_router(assignments_router)
    dp.include_router(common.router)
    dp.include_router(common.group_router)
    dp.include_router(common.fallback_router)
