"""Cliente HTTP/WebSocket para a API do ComfyUI.

Responsabilidades:
  * preencher templates JSON parametrizados ({{PLACEHOLDER}});
  * enviar o grafo via POST /prompt;
  * acompanhar a execucao por WebSocket (/ws) com fallback para polling em /history/{id};
  * baixar as midias geradas via /view para as pastas locais;
  * limpar historico/fila/memoria do servidor depois do download.
"""

from __future__ import annotations

import json
import mimetypes
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import requests
import websocket

from config import PASTA_CLIPES, PASTA_MUSICAS, PASTA_PERSONAGENS, PASTA_TEMPLATES, carregar_env

_PLACEHOLDER = re.compile(r"\{\{([A-Z_0-9]+)\}\}")

_EXTENSOES = {
    "personagens": {".png", ".jpg", ".jpeg", ".webp"},
    "clipes": {".mp4", ".webm", ".gif", ".mkv", ".mov"},
    "musicas": {".mp3", ".flac", ".wav", ".ogg", ".m4a"},
}

_CHAVES_MIDIA = ("images", "audio", "video", "videos", "gifs", "files")


class ErroComfyUI(RuntimeError):
    """Falha de comunicacao ou execucao no ComfyUI."""


def pasta_por_extensao(nome: str, padrao: Path = PASTA_CLIPES) -> Path:
    ext = Path(nome).suffix.lower()
    for pasta, exts in _EXTENSOES.items():
        if ext in exts:
            return {"personagens": PASTA_PERSONAGENS, "clipes": PASTA_CLIPES, "musicas": PASTA_MUSICAS}[pasta]
    return padrao


def preencher_template(template: Any, parametros: dict[str, Any]) -> Any:
    """Substitui {{CHAVE}} mantendo o tipo original do valor (int, float, str)."""

    def resolver(chave: str) -> Any:
        if chave not in parametros:
            raise ErroComfyUI(f"Placeholder {{{{ '{chave}' }}}} sem valor nos parametros")
        return parametros[chave]

    if isinstance(template, dict):
        return {k: preencher_template(v, parametros) for k, v in template.items()}
    if isinstance(template, list):
        return [preencher_template(v, parametros) for v in template]
    if isinstance(template, str):
        achado = _PLACEHOLDER.fullmatch(template)
        if achado:
            return resolver(achado.group(1))
        return _PLACEHOLDER.sub(lambda m: str(resolver(m.group(1))), template)
    return template


class ClienteComfyUI:
    def __init__(
        self,
        url: str | None = None,
        usar_ws: bool | None = None,
        timeout: int | None = None,
        verboso: bool = True,
    ) -> None:
        cfg = carregar_env()
        self.url = (url or cfg["COMFYUI_URL"]).rstrip("/")
        self.usar_ws = bool(int(cfg.get("COMFYUI_WS", "1"))) if usar_ws is None else usar_ws
        self.timeout = int(cfg.get("COMFYUI_TIMEOUT", "900")) if timeout is None else timeout
        self.verboso = verboso
        self.cliente_id = uuid.uuid4().hex
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "estudio-ia/1.0"

    # ------------------------------------------------------------------ util
    def _log(self, mensagem: str) -> None:
        if self.verboso:
            print(mensagem, flush=True)

    def _get(self, rota: str, timeout: int = 30, **kwargs: Any) -> requests.Response:
        try:
            resposta = self.session.get(f"{self.url}{rota}", timeout=timeout, **kwargs)
        except requests.RequestException as exc:
            raise ErroComfyUI(f"Falha ao acessar {self.url}{rota}: {exc}") from exc
        return resposta

    def _post(self, rota: str, **kwargs: Any) -> requests.Response:
        try:
            resposta = self.session.post(f"{self.url}{rota}", timeout=60, **kwargs)
        except requests.RequestException as exc:
            raise ErroComfyUI(f"Falha ao acessar {self.url}{rota}: {exc}") from exc
        return resposta

    @property
    def ws_url(self) -> str:
        base = self.url.replace("https://", "wss://").replace("http://", "ws://")
        return f"{base}/ws?clientId={self.cliente_id}"

    # ------------------------------------------------------------ endpoints
    def system_stats(self) -> dict:
        resposta = self._get("/system_stats")
        resposta.raise_for_status()
        return resposta.json()

    def object_info(self) -> dict:
        # servidores com muitos custom nodes levam dezenas de segundos
        resposta = self._get("/object_info", timeout=180)
        resposta.raise_for_status()
        return resposta.json()

    def carregar_template(self, nome: str) -> dict:
        arquivo = Path(nome) if Path(nome).suffix == ".json" else PASTA_TEMPLATES / f"{nome}.json"
        if not arquivo.is_file():
            raise ErroComfyUI(f"Template nao encontrado: {arquivo}")
        return json.loads(arquivo.read_text(encoding="utf-8"))

    # -------------------------------------------------------------- envio
    def enviar_prompt(self, grafo: dict, extra_data: dict | None = None) -> str:
        payload = {"prompt": grafo, "client_id": self.cliente_id}
        if extra_data:
            payload["extra_data"] = extra_data
        resposta = self._post("/prompt", json=payload)
        if resposta.status_code != 200:
            raise ErroComfyUI(f"POST /prompt falhou ({resposta.status_code}): {resposta.text[:500]}")
        dados = resposta.json()
        if dados.get("node_errors"):
            raise ErroComfyUI(f"ComfyUI recusou o workflow: {json.dumps(dados['node_errors'])[:500]}")
        prompt_id = dados.get("prompt_id")
        if not prompt_id:
            raise ErroComfyUI(f"Resposta sem prompt_id: {dados}")
        self._log(f"  prompt_id: {prompt_id}")
        return prompt_id

    # ---------------------------------------------------------- acompanhar
    def esperar(self, prompt_id: str) -> dict:
        if self.usar_ws:
            try:
                return self._esperar_ws(prompt_id)
            except ErroComfyUI:
                raise
            except Exception as exc:  # WebSocket indisponivel -> polling
                self._log(f"  WebSocket falhou ({exc}); usando polling em /history")
        return self._esperar_polling(prompt_id)

    def _esperar_ws(self, prompt_id: str) -> dict:
        self._log("  acompanhando por WebSocket...")
        ws = websocket.create_connection(self.ws_url, timeout=30)
        inicio = time.time()
        ultimo_percentual = -1
        try:
            while time.time() - inicio < self.timeout:
                try:
                    bruto = ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                if isinstance(bruto, bytes) or not bruto:
                    continue
                try:
                    evento = json.loads(bruto)
                except json.JSONDecodeError:
                    continue

                tipo = evento.get("type")
                dados = evento.get("data") or {}

                if tipo == "progress":
                    percentual = int(100 * dados.get("value", 0) / max(dados.get("max", 1), 1))
                    if percentual // 10 != ultimo_percentual // 10 or percentual == 100:
                        ultimo_percentual = percentual
                        self._log(f"  progresso: {percentual:3d}%")

                if tipo in ("executing",) and dados.get("prompt_id") == prompt_id and dados.get("node") is None:
                    return self._buscar_historico(prompt_id)

                if tipo == "execution_success" and dados.get("prompt_id") == prompt_id:
                    return self._buscar_historico(prompt_id)

                if tipo == "execution_error" and dados.get("prompt_id") == prompt_id:
                    raise ErroComfyUI(f"ComfyUI falhou na execucao: {json.dumps(dados)[:500]}")

                if tipo == "execution_cached" and dados.get("prompt_id") == prompt_id:
                    continue
            raise ErroComfyUI(f"Timeout de {self.timeout}s esperando o workflow {prompt_id}")
        finally:
            try:
                ws.close()
            except Exception:
                pass

    def _esperar_polling(self, prompt_id: str) -> dict:
        self._log("  acompanhando por polling em /history...")
        inicio = time.time()
        while time.time() - inicio < self.timeout:
            entrada = self._entrada_historico(prompt_id)
            if entrada:
                self._validar_status(entrada)
                if entrada.get("outputs"):
                    return entrada
            time.sleep(0.5)
        raise ErroComfyUI(f"Timeout de {self.timeout}s esperando o workflow {prompt_id}")

    def _entrada_historico(self, prompt_id: str) -> dict | None:
        resposta = self._get(f"/history/{prompt_id}")
        if resposta.status_code != 200:
            return None
        dados = resposta.json()
        return dados.get(prompt_id) if isinstance(dados, dict) else None

    @staticmethod
    def _validar_status(entrada: dict) -> None:
        status = entrada.get("status") or {}
        if status.get("status_str") == "error":
            raise ErroComfyUI(f"Execucao com erro: {json.dumps(status)[:500]}")

    def _buscar_historico(self, prompt_id: str) -> dict:
        for _ in range(20):
            entrada = self._entrada_historico(prompt_id)
            if entrada and entrada.get("outputs") is not None:
                self._validar_status(entrada)
                return entrada
            time.sleep(0.25)
        raise ErroComfyUI(f"Workflow {prompt_id} finalizou mas nao ha saidas em /history")

    # ------------------------------------------------------------ download
    def baixar_arquivo(self, nome: str, subpasta: str = "", tipo: str = "output", destino: Path | None = None) -> Path:
        destino_dir = Path(destino) if destino else pasta_por_extensao(nome)
        destino_dir.mkdir(parents=True, exist_ok=True)
        resposta = self.session.get(
            f"{self.url}/view",
            params={"filename": nome, "subfolder": subpasta, "type": tipo},
            timeout=300,
            stream=True,
        )
        if resposta.status_code != 200:
            raise ErroComfyUI(f"GET /view falhou para {nome} ({resposta.status_code})")
        alvo = destino_dir / Path(nome).name
        with alvo.open("wb") as fh:
            for bloco in resposta.iter_content(chunk_size=1 << 16):
                if bloco:
                    fh.write(bloco)
        if alvo.stat().st_size == 0:
            alvo.unlink(missing_ok=True)
            raise ErroComfyUI(f"Arquivo {nome} veio vazio do servidor")
        self._log(f"  baixado: {alvo} ({alvo.stat().st_size / 1024:.0f} KB)")
        return alvo

    def baixar_saidas(self, entrada: dict, destino: Path | None = None, nome_local: str | None = None) -> list[Path]:
        baixados: list[Path] = []
        for _no, saida in (entrada.get("outputs") or {}).items():
            if not isinstance(saida, dict):
                continue
            for chave in _CHAVES_MIDIA:
                for item in saida.get(chave) or []:
                    if not isinstance(item, dict) or "filename" not in item:
                        continue
                    if nome_local and len(saida.get(chave)) == 1:
                        ext = Path(item["filename"]).suffix or ".bin"
                        fake = f"{nome_local}{ext}"
                        caminho = self.baixar_arquivo(item["filename"], item.get("subfolder", ""), item.get("type", "output"), destino)
                        alvo = Path(destino or caminho.parent) / fake
                        if alvo != caminho:
                            caminho.replace(alvo)
                            caminho = alvo
                        baixados.append(caminho)
                    else:
                        baixados.append(
                            self.baixar_arquivo(
                                item["filename"],
                                item.get("subfolder", ""),
                                item.get("type", "output"),
                                destino,
                            )
                        )
        return baixados

    # -------------------------------------------------------------- limpeza
    def limpar(self, prompt_id: str | None = None) -> dict[str, bool]:
        """Remove o job do historico/fila e devolve memoria ao servidor."""
        resultado: dict[str, bool] = {}

        if prompt_id:
            try:
                resposta = self.session.delete(f"{self.url}/history/{prompt_id}", timeout=30)
                resultado["apagar_historico"] = resposta.status_code < 400
            except requests.RequestException:
                resultado["apagar_historico"] = False

        try:
            resultado["limpar_historico"] = self._post("/history", json={"clear": True}).status_code < 400
        except requests.RequestException:
            resultado["limpar_historico"] = False

        try:
            resultado["limpar_fila"] = self._post("/queue", json={"clear": True}).status_code < 400
        except requests.RequestException:
            resultado["limpar_fila"] = False

        try:
            resposta = self._post("/free", json={"unload_models": False, "free_memory": True})
            resultado["liberar_memoria"] = resposta.status_code < 400
        except requests.RequestException:
            resultado["liberar_memoria"] = False

        if resultado.get("limpar_historico") and not resultado.get("apagar_historico"):
            # algumas versoes do ComfyUI nao tem DELETE /history/{id}; o clear geral ja resolve
            resultado.pop("apagar_historico", None)
        self._log("  servidor limpo: " + ", ".join(f"{k}={'ok' if v else 'falhou'}" for k, v in resultado.items()))
        return resultado

    # --------------------------------------------------------------- upload
    def enviar_imagem(self, caminho: Path, subpasta: str = "estudio_ia", sobrescrever: bool = True) -> str:
        caminho = Path(caminho)
        mime = mimetypes.guess_type(caminho.name)[0] or "application/octet-stream"
        with caminho.open("rb") as fh:
            arquivos = {"image": (caminho.name, fh, mime)}
            dados = {"overwrite": "true" if sobrescrever else "false", "subfolder": subpasta}
            resposta = self._post("/upload/image", files=arquivos, data=dados)
        if resposta.status_code != 200:
            raise ErroComfyUI(f"POST /upload/image falhou ({resposta.status_code}): {resposta.text[:300]}")
        dados = resposta.json()
        nome = dados.get("name", caminho.name)
        pasta = dados.get("subfolder") or subpasta
        self._log(f"  upload: {pasta}/{nome}")
        return f"{pasta}/{nome}" if pasta else nome

    # ------------------------------------------------------- fluxo completo
    def executar_template(
        self,
        template: str,
        parametros: dict[str, Any],
        destino: Path | None = None,
        nome_local: str | None = None,
        limpar_apos: bool = True,
        ao_progresso: Callable[[str], None] | None = None,
    ) -> list[Path]:
        self._log(f">> workflow: {template}")
        grafo = preencher_template(self.carregar_template(template), parametros)
        prompt_id = self.enviar_prompt(grafo)
        if ao_progresso:
            ao_progresso(prompt_id)
        entrada = self.esperar(prompt_id)
        baixados = self.baixar_saidas(entrada, destino=destino, nome_local=nome_local)
        if not baixados:
            raise ErroComfyUI(f"Workflow {template} nao retornou arquivos")
        if limpar_apos:
            self.limpar(prompt_id)
        return baixados
