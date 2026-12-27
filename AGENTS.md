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

- **Wan 2.2 TI2V exige `Wan22ImageToVideoLatent`**, nao `WanImageToVideo` (esse e do
  Wan 2.1). Com o no errado o video ignora a imagem: personagem/cenario mudam e o
  VAE devolve 2x a resolucao (480x832 saia 960x1664) em ~450 s. Com o no certo sai
  480x832, coerente com a imagem, em **83 s** (33 frames, 10 steps).
- Cadeia de video: `VAEDecode -> CreateVideo(images, fps) -> SaveVideo(video,
  format="mp4", codec="h264")`. `SaveVideo` recebe VIDEO, nao IMAGE.
- VAE do Wan 2.2 neste servidor: `wan2.2_vae.safetensors` (nao existe `wan_2.1_vae`).
- Tempos reais (T4, modelos em cache): FLUX 720x1280 / 4 steps = 60-100 s por
  imagem; Wan 480x832 / 10 steps = 83 s por 33 frames (~4 min por 97 frames);
  ACE-Step 30 steps para 28 s de audio = ~4 min. Producao de 3 cenas: ~22 min.
- Jobs longos derrubam o WebSocket do Cloudflare; o cliente cai sozinho para
  polling em `/history` e o download continua normal.
- O link do Cloudflare Tunnel muda a cada sessao: quando cai, `/system_stats`
  responde 530. Basta trocar `COMFYUI_URL` no `.env`.
- `/object_info` tem ~3 MB e leva ~30 s (daí o timeout de 180 s no cliente).
- `DELETE /history/{id}` nao existe nessa versao; o `POST /history` com
  `clear=true` resolve, e o cliente nao reporta mais isso como falha.

## Modo dialogo (dialogo.py) - aprendido na pratica

- Cobertura por angulos: geral abre, plano de quem fala no meio, dois fecha.
  Angulo repetido reusa imagem e clipe; o `--reaproveitar` evita regerar tudo
  quando so um angulo precisa ser refeito.
- edge-tts: cada mp3 trazia ~0,15 s de silencio na frente e ~0,85 s no fim;
  aparar os dois baixou o erro de sincronia de ~230 ms para ~80 ms.
- `-t` do FFmpeg trunca para baixo na grade de frames: cada corte perdia um
  frame e o video adiantava. Arredondar a duracao de cada plano para cima
  (`ceil`) resolve.
- edge-tts derruba a conexao quando se pedem muitas falas seguidas: dublar
  em um unico loop com retry (3 tentativas, backoff) e pausa de 0,8 s.
- Wan com 97 frames ENGOLE a VRAM quando o servidor ja esta apertado (12 GB
  em uso em uma T4): o job travou 35 min. Com 49 frames roda normal e o
  boomerang cobre o resto.
- O Colab caiu no meio da producao (HTTP 000, sessao encerrada). Como as
  imagens, as vozes e a trilha ja estavam em disco, a montagem foi refeita
  localmente com `--sem-ia --reaproveitar --musica-arquivo`.
