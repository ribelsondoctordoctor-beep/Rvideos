# Estudio IA (ComfyUI + FFmpeg + edge-tts)

Pipeline que transforma um `roteiro.json` em vídeo vertical 1080x1920 com narração
em português, cenas geradas no ComfyUI, trilha musical, legendas queimadas e
ducking da música sob a voz.

## Estrutura

```
requirements.txt                  dependencias Python (ffmpeg vem do apt)
estudio_ia/
  .env / .env.exemplo             COMFYUI_URL, LARGURA, ALTURA, FPS
  config.py                       leitura do .env + caminhos das pastas
  diagnostico.py                  consulta /system_stats e /object_info
  producao_completa.py            pipeline dos 5 passos
  mock_comfyui.py                 servidor falso (HTTP + WebSocket + ffmpeg)
  roteiro.json                    roteiro de exemplo (3 cenas)
  workflows_api/
    cliente.py                    cliente ComfyUI (prompt/WS/polling/view/cleanup)
    templates/                    flux_t2i.json, wan_i2v.json, ace_step.json
  personagens/ clipes/ musicas/ audio_narracao/ final/ temp/
```

## Comandos

```bash
pip install -r requirements.txt
sudo apt-get install -y ffmpeg

# servidor de teste local
python3 estudio_ia/mock_comfyui.py --porta 8188          # --limpar, --sem-video
python3 estudio_ia/diagnostico.py                        # --url ... --json

# producao
python3 estudio_ia/producao_completa.py --modo infantil --roteiro roteiro.json
python3 estudio_ia/producao_completa.py --modo realista --sem-ia --limite 2
```

## Notas de implementacao

- Templates usam placeholders `{{CHAVE}}`; `cliente.preencher_template` preserva o
  tipo do valor (int/float/str), então `seed`/`width` chegam como número no JSON.
- `executar_template()` faz o ciclo completo: POST /prompt -> WebSocket (com
  fallback automático para polling em /history/{id}) -> download em /view ->
  POST /history {"clear":true}, POST /queue {"clear":true} e POST /free.
- `COMFYUI_WS=0` no .env força polling (útil atrás de proxy sem WebSocket).
- Saídas são roteadas por extensão: imagem -> personagens/, vídeo -> clipes/,
  áudio -> musicas/.
- `wan_i2v` exige upload prévio da imagem em POST /upload/image e devolve
  `estudio_ia/<arquivo>`; se o nó falhar, `producao_completa.py` cai para
  Ken Burns (zoompan) e continua o vídeo.
- Mixagem: concat -> subtitles (libass) -> narrações com `adelay` -> `loudnorm`
  -> `asplit` + `sidechaincompress` para ducking -> `amix` -> `alimiter`.
  Um label de filtro só pode ser consumido uma vez, por isso o `asplit`.
- `edge-tts` precisa de internet; sem ela a narração vira pausa e a trilha vira
  síntese local (aevalsrc), sem quebrar o pipeline.

## Servidor Colab (ComfyUI 0.50, Tesla T4 14.6 GB) - medido de verdade

- `SaveVideo` recebe **VIDEO**, não IMAGE. O grafo correto é
  `VAEDecode -> CreateVideo(images, fps) -> SaveVideo(video, format="mp4", codec="h264")`.
- VAE do Wan 2.2 neste servidor: `wan2.2_vae.safetensors` (não existe `wan_2.1_vae`).
- Pedindo 480x832 o vídeo sai em **960x1664** (o decoder do VAE dobra a resolução).
- Tempos medidos: flux schnell 720x1280 / 4 steps = ~100 s por imagem;
  Wan 2.2 5B 33 frames / 8 steps = ~450 s. Logo, `WAN_MAX_FRAMES` baixo (49) +
  boomerang/loop no ffmpeg é o que torna a produção viável na T4.
- O link do Cloudflare Tunnel é efêmero: quando cai, `/system_stats` responde 530.
  Basta trocar `COMFYUI_URL` no `.env`.
- `/object_info` desse servidor tem ~3 MB e leva ~30 s (daí o timeout de 180 s no cliente).
