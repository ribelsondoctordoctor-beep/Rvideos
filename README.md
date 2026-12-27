# Rvideos — Estúdio IA

Pipeline que transforma um `roteiro.json` em vídeo vertical **1080x1920** com
narração em português, cenas geradas no ComfyUI (FLUX + Wan 2.2 + ACE-Step),
trilha musical, legendas queimadas e ducking da música sob a voz.

## Instalação

```bash
pip install -r requirements.txt
sudo apt-get install -y ffmpeg
cp estudio_ia/.env.exemplo estudio_ia/.env   # e edite COMFYUI_URL
```

## Uso

```bash
# 1. Confere o servidor (GPU, VRAM, nós e modelos disponíveis)
python3 estudio_ia/diagnostico.py
python3 estudio_ia/diagnostico.py --url https://SEU-LINK.trycloudflare.com

# 2. Produção completa
python3 estudio_ia/producao_completa.py --modo infantil --roteiro roteiro.json
python3 estudio_ia/producao_completa.py --modo realista --sem-ia --limite 2

# 3. Teste sem GPU (mock local com ffmpeg)
python3 estudio_ia/mock_comfyui.py --porta 8188 &
COMFYUI_URL=http://127.0.0.1:8188 python3 estudio_ia/producao_completa.py --limite 1
```

Saída: `estudio_ia/final/video_final.mp4` (+ `legendas.ass`).

## Estrutura

| caminho | função |
|---|---|
| `estudio_ia/config.py` | lê o `.env`, define pastas e resoluções |
| `estudio_ia/diagnostico.py` | `/system_stats` + `/object_info` |
| `estudio_ia/producao_completa.py` | narração, cenas, trilha, legendas, mixagem |
| `estudio_ia/workflows_api/cliente.py` | `/prompt`, WebSocket→polling, `/view`, limpeza |
| `estudio_ia/workflows_api/templates/` | `flux_t2i`, `wan_i2v`, `ace_step` |
| `estudio_ia/mock_comfyui.py` | servidor falso (HTTP + WebSocket) para testar |
| `estudio_ia/roteiro.json` | roteiro de exemplo (3 cenas) |

## O que fica no Git e o que não fica

Versionado: código, templates, `roteiro.json`, `requirements.txt`, `.env.exemplo`.

Fora do Git (por `.gitignore`): `.env` real (o link do Colab muda a cada sessão) e
as mídias geradas (`personagens/`, `clipes/`, `musicas/`, `final/`, `temp/`).
São arquivos grandes e descartáveis — o GitHub bloqueia arquivos acima de 100 MB e
recomenda repositórios abaixo de 1 GB. Para versionar mídia, use Git LFS ou
GitHub Releases.

## Notas do servidor Colab (ComfyUI 0.50, Tesla T4 14.6 GB)

- O link do Cloudflare Tunnel é efêmero: quando cai, `/system_stats` responde 530.
- Wan 2.2 TI2V usa `Wan22ImageToVideoLatent` (o `WanImageToVideo` é do Wan 2.1 e
  faz o vídeo perder a referência da imagem).
- `SaveVideo` recebe `VIDEO`: o grafo é `VAEDecode → CreateVideo → SaveVideo`.
- Tempos medidos (T4): FLUX 720x1280/4 steps = 60-100 s por imagem; Wan 480x832 a
  10 steps = 83 s por 33 frames; produção de 3 cenas ≈ 22 min. Clipes curtos são
  esticados com boomerang + loop no FFmpeg.
- Jobs longos derrubam o WebSocket do Cloudflare: o cliente troca para polling.
- Se o nó de vídeo falhar, o pipeline cai para Ken Burns e continua.
