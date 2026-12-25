"""Pedidos do OBS que ninguém faz por aqui, e os que só rodam depois do "sim" de uma pessoa."""

from __future__ import annotations

from app.obs.client import ObsError

# Mostram ou trocam a chave da transmissão, ou gravam arquivo em qualquer pasta do PC.
FORBIDDEN = {
    "GetStreamServiceSettings", "SetStreamServiceSettings",
    "GetOutputSettings", "SetOutputSettings",
    "GetProfileParameter", "SetProfileParameter",
    "GetPersistentData", "SetPersistentData",
    "CallVendorRequest",  # plugins de multi-transmissão devolvem as chaves por aqui
    "SaveSourceScreenshot", "SetRecordDirectory",
}

# Pedido → pergunta feita ao usuário ("Confirma ...?")
HIGH_IMPACT = {
    "StartStream": "COMEÇAR a transmissão ao vivo",
    "StopStream": "PARAR a transmissão ao vivo",
    "ToggleStream": "LIGAR ou DESLIGAR a transmissão ao vivo",
    "StartOutput": "ligar uma saída do OBS",
    "StopOutput": "desligar uma saída do OBS (pode ser a transmissão ao vivo)",
    "ToggleOutput": "ligar ou desligar uma saída do OBS (pode ser a transmissão ao vivo)",
    "StartRecord": "COMEÇAR a gravação",
    "StopRecord": "PARAR a gravação",
    "ToggleRecord": "LIGAR ou DESLIGAR a gravação",
    "TriggerHotkeyByName": "disparar um atalho do OBS",
    "TriggerHotkeyByKeySequence": "disparar um atalho de teclado do OBS",
    "RemoveSceneItem": "tirar uma fonte de uma cena",
    "RemoveSourceFilter": "apagar um filtro",
    "RemoveProfile": "APAGAR um perfil",
    "SetCurrentProfile": "trocar de perfil (muda as configurações da transmissão)",
    "CreateProfile": "criar um perfil e trocar para ele",
    "SetCurrentSceneCollection": "trocar a coleção de cenas (muda tudo o que está no ar)",
    "CreateSceneCollection": "criar uma coleção de cenas e trocar para ela (muda tudo o que está no ar)",
    "SetVideoSettings": "mudar a resolução ou os quadros por segundo do OBS",
}


# Pedido → ferramenta que faz a mesma coisa com mais cuidado (as de apagar recusam o que está no ar)
INSTEAD = {"GetSourceScreenshot": "capturar_imagem", "RemoveScene": "remover_cena", "RemoveInput": "remover_fonte"}


def check_allowed(request: str) -> None:
    if request in FORBIDDEN:
        raise ObsError(f"{request} não é permitido por aqui: mexe na chave da transmissão ou grava arquivo no PC. "
                       "Faça direto no OBS.")
    if request in INSTEAD:
        raise ObsError(f"Para isso use {INSTEAD[request]}.")


def is_read_only(request: str) -> bool:
    return request.startswith("Get")
