"""Tarefas de fundo: a referência fica guardada, a falha aparece no log e nenhuma morre por um erro passageiro."""

from __future__ import annotations

import asyncio
import gc
import logging

from app.news import collector as news
from app.tasks import BackgroundTasks
from tests.conftest import eventually


async def test_tarefa_que_morre_aparece_no_log(caplog):
    async def breaks() -> None:
        raise RuntimeError("falha de teste")

    tasks = BackgroundTasks()
    with caplog.at_level(logging.ERROR):
        tasks.spawn(breaks(), "exemplo")
        await eventually(lambda: "falha de teste" in caplog.text and "exemplo" in caplog.text)


async def test_tarefa_em_andamento_nao_e_descartada():
    """O asyncio só guarda uma referência fraca: sem a nossa, o coletor de lixo mata a tarefa no meio."""
    started = asyncio.Event()
    cancelled = []

    async def stuck() -> None:
        started.set()
        try:
            await asyncio.get_running_loop().create_future()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    tasks = BackgroundTasks()
    tasks.spawn(stuck(), "presa")
    await started.wait()
    gc.collect()
    assert not cancelled
    await tasks.cancel()
    assert cancelled


async def test_coleta_continua_se_o_banco_falhar(env, monkeypatch, caplog):
    def broken():
        raise RuntimeError("banco ocupado")

    monkeypatch.setattr(news.settings_store, "automation", broken)
    collector, stop = news.NewsCollector(), asyncio.Event()
    task = asyncio.create_task(collector.run_forever(stop))
    with caplog.at_level(logging.ERROR):
        await eventually(lambda: "banco ocupado" in caplog.text)
    await asyncio.sleep(0)
    assert not task.done()
    stop.set()
    await asyncio.wait_for(task, 3)
