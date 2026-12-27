"""Configuracao compartilhada do estudio (leitura de .env e caminhos)."""

from __future__ import annotations

import os
from pathlib import Path

RAIZ = Path(__file__).resolve().parent
PASTA_TEMPLATES = RAIZ / "workflows_api" / "templates"
PASTA_PERSONAGENS = RAIZ / "personagens"
PASTA_CLIPES = RAIZ / "clipes"
PASTA_MUSICAS = RAIZ / "musicas"
PASTA_NARRACAO = RAIZ / "audio_narracao"
PASTA_FINAL = RAIZ / "final"
PASTA_TEMP = RAIZ / "temp"

PASTAS = (
    PASTA_PERSONAGENS,
    PASTA_CLIPES,
    PASTA_MUSICAS,
    PASTA_NARRACAO,
    PASTA_FINAL,
    PASTA_TEMP,
)

PADROES = {
    "COMFYUI_URL": "http://127.0.0.1:8188",
    "LARGURA": "1080",
    "ALTURA": "1920",
    "FPS": "30",
    "LARGURA_GEN": "720",
    "ALTURA_GEN": "1280",
    "WAN_LARGURA": "480",
    "WAN_ALTURA": "832",
    "WAN_MAX_FRAMES": "97",
    "COMFYUI_WS": "1",
    "COMFYUI_TIMEOUT": "900",
}


def garantir_pastas() -> None:
    for pasta in PASTAS:
        pasta.mkdir(parents=True, exist_ok=True)


def carregar_env(caminho: Path | None = None) -> dict[str, str]:
    """Le o .env do estudio e devolve a configuracao efetiva.

    Variaveis ja presentes no ambiente tem prioridade sobre o arquivo.
    """
    valores = dict(PADROES)
    arquivo = caminho or (RAIZ / ".env")

    if arquivo.is_file():
        for linha in arquivo.read_text(encoding="utf-8").splitlines():
            linha = linha.strip()
            if not linha or linha.startswith("#") or "=" not in linha:
                continue
            chave, _, valor = linha.partition("=")
            valores[chave.strip()] = valor.strip().strip("'\"")

    for chave in valores:
        if os.environ.get(chave):
            valores[chave] = os.environ[chave]

    return valores


def config_geracao(cfg: dict[str, str]) -> dict[str, int]:
    """Resolucoes usadas na geracao (menores que a saida para caber na GPU)."""
    return {
        "largura": int(cfg.get("LARGURA_GEN", PADROES["LARGURA_GEN"])),
        "altura": int(cfg.get("ALTURA_GEN", PADROES["ALTURA_GEN"])),
        "wan_largura": int(cfg.get("WAN_LARGURA", PADROES["WAN_LARGURA"])),
        "wan_altura": int(cfg.get("WAN_ALTURA", PADROES["WAN_ALTURA"])),
        "wan_max_frames": int(cfg.get("WAN_MAX_FRAMES", PADROES["WAN_MAX_FRAMES"])),
    }


def config_visual(cfg: dict[str, str]) -> tuple[int, int, int]:
    """Retorna (largura, altura, fps) validados."""
    largura = int(cfg.get("LARGURA", PADROES["LARGURA"]))
    altura = int(cfg.get("ALTURA", PADROES["ALTURA"]))
    fps = int(cfg.get("FPS", PADROES["FPS"]))
    return largura, altura, fps
