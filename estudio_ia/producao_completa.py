#!/usr/bin/env python3
"""Producao completa de um video a partir de um roteiro.json.

Fluxo:
  1. narracao em portugues por cena (edge-tts);
  2. imagem de cada cena no ComfyUI (flux_t2i) ou placeholder local;
  3. clipe de cada cena no ComfyUI (wan_i2v) com fallback Ken Burns (FFmpeg);
  4. trilha musical no ComfyUI (ace_step) ou trilha sintetizada local;
  5. mixagem final com FFmpeg: cortes, legendas queimadas e ducking da musica;
  6. exporta final/video_final.mp4.

Uso:
  python3 producao_completa.py --modo infantil --roteiro roteiro.json
  python3 producao_completa.py --modo realista --sem-ia        # so Ken Burns
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import edge_tts  # noqa: E402

from config import (  # noqa: E402
    PASTA_CLIPES,
    PASTA_FINAL,
    PASTA_MUSICAS,
    PASTA_NARRACAO,
    PASTA_PERSONAGENS,
    PASTA_TEMP,
    carregar_env,
    config_geracao,
    config_modelos,
    config_visual,
    garantir_pastas,
)
from workflows_api.cliente import ClienteComfyUI, ErroComfyUI  # noqa: E402

MODOS = {
    "realista": {
        "voz": "pt-BR-AntonioNeural",
        "rate": "-4%",
        "pitch": "+0Hz",
        "estilo_imagem": "fotografia cinematografica ultra realista, lente 35mm, luz natural suave, alto detalhe, 8k",
        "estilo_musica": "cinematic ambient score, piano e cordas, emocional, sem vocais",
        "estilo_video": "movimento de camera suave e realista",
        "negativo": "desenho, cartoon, texto, marca d'agua, baixa qualidade, deformado",
    },
    "infantil": {
        "voz": "pt-BR-FranciscaNeural",
        "rate": "-6%",
        "pitch": "+12Hz",
        "estilo_imagem": "ilustracao 3d infantil colorida estilo Pixar, personagens fofos, fundo simples, luz alegre",
        "estilo_musica": "trilha infantil alegre, xilofone, ukulele, leve e divertida, sem vocais",
        "estilo_video": "animacao suave e divertida, movimento delicado",
        "negativo": "assustador, violento, texto, marca d'agua, baixa qualidade",
    },
}

FONTE = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
PAUSA_CENA = 0.45
DURACAO_MINIMA = 2.5


class ErroProducao(RuntimeError):
    pass


# --------------------------------------------------------------------- ffmpeg
def rodar_ffmpeg(argumentos: list[str], descricao: str = "ffmpeg") -> None:
    comando = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *argumentos]
    resultado = subprocess.run(comando, capture_output=True, text=True)
    if resultado.returncode != 0:
        raise ErroProducao(f"{descricao} falhou:\n{resultado.stderr[-1200:]}")


def duracao_video(caminho: Path) -> float:
    resultado = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=duration",
         "-of", "default=nw=1:nk=1", str(caminho)],
        capture_output=True,
        text=True,
    )
    try:
        return float(resultado.stdout.strip())
    except ValueError:
        return duracao_audio(caminho)


def duracao_audio(caminho: Path) -> float:
    resultado = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(caminho)],
        capture_output=True,
        text=True,
    )
    try:
        return float(resultado.stdout.strip())
    except ValueError:
        return 0.0


def tem_audio(caminho: Path) -> bool:
    resultado = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(caminho)],
        capture_output=True,
        text=True,
    )
    return "audio" in resultado.stdout


# -------------------------------------------------------------------- roteiro
@dataclass
class Cena:
    indice: int
    narracao: str
    prompt_imagem: str
    prompt_video: str
    legenda: str
    duracao_sugerida: float | None
    imagem: Path | None = None
    clipe: Path | None = None
    narracao_arquivo: Path | None = None
    narracao_segundos: float = 0.0
    inicio: float = 0.0
    duracao: float = 0.0
    origem_clipe: str = "?"


def carregar_roteiro(caminho: Path) -> dict:
    if not caminho.is_file():
        raise ErroProducao(f"Roteiro nao encontrado: {caminho}")
    try:
        dados = json.loads(caminho.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ErroProducao(f"Roteiro com JSON invalido: {exc}") from exc
    if not isinstance(dados.get("cenas"), list) or not dados["cenas"]:
        raise ErroProducao("Roteiro precisa de uma lista 'cenas' com pelo menos 1 item")
    return dados


def montar_cenas(roteiro: dict, limite: int | None = None) -> list[Cena]:
    cenas: list[Cena] = []
    for posicao, bruta in enumerate(roteiro["cenas"], start=1):
        if limite and len(cenas) >= limite:
            break
        narracao = (bruta.get("narracao") or bruta.get("texto") or "").strip()
        prompt_imagem = (bruta.get("prompt_imagem") or bruta.get("imagem") or narracao).strip()
        if not narracao and not prompt_imagem:
            raise ErroProducao(f"Cena {posicao} sem narracao e sem prompt de imagem")
        cenas.append(
            Cena(
                indice=posicao,
                narracao=narracao,
                prompt_imagem=prompt_imagem,
                prompt_video=(bruta.get("prompt_video") or prompt_imagem).strip(),
                legenda=(bruta.get("legenda") or narracao).strip(),
                duracao_sugerida=bruta.get("duracao"),
            )
        )
    return cenas


# ------------------------------------------------------------------ narracao
async def _sintetizar(texto: str, destino: Path, preset: dict) -> None:
    comunicador = edge_tts.Communicate(texto, preset["voz"], rate=preset["rate"], pitch=preset["pitch"])
    await comunicador.save(str(destino))


def gerar_narracao(cena: Cena, preset: dict, voz_override: str | None = None) -> None:
    destino = PASTA_NARRACAO / f"cena_{cena.indice:02d}.mp3"
    if not cena.narracao:
        cena.narracao_segundos = 0.0
        return
    preset = dict(preset)
    if voz_override:
        preset["voz"] = voz_override
    try:
        asyncio.run(_sintetizar(cena.narracao, destino, preset))
        segundos = duracao_audio(destino)
        if segundos <= 0:
            raise ErroProducao("audio vazio")
        cena.narracao_arquivo = destino
        cena.narracao_segundos = segundos
        print(f"  cena {cena.indice}: narracao {segundos:.1f}s ({preset['voz']})")
    except Exception as exc:  # noqa: BLE001
        estimativa = max(2.0, len(cena.narracao) / 14.0)
        print(f"  cena {cena.indice}: edge-tts falhou ({exc}); usando pausa de {estimativa:.1f}s")
        rodar_ffmpeg(
            ["-f", "lavfi", "-i", f"anullsrc=r=44100:cl=stereo", "-t", f"{estimativa:.2f}", "-c:a", "libmp3lame", str(destino)],
            "silencio de emergencia",
        )
        cena.narracao_arquivo = destino
        cena.narracao_segundos = estimativa


# ------------------------------------------------------------------- imagens
def imagem_placeholder(destino: Path, texto: str, largura: int, altura: int) -> Path:
    texto_seguro = texto.replace("'", " ").replace(":", " ")[:70] or "cena"
    rodar_ffmpeg(
        [
            "-f", "lavfi",
            "-i", f"gradients=s={largura}x{altura}:c0=0x2b5876:c1=0x4e4376:duration=1",
            "-frames:v", "1",
            "-vf", f"drawtext=fontfile={FONTE}:text='{texto_seguro}':fontcolor=white:fontsize={max(28, largura // 18)}:"
                   f"x=(w-text_w)/2:y=(h-text_h)/2:box=1:boxcolor=black@0.35:boxborderw=24:line_spacing=12",
            str(destino),
        ],
        "placeholder de imagem",
    )
    return destino


def gerar_imagem(
    cena: Cena,
    cliente: ClienteComfyUI | None,
    preset: dict,
    largura: int,
    altura: int,
    passos: int = 4,
    cfg: float = 1.0,
) -> None:
    destino = PASTA_PERSONAGENS / f"cena_{cena.indice:02d}.png"
    if cliente is not None:
        try:
            arquivos = cliente.executar_template(
                "flux_t2i",
                {
                    "PROMPT": f"{cena.prompt_imagem}. {preset['estilo_imagem']}",
                    "NEGATIVO": preset["negativo"],
                    "LARGURA": largura,
                    "ALTURA": altura,
                    "BATCH": 1,
                    "SEED": 1000 + cena.indice,
                    "STEPS": passos,
                    "CFG": cfg,
                    "PREFIXO": f"estudio/cena_{cena.indice:02d}",
                },
                destino=PASTA_PERSONAGENS,
                nome_local=f"cena_{cena.indice:02d}",
            )
            cena.imagem = arquivos[0]
            return
        except ErroComfyUI as exc:
            print(f"  cena {cena.indice}: flux falhou ({str(exc)[:160]}); usando placeholder")
    cena.imagem = imagem_placeholder(destino, cena.prompt_imagem, largura, altura)
    print(f"  cena {cena.indice}: imagem local {cena.imagem.name}")


# -------------------------------------------------------------------- clipes
def ken_burns(cena: Cena, destino: Path, largura: int, altura: int, fps: int) -> Path:
    quadros = max(1, int(round(cena.duracao * fps)))
    zoom_final = 1.30
    passo_zoom = (zoom_final - 1.0) / quadros
    if cena.indice % 2 == 0:  # pan lateral nas cenas pares
        filtro_zoom = (
            f"zoompan=z='{1.12:.2f}':x='(iw-iw/zoom)*on/{quadros}':y='ih/2-(ih/zoom/2)':d=1:s={largura}x{altura}:fps={fps}"
        )
    else:  # zoom-in central nas impares
        filtro_zoom = (
            f"zoompan=z='min(1+{passo_zoom:.6f}*on,{zoom_final})':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
            f":d=1:s={largura}x{altura}:fps={fps}"
        )
    rodar_ffmpeg(
        [
            "-loop", "1", "-framerate", str(fps), "-i", str(cena.imagem),
            "-t", f"{cena.duracao:.3f}",
            "-vf", f"scale={largura * 2}:{altura * 2}:force_original_aspect_ratio=increase,crop={largura * 2}:{altura * 2},"
                   f"{filtro_zoom},setsar=1",
            "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
            str(destino),
        ],
        f"Ken Burns da cena {cena.indice}",
    )
    return destino


def gerar_clipe(
    cena: Cena,
    cliente: ClienteComfyUI | None,
    preset: dict,
    largura: int,
    altura: int,
    fps: int,
    max_frames: int = 97,
    passos: int = 20,
    cfg: float = 5.0,
) -> None:
    destino_ia = PASTA_CLIPES / f"cena_{cena.indice:02d}_ia.mp4"
    if cliente is not None and cena.imagem is not None:
        try:
            imagem_remota = cliente.enviar_imagem(cena.imagem)
            video_fps = 24
            quadros = min(int(round(cena.duracao * video_fps)), max_frames)
            quadros = max(33, ((quadros - 1) // 4) * 4 + 1)
            arquivos = cliente.executar_template(
                "wan_i2v",
                {
                    "IMAGEM": imagem_remota,
                    "PROMPT": f"{cena.prompt_video}. {preset['estilo_video']}",
                    "NEGATIVO": preset["negativo"],
                    "LARGURA": largura,
                    "ALTURA": altura,
                    "FRAMES": quadros,
                    "VIDEO_FPS": float(video_fps),
                    "SEED": 2000 + cena.indice,
                    "STEPS": passos,
                    "CFG": cfg,
                    "PREFIXO": f"estudio/clipe_{cena.indice:02d}",
                },
                destino=PASTA_CLIPES,
                nome_local=f"cena_{cena.indice:02d}_ia",
            )
            cena.clipe = arquivos[0]
            cena.origem_clipe = "wan_i2v"
            print(f"  cena {cena.indice}: clipe IA {cena.clipe.name}")
            return
        except ErroComfyUI as exc:
            print(f"  cena {cena.indice}: wan_i2v indisponivel ({str(exc)[:160]}); fallback Ken Burns")

    cena.clipe = ken_burns(cena, PASTA_CLIPES / f"cena_{cena.indice:02d}_kenburns.mp4", largura, altura, fps)
    cena.origem_clipe = "ken_burns"
    print(f"  cena {cena.indice}: Ken Burns {cena.clipe.name}")


def normalizar_clipe(entrada: Path, saida: Path, duracao: float, largura: int, altura: int, fps: int) -> Path:
    fonte = entrada
    if duracao_video(entrada) < duracao - 0.1:
        # clipe mais curto que a cena: vira "boomerang" e depois repete em loop
        fonte = PASTA_TEMP / f"{entrada.stem}_boomerang.mp4"
        rodar_ffmpeg(
            [
                "-i", str(entrada),
                "-filter_complex", "[0:v]split[a][b];[b]reverse[r];[a][r]concat=n=2:v=1:a=0[v]",
                "-map", "[v]", "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                str(fonte),
            ],
            f"boomerang de {entrada.name}",
        )
    rodar_ffmpeg(
        [
            "-stream_loop", "-1", "-i", str(fonte),
            "-t", f"{duracao:.3f}",
            "-vf", f"scale={largura}:{altura}:force_original_aspect_ratio=increase,crop={largura}:{altura},"
                   f"fps={fps},setsar=1,tpad=stop_mode=clone:stop_duration={duracao:.3f}",
            "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
            str(saida),
        ],
        f"normalizacao de {entrada.name}",
    )
    return saida


# --------------------------------------------------------------------- musica
def trilha_sintetizada(destino: Path, segundos: float) -> Path:
    acorde = (
        "0.10*sin(2*PI*196*t)+0.07*sin(2*PI*247*t)+0.05*sin(2*PI*294*t)+0.04*sin(2*PI*392*t)"
    )
    rodar_ffmpeg(
        [
            "-f", "lavfi",
            "-i", f"aevalsrc='{acorde}':s=44100:d={segundos:.2f}",
            "-af", "tremolo=f=0.4:d=0.35,lowpass=f=1400,afade=t=in:d=1.5,afade=t=out:st={:.2f}:d=2".format(max(0.0, segundos - 2)),
            "-c:a", "libmp3lame", "-q:a", "4",
            str(destino),
        ],
        "trilha sintetizada",
    )
    return destino


def gerar_trilha(
    cliente: ClienteComfyUI | None,
    preset: dict,
    roteiro: dict,
    segundos: float,
    passos: int = 50,
) -> Path | None:
    if segundos <= 0:
        return None
    musica = roteiro.get("musica") or {}
    tags = (musica.get("tags") or preset["estilo_musica"]).strip()
    letra = (musica.get("letra") or "[instrumental]").strip()
    if cliente is not None:
        try:
            arquivos = cliente.executar_template(
                "ace_step",
                {
                    "TAGS": tags,
                    "LETRA": letra,
                    "FORCA_LETRA": 0.0 if letra == "[instrumental]" else 1.0,
                    "SEGUNDOS": round(min(segundos, 240.0), 2),
                    "SEED": 777,
                    "STEPS": passos,
                    "CFG": 5.0,
                    "PREFIXO": "estudio/trilha",
                },
                destino=PASTA_MUSICAS,
                nome_local="trilha",
            )
            print(f"  trilha IA: {arquivos[0].name}")
            return arquivos[0]
        except ErroComfyUI as exc:
            print(f"  ace_step indisponivel ({str(exc)[:160]}); usando trilha sintetizada")
    trilha = trilha_sintetizada(PASTA_MUSICAS / "trilha_local.mp3", segundos)
    print(f"  trilha local: {trilha.name}")
    return trilha


# ----------------------------------------------------------------- legendas
def _ass_tempo(segundos: float) -> str:
    horas = int(segundos // 3600)
    minutos = int((segundos % 3600) // 60)
    resto = segundos % 60
    return f"{horas}:{minutos:02d}:{resto:05.2f}"


def _quebrar(texto: str, largura: int = 34) -> str:
    palavras = texto.split()
    linhas: list[str] = []
    atual = ""
    for palavra in palavras:
        if len(atual) + len(palavra) + 1 > largura and atual:
            linhas.append(atual)
            atual = palavra
        else:
            atual = f"{atual} {palavra}".strip()
    if atual:
        linhas.append(atual)
    if len(linhas) > 3:  # mantem no maximo 3 linhas, juntando o excedente
        linhas = linhas[:2] + [" ".join(linhas[2:])]
    return r"\N".join(linhas)


def escrever_legendas(cenas: list[Cena], destino: Path, largura: int, altura: int) -> Path:
    tamanho = max(30, int(largura / 22))
    cabecalho = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {largura}
PlayResY: {altura}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Estudio,DejaVu Sans,{tamanho},&H00FFFFFF,&H000000FF,&H00101010,&H80000000,-1,0,0,0,100,100,0,0,1,{max(2, tamanho // 14)},{max(1, tamanho // 22)},2,{int(largura * 0.06)},{int(largura * 0.06)},{int(altura * 0.08)},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    eventos = []
    for cena in cenas:
        if not cena.legenda:
            continue
        inicio = cena.inicio + 0.15
        fim = max(inicio + 0.8, cena.inicio + cena.duracao - 0.15)
        texto = _quebrar(cena.legenda)
        eventos.append(f"Dialogue: 0,{_ass_tempo(inicio)},{_ass_tempo(fim)},Estudio,,0,0,0,,{{\\fad(180,180)}}{texto}")
    destino.write_text(cabecalho + "\n".join(eventos) + "\n", encoding="utf-8")
    return destino


# -------------------------------------------------------------------- mixagem
def mixar(
    cenas: list[Cena],
    clipes: list[Path],
    trilha: Path | None,
    saida: Path,
    largura: int,
    altura: int,
    fps: int,
    legendas: Path | None,
    total: float,
) -> Path:
    entradas: list[str] = []
    for clipe in clipes:
        entradas += ["-i", str(clipe)]
    narracoes = [c for c in cenas if c.narracao_arquivo and tem_audio(c.narracao_arquivo)]
    for cena in narracoes:
        entradas += ["-i", str(cena.narracao_arquivo)]
    indice_trilha = len(clipes) + len(narracoes)
    if trilha is not None:
        entradas += ["-stream_loop", "-1", "-i", str(trilha)]

    filtros: list[str] = []
    rotulos_video = "".join(f"[{i}:v]" for i in range(len(clipes)))
    filtros.append(f"{rotulos_video}concat=n={len(clipes)}:v=1:a=0[vseq]")

    video_final = "[vseq]"
    if legendas is not None:
        filtros.append(f"[vseq]subtitles=filename='{legendas}'[vleg]")
        video_final = "[vleg]"

    if narracoes:
        for posicao, cena in enumerate(narracoes):
            indice = len(clipes) + posicao
            atraso = int(round(cena.inicio * 1000))
            filtros.append(
                f"[{indice}:a]aresample=44100,aformat=sample_rates=44100:channel_layouts=stereo,"
                f"adelay=delays={atraso}:all=1[voz{posicao}]"
            )
        mistura = "".join(f"[voz{i}]" for i in range(len(narracoes)))
        filtros.append(f"{mistura}amix=inputs={len(narracoes)}:normalize=0:dropout_transition=0[vozmix]")
        filtros.append("[vozmix]loudnorm=I=-16:TP=-1.5:LRA=11[vozfull]")

    if trilha is not None:
        filtros.append(
            f"[{indice_trilha}:a]aresample=44100,aformat=sample_rates=44100:channel_layouts=stereo,"
            f"atrim=0:{total:.3f},volume=0.55[mus]"
        )

    if narracoes and trilha is not None:
        filtros.append("[vozfull]asplit=2[voz][vozchave]")
        filtros.append("[mus][vozchave]sidechaincompress=threshold=0.035:ratio=10:attack=15:release=400[musduck]")
        filtros.append("[voz][musduck]amix=inputs=2:normalize=0:duration=longest,alimiter=limit=0.95[aout]")
    elif narracoes:
        filtros.append("[vozfull]alimiter=limit=0.95[aout]")
    elif trilha is not None:
        filtros.append("[mus]alimiter=limit=0.95[aout]")
    else:
        filtros.append(f"anullsrc=r=44100:cl=stereo:d={total:.3f}[aout]")

    argumentos = [
        *entradas,
        "-filter_complex", ";".join(filtros),
        "-map", video_final,
        "-map", "[aout]",
        "-t", f"{total:.3f}",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
        "-movflags", "+faststart",
        str(saida),
    ]
    try:
        rodar_ffmpeg(argumentos, "mixagem final")
    except ErroProducao as exc:
        if legendas is None:
            raise
        print(f"  aviso: legendas nao puderam ser queimadas ({str(exc)[:200]}); refazendo sem legenda")
        return mixar(cenas, clipes, trilha, saida, largura, altura, fps, None, total)
    return saida


# ----------------------------------------------------------------------- main
def main() -> int:
    parser = argparse.ArgumentParser(description="Producao completa de video com ComfyUI")
    parser.add_argument("--modo", choices=sorted(MODOS), default="infantil")
    parser.add_argument("--roteiro", default="roteiro.json")
    parser.add_argument("--url", help="URL do ComfyUI (padrao: .env)")
    parser.add_argument("--sem-ia", action="store_true", help="nao usa ComfyUI: so placeholder + Ken Burns")
    parser.add_argument("--sem-musica", action="store_true", help="nao gera trilha")
    parser.add_argument("--sem-legendas", action="store_true", help="nao queima legendas")
    parser.add_argument("--limite", type=int, help="processa apenas as N primeiras cenas (teste rapido)")
    parser.add_argument("--saida", default=str(PASTA_FINAL / "video_final.mp4"))
    args = parser.parse_args()

    garantir_pastas()
    cfg = carregar_env()
    largura, altura, fps = config_visual(cfg)
    geracao = config_geracao(cfg)
    modelos = config_modelos(cfg)
    preset = MODOS[args.modo]
    roteiro_path = Path(args.roteiro)
    if not roteiro_path.is_absolute() and not roteiro_path.is_file():
        roteiro_path = Path(__file__).resolve().parent / roteiro_path

    roteiro = carregar_roteiro(roteiro_path)
    cenas = montar_cenas(roteiro, args.limite)

    cliente: ClienteComfyUI | None = None
    if not args.sem_ia:
        cliente = ClienteComfyUI(url=args.url)
        try:
            cliente.system_stats()
        except ErroComfyUI as exc:
            print(f"Aviso: ComfyUI indisponivel ({exc}). Seguindo sem IA.")
            cliente = None

    print(f"\n=== PRODUCAO | modo {args.modo} | {len(cenas)} cenas | {largura}x{altura}@{fps}fps ===")
    print(f"Roteiro: {roteiro.get('titulo', roteiro_path.name)}")

    print("\n[1/5] narracoes")
    for cena in cenas:
        gerar_narracao(cena, preset, roteiro.get("voz"))

    inicio = 0.0
    for cena in cenas:
        cena.inicio = inicio
        cena.duracao = max(DURACAO_MINIMA, (cena.narracao_segundos + PAUSA_CENA) if cena.narracao_segundos else 0.0)
        if cena.duracao_sugerida:
            cena.duracao = max(cena.duracao, float(cena.duracao_sugerida))
        inicio += cena.duracao
    total = inicio

    print("\n[2/5] imagens das cenas")
    for cena in cenas:
        gerar_imagem(cena, cliente, preset, geracao["largura"], geracao["altura"], modelos["flux_steps"], modelos["flux_cfg"])

    print("\n[3/5] clipes das cenas")
    for cena in cenas:
        gerar_clipe(
            cena, cliente, preset,
            geracao["wan_largura"], geracao["wan_altura"], fps, geracao["wan_max_frames"],
            modelos["wan_steps"], modelos["wan_cfg"],
        )

    print("\n[4/5] trilha musical")
    trilha = None if args.sem_musica else gerar_trilha(cliente, preset, roteiro, total)

    print("\n[5/5] legendas e mixagem")
    legendas = None
    if not args.sem_legendas:
        legendas = escrever_legendas(cenas, PASTA_TEMP / "legendas.ass", largura, altura)
        print(f"  legendas: {legendas.name}")
    saida = Path(args.saida)
    saida.parent.mkdir(parents=True, exist_ok=True)

    clipes_normalizados = [
        normalizar_clipe(cena.clipe, PASTA_TEMP / f"norm_{cena.indice:02d}.mp4", cena.duracao, largura, altura, fps)
        for cena in cenas
    ]
    mixar(cenas, clipes_normalizados, trilha, saida, largura, altura, fps, legendas, total)

    if legendas is not None and legendas.is_file():
        shutil.copy2(legendas, saida.parent / "legendas.ass")

    tamanho_mb = saida.stat().st_size / 1024 ** 2
    print("\n=== CONCLUIDO ===")
    print(f"Video final : {saida} ({tamanho_mb:.1f} MB, {total:.1f}s)")
    for cena in cenas:
        print(f"  cena {cena.indice}: {cena.duracao:4.1f}s | clipe {cena.origem_clipe:10s} | {cena.imagem.name if cena.imagem else '-'}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ErroProducao as erro:
        print(f"\nERRO: {erro}", file=sys.stderr)
        raise SystemExit(1)
