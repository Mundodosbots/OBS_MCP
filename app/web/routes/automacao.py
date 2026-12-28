"""Automação: câmeras, cenas do sistema, horários e regras."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from app import control, ops, settings_store
from app.auth.permissions import Principal
from app.automation import scheduler
from app.obs import resolver
from app.obs.state import ObsState
from app.services import get_services
from app.settings_store import ROLE_LABELS, TRANSITION_LABELS, CameraRole, ObsRef
from app.timeutil import now_local
from app.web.actions import run_action
from app.web.deps import back_to, render, require

router = APIRouter()

ALLOWED = require("automacao_config")

NUMBERS = ("bloco_minutos", "noticia_offset_min", "patrocinador_offset_min", "limite_tentativa_min", "intervalo_tentativa_s",
           "preparacao_s", "intervalo_minimo_entre_insercoes_s", "noticia_duracao_s", "patrocinador_imagem_duracao_s",
           "patrocinador_video_max_s", "coleta_intervalo_min", "titulo_max_caracteres", "noticia_janela_horas",
           "limpeza_midia_dias", "retomar_pausa_manual_min")
SWITCHES = ("montar_sozinho", "noticia_ativa", "patrocinador_ativo", "patrocinador_sem_som", "esconder_cartao", "buscar_imagem_na_pagina",
            "retomar_apos_reinicio")
TEXTS = ("noticia_chamada", "noticia_imagem_padrao", "feed_reserva", "feed_reserva_categoria")


def _limits() -> dict[str, dict[str, Any]]:
    """Mínimo, máximo e passo de cada número, tirados do modelo: o formulário nem deixa digitar o que ele recusaria."""
    limits: dict[str, dict[str, Any]] = {}
    for name in NUMBERS:
        field = settings_store.AutomationConfig.model_fields[name]
        limits[name] = {"step": "0.5" if field.annotation is float else "1", "required": ""}
        for rule in field.metadata:
            limits[name] |= {"min": rule.ge} if hasattr(rule, "ge") else {"max": rule.le}
    return limits


def _window_choices(state: ObsState) -> list[str]:
    """Fontes que podem ser a imagem de uma câmera (as do próprio sistema não)."""
    return [s.name for s in state.sources if s.has_video and s.kind not in ("browser_source", "color_source_v3")]


def _key(ref: ObsRef) -> str:
    return ref.uuid or ref.nome


@router.get("/automacao")
async def automation_page(request: Request, _p: Principal = Depends(ALLOWED)) -> Response:
    state, roles, cfg = get_services().obs.state, settings_store.roles(), settings_store.automation()
    chosen = {scene.uuid: ref for ref in roles.cameras if (scene := resolver.scene_of(state, ref))}
    own = {role: resolver.system_scene(state, roles, role) for role in resolver.SYSTEM_ROLES}
    return render(
        request, "automacao.html", cfg=cfg, roles=roles, state=state, proximos=scheduler.upcoming(now_local(), cfg, count=6),
        cenas=[s for s in state.scenes if s not in own.values()], cameras=chosen, cenas_do_sistema=own,
        cameras_fora={_key(ref): ref for ref in roles.cameras if resolver.scene_of(state, ref) is None},
        camera_padrao=resolver.default_camera(state, roles), fontes=_window_choices(state), nomes=ROLE_LABELS,
        problemas=resolver.role_problems(state, roles), transicoes=TRANSITION_LABELS,
        ignorados=settings_store.problems(), limites=_limits())


@router.post("/automacao/cameras")
async def cameras_save(request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    form = await request.form()

    async def work(d: dict[str, str]) -> str:
        state, roles = await get_services().obs.fresh(), settings_store.roles()
        stored = {_key(ref): ref for ref in roles.cameras}

        def camera(key: str) -> CameraRole:
            scene = state.scene_by_uuid(key)
            if scene is None and key in stored:  # outra coleção de cenas aberta, por exemplo: continua guardada
                return stored[key]
            if scene is None:
                raise ops.OpError("Uma das cenas escolhidas não existe mais no OBS. Confira a lista de novo.")
            name = d.get(f"janela_{key}", "")
            source = state.source_by_name(name)
            return CameraRole(uuid=scene.uuid, nome=scene.name, janela=ObsRef(uuid=source.uuid if source else "", nome=name))

        chosen, default = [camera(key) for key in form.getlist("cameras")], d.get("camera_padrao", "")
        if not chosen:
            raise ops.OpError("Marque pelo menos uma câmera.")
        if default and default not in form.getlist("cameras"):
            raise ops.OpError(f"A câmera padrão precisa ser uma das marcadas: marque '{camera(default).nome}' também.")
        roles.cameras = chosen
        roles.camera_padrao = ObsRef(uuid=camera(default).uuid, nome=camera(default).nome) if default else ObsRef()
        settings_store.save(settings_store.KEY_ROLES, roles, changed=("cameras", "camera_padrao"))
        settings_store.set_raw(settings_store.KEY_SOUND_CHECK, None)  # as câmeras são outras: o som precisa de nova medição
        return f"Câmeras salvas: {', '.join(camera.nome for camera in roles.cameras)}."

    return await run_action(request, principal, "escolher_cameras", work, back="/automacao", form=form)


@router.post("/automacao/preparar-cenas")
async def scenes_prepare(request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    return await run_action(request, principal, "preparar_cenas", lambda _d: control.prepare_scenes(get_services()),
                            back=back_to(request, "/automacao"))


@router.post("/automacao/config")
async def rules_save(request: Request, principal: Principal = Depends(ALLOWED)) -> Response:
    def work(d: dict[str, str]) -> str:
        changes: dict[str, Any] = {name: d[name].strip().replace(",", ".") for name in NUMBERS if d.get(name, "").strip()}
        changes |= {name: d[name].strip() for name in TEXTS if name in d}
        changes |= {name: d.get(name) == "1" for name in SWITCHES}
        for name in ("transicao_entrada", "transicao_saida"):
            parts = {part: d[f"{name}_{part}"] for part in ("tipo", "duracao_ms") if d.get(f"{name}_{part}")}
            if parts:
                changes[name] = parts
        if feeds := [line.strip() for line in d.get("feeds", "").splitlines() if line.strip()]:
            changes["feeds"] = feeds
        ops.configure_automation(changes)
        return "Regras da automação salvas."

    return await run_action(request, principal, "configurar_automacao", work, back="/automacao")
