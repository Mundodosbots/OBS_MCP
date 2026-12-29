"""Programas da rádio: grade, começo e fim à mão, troca de tela, patrocinadores de cada um, listas, música e tempo."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from app import ops, settings_store
from app.auth.permissions import SYSTEM_PRINCIPAL
from app.automation.engine import Mode
from app.db.models import AuditLog, DisplayLog, Program
from app.db.session import db_session
from app.programs import items, service
from app.programs.service import ProgramError
from app.screens import live, song, weather
from app.screens import service as screens
from app.screens.song import Song, SongError
from app.settings_store import (KEY_PROGRAMS, KEY_SONG, KEY_WEATHER, ProgramsConfig, SongConfig, TransitionConfig,
                                WeatherConfig)
from app.sponsors import service as sponsors
from app.timeutil import local_tz, now_utc
from tests.conftest import Gate, configure, eventually
from tests.test_telas import picture_art

TUESDAY = date(2026, 9, 15)


class Clock:
    """O relógio da rádio, parado na hora que o teste quiser."""

    def __init__(self) -> None:
        self.at("10:00")

    def at(self, hour: str, days: int = 0) -> datetime:
        self.now = datetime.combine(TUESDAY + timedelta(days=days), datetime.strptime(hour, "%H:%M").time(), local_tz())
        return self.now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock(env, monkeypatch):
    fake = Clock()
    for module in ("app.programs.service", "app.screens.live", "app.sponsors.service"):
        monkeypatch.setattr(f"{module}.now_local", fake)
    return fake


def program(name: str, start: str = "", end: str = "", days: tuple[str, ...] = ("todos",), **fields) -> Program:
    return service.save(None, {"name": name, "slots": [service.slot(days, start, end)] if start else [], **fields})


def names(showing: service.Showing) -> tuple[str | None, str]:
    return showing.program.name if showing.program else None, showing.origin


# -------------------------------------------------------------------------- grade
@pytest.mark.parametrize(("text", "expected"), [
    ("9h", "09:00"), ("9:00", "09:00"), ("09h30", "09:30"), (" 23:59 ", "23:59"), ("24:00", "00:00"), ("24h", "00:00")])
def test_hora(text, expected):
    assert service.hour(text) == expected


@pytest.mark.parametrize("text", ["9", "25:00", "9:60", "meio-dia", "", "-1:00", "24:30"])
def test_hora_invalida(text):
    with pytest.raises(ProgramError, match="Hora inválida"):
        service.hour(text)


def test_grade_do_dia(clock):
    program("Manhã", "09:00", "12:00", ("segunda_a_sexta",))
    program("Tarde", "12:00", "14:00")
    program("Só sábado", "09:00", "12:00", ("sabado",))
    program("Madrugada", "22:00", "02:00")
    geral = program("Ao vivo", is_default=True)
    for hour, expected in (("08:59", ("Ao vivo", "padrao")), ("09:00", ("Manhã", "grade")), ("11:59", ("Manhã", "grade")),
                           ("12:00", ("Tarde", "grade")), ("14:00", ("Ao vivo", "padrao")), ("23:00", ("Madrugada", "grade")),
                           ("01:30", ("Madrugada", "grade")), ("02:00", ("Ao vivo", "padrao"))):
        clock.at(hour)
        assert names(service.current()) == expected, hour
    clock.at("09:30", days=4)
    assert names(service.current()) == ("Só sábado", "grade")
    clock.at("10:00")
    assert [(row["nome"], row["passou"], row["atual"]) for row in service.schedule()] == [
        ("Madrugada", True, False), ("Manhã", False, True), ("Tarde", False, False), ("Madrugada", False, False)][1:]
    clock.at("01:00")  # o que começou ontem ainda está no ar
    assert [(row["nome"], row["atual"]) for row in service.schedule()][0] == ("Madrugada", True)
    service.save(geral.id, {"active": False})
    clock.at("15:00")
    assert names(service.current()) == (None, "nenhum")
    start, following = service.next_start(clock())
    assert (f"{start:%d %H:%M}", following.name) == ("15 22:00", "Madrugada")


def test_dois_no_mesmo_horario_vale_o_que_comecou_por_ultimo(clock):
    program("Longo", "08:00", "18:00")
    short = program("Curto", "09:00", "11:00")
    assert names(service.current()) == ("Curto", "grade") and service.overlaps(short) == ["Longo"]
    clock.at("11:00")
    assert names(service.current()) == ("Longo", "grade")


@pytest.mark.parametrize(("slots", "text"), [
    ([(("segunda_a_sexta",), "9h", "12h"), (("sabado",), "10h", "12h")], "seg a sex 09:00–12:00; sáb 10:00–12:00"),
    ([(("todos",), "0:00", "24:00")], "todos os dias 00:00–00:00"), ([(("terca", "quinta"), "9h", "10h")], "ter, qui 09:00–10:00")])
def test_horarios_para_ler(env, slots, text):
    assert service.slots_text(Program(slots=[service.slot(*slot) for slot in slots])) == text


def test_dia_inteiro_vale_o_dia_todo(clock):
    program("Sem parar", "00:00", "24:00")
    for hour in ("00:00", "13:00", "23:59"):
        clock.at(hour)
        assert names(service.current()) == ("Sem parar", "grade")


def test_cadastro(clock):
    first = program("Manhã", "09:00", "12:00", is_default=True)
    second = program("Tarde", is_default=True)
    assert not service.get(first.id).is_default and service.get(second.id).is_default  # só um é o padrão
    with pytest.raises(ProgramError, match="Já existe um programa"):
        program("MANHÃ")
    with pytest.raises(ProgramError, match="Diga o nome"):
        service.save(None, {"presenter": "Ana"})
    with pytest.raises(ProgramError, match="mesma hora"):
        service.slot(("todos",), "09:00", "9h")
    assert service.find("manha").id == first.id and service.find(str(second.id)).id == second.id
    with pytest.raises(ProgramError, match="Programas: 'Manhã', 'Tarde'"):
        service.find("Noite")


# -------------------------------------------------------------- começar e encerrar
def test_comecado_a_mao_vale_ate_o_proximo_da_grade(clock):
    program("Tarde", "12:00", "14:00")
    special = program("Especial")
    service.begin(special)
    assert names(service.current()) == ("Especial", "manual") and f"{service.current().end:%H:%M}" == "12:00"
    clock.at("12:00")
    assert names(service.current()) == ("Tarde", "grade")


def test_esticar_o_programa(clock):
    program("Tarde", "12:00", "14:00")
    morning = program("Manhã", "09:00", "12:00")
    service.begin(morning, until=clock().replace(hour=12, minute=30))
    showing = service.current()
    assert (f"{showing.start:%H:%M}", f"{showing.end:%H:%M}") == ("09:00", "12:30")
    assert showing.progress(clock()) == 29  # 60 de 210 minutos
    clock.at("12:10")
    assert names(service.current()) == ("Manhã", "manual")
    clock.at("12:30")
    assert names(service.current()) == ("Tarde", "grade")


def test_encerrar(clock):
    morning = program("Manhã", "09:00", "12:00")
    geral, special = program("Ao vivo", is_default=True), program("Especial")
    service.begin(special)
    assert service.if_finished().id == morning.id and names(service.finish()) == ("Manhã", "grade")
    assert service.if_finished().id == geral.id and names(service.finish()) == ("Ao vivo", "manual")
    clock.at("09:30", days=1)  # encerrado hoje; amanhã a grade vale de novo
    assert names(service.current()) == ("Manhã", "grade")
    service.save(geral.id, {"is_default": False})
    assert names(service.finish()) == (None, "manual")
    service.remove(special.id)
    clock.at("09:30", days=2)
    assert names(service.current()) == ("Manhã", "grade")


def test_programa_da_mao_apagado_ou_relogio_para_tras(clock):
    special = program("Especial")
    service.begin(special)
    clock.at("08:00")
    assert names(service.current()) == (None, "nenhum")
    clock.at("10:00")
    service.save(special.id, {"active": False})
    assert names(service.current()) == (None, "nenhum")


def test_edicao_conta_uma_vez_por_dia(clock):
    night = program("Noite", "22:00", "02:00", edition=142)
    for hour, days, expected in (("22:00", 0, 142), ("23:00", 0, 142), ("01:00", 1, 142), ("22:00", 1, 143), ("22:05", 1, 143)):
        clock.at(hour, days)
        service.count_edition(service.current())
        assert service.get(night.id).edition == expected, (hour, days)
    service.save(night.id, {"edition": 10})  # o número informado vale para a próxima vez
    service.count_edition(service.current())
    assert service.get(night.id).edition == 10


# ------------------------------------------------------------------ troca de tela
@pytest.fixture
def sim(simulator):
    return simulator.sim


@pytest.fixture
async def director(services, sim, clock):
    """Dois programas com tela própria e a troca sozinha ligada. As voltas ficam na mão do teste."""
    next(task for task in services._tasks._tasks if task.get_name() == "programas").cancel()
    services.director._looking = asyncio.Lock()
    for name in ("TELA MANHÃ", "TELA TARDE"):
        sim.add_scene(name)
    await services.obs.refresh()
    program("Manhã", "09:00", "12:00", scene_name="TELA MANHÃ", scene_uuid=sim.scene("TELA MANHÃ").uuid)
    program("Tarde", "12:00", "14:00", scene_name="TELA TARDE", scene_uuid=sim.scene("TELA TARDE").uuid)
    settings_store.save(KEY_PROGRAMS, ProgramsConfig(troca_automatica=True, transicao=TransitionConfig(tipo="fade", duracao_ms=60)))
    clock.at("08:00")
    services.engine.turn_on(SYSTEM_PRINCIPAL)
    await services.director.look()
    return services.director


async def test_troca_sozinha_no_horario(services, sim, clock, director):
    await director.look()
    assert sim.on_screen == "CAM FRENTE"
    for hour, scene in (("09:00", "TELA MANHÃ"), ("12:00", "TELA TARDE"), ("14:00", "CAM FRENTE")):
        clock.at(hour)
        await director.look()
        await services.obs.refresh()
        assert sim.on_screen == scene, hour
        assert services.engine.mode == Mode.LIGADO  # a troca do sistema não conta como mexida de alguém
        assert "Áudio da mesa" in sim.sounding(sim.frame) and all("Áudio da mesa" in heard for heard in sim.sound_log[1:])
    assert sim.transition == "Cortar"  # a do operador volta
    with db_session() as session:
        assert session.query(AuditLog).filter_by(action="troca_de_programa", source="automacao").count() == 3


async def test_desligada_so_muda_os_dados(services, sim, clock, director):
    settings_store.save(KEY_PROGRAMS, ProgramsConfig(troca_automatica=False))
    clock.at("09:00")
    await director.look()
    assert sim.on_screen == "CAM FRENTE" and service.applied() == service.find("Manhã").id and not service.pending()


@pytest.mark.parametrize("obstacle", ["cena de alguém", "modo pausado", "modo desligado", "inserção"])
async def test_nunca_por_cima_de_alguem(services, sim, simulator, clock, director, obstacle):
    engine = services.engine
    if obstacle == "cena de alguém":
        sim.add_scene("ENTREVISTA")
        simulator.run(lambda: sim.cut(sim.scene("ENTREVISTA").uuid))
        await eventually(lambda: services.obs.state.program.name == "ENTREVISTA" and sim.running is None)
        engine.turn_on(SYSTEM_PRINCIPAL)
    elif obstacle == "inserção":
        gate = engine.airing.sleep = Gate()
        sponsors.create_sponsor({"name": "Padaria Exemplo", "material_type": "card"})
        engine.insert_sponsor_now()
        await eventually(lambda: gate.waiting)
    else:
        engine._set_mode(Mode.PAUSADO_MANUAL if obstacle == "modo pausado" else Mode.DESLIGADO, "")
    shown = sim.on_screen
    clock.at("09:00")
    await director.look()
    assert sim.on_screen == shown and director.waiting and service.pending() == "auto"
    # liberado o caminho, ela entra
    if obstacle == "cena de alguém":
        simulator.run(lambda: sim.cut(sim.scene("CAM LADO").uuid))
        await eventually(lambda: services.obs.state.program.name == "CAM LADO" and sim.running is None)
    elif obstacle == "inserção":
        gate.release()
        await eventually(lambda: engine.current is None and not engine.busy)
    engine.turn_on(SYSTEM_PRINCIPAL)
    await director.look()
    assert sim.on_screen == "TELA MANHÃ" and not service.pending() and not director.waiting


async def test_pedido_de_alguem_vale_com_tudo_desligado(services, sim, clock, director):
    settings_store.save(KEY_PROGRAMS, ProgramsConfig())
    services.engine.turn_off(SYSTEM_PRINCIPAL)
    afternoon = service.find("Tarde")
    service.begin(afternoon)
    assert await director.start(afternoon, switch=True) == "No ar: TELA TARDE."
    assert await director.start(service.finish().program, switch=True) == "No ar: CAM FRENTE."
    service.begin(afternoon)
    assert await director.start(afternoon, switch=False) == "" and sim.on_screen == "CAM FRENTE"
    assert service.applied() == afternoon.id


async def test_troca_recusada_pelo_obs_continua_de_pe(services, sim, clock, director):
    """O programa já vale: a resposta diz por que a tela não entrou, e a próxima volta tenta de novo."""
    afternoon = service.find("Tarde")
    service.begin(afternoon)
    sim.fail["SetCurrentPreviewScene"] = sim.fail["SetCurrentProgramScene"] = 702
    said = await director.start(afternoon, switch=True)
    assert said.startswith("A tela dele entra assim que der: ") and ".." not in said and service.pending() == "pedido"
    assert service.current().program.id == afternoon.id and sim.on_screen == "CAM FRENTE"
    sim.fail.clear()
    await director.look()
    assert sim.on_screen == "TELA TARDE" and not service.pending() and not director.waiting


async def test_cena_do_programa_que_sumiu(services, sim, simulator, clock, director):
    simulator.run(lambda: sim.r_RemoveScene({"sceneName": "TELA MANHÃ"}))
    await services.obs.refresh()
    clock.at("09:00")
    await director.look()
    assert "a cena 'TELA MANHÃ' não está no OBS" in director.waiting and sim.on_screen == "CAM FRENTE"
    sim.add_scene("TELA MANHÃ")  # refeita com o mesmo nome, serve
    await services.obs.refresh()
    await director.look()
    assert sim.on_screen == "TELA MANHÃ"


async def test_mexer_no_cadastro_nao_troca_a_cena(services, sim, clock, director):
    clock.at("10:00")
    await director.look()
    assert sim.on_screen == "TELA MANHÃ"
    looking = []

    def earlier() -> Program:
        looking.append(asyncio.create_task(director.look()))  # a volta do vigia cai bem no meio da mudança
        return service.save(service.find("Tarde").id, {"slots": [service.slot(("todos",), "09:30", "14:00")]})

    changed, other_now = await director.edit(earlier)
    assert other_now and changed.name == "Tarde"
    await looking[0]
    await director.look()
    assert sim.on_screen == "TELA MANHÃ" and service.applied() == changed.id
    assert (await director.edit(lambda: None)) == (None, False)


# --------------------------------------------------------- inserções e patrocinadores
@pytest.fixture
def engine(services, clock):
    """Agendador na mão do teste, com o mesmo relógio dos programas."""
    engine = services.engine
    engine._loop_task.cancel()
    engine.now, engine._last_tick = clock, None
    engine.airing.sleep = Gate()
    engine.airing.sleep.release()
    configure(patrocinador_ativo=True, intervalo_minimo_entre_insercoes_s=0)
    return engine


def shown() -> list[tuple[str, str, str]]:
    with db_session() as session:
        return [(row.sponsor_name, row.program_name, row.result) for row in session.query(DisplayLog).order_by(DisplayLog.id)]


async def passing(engine, clock, minutes: float) -> None:
    clock.now += timedelta(minutes=minutes)
    await engine.tick()
    await eventually(lambda: engine.current is None and not engine.busy)


async def test_insercao_sai_da_tela_do_programa_e_volta_para_ela(services, sim, simulator, engine):
    scene = sim.add_scene("TELA")
    sim.add_input("Webcam da tela", "dshow_input", scene)
    program("Manhã", "09:00", "12:00", scene_name="TELA", scene_uuid=scene.uuid)
    await services.obs.refresh()
    simulator.run(lambda: sim.cut(scene.uuid))
    await eventually(lambda: services.obs.state.program.name == "TELA" and sim.running is None)
    sponsors.create_sponsor({"name": "Padaria Exemplo", "material_type": "card"})
    engine.insert_sponsor_now()
    await eventually(lambda: engine.current is None and not engine.busy)
    assert shown() == [("Padaria Exemplo", "Manhã", "exibido")] and sim.on_screen == "TELA"
    assert "PATROCINIO CARD" in sim.picture_log


async def test_comprovante_guarda_o_programa_de_quando_entrou(services, sim, engine, clock):
    program("Manhã", "09:00", "12:00")
    program("Tarde", "12:00", "14:00")
    sponsors.create_sponsor({"name": "Padaria Exemplo", "material_type": "card"})
    engine.airing.sleep = Gate()
    clock.at("11:59")
    engine.insert_sponsor_now()
    await eventually(lambda: sim.on_screen == "PATROCINIO CARD")
    clock.at("12:01")
    engine.airing.sleep.release()
    await eventually(lambda: engine.current is None and not engine.busy)
    assert shown() == [("Padaria Exemplo", "Manhã", "exibido")]


async def test_patrocinador_so_no_programa_dele(services, engine, clock):
    morning = program("Manhã", "09:00", "12:00")
    program("Tarde", "12:00", "14:00")
    sponsors.create_sponsor({"name": "Só de manhã", "material_type": "card", "program_ids": [morning.id]})
    sponsors.create_sponsor({"name": "Só no card", "material_type": "card", "on_full": False})
    assert sponsors.next_in_rotation(now=clock()).name == "Só de manhã"
    clock.at("12:30")
    assert sponsors.next_in_rotation(now=clock()) is None and sponsors.rotation_is_empty_on_purpose(clock())
    engine.turn_on(SYSTEM_PRINCIPAL)
    await passing(engine, clock, 7)
    await passing(engine, clock, 3)
    assert shown() == []  # é escolha da rádio: não vira aviso de defeito


async def test_programa_sem_insercoes(services, engine, clock):
    program("Entrevista", "09:00", "12:00", sponsors=False, news=False)
    sponsors.create_sponsor({"name": "Padaria Exemplo", "material_type": "card"})
    engine.turn_on(SYSTEM_PRINCIPAL)
    for hour in ("10:07", "11:57", "12:00"):
        clock.at(hour)
        await passing(engine, clock, 0)
    assert shown() == []
    await passing(engine, clock, 7)
    assert shown() == [("Padaria Exemplo", "", "exibido")]


async def test_patrocinador_de_tantos_em_tantos_minutos(services, engine, clock, monkeypatch):
    """"Põe o X em tela cheia a cada 15 minutos, mas só neste programa": conta desde o começo dele, fora do rodízio."""
    monkeypatch.setattr("app.sponsors.service.now_utc", lambda: clock().astimezone(UTC))
    morning = program("Manhã", "10:00", "12:00")
    sponsors.create_sponsor({"name": "Mercado Exemplo", "material_type": "card", "program_ids": [morning.id], "gap_min": 15})
    clock.at("09:50")
    engine.turn_on(SYSTEM_PRINCIPAL)
    times = []
    for _minute in range(60):
        before = len(shown())
        await passing(engine, clock, 1)
        if len(shown()) > before:
            times.append(f"{clock():%H:%M}")
    assert times == ["10:15", "10:30", "10:45"]
    assert {row for row in shown()} == {("Mercado Exemplo", "Manhã", "exibido")}


def test_onde_o_patrocinador_aparece(clock):
    morning = program("Manhã", "09:00", "12:00")
    for name, fields in (("Grande", {"level": "master"}), ("Pequeno", {}), ("Escondido", {"on_card": False}),
                         ("De outro", {"program_ids": [program("Tarde").id]}), ("Vencido", {"valid_until": "2020-01-01"})):
        sponsors.create_sponsor({"name": name, "material_type": "card", **fields})
    assert [s.name for s in live.card_sponsors(morning)] == ["Grande", "Pequeno"]
    assert [s.name for s in live.card_sponsors(None)] == ["Grande", "Pequeno"]
    with pytest.raises(sponsors.SponsorError, match="Programa que não existe"):
        sponsors.create_sponsor({"name": "X", "program_ids": [99]})
    with pytest.raises(sponsors.SponsorError, match="1 a 1440"):
        sponsors.create_sponsor({"name": "X", "gap_min": 5000})


def test_cadastro_de_patrocinador_repetido_ou_sem_lugar(clock):
    """O agente repete o pedido quando a resposta demora: o rodízio não pode ficar com dois iguais."""
    first = sponsors.create_sponsor({"name": "Ótica Exemplo"})
    with pytest.raises(sponsors.SponsorError, match=rf"Já existe o patrocinador 'Ótica Exemplo' \(id {first.id}\)"):
        sponsors.create_sponsor({"name": " otica  exemplo "})
    other = sponsors.create_sponsor({"name": "Mercado Exemplo"})
    with pytest.raises(sponsors.SponsorError, match="Já existe"):
        sponsors.update_sponsor(other.id, {"name": "ÓTICA EXEMPLO"})
    assert sponsors.update_sponsor(first.id, {"name": "ÓTICA EXEMPLO"}).name == "ÓTICA EXEMPLO"
    with pytest.raises(sponsors.SponsorError, match="Escolha onde"):
        sponsors.update_sponsor(other.id, {"on_card": False, "on_full": False})
    assert len(sponsors.list_sponsors()) == 2


def test_apagar_programa_nao_espalha_o_patrocinador_dele(clock):
    morning, afternoon = program("Manhã"), program("Tarde")
    both = sponsors.create_sponsor({"name": "Dos dois", "program_ids": [morning.id, afternoon.id]})
    only = sponsors.create_sponsor({"name": "Só dela", "program_ids": [morning.id]})
    with pytest.raises(ProgramError, match="Só dela"):
        service.remove(morning.id)
    sponsors.update_sponsor(only.id, {"program_ids": [afternoon.id]})
    service.remove(morning.id)
    assert sponsors.get_sponsor(both.id).program_ids == [afternoon.id] and service.get(morning.id) is None


# ------------------------------------------------------------------------- listas
def test_itens_seguem_as_datas_da_entidade(clock):
    fair = program("Feira")
    day = TUESDAY
    items.save([
        (None, {"program_id": fair.id, "list_name": "Entidades", "title": "Entidade A", "contact": "(66) 3000-0000",
                "starts_on": day, "ends_on": day + timedelta(days=6)}),
        (None, {"program_id": fair.id, "list_name": "Entidades", "title": "Entidade B", "starts_on": day + timedelta(days=7)}),
        (None, {"program_id": fair.id, "list_name": "Produtos", "title": "Bolsa", "group": "Entidade A", "price": "R$ 25,00",
                "highlight": True}),
        (None, {"program_id": fair.id, "list_name": "Produtos", "title": "Vela", "group": "ENTIDADE B"}),
        (None, {"list_name": "avisos", "title": "Para todos"}),
    ])
    screen = screens.create("T", html="<p>", program_id=fair.id)

    def lists() -> dict:
        class Services:
            song = song.SongWatcher()
            weather = weather.WeatherWatcher()

        return live.data(Services, screen)

    data = lists()
    assert {name: [row["titulo"] for row in rows] for name, rows in data["listas"].items()} == {
        "entidades": ["Entidade A"], "produtos": ["Bolsa"], "avisos": ["Para todos"]}
    assert [row["titulo"] for row in data["proximos"]["entidades"]] == ["Entidade B"]
    bag = data["listas"]["produtos"][0]
    assert (bag["contato"], bag["periodo"]) == ("(66) 3000-0000", "15 a 21/09")
    assert bag["qr"].startswith("/qr?d=https%3A%2F%2Fwa.me%2F556630000000")
    clock.at("00:10", days=7)  # na semana seguinte a tela troca sozinha
    assert [row["titulo"] for row in lists()["listas"]["produtos"]] == ["Vela"]


async def test_o_produto_leva_o_que_e_da_entidade(services, clock):
    """No cartão do produto aparecem o nome, a frase, a foto e o contato de quem o faz."""
    picture = picture_art("Fachada")
    items.save([(None, {"list_name": "entidades", "title": "Casa Exemplo", "subtitle": "Artesanato", "image_id": picture,
                        "contact": "(66) 90000-0000"}),
                (None, {"list_name": "produtos", "title": "Tapete", "group": "casa exemplo", "price": "R$ 80"}),
                (None, {"list_name": "produtos", "title": "Mel", "contact": "@mel.exemplo"})])
    shown = live.data(services, screens.create("T", html="<p>"))["listas"]["produtos"]
    assert [(i["titulo"], i["grupo_subtitulo"], i["grupo_imagem"], i["contato"], i["zap"]) for i in shown] == [
        ("Tapete", "Artesanato", f"/midia/{picture}", "(66) 90000-0000", True), ("Mel", "", "", "@mel.exemplo", False)]


def test_gravar_itens_e_tudo_ou_nada(clock):
    with pytest.raises(ProgramError, match="2º item precisa"):
        items.save([(None, {"list_name": "avisos", "title": "Um"}), (None, {"list_name": "avisos"})])
    with pytest.raises(ProgramError, match="data final"):
        items.save([(None, {"list_name": "avisos", "title": "Um", "starts_on": TUESDAY, "ends_on": TUESDAY - timedelta(1)})])
    with pytest.raises(ProgramError, match="item 7 não existe"):
        items.save([(None, {"list_name": "avisos", "title": "Um"}), (7, {"title": "x"})])
    assert items.list_items() == []
    first = items.save([(None, {"list_name": "Avisos do dia", "title": "Um"})])[0]
    again = items.save([(None, {"list_name": "avisos do dia", "title": "um", "text": "novo"})])[0]  # o agente repetiu o pedido
    assert again.id == first.id and [(i.title, i.text, i.list_name) for i in items.list_items()] == [("um", "novo", "avisos_do_dia")]
    assert items.remove([first.id]) == ["um"] and items.list_items() == []


async def test_cada_lista_tem_os_proprios_campos(services, clock):
    """Um programa novo traz dados que ninguém previu, e eles não podem depender de uma mudança no sistema."""
    before = picture_art("Antes")
    dog = items.save([(None, {"list_name": "Animais para adoção", "title": "Rex", "extra": {
        "Idade": "2 anos", "porte": "médio", "castrado": False, "Foto 2": f"arte:{before}", "peso": 12.5}})])[0]
    items.save([(dog.id, {"extra": {"idade": "3 anos", "porte": ""}})])  # só o informado muda, e vazio apaga
    row = live.data(services, screens.create("T", html="<p>"))["listas"]["animais_para_adocao"][0]
    assert (row["titulo"], row["idade"], row["castrado"], row["peso"]) == ("Rex", "3 anos", False, 12.5)
    assert row["foto_2"] == f"/midia/{before}" and "porte" not in row
    assert ops.items_list(items.list_items())[0]["campos"]["foto_2"] == f"arte:{before}"
    with pytest.raises(ops.OpError, match="o item 'Rex'"):  # a foto de um campo também está em uso
        ops.unused_art(before)
    for bad, message in (({"titulo": "x"}, "campo do sistema"), ({"QR": "x"}, "campo do sistema"), ({"2x": "x"}, "por uma letra"),
                         ({"cores": ["a"]}, "um texto, um número"), ({"historia": "x" * 2001}, "até 2000 letras"),
                         ({f"c{n}": "x" for n in range(31)}, "até 30 campos")):
        with pytest.raises(ProgramError, match=message):
            items.save([(dog.id, {"title": "Outro", "extra": bad})])
    assert items.get(dog.id).title == "Rex" and items.get(dog.id).extra["idade"] == "3 anos"


@pytest.mark.parametrize(("contact", "link"), [
    ("(66) 3000-0000", "https://wa.me/556630000000"), ("+55 66 90000-0000", "https://wa.me/5566900000000"),
    ("exemplo.com.br/loja", "https://exemplo.com.br/loja"), ("https://exemplo.com.br", "https://exemplo.com.br"),
    ("javascript:alert(1)", ""), ("@perfil", ""), ("fale com a gente", ""), ("", ""), ("190", "")])
def test_endereco_do_qr(contact, link):
    assert live.contact_link(contact) == link


# ------------------------------------------------------------------------- música
@pytest.mark.parametrize(("text", "expected"), [
    ("Artista - Música", Song("Música", "Artista")), ("Só o nome", Song("Só o nome")), ("  \n\n", None),
    ("Banda - Nome - Ao vivo", Song("Nome - Ao vivo", "Banda")),
    ('{"now": {"artist": "Banda", "title": "Nome &amp; tal"}}', Song("Nome & tal", "Banda")),
    ('{"icestats": {"source": {"title": "Banda - Nome", "listeners": 3}}}', Song("Nome", "Banda")),
    ("<Event><Song title='x'/><Artist>Banda</Artist><Title><![CDATA[Nome]]></Title></Event>", Song("Nome", "Banda")),
    ("<html><body>1,1,1,100,1,128,Banda - Nome</body></html>", Song("Nome", "Banda")), ("{quebrado", Song("{quebrado")),
])
def test_ler_a_musica(text, expected):
    assert song.parse(text) == expected


async def test_musica_do_arquivo(env, tmp_path):
    file, watcher = tmp_path / "tocando.txt", song.SongWatcher()
    settings_store.save(KEY_SONG, SongConfig(origem="arquivo", arquivo=str(file), ignorar=["vinheta"]))
    await watcher.look()
    assert "não consegui ler" in watcher.error and watcher.current() is None
    file.write_bytes("Banda Açaí - Canção".encode("cp1252"))  # programa antigo, sem UTF-8
    await watcher.look()
    playing = watcher.current()
    assert (playing.title, playing.artist, watcher.error) == ("Canção", "Banda Açaí", "")
    await watcher.look()
    assert watcher.current().since == playing.since  # a mesma música não recomeça
    file.write_text("VINHETA 03", encoding="utf-8")
    await watcher.look()
    assert watcher.current() is None
    with pytest.raises(SongError, match="precisa ser de texto"):
        song.read_file(str(tmp_path / ".env"))


async def test_musica_velha_some(env, monkeypatch):
    watcher = song.SongWatcher()
    settings_store.save(KEY_SONG, SongConfig(origem="manual", validade_min=5))
    watcher.tell(Song("Nome"))
    assert watcher.current().title == "Nome"
    later = now_utc() + timedelta(minutes=6)
    monkeypatch.setattr(song, "now_utc", lambda: later)
    assert watcher.current() is None


@pytest.fixture
def radio_server(monkeypatch):
    """Um servidor de áudio na internet. Guarda os pedidos que recebeu."""
    received: list[httpx.Request] = []

    async def resolve(host: str, _port: int) -> list[str]:
        return ["10.0.0.5"] if host == "interno" else ["2606:2800:220:1::1", "93.184.216.34"]

    def answer(request: httpx.Request) -> httpx.Response:
        received.append(request)
        if request.url.path == "/audio":
            title = b"StreamTitle='Banda - Nome';".ljust(32, b"\0")
            return httpx.Response(200, headers={"icy-metaint": "16", "content-type": "audio/mpeg"},
                                  content=b"\1" * 16 + b"\2" + title + b"\1" * 500)
        if request.url.path == "/mudo":
            return httpx.Response(200, headers={"content-type": "audio/mpeg"}, content=b"\1" * 50)
        if request.url.path == "/fora":
            return httpx.Response(302, headers={"location": "http://10.0.0.5/"})
        return httpx.Response(200, json={"icestats": {"source": {"title": "Banda - Página"}}})

    monkeypatch.setattr(song, "resolve_host", resolve)
    return httpx.MockTransport(answer), received


async def test_musica_do_servidor_de_audio(env, radio_server):
    transport, received = radio_server
    assert await song.read_address("https://radio.example.com/audio", local=False, transport=transport) == Song("Nome", "Banda")
    assert await song.read_address("https://radio.example.com/status-json.xsl", local=False, transport=transport) == \
        Song("Página", "Banda")
    # vai direto ao endereço que foi conferido, com o nome do site no pedido
    assert {(r.url.host, r.headers["host"], r.extensions["sni_hostname"]) for r in received} == {
        ("93.184.216.34", "radio.example.com", "radio.example.com")}
    for url, problem in (("https://radio.example.com/mudo", "não traz o nome"), ("https://radio.example.com/fora", "erro 302"),
                         ("http://interno/status", "rede interna"), ("ftp://radio.example.com", "http"),
                         ("https://a:b@radio.example.com", "sem usuário")):
        with pytest.raises(SongError, match=problem):
            await song.read_address(url, local=False, transport=transport)
    assert (await song.read_address("http://interno/status", local=True, transport=transport)).title == "Página"


def test_link_por_onde_outro_sistema_avisa(app_client):
    raw, stored = song.new_code()
    settings_store.save(KEY_SONG, SongConfig(origem="envio", codigo=stored))
    watcher = app_client.services.song

    def told() -> tuple[str, str] | None:
        return (watcher.current().title, watcher.current().artist) if watcher.current() else None

    link = f"/musica/{raw}"
    for send in (lambda: app_client.get(link, params={"titulo": "Nome", "artista": "Banda"}),
                 lambda: app_client.post(link, data={"title": "Nome", "artist": "Banda"}),
                 lambda: app_client.post(link, json={"song": {"title": "Nome", "artist": "Banda"}}),
                 lambda: app_client.post(link, content="Banda - Nome", headers={"content-type": "text/plain"}),
                 lambda: app_client.get(link, params={"texto": "Banda - Nome"})):
        watcher.tell(None)
        assert send().json() == {"ok": True, "titulo": "Nome", "artista": "Banda"} and told() == ("Nome", "Banda")
    assert app_client.get(link).json()["titulo"] is None and told() is None  # vazio: não está tocando música
    assert app_client.get("/musica/errado", params={"titulo": "X"}).status_code == 404 and told() is None
    settings_store.save(KEY_SONG, SongConfig(origem="manual", codigo=stored))
    assert app_client.get(link, params={"titulo": "X"}).status_code == 404


# -------------------------------------------------------------------------- tempo
def forecast(symbol: str = "partlycloudy_day", celsius: float = 29.4) -> dict:
    start = now_utc().replace(minute=0, second=0, microsecond=0)
    return {"properties": {"timeseries": [
        {"time": f"{start + timedelta(hours=hour):%Y-%m-%dT%H:%M:%SZ}", "data": {
            "instant": {"details": {"air_temperature": celsius}}, "next_1_hours": {"summary": {"symbol_code": symbol}}}}
        for hour in range(6)]}}


async def test_tempo(env, monkeypatch):
    received: list[httpx.Request] = []
    replies = [httpx.Response(200, json=forecast(), headers={"last-modified": "Tue, 15 Sep 2026 12:00:00 GMT"}),
               httpx.Response(304), httpx.Response(500)]

    def answer(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return replies[len(received) - 1]

    watcher = weather.WeatherWatcher(transport=httpx.MockTransport(answer))
    await watcher.look()
    assert not received and watcher.current() is None  # nasce desligado
    cfg = WeatherConfig(ligado=True, cidade="Cidade Exemplo", latitude=-10.12042, longitude=-50.509123)
    settings_store.save(KEY_WEATHER, cfg)
    await watcher.look()
    assert not received and "contato" in watcher.error  # sem contato o serviço não aceita: nem pergunta
    settings_store.save(KEY_WEATHER, cfg.model_copy(update={"contato": "radio.example.com"}))
    await watcher.look()
    request = received[0]
    assert "radio.example.com" in request.headers["user-agent"] and "if-modified-since" not in request.headers
    assert dict(request.url.params) == {"lat": "-10.1204", "lon": "-50.5091"}
    assert watcher.current() == {"cidade": "Cidade Exemplo", "temperatura": 29, "descricao": "sol com nuvens",
                                 "icone": "/icone/sol_nuvem.svg", "credito": weather.CREDIT}
    await watcher.look()
    assert len(received) == 1  # só de novo daqui a três horas
    watcher._next = now_utc()
    await watcher.look()
    assert received[1].headers["if-modified-since"] == "Tue, 15 Sep 2026 12:00:00 GMT" and watcher.current()["temperatura"] == 29
    watcher._next = now_utc()
    await watcher.look()
    assert "não respondeu" in watcher.error and watcher.current()  # com o que já tinha, continua mostrando
    settings_store.save(KEY_WEATHER, cfg.model_copy(update={"latitude": 1.0, "contato": "radio.example.com"}))
    assert watcher.current() is None  # mudou de cidade: o de antes não serve


@pytest.mark.parametrize(("symbol", "text", "icon"), [
    ("clearsky_day", "céu limpo", "sol"), ("clearsky_night", "céu limpo", "lua"), ("fair_night", "poucas nuvens", "lua_nuvem"),
    ("partlycloudy_night", "parcialmente nublado", "lua_nuvem"), ("lightrainshowersandthunder_day", "chuva com trovoadas", "trovoada"),
    ("rain", "chuva", "chuva"), ("cloudy", "nublado", "nuvem"), ("inventado", "", "")])
def test_ceu(symbol, text, icon):
    assert weather.sky(symbol) == (text, icon)
