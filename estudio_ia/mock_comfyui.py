#!/usr/bin/env python3
"""Mock do ComfyUI para testes locais, sem GPU.

Imita os endpoints usados pelo estudio:
  GET  /system_stats            -> GPU/VRAM falsas
  GET  /object_info             -> catalogo de nos e modelos
  POST /prompt                  -> enfileira e "executa" (gera midia real com ffmpeg)
  GET  /history, /history/{id}  -> resultados; POST /history {"clear":true}
  DELETE /history/{id}
  GET  /queue, POST /queue      -> fila; {"clear":true} / {"delete":[ids]}
  GET  /view                    -> entrega o arquivo gerado
  POST /upload/image            -> recebe imagem para image-to-video
  POST /free, /interrupt
  GET  /ws?clientId=...         -> WebSocket com status/executing/progress/executed

Uso: python3 mock_comfyui.py --porta 8188
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

RAIZ = Path(__file__).resolve().parent
SAIDA = RAIZ / "temp" / "mock_saida"
UPLOADS = RAIZ / "temp" / "mock_uploads"

LOCK = threading.Lock()
HISTORICO: dict[str, dict] = {}
FILA: list[str] = []
WS_CLIENTES: dict[str, list[socket.socket]] = {}
WS_TRAVAS: dict[socket.socket, threading.Lock] = {}

MODELOS = {
    "checkpoints": ["flux1-schnell-fp8.safetensors", "ace_step_v1_3.5b.safetensors"],
    "unet": ["wan2.2_ti2v_5B_fp16.safetensors"],
    "clip": ["umt5_xxl_fp8_e4m3fn_scaled.safetensors", "t5xxl_fp16.safetensors"],
    "vae": ["wan2.2_vae.safetensors", "ae.safetensors"],
}


def _no(entradas: dict, saidas: list[str]) -> dict:
    return {
        "input": {"required": entradas},
        "output": saidas,
        "output_name": saidas,
        "name": "mock",
        "description": "no simulado",
        "category": "mock",
    }


CATALOGO = {
    "CheckpointLoaderSimple": _no({"ckpt_name": [MODELOS["checkpoints"]]}, ["MODEL", "CLIP", "VAE"]),
    "UNETLoader": _no({"unet_name": [MODELOS["unet"]], "weight_dtype": [["default", "fp8_e4m3fn"]]}, ["MODEL"]),
    "CLIPLoader": _no({"clip_name": [MODELOS["clip"]], "type": [["wan", "flux"]], "device": [["default", "cpu"]]}, ["CLIP"]),
    "VAELoader": _no({"vae_name": [MODELOS["vae"]]}, ["VAE"]),
    "CLIPTextEncode": _no({"text": ["STRING", {"multiline": True}], "clip": ["CLIP"]}, ["CONDITIONING"]),
    "EmptyLatentImage": _no({"width": ["INT", {"default": 1024}], "height": ["INT", {"default": 1024}], "batch_size": ["INT", {"default": 1}]}, ["LATENT"]),
    "KSampler": _no(
        {
            "model": ["MODEL"],
            "positive": ["CONDITIONING"],
            "negative": ["CONDITIONING"],
            "latent_image": ["LATENT"],
            "seed": ["INT", {"default": 0}],
            "steps": ["INT", {"default": 20}],
            "cfg": ["FLOAT", {"default": 8.0}],
            "sampler_name": [["euler", "dpmpp_2m", "uni_pc"]],
            "scheduler": [["simple", "normal", "karras"]],
            "denoise": ["FLOAT", {"default": 1.0}],
        },
        ["LATENT"],
    ),
    "VAEDecode": _no({"samples": ["LATENT"], "vae": ["VAE"]}, ["IMAGE"]),
    "SaveImage": _no({"images": ["IMAGE"], "filename_prefix": ["STRING", {"default": "ComfyUI"}]}, []),
    "LoadImage": _no({"image": [["exemplo.png"]]}, ["IMAGE", "MASK"]),
    "WanImageToVideo": _no(
        {
            "positive": ["CONDITIONING"],
            "negative": ["CONDITIONING"],
            "vae": ["VAE"],
            "start_image": ["IMAGE"],
            "width": ["INT", {"default": 832}],
            "height": ["INT", {"default": 480}],
            "length": ["INT", {"default": 81}],
            "batch_size": ["INT", {"default": 1}],
        },
        ["CONDITIONING", "CONDITIONING", "LATENT"],
    ),
    "Wan22ImageToVideoLatent": _no(
        {"vae": ["VAE"], "width": ["INT", {"default": 1280, "min": 32, "max": 16384, "step": 32}],
         "height": ["INT", {"default": 704, "min": 32, "max": 16384, "step": 32}],
         "length": ["INT", {"default": 49, "min": 1, "max": 16384, "step": 4}],
         "batch_size": ["INT", {"default": 1}], "start_image": ["IMAGE"]},
        ["LATENT"],
    ),
    "CreateVideo": _no({"images": ["IMAGE"], "fps": ["FLOAT", {"default": 24.0}], "audio": ["AUDIO"]}, ["VIDEO"]),
    "SaveVideo": _no(
        {"video": ["IMAGE"], "filename_prefix": ["STRING"], "format": [["mp4", "webm"]], "codec": [["h264", "vp9"]]},
        [],
    ),
    "TextEncodeAceStepAudio": _no(
        {"clip": ["CLIP"], "tags": ["STRING"], "lyrics": ["STRING"], "lyrics_strength": ["FLOAT", {"default": 1.0}]},
        ["CONDITIONING"],
    ),
    "ConditioningZeroOut": _no({"conditioning": ["CONDITIONING"]}, ["CONDITIONING"]),
    "EmptyAceStepLatentAudio": _no({"seconds": ["FLOAT", {"default": 30.0}], "batch_size": ["INT", {"default": 1}]}, ["LATENT"]),
    "VAEDecodeAudio": _no({"samples": ["LATENT"], "vae": ["VAE"]}, ["AUDIO"]),
    "SaveAudio": _no({"audio": ["AUDIO"], "filename_prefix": ["STRING"]}, []),
}

SAVE_POR_TIPO = {"SaveImage": "image", "SaveVideo": "video", "SaveAudio": "audio"}
CORES = ["#1f3b57", "#3b2f57", "#2f5740", "#573f2f"]


def enviar_ws(client_id: str, mensagem: dict) -> None:
    soquetes = WS_CLIENTES.get(client_id, [])
    dados = json.dumps(mensagem).encode("utf-8")
    cabecalho = bytearray([0x81])  # texto, FIN
    tamanho = len(dados)
    if tamanho < 126:
        cabecalho.append(tamanho)
    elif tamanho < 65536:
        cabecalho.append(126)
        cabecalho += struct.pack(">H", tamanho)
    else:
        cabecalho.append(127)
        cabecalho += struct.pack(">Q", tamanho)
    for soquete in list(soquetes):
        trava = WS_TRAVAS.setdefault(soquete, threading.Lock())
        try:
            with trava:
                soquete.sendall(bytes(cabecalho) + dados)
        except OSError:
            with LOCK:
                WS_CLIENTES[client_id] = [s for s in soquetes if s is not soquete]


def ffmpeg(argumentos: list[str]) -> None:
    comando = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *argumentos]
    resultado = subprocess.run(comando, capture_output=True, text=True)
    if resultado.returncode != 0:
        raise RuntimeError(f"ffmpeg falhou: {resultado.stderr[-400:]}")


def gerar_midia(tipo: str, grafo: dict, arquivo: Path) -> None:
    valores = [n.get("inputs", {}) for n in grafo.values()]
    largura = next((int(v["width"]) for v in valores if "width" in v), 1080)
    altura = next((int(v["height"]) for v in valores if "height" in v), 1920)
    quadros = next((int(v["length"]) for v in valores if "length" in v), 0)
    segundos = next((float(v["seconds"]) for v in valores if "seconds" in v), 0.0)
    fps = 24
    duracao = max(1.0, segundos) if segundos else (quadros / fps if quadros else 3.0)

    if tipo == "image":
        cor = CORES[abs(hash(arquivo.name)) % len(CORES)]
        ffmpeg([
            "-f", "lavfi", "-i", f"color=c={cor}:s={largura}x{altura}",
            "-frames:v", "1", "-vf", f"drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:text='MOCK imagem {largura}x{altura}':fontcolor=white:fontsize=48:x=(w-text_w)/2:y=(h-text_h)/2",
            str(arquivo),
        ])
    elif tipo == "video":
        cor = CORES[abs(hash(arquivo.name)) % len(CORES)]
        ffmpeg([
            "-f", "lavfi", "-i", f"color=c={cor}:s={largura}x{altura}:d={duracao:.2f}",
            "-r", str(fps), "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-vf", f"drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf:text='MOCK video {int(duracao)}s':fontcolor=white:fontsize=48:x=(w-text_w)/2:y=(h-text_h)/2",
            "-t", f"{duracao:.2f}", str(arquivo),
        ])
    else:
        ffmpeg([
            "-f", "lavfi", "-i", f"sine=frequency=220:sample_rate=44100:duration={duracao:.2f}",
            "-af", "volume=0.25,tremolo=f=3:d=0.4",
            "-c:a", "flac", "-t", f"{duracao:.2f}", str(arquivo),
        ])


def executar(prompt_id: str, grafo: dict, client_id: str) -> None:
    enviar_ws(client_id, {"type": "status", "data": {"status": {"exec_info": {"queue_remaining": 1}}}})
    enviar_ws(client_id, {"type": "execution_start", "data": {"prompt_id": prompt_id}})

    save_id = next((i for i, n in grafo.items() if n.get("class_type") in SAVE_POR_TIPO), None)
    tipo = SAVE_POR_TIPO.get(grafo.get(save_id, {}).get("class_type"), "image") if save_id else "image"

    ksampler = next((i for i, n in grafo.items() if n.get("class_type") == "KSampler"), None)
    passos = int(grafo.get(ksampler, {}).get("inputs", {}).get("steps", 20)) if ksampler else 10
    passos = max(1, min(passos, 40))

    for passo in range(1, passos + 1):
        enviar_ws(client_id, {"type": "executing", "data": {"node": ksampler, "prompt_id": prompt_id}})
        enviar_ws(client_id, {"type": "progress", "data": {"value": passo, "max": passos, "node": ksampler, "prompt_id": prompt_id}})
        time.sleep(0.04)

    prefixo = "mock"
    if save_id:
        prefixo = str(grafo[save_id].get("inputs", {}).get("filename_prefix", "mock"))
    prefixo = re.sub(r"[^A-Za-z0-9_-]+", "_", prefixo).strip("_") or "mock"
    extensao = {"image": ".png", "video": ".mp4", "audio": ".flac"}[tipo]
    nome = f"{prefixo}_{prompt_id[:8]}_00001_{extensao}"
    arquivo = SAIDA / nome
    arquivo.parent.mkdir(parents=True, exist_ok=True)

    saida = {"filename": nome, "subfolder": "", "type": "output"}
    chave = {"image": "images", "video": "images", "audio": "audio"}[tipo]

    erro = None
    try:
        gerar_midia(tipo, grafo, arquivo)
    except Exception as exc:  # noqa: BLE001
        erro = str(exc)

    with LOCK:
        if erro:
            HISTORICO[prompt_id] = {
                "prompt": [0, prompt_id, grafo, {}, []],
                "outputs": {},
                "status": {"status_str": "error", "completed": False, "messages": [["execution_error", {"exception_message": erro}]]},
            }
        else:
            HISTORICO[prompt_id] = {
                "prompt": [0, prompt_id, grafo, {}, []],
                "outputs": {save_id or "0": {chave: [saida]}},
                "status": {"status_str": "success", "completed": True, "messages": []},
            }
        if prompt_id in FILA:
            FILA.remove(prompt_id)

    if erro:
        enviar_ws(client_id, {"type": "execution_error", "data": {"prompt_id": prompt_id, "exception_message": erro}})
        return

    enviar_ws(client_id, {"type": "executed", "data": {"node": save_id, "output": {chave: [saida]}, "prompt_id": prompt_id}})
    enviar_ws(client_id, {"type": "executing", "data": {"node": None, "prompt_id": prompt_id}})
    enviar_ws(client_id, {"type": "execution_success", "data": {"prompt_id": prompt_id, "timestamp": int(time.time())}})
    enviar_ws(client_id, {"type": "status", "data": {"status": {"exec_info": {"queue_remaining": 0}}}})


def validar_grafo(grafo: dict) -> dict:
    erros = {}
    for no_id, no in grafo.items():
        classe = no.get("class_type")
        if classe not in CATALOGO:
            erros[no_id] = {"class_type": classe, "errors": [{"message": f"Node class nao encontrada: {classe}"}]}
            continue
        for entrada, valor in (no.get("inputs") or {}).items():
            especificacao = CATALOGO[classe]["input"]["required"].get(entrada)
            if not especificacao or not isinstance(especificacao[0], list):
                continue
            if isinstance(valor, (list, dict)):
                continue
            if classe == "LoadImage" and entrada == "image":
                # o ComfyUI real lista os arquivos da pasta input, incluindo os enviados
                if (UPLOADS / str(valor)).is_file() or (UPLOADS / Path(str(valor)).name).is_file():
                    continue
            if valor not in especificacao[0]:
                erros[no_id] = {
                    "class_type": classe,
                    "errors": [{"message": f"Valor '{valor}' nao esta na lista de {entrada}: {especificacao[0][:4]}"}],
                }
    return erros


class Manipulador(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MockComfyUI/1.0"

    def log_message(self, formato: str, *args) -> None:  # silencioso
        pass

    # ------------------------------------------------------------- respostas
    def _json(self, dados: dict, status: int = 200) -> None:
        corpo = json.dumps(dados).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)

    def _texto(self, texto: str, status: int = 200) -> None:
        corpo = texto.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)

    def _corpo(self) -> bytes:
        tamanho = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(tamanho) if tamanho else b""

    @staticmethod
    def _decodificar(corpo: bytes) -> dict:
        if not corpo.lstrip()[:1] == b"{":
            return {}
        try:
            return json.loads(corpo)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    # ----------------------------------------------------------------- GET
    def do_GET(self) -> None:  # noqa: N802
        rota = urlparse(self.path)
        caminho = rota.path

        if caminho == "/ws":
            self._websocket(parse_qs(rota.query))
            return

        if caminho == "/system_stats":
            self._json(
                {
                    "system": {
                        "os": "posix",
                        "ram_total": 68 * 1024**3,
                        "ram_free": 52 * 1024**3,
                        "comfyui_version": "0.3.40 (MOCK)",
                        "python_version": "3.12.0",
                        "pytorch_version": "2.7.0+cu126",
                        "argv": ["mock_comfyui.py"],
                    },
                    "devices": [
                        {
                            "name": "cuda:0 NVIDIA A100-SXM4-40GB :: MOCK",
                            "type": "cuda",
                            "index": 0,
                            "vram_total": 40 * 1024**3,
                            "vram_free": 34 * 1024**3,
                            "torch_vram_total": 40 * 1024**3,
                            "torch_vram_free": 34 * 1024**3,
                        }
                    ],
                }
            )
            return

        if caminho == "/object_info":
            self._json(CATALOGO)
            return

        if caminho.startswith("/history"):
            partes = caminho.strip("/").split("/")
            with LOCK:
                if len(partes) == 1:
                    self._json(dict(HISTORICO))
                else:
                    prompt_id = partes[1]
                    if prompt_id in HISTORICO:
                        self._json({prompt_id: HISTORICO[prompt_id]})
                    else:
                        self._json({})
            return

        if caminho == "/queue":
            with LOCK:
                self._json({"queue_running": [], "queue_pending": [[i, i] for i in FILA]})
            return

        if caminho == "/view":
            self._servir_arquivo(parse_qs(rota.query))
            return

        if caminho == "/embeddings":
            self._json([])
            return

        self._texto("nao encontrado", 404)

    # ---------------------------------------------------------------- POST
    def do_POST(self) -> None:  # noqa: N802
        caminho = urlparse(self.path).path
        corpo = self._corpo()
        dados = self._decodificar(corpo)

        if caminho == "/prompt":
            grafo = dados.get("prompt")
            if not isinstance(grafo, dict) or not grafo:
                self._json({"error": "prompt ausente"}, 400)
                return
            erros = validar_grafo(grafo)
            if erros:
                self._json({"error": {"type": "prompt_outputs_failed_validation"}, "node_errors": erros}, 400)
                return
            prompt_id = str(uuid.uuid4())
            client_id = dados.get("client_id") or ""
            with LOCK:
                FILA.append(prompt_id)
            threading.Thread(target=executar, args=(prompt_id, grafo, client_id), daemon=True).start()
            self._json({"prompt_id": prompt_id, "number": len(FILA), "node_errors": {}})
            return

        if caminho == "/history":
            with LOCK:
                if dados.get("clear"):
                    HISTORICO.clear()
            self._json({})
            return

        if caminho == "/queue":
            with LOCK:
                if dados.get("clear"):
                    FILA.clear()
                for prompt_id in dados.get("delete") or []:
                    if prompt_id in FILA:
                        FILA.remove(prompt_id)
            self._json({})
            return

        if caminho == "/free":
            self._json({})
            return

        if caminho == "/interrupt":
            self._json({})
            return

        if caminho == "/upload/image":
            self._upload(corpo)
            return

        self._texto("nao encontrado", 404)

    def do_DELETE(self) -> None:  # noqa: N802
        caminho = urlparse(self.path).path
        self._corpo()
        if caminho.startswith("/history/"):
            prompt_id = caminho.split("/")[-1]
            with LOCK:
                HISTORICO.pop(prompt_id, None)
            self._json({})
            return
        self._texto("nao encontrado", 404)

    # ----------------------------------------------------------- auxiliares
    def _servir_arquivo(self, consulta: dict) -> None:
        nome = (consulta.get("filename") or [""])[0]
        subpasta = (consulta.get("subfolder") or [""])[0]
        base = (SAIDA / subpasta).resolve()
        alvo = (base / Path(nome).name).resolve()
        if not str(alvo).startswith(str(SAIDA.resolve())) or not alvo.is_file():
            self._texto("arquivo nao encontrado", 404)
            return
        conteudo = alvo.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(conteudo)))
        self.end_headers()
        self.wfile.write(conteudo)

    def _upload(self, corpo: bytes) -> None:
        tipo_conteudo = self.headers.get("Content-Type", "")
        achado = re.search(r"boundary=(.+)$", tipo_conteudo)
        if not achado:
            self._json({"error": "multipart invalido"}, 400)
            return
        fronteira = achado.group(1).strip('"').encode()
        campos: dict[str, tuple[str | None, bytes]] = {}
        for parte in corpo.split(b"--" + fronteira):
            if b"\r\n\r\n" not in parte:
                continue
            cabecalho, conteudo = parte.split(b"\r\n\r\n", 1)
            cabecalho_txt = cabecalho.decode("utf-8", "replace")
            nome_campo = re.search(r'name="([^"]+)"', cabecalho_txt)
            if not nome_campo:
                continue
            nome_arquivo = re.search(r'filename="([^"]*)"', cabecalho_txt)
            campos[nome_campo.group(1)] = (nome_arquivo.group(1) if nome_arquivo else None, conteudo.rstrip(b"\r\n"))

        if "image" not in campos or not campos["image"][0]:
            self._json({"error": "campo image ausente"}, 400)
            return

        nome_arquivo = Path(campos["image"][0]).name
        subpasta = (campos.get("subfolder", (None, b""))[1] or b"").decode() or ""
        destino = UPLOADS / subpasta
        destino.mkdir(parents=True, exist_ok=True)
        (destino / nome_arquivo).write_bytes(campos["image"][1])
        self._json({"name": nome_arquivo, "subfolder": subpasta, "type": "input"})

    def _websocket(self, consulta: dict) -> None:
        chave = self.headers.get("Sec-WebSocket-Key")
        if not chave:
            self._texto("requer handshake websocket", 400)
            return
        client_id = (consulta.get("clientId") or [""])[0]
        aceite = base64.b64encode(
            hashlib.sha1((chave + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        ).decode()

        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", aceite)
        self.end_headers()
        self.wfile.flush()

        soquete = self.connection
        self.close_connection = True
        with LOCK:
            WS_CLIENTES.setdefault(client_id, []).append(soquete)
        WS_TRAVAS.setdefault(soquete, threading.Lock())
        enviar_ws(client_id, {"type": "status", "data": {"status": {"exec_info": {"queue_remaining": 0}}}})

        try:
            soquete.settimeout(1.0)
            while True:
                try:
                    if not soquete.recv(4096):
                        break
                except socket.timeout:
                    continue
                except OSError:
                    break
        finally:
            with LOCK:
                soquetes = [s for s in WS_CLIENTES.get(client_id, []) if s is not soquete]
                if soquetes:
                    WS_CLIENTES[client_id] = soquetes
                else:
                    WS_CLIENTES.pop(client_id, None)
            WS_TRAVAS.pop(soquete, None)


def main() -> None:
    parser = argparse.ArgumentParser(description="Mock do ComfyUI para o estudio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--porta", type=int, default=8188)
    parser.add_argument("--limpar", action="store_true", help="apaga a pasta de saida simulada antes de iniciar")
    parser.add_argument("--sem-video", action="store_true", help="simula servidor sem os nos de video (forca fallback Ken Burns)")
    args = parser.parse_args()

    if args.sem_video:
        for nome in ("WanImageToVideo", "SaveVideo"):
            CATALOGO.pop(nome, None)

    if args.limpar:
        shutil.rmtree(SAIDA, ignore_errors=True)
    SAIDA.mkdir(parents=True, exist_ok=True)
    UPLOADS.mkdir(parents=True, exist_ok=True)

    servidor = ThreadingHTTPServer((args.host, args.porta), Manipulador)
    servidor.daemon_threads = True
    print(f"Mock ComfyUI ouvindo em http://{args.host}:{args.porta}", flush=True)
    print("Endpoints: /system_stats /object_info /prompt /history /queue /view /upload/image /ws", flush=True)
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nEncerrando mock.", flush=True)
    finally:
        servidor.server_close()


if __name__ == "__main__":
    main()
