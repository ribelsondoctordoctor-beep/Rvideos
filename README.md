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

## Modo diálogo (casal, duas vozes)

`dialogo.py` monta uma cena falada: cada fala recebe a voz do seu personagem,
a câmera corta no instante em que a fala começa e a legenda mostra o nome de
quem fala. O roteiro fica em `dialogo.json`:

```bash
python3 estudio_ia/dialogo.py --roteiro estudio_ia/dialogo.json
python3 estudio_ia/dialogo.py --roteiro dialogo.json --sem-ia          # só Ken Burns
python3 estudio_ia/dialogo.py --roteiro dialogo.json --reaproveitar     # reusa imagens/clipes
python3 estudio_ia/dialogo.py --roteiro dialogo.json --musica-arquivo musicas/trilha.flac
```

Como funciona:

- **1 plano geral** abre, **1 plano por personagem** cobre as falas (agrupadas
  quando o mesmo personagem fala em sequência) e **1 plano dois** fecha.
- Ângulos repetidos **reusam a mesma imagem e o mesmo clipe** (continuidade de
  figurino) e variam pelo ponto de entrada — o custo é 1 imagem + 1 clipe por
  ângulo, não por fala.
- O TTS entrega ~0,15 s de silêncio na frente e ~0,85 s no fim; o script apara
  os dois para a voz entrar junto com o corte.
- Cada plano é arredondado para a grade de frames (30 fps), senão o vídeo
  adianta em relação ao áudio a cada corte.
- Não há lip-sync local: a sincronia vem do corte, da legenda e do áudio.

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
