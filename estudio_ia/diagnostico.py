#!/usr/bin/env python3
"""Diagnostico do servidor ComfyUI.

Consulta /system_stats (GPU/VRAM) e /object_info (nos e modelos) e mostra
o que o estudio precisa para trabalhar.

Uso:
  python3 diagnostico.py
  python3 diagnostico.py --url https://xxxx-8188.proxy.colab.google.com
  python3 diagnostico.py --json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from config import carregar_env, config_visual  # noqa: E402
from workflows_api.cliente import ClienteComfyUI, ErroComfyUI  # noqa: E402

MODELOS_NECESSARIOS = {
    "checkpoint": ["flux1-schnell-fp8.safetensors", "ace_step_v1_3.5b.safetensors"],
    "unet": ["wan2.2_ti2v_5B_fp16.safetensors"],
}

NOS_NECESSARIOS = {
    "flux_t2i": ["CheckpointLoaderSimple", "CLIPTextEncode", "EmptyLatentImage", "KSampler", "VAEDecode", "SaveImage"],
    "wan_i2v": ["UNETLoader", "CLIPLoader", "VAELoader", "LoadImage", "WanImageToVideo", "KSampler", "SaveVideo"],
    "ace_step": ["CheckpointLoaderSimple", "TextEncodeAceStepAudio", "EmptyAceStepLatentAudio", "VAEDecodeAudio", "SaveAudio"],
}


def gib(bytes_: float | int) -> str:
    return f"{bytes_ / 1024 ** 3:.1f} GB"


def listar_modelos(object_info: dict) -> dict[str, list[str]]:
    modelos: dict[str, list[str]] = {"checkpoint": [], "unet": [], "clip": [], "vae": [], "lora": []}
    for dado in object_info.values():
        if not isinstance(dado, dict):
            continue
        obrigatorios = ((dado.get("input") or {}).get("required") or {})
        for campo, alvo in (
            ("ckpt_name", "checkpoint"),
            ("unet_name", "unet"),
            ("clip_name", "clip"),
            ("vae_name", "vae"),
            ("lora_name", "lora"),
        ):
            especificacao = obrigatorios.get(campo)
            if especificacao and isinstance(especificacao[0], list):
                itens = [i for i in especificacao[0] if i not in modelos[alvo]]
                modelos[alvo].extend(itens)
    return modelos


def coletar(url: str | None, timeout: int | None = None) -> dict:
    cliente = ClienteComfyUI(url=url, timeout=timeout, verboso=False)
    stats = cliente.system_stats()
    info = cliente.object_info()
    modelos = listar_modelos(info)

    dispositivos = []
    for dev in stats.get("devices") or []:
        dispositivos.append(
            {
                "nome": dev.get("name", "?"),
                "tipo": dev.get("type", "?"),
                "vram_total": dev.get("vram_total", 0),
                "vram_livre": dev.get("vram_free", 0),
            }
        )

    presentes = {m for lista in modelos.values() for m in lista}
    faltando = [m for grupo in MODELOS_NECESSARIOS.values() for m in grupo if m not in presentes]
    nos_ausentes = {
        fluxo: [n for n in necessarios if n not in info] for fluxo, necessarios in NOS_NECESSARIOS.items()
    }
    nos_ausentes = {k: v for k, v in nos_ausentes.items() if v}

    return {
        "url": cliente.url,
        "comfyui": (stats.get("system") or {}).get("comfyui_version", "?"),
        "python": (stats.get("system") or {}).get("python_version", "?"),
        "pytorch": (stats.get("system") or {}).get("pytorch_version", "?"),
        "ram_total": (stats.get("system") or {}).get("ram_total", 0),
        "dispositivos": dispositivos,
        "total_nos": len(info),
        "nos": sorted(info.keys()),
        "modelos": modelos,
        "modelos_faltando": faltando,
        "nos_faltando": nos_ausentes,
        "pronto": not faltando and not nos_ausentes,
    }


def imprimir(relatorio: dict) -> None:
    print("=" * 62)
    print("  DIAGNOSTICO DO ESTUDIO IA - ComfyUI")
    print("=" * 62)
    print(f"Servidor        : {relatorio['url']}")
    print(f"ComfyUI         : {relatorio['comfyui']}")
    print(f"Python / Torch  : {relatorio['python']} / {relatorio['pytorch']}")
    print(f"RAM do servidor : {gib(relatorio['ram_total'])}")
    print()

    print("HARDWARE")
    if not relatorio["dispositivos"]:
        print("  nenhum dispositivo de aceleracao reportado (vai rodar em CPU)")
    for dev in relatorio["dispositivos"]:
        uso = 100 * (dev["vram_total"] - dev["vram_livre"]) / max(dev["vram_total"], 1)
        print(f"  - {dev['nome']}  [{dev['tipo']}]")
        print(f"    VRAM: {gib(dev['vram_livre'])} livres de {gib(dev['vram_total'])} ({uso:.0f}% em uso)")
    print()

    print(f"NOS DISPONIVEIS: {relatorio['total_nos']}")
    print("  " + ", ".join(relatorio["nos"][:14]) + (" ..." if relatorio["total_nos"] > 14 else ""))
    print()

    print("MODELOS CARREGADOS NO SERVIDOR")
    rotulos = {"checkpoint": "checkpoints", "unet": "unets", "clip": "text encoders", "vae": "vaes", "lora": "loras"}
    for chave, rotulo in rotulos.items():
        lista = relatorio["modelos"].get(chave) or []
        if not lista:
            continue
        print(f"  {rotulo}:")
        for modelo in lista:
            print(f"    - {modelo}")
    print()

    print("VERIFICACAO DO ESTUDIO")
    if relatorio["modelos_faltando"]:
        for modelo in relatorio["modelos_faltando"]:
            print(f"  [FALTA] modelo: {modelo}")
    else:
        print("  [OK] todos os modelos necessarios estao no servidor")

    if relatorio["nos_faltando"]:
        for fluxo, ausentes in relatorio["nos_faltando"].items():
            print(f"  [FALTA] nos para {fluxo}: {', '.join(ausentes)}")
    else:
        print("  [OK] todos os nos dos 3 fluxos existem")

    cfg = carregar_env()
    largura, altura, fps = config_visual(cfg)
    print(f"  Saida configurada: {largura}x{altura} @ {fps}fps (do .env)")
    print()
    print("RESULTADO: " + ("PRONTO para gerar" if relatorio["pronto"] else "INCOMPLETO - veja os itens [FALTA]"))
    print("=" * 62)


def main() -> int:
    parser = argparse.ArgumentParser(description="Diagnostico do servidor ComfyUI do estudio")
    parser.add_argument("--url", help="URL do ComfyUI (padrao: COMFYUI_URL do .env)")
    parser.add_argument("--json", action="store_true", help="mostra o relatorio em JSON")
    parser.add_argument("--timeout", type=int, help="timeout em segundos")
    args = parser.parse_args()

    try:
        relatorio = coletar(args.url, args.timeout)
    except ErroComfyUI as exc:
        print(f"ERRO: nao foi possivel falar com o ComfyUI -> {exc}", file=sys.stderr)
        print("Dica: suba o mock com 'python3 mock_comfyui.py' ou ajuste COMFYUI_URL no .env", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(relatorio, indent=2, ensure_ascii=False))
    else:
        imprimir(relatorio)
    return 0 if relatorio["pronto"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
