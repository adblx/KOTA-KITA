"""Membuat role yang diminta Owner dari aplikasi."""
import asyncio
import logging

import discord

_task = None


async def _run(bot, guild_channel_id):
    from control_center_api import claim_role_job, finish_role_job

    while not bot.is_closed():
        await asyncio.sleep(5)
        try:
            job = await asyncio.to_thread(claim_role_job)
            if not job:
                continue
            channel = bot.get_channel(guild_channel_id)
            if channel is None:
                await asyncio.to_thread(finish_role_job, job["id"], "Server tidak ditemukan.")
                continue
            guild = channel.guild
            permissions = discord.Permissions(**{key: True for key in job["permissions"]})
            results = []
            for name in job["names"]:
                if discord.utils.get(guild.roles, name=name):
                    results.append(f"{name}: sudah ada")
                    continue
                try:
                    await guild.create_role(name=name, permissions=permissions,
                                            reason="Dibuat Owner dari Control Center")
                    results.append(f"{name}: dibuat")
                except discord.HTTPException as exc:
                    results.append(f"{name}: gagal ({type(exc).__name__}, cek izin Manage Roles)")
            await asyncio.to_thread(finish_role_job, job["id"], "\n".join(results))
        except Exception:
            logging.exception("Gagal memproses antrean buat role")


def start_role_jobs(bot, guild_channel_id):
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_run(bot, guild_channel_id))
