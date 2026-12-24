"""O que o agente pode fazer no OBS: o que fica escondido e o que só roda depois do "sim" do usuário.

A lista vale para o obs-mcp 0.2.0. Ao trocar de versão, tests/test_servidor.py falha até alguém rever isto aqui.
"""

BASE_TOOL_COUNT = 148

# Mostram ou trocam a chave da transmissão, ou gravam arquivo em qualquer pasta do PC.
HIDDEN = {
    "get_stream_service_settings", "set_stream_service_settings",
    "get_output_settings", "set_output_settings",
    "get_profile_parameter", "set_profile_parameter",
    "get_persistent_data", "set_persistent_data",
    "call_vendor_request",  # plugins de multi-transmissão devolvem as chaves por aqui
    "save_source_screenshot", "set_record_directory",
    "get_source_screenshot",  # trocada pela ver_imagem, que devolve uma imagem de verdade
}

# nome da ferramenta -> pergunta feita ao usuário ("Confirma ...?")
CONFIRM = {
    "start_stream": "COMEÇAR a transmissão ao vivo",
    "stop_stream": "PARAR a transmissão ao vivo",
    "toggle_stream": "LIGAR ou DESLIGAR a transmissão ao vivo",
    "start_output": "ligar a saída {output_name}",
    "stop_output": "desligar a saída {output_name} (pode ser a transmissão ao vivo)",
    "toggle_output": "ligar ou desligar a saída {output_name} (pode ser a transmissão ao vivo)",
    "start_record": "COMEÇAR a gravação",
    "stop_record": "PARAR a gravação",
    "toggle_record": "LIGAR ou DESLIGAR a gravação",
    "trigger_hotkey_by_name": "disparar o atalho {hotkey_name}",
    "trigger_hotkey_by_key_sequence": "disparar o atalho da tecla {key_id}",
    "remove_scene": "APAGAR a cena {scene_name}",
    "remove_input": "APAGAR a fonte {input_name} de todas as cenas",
    "remove_scene_item": "tirar o item {scene_item_id} da cena {scene_name}",
    "remove_source_filter": "apagar o filtro {filter_name} de {source_name}",
    "remove_profile": "APAGAR o perfil {name}",
    "set_current_profile": "trocar para o perfil {name}",
    "create_profile": "criar o perfil {name} e trocar para ele",
    "set_current_scene_collection": "trocar para a coleção de cenas {name} (muda tudo o que está no ar)",
    "create_scene_collection": "criar a coleção de cenas {name} e trocar para ela (muda tudo o que está no ar)",
    "set_video_settings": "mudar a resolução ou os quadros por segundo do OBS",
}
