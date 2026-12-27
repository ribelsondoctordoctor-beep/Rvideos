#!/usr/bin/env python3
"""Dialogo sincronizado entre dois personagens.

Cada fala recebe a voz do seu personagem (edge-tts) e a camera corta no
instante em que a fala comeca. Como o servidor nao tem lip-sync local, a
sincronia vem da montagem: plano geral abrindo, plano de quem fala, plano
dois fechando, legenda com o nome de quem fala e trilha abaixando na voz.

Uso:
  python3 dialogo.py --roteiro dialogo.json
  python3 dialogo.py --roteiro dialogo.json --sem-musica --sem-ia
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import edge_tts  # noqa: E402

from config import (  # noqa: E402
    PASTA_CLIPES,
    PASTA_FINAL,
    PASTA_NARRACAO,
    PASTA_PERSONAGENS,
    PASTA_TEMP,
    carregar_env,
    config_geracao,
    config_modelos,
    config_visual,
    garantir_pastas,
)
from producao_completa import (  # noqa: E402
    MODOS,
    ErroProducao,
    _ass_tempo,
    _quebrar,
    duracao_audio,
    duracao_video,
    gerar_trilha,
    normalizar_clipe,
    rodar_ffmpeg,
    tem_audio,
)
from workflows_api.cliente import ClienteComfyUI, ErroComfyUI  # noqa: E402

CORES = {"ela": "&H0077DDFF", "ele": "&H00FFB07A"}
ABERTURA = 0.40
PAUSA_FALA = 0.35
PAUSA_TROCA = 0.55
FECHAMENTO = 1.20
ESTILO_VIDEO_DIALOGO = "pessoas conversando, respiracao natural, camera lenta e estavel"


@dataclass
class Fala:
    indice: int
    quem: str
    texto: str
    inicio: float = 0.0
    duracao: float = 0.0
    audio: Path | None = None


@dataclass
class Plano:
    chave: str
    prompt: str
    falas: list[Fala] = field(default_factory=list)
    inicio: float = 0.0
    duracao: float = 0.0
    imagem: Path | None = None
    clipe: Path | None = None
    origem: str = ""
    usos: int = 0


# ----------------------------------------------------------------- dublagem
async def _dublar(texto: str, voz: str, rate: str, destino: Path) -> None:
    await edge_tts.Communicate(texto, voz, rate=rate).save(str(destino))


def _aparar_silencio(caminho: Path) -> None:
    """O TTS entrega ~0,2 s de silencio na frente; sem aparar, a voz entra tarde."""
    temporario = caminho.with_suffix(".aparado.mp3")
    rodar_ffmpeg(
        [
            "-i", str(caminho), "-af",
            "silenceremove=start_periods=1:start_silence=0.02:start_threshold=-45dB,"
            "areverse,silenceremove=start_periods=1:start_silence=0.08:start_threshold=-45dB,areverse",
            "-c:a", "libmp3lame", "-b:a", "192k", str(temporario),
        ],
        f"limpeza de silencio de {caminho.name}",
    )
    temporario.replace(caminho)


def dublar_falas(falas: list[Fala], personagens: dict, razao: str, refazer: bool = False) -> None:
    """Dubla tudo em um unico loop, com retry: o edge-tts derruba conexao em lote."""
    asyncio.run(_dublar_todas(falas, personagens, razao, refazer))


async def _dublar_todas(falas: list[Fala], personagens: dict, razao: str, refazer: bool) -> None:
    for fala in falas:
        voz = personagens[fala.quem]["voz"]
        destino = PASTA_NARRACAO / f"dlg_{fala.indice:02d}_{fala.quem}.mp3"
        reaproveitar = destino.is_file() and duracao_audio(destino) > 0.4 and not refazer
        if not reaproveitar:
            for tentativa in range(1, 4):
                try:
                    await _dublar(fala.texto, voz, razao, destino)
                    break
                except Exception as exc:
                    if tentativa == 3:
                        raise ErroProducao(
                            f"edge-tts falhou na fala {fala.indice} apos 3 tentativas: {str(exc)[:180]}"
                        ) from exc
                    espera = 3 * tentativa
                    print(f"  fala {fala.indice}: voz indisponivel ({str(exc)[:60]}); "
                          f"tentando de novo em {espera}s")
                    await asyncio.sleep(espera)
            await asyncio.sleep(0.8)
        _aparar_silencio(destino)
        fala.audio = destino
        fala.duracao = duracao_audio(destino)
        nome = personagens[fala.quem]["nome"]
        marca = " (reaproveitada)" if reaproveitar else ""
        print(f"  fala {fala.indice}: {nome:<6} {fala.duracao:5.2f}s | {fala.texto[:52]}{marca}")


# ------------------------------------------------------------------ montagem
def montar_timeline(falas: list[Fala]) -> float:
    cursor = ABERTURA
    for posicao, fala in enumerate(falas):
        fala.inicio = cursor
        cursor += fala.duracao
        proxima = falas[posicao + 1] if posicao + 1 < len(falas) else None
        if proxima is None:
            break
        cursor += PAUSA_TROCA if proxima.quem != fala.quem else PAUSA_FALA
    return cursor + FECHAMENTO


def montar_planos(falas: list[Fala], definicoes: dict) -> list[Plano]:
    planos: list[Plano] = []
    for posicao, fala in enumerate(falas):
        if posicao == 0:
            chave = "geral"
        elif posicao == len(falas) - 1:
            chave = "dois"
        else:
            chave = fala.quem
        if chave not in definicoes:
            chave = "dois" if "dois" in definicoes else fala.quem
        if planos and planos[-1].chave == chave:
            planos[-1].falas.append(fala)
        else:
            planos.append(Plano(chave=chave, prompt=definicoes[chave], falas=[fala]))

    for plano in planos:
        plano.inicio = plano.falas[0].inicio
    total = falas[-1].inicio + falas[-1].duracao + FECHAMENTO
    for posicao, plano in enumerate(planos):
        fim = planos[posicao + 1].inicio if posicao + 1 < len(planos) else total
        plano.duracao = max(1.0, fim - plano.inicio)
    return planos


# ---------------------------------------------------------------- geracao IA
def gerar_imagem_plano(
    plano: Plano,
    indice: int,
    cliente: ClienteComfyUI | None,
    preset: dict,
    largura: int,
    altura: int,
    passos: int,
    cfg: float,
) -> None:
    nome = f"plano_{indice:02d}_{plano.chave}"
    if cliente is not None:
        try:
            arquivos = cliente.executar_template(
                "flux_t2i",
                {
                    "PROMPT": f"{plano.prompt}. {preset['estilo_imagem']}",
                    "NEGATIVO": preset["negativo"],
                    "LARGURA": largura,
                    "ALTURA": altura,
                    "BATCH": 1,
                    "SEED": 3000 + indice,
                    "STEPS": passos,
                    "CFG": cfg,
                    "PREFIXO": f"estudio/{nome}",
                },
                destino=PASTA_PERSONAGENS,
                nome_local=nome,
            )
            plano.imagem = arquivos[0]
            print(f"  plano {indice} ({plano.chave}): imagem {plano.imagem.name}")
            return
        except ErroComfyUI as exc:
            print(f"  plano {indice}: flux falhou ({str(exc)[:140]}); usando placeholder")
    plano.imagem = _placeholder(PASTA_PERSONAGENS / f"{nome}.png", plano.prompt, largura, altura)
    print(f"  plano {indice}: imagem local {plano.imagem.name}")


def _placeholder(destino: Path, texto: str, largura: int, altura: int) -> Path:
    cor = "0x101820"
    rodar_ffmpeg(
        [
            "-f", "lavfi", "-i", f"color=c={cor}:s={largura}x{altura}:d=1",
            "-vf", f"drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:"
                   f"text='{texto[:60]}':fontcolor=white:fontsize={max(24, largura // 26)}:"
                   f"x=(w-text_w)/2:y=(h-text_h)/2:box=1:boxcolor=black@0.4:boxborderw=18",
            "-frames:v", "1", str(destino),
        ],
        "placeholder",
    )
    return destino


def gerar_clipe_plano(
    plano: Plano,
    indice: int,
    cliente: ClienteComfyUI | None,
    preset: dict,
    largura: int,
    altura: int,
    max_frames: int,
    passos: int,
    cfg: float,
    fps: int,
) -> None:
    if cliente is not None and plano.imagem is not None:
        try:
            imagem_remota = cliente.enviar_imagem(plano.imagem)
            video_fps = 24
            quadros = min(int(round(plano.duracao * video_fps)) + 12, max_frames)
            quadros = max(33, ((quadros - 1) // 4) * 4 + 1)
            arquivos = cliente.executar_template(
                "wan_i2v",
                {
                    "IMAGEM": imagem_remota,
                    "PROMPT": f"{ESTILO_VIDEO_DIALOGO}. {preset['estilo_video']}",
                    "NEGATIVO": preset["negativo"],
                    "LARGURA": largura,
                    "ALTURA": altura,
                    "FRAMES": quadros,
                    "VIDEO_FPS": float(video_fps),
                    "SEED": 4000 + indice,
                    "STEPS": passos,
                    "CFG": cfg,
                    "PREFIXO": f"estudio/plano_{indice:02d}_{plano.chave}",
                },
                destino=PASTA_CLIPES,
                nome_local=f"plano_{indice:02d}_{plano.chave}_ia",
            )
            plano.clipe = arquivos[0]
            plano.origem = "wan_i2v"
            print(f"  plano {indice}: clipe IA {plano.clipe.name}")
            return
        except ErroComfyUI as exc:
            print(f"  plano {indice}: wan indisponivel ({str(exc)[:140]}); fallback Ken Burns")
    plano.clipe = _ken_burns(plano, indice, largura, altura, fps)
    plano.origem = "ken_burns"
    print(f"  plano {indice}: Ken Burns {plano.clipe.name}")


def _ken_burns(plano: Plano, indice: int, largura: int, altura: int, fps: int) -> Path:
    destino = PASTA_CLIPES / f"plano_{indice:02d}_{plano.chave}_kb.mp4"
    quadros = max(1, int(round(plano.duracao * fps)))
    zoom = "zoom+0.0009" if indice % 2 == 0 else "if(lte(zoom,1.0),1.30,max(1.001,zoom-0.0009))"
    rodar_ffmpeg(
        [
            "-loop", "1", "-i", str(plano.imagem), "-t", f"{plano.duracao:.3f}",
            "-vf", f"scale={largura * 2}:{altura * 2},zoompan=z='{zoom}':d={quadros}:"
                   f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={largura}x{altura}:fps={fps},setsar=1",
            "-frames:v", str(quadros), "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", str(destino),
        ],
        f"ken burns {indice}",
    )
    return destino


def preparar_trecho(plano: Plano, indice: int, largura: int, altura: int, fps: int) -> Path:
    fonte = plano.clipe
    if plano.usos > 0 and fonte is not None:
        # mesmo angulo reaproveitado: entra em outro ponto para nao repetir o movimento
        limite = max(0.0, duracao_video(fonte) - 0.5)
        deslocamento = min(limite, 0.9 * plano.usos)
        if deslocamento > 0.05:
            recorte = PASTA_TEMP / f"recorte_{indice:02d}.mp4"
            rodar_ffmpeg(
                ["-ss", f"{deslocamento:.2f}", "-i", str(fonte), "-an",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", str(recorte)],
                f"recorte do plano {indice}",
            )
            fonte = recorte
    plano.usos += 1
    return normalizar_clipe(fonte, PASTA_TEMP / f"norm_dlg_{indice:02d}.mp4", plano.duracao, largura, altura, fps)


# ---------------------------------------------------------------- legendas
def escrever_legendas(falas: list[Fala], personagens: dict, destino: Path, largura: int, altura: int) -> Path:
    tamanho = max(30, int(largura / 24))
    estilos = []
    for chave, dados in personagens.items():
        cor = CORES.get(chave, "&H00FFFFFF")
        estilos.append(
            f"Style: {dados['nome']},DejaVu Sans,{tamanho},{cor},&H000000FF,&H00101010,&H80000000,"
            f"-1,0,0,0,100,100,0,0,1,{max(2, tamanho // 14)},{max(1, tamanho // 22)},2,"
            f"{int(largura * 0.06)},{int(largura * 0.06)},{int(altura * 0.14)},1"
        )
    cabecalho = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {largura}
PlayResY: {altura}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{chr(10).join(estilos)}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    eventos = []
    for fala in falas:
        nome = personagens[fala.quem]["nome"]
        inicio = fala.inicio - 0.10
        fim = fala.inicio + fala.duracao + 0.25
        texto = _quebrar(fala.texto, 30)
        eventos.append(
            f"Dialogue: 0,{_ass_tempo(inicio)},{_ass_tempo(fim)},{nome},,0,0,0,,"
            f"{{\\fad(120,120)}}{nome.upper()}: {texto}"
        )
    destino.write_text(cabecalho + "\n".join(eventos) + "\n", encoding="utf-8")
    return destino


# ---------------------------------------------------------------- mixagem
def mixar(
    trechos: list[Path],
    falas: list[Fala],
    trilha: Path | None,
    legendas: Path | None,
    saida: Path,
    total: float,
) -> Path:
    entradas: list[str] = []
    for trecho in trechos:
        entradas += ["-i", str(trecho)]
    vozes = [f for f in falas if f.audio and tem_audio(f.audio)]
    for fala in vozes:
        entradas += ["-i", str(fala.audio)]
    indice_trilha = len(trechos) + len(vozes)
    if trilha is not None:
        entradas += ["-stream_loop", "-1", "-i", str(trilha)]

    filtros: list[str] = []
    rotulos = "".join(f"[{i}:v]" for i in range(len(trechos)))
    filtros.append(f"{rotulos}concat=n={len(trechos)}:v=1:a=0[vseq]")
    video_final = "[vseq]"
    if legendas is not None:
        filtros.append(f"[vseq]subtitles=filename='{legendas}'[vleg]")
        video_final = "[vleg]"

    if vozes:
        for posicao, fala in enumerate(vozes):
            atraso = int(round(fala.inicio * 1000))
            filtros.append(
                f"[{len(trechos) + posicao}:a]aresample=44100,"
                f"aformat=sample_rates=44100:channel_layouts=stereo,"
                f"adelay=delays={atraso}:all=1[voz{posicao}]"
            )
        mistura = "".join(f"[voz{i}]" for i in range(len(vozes)))
        filtros.append(f"{mistura}amix=inputs={len(vozes)}:normalize=0:dropout_transition=0[vozmix]")
        filtros.append("[vozmix]loudnorm=I=-16:TP=-1.5:LRA=11[vozfull]")

    if trilha is not None:
        filtros.append(
            f"[{indice_trilha}:a]aresample=44100,aformat=sample_rates=44100:channel_layouts=stereo,"
            f"atrim=0:{total:.3f},volume=0.45[mus]"
        )

    if vozes and trilha is not None:
        filtros.append("[vozfull]asplit=2[voz][vozchave]")
        filtros.append("[mus][vozchave]sidechaincompress=threshold=0.03:ratio=12:attack=15:release=450[musduck]")
        filtros.append("[voz][musduck]amix=inputs=2:normalize=0:duration=longest,alimiter=limit=0.95[aout]")
    elif vozes:
        filtros.append("[vozfull]alimiter=limit=0.95[aout]")
    elif trilha is not None:
        filtros.append("[mus]alimiter=limit=0.95[aout]")
    else:
        filtros.append(f"anullsrc=r=44100:cl=stereo:d={total:.3f}[aout]")

    argumentos = [
        *entradas,
        "-filter_complex", ";".join(filtros),
        "-map", video_final, "-map", "[aout]",
        "-t", f"{total:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
        "-movflags", "+faststart",
        str(saida),
    ]
    try:
        rodar_ffmpeg(argumentos, "mixagem do dialogo")
    except ErroProducao as exc:
        if legendas is None:
            raise
        print(f"  aviso: legenda nao pode ser queimada ({str(exc)[:160]}); refazendo sem legenda")
        return mixar(trechos, falas, trilha, None, saida, total)
    return saida


# --------------------------------------------------------------------- main
def main() -> int:
    parser = argparse.ArgumentParser(description="Dialogo sincronizado entre personagens")
    parser.add_argument("--roteiro", default="dialogo.json")
    parser.add_argument("--saida", default=str(PASTA_FINAL / "dialogo_final.mp4"))
    parser.add_argument("--sem-ia", action="store_true", help="nao usa ComfyUI (Ken Burns)")
    parser.add_argument("--sem-musica", action="store_true")
    parser.add_argument("--refazer-vozes", action="store_true", help="ignora audios de fala ja gerados")
    parser.add_argument("--musica-arquivo", default=None,
                        help="usa uma trilha local em vez de gerar no ACE-Step")
    parser.add_argument("--reaproveitar", action="store_true",
                        help="reusa imagens/clipes ja gerados (para refazer so um angulo)")
    args = parser.parse_args()

    garantir_pastas()
    roteiro = json.loads(Path(args.roteiro).read_text(encoding="utf-8"))
    cfg = carregar_env()
    largura, altura, fps = config_visual(cfg)
    geracao = config_geracao(cfg)
    modelos = config_modelos(cfg)
    preset = MODOS[roteiro.get("preset", "realista")]
    personagens = roteiro["personagens"]
    falas = [Fala(i, f["quem"], f["texto"]) for i, f in enumerate(roteiro["falas"], start=1)]

    print(f"\n=== DIALOGO | {roteiro.get('titulo', 'sem titulo')} | {len(falas)} falas ===")
    print(f"    {largura}x{altura}@{fps}fps | geracao {geracao['largura']}x{geracao['altura']}")

    print("\n[1/6] vozes")
    dublar_falas(falas, personagens, preset["rate"], args.refazer_vozes)
    total = montar_timeline(falas)
    print(f"  duracao total: {total:.1f}s")

    print("\n[2/6] planos e cortes")
    planos = montar_planos(falas, roteiro["planos"])
    for posicao, plano in enumerate(planos, start=1):
        quem = ", ".join(f.quem for f in plano.falas)
        print(f"  plano {posicao}: {plano.chave:<6} {plano.inicio:5.2f}s +{plano.duracao:5.2f}s ({quem})")

    cliente = None if args.sem_ia else ClienteComfyUI(usar_ws=cfg.get("COMFYUI_WS", "1") != "0")

    # um angulo repetido reusa a mesma imagem e o mesmo clipe: continuidade de
    # figurino/cenario e menos GPU (a variacao vem do ponto de entrada)
    cache: dict[str, Plano] = {}
    # um angulo repetido reusa a mesma imagem e o mesmo clipe: continuidade de
    # figurino/cenario e menos GPU (a variacao vem do ponto de entrada)
    primeiros: dict[str, Plano] = {}
    for plano in planos:
        primeiros.setdefault(plano.chave, plano)

    print("\n[3/6] imagens")
    for posicao, plano in enumerate(planos, start=1):
        primeiro = primeiros[plano.chave]
        if primeiro is not plano:
            plano.imagem = primeiro.imagem
            print(f"  plano {posicao} ({plano.chave}): reusa imagem {plano.imagem.name}")
            continue
        existente = PASTA_PERSONAGENS / f"plano_{posicao:02d}_{plano.chave}.png"
        if args.reaproveitar and existente.is_file():
            plano.imagem = existente
            print(f"  plano {posicao} ({plano.chave}): reaproveita imagem {existente.name}")
            continue
        gerar_imagem_plano(plano, posicao, cliente, preset, geracao["largura"], geracao["altura"],
                           modelos["flux_steps"], modelos["flux_cfg"])

    print("\n[4/6] clipes")
    for posicao, plano in enumerate(planos, start=1):
        primeiro = primeiros[plano.chave]
        if primeiro is not plano:
            plano.clipe, plano.origem = primeiro.clipe, primeiro.origem
            print(f"  plano {posicao} ({plano.chave}): reusa clipe {plano.clipe.name}")
            continue
        existente = PASTA_CLIPES / f"plano_{posicao:02d}_{plano.chave}_ia.mp4"
        if args.reaproveitar and existente.is_file():
            plano.clipe, plano.origem = existente, "wan_i2v"
            print(f"  plano {posicao} ({plano.chave}): reaproveita clipe {existente.name}")
            continue
        gerar_clipe_plano(plano, posicao, cliente, preset, geracao["wan_largura"], geracao["wan_altura"],
                          geracao["wan_max_frames"], modelos["wan_steps"], modelos["wan_cfg"], fps)

    print("\n[5/6] montagem, legenda e trilha")
    # sobe cada plano para a grade de frames: -t trunca, e cada corte perdendo
    # um frame faria o video adiantar em relacao ao audio
    for plano in planos:
        plano.duracao = max(1, math.ceil(plano.duracao * fps - 1e-6)) / fps
    total = sum(plano.duracao for plano in planos)
    trechos = [preparar_trecho(plano, posicao, largura, altura, fps) for posicao, plano in enumerate(planos, start=1)]
    legendas = escrever_legendas(falas, personagens, PASTA_FINAL / "dialogo_legendas.ass", largura, altura)
    print(f"  legendas: {legendas.name}")
    if args.musica_arquivo:
        trilha = Path(args.musica_arquivo)
        print(f"  trilha local: {trilha.name}")
    elif args.sem_musica:
        trilha = None
    else:
        trilha = gerar_trilha(
            cliente, preset, {"musica": roteiro.get("musica") or {}}, total, modelos["ace_steps"]
        )

    print("\n[6/6] mixagem")
    saida = Path(args.saida)
    mixar(trechos, falas, trilha, legendas, saida, total)

    print("\n=== CONCLUIDO ===")
    print(f"Video   : {saida} ({saida.stat().st_size / 1024 / 1024:.1f} MB, {total:.1f}s)")
    for posicao, plano in enumerate(planos, start=1):
        print(f"  plano {posicao}: {plano.duracao:5.2f}s | {plano.chave:<6} | {plano.origem}")
    esperado = {chave: dados["voz"] for chave, dados in personagens.items()}
    print(f"  vozes: {esperado}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ErroProducao as erro:
        print(f"\nERRO: {erro}")
        sys.exit(1)
