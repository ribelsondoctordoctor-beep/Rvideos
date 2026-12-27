#!/usr/bin/env bash
# Sobe o estudio no Colab do zero, numa celula so:
#   1. instala PuLID (identidade) e LatentSync (lip-sync)
#   2. inicia o ComfyUI
#   3. abre o tunel novo do Cloudflare e imprime a URL
#
# Uso no Colab:
#   !git clone --depth 1 https://github.com/ribelsondoctordoctor-beep/Rvideos.git /content/Rvideos 2>/dev/null; bash /content/Rvideos/colab/iniciar_tudo.sh

set -u

echo "== 1/4 localizando o ComfyUI =="
COMFY=""
for candidato in /content/ComfyUI /content/comfyui /content/ComfyUI_portable /content/drive/MyDrive/ComfyUI; do
  if [ -f "$candidato/main.py" ]; then COMFY="$candidato"; break; fi
done
if [ -z "$COMFY" ]; then
  echo "ERRO: nao achei o main.py do ComfyUI. Me diga o caminho: COMFY=/caminho bash $0"
  exit 1
fi
echo "   usando: $COMFY"

echo "== 2/4 instalando nos avancados =="
COMFY="$COMFY" bash /content/Rvideos/colab/instalar_avancados.sh

echo "== 3/4 iniciando o ComfyUI =="
pkill -f "python.*main.py.*--port 8188" 2>/dev/null
cd "$COMFY" || exit 1
nohup python main.py --listen 127.0.0.1 --port 8188 > /content/comfy.log 2>&1 &
echo "   subindo... (acompanhe em /content/comfy.log)"
for i in $(seq 1 60); do
  if curl -s -o /dev/null -m 3 http://127.0.0.1:8188/system_stats; then
    echo "   ComfyUI respondendo depois de ${i}x5s"
    break
  fi
  sleep 5
done

echo "== 4/4 abrindo o tunel =="
if [ ! -x /usr/local/bin/cloudflared ]; then
  wget -q -O /usr/local/bin/cloudflared \
    https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
  chmod +x /usr/local/bin/cloudflared
fi
pkill -f "cloudflared tunnel" 2>/dev/null
nohup /usr/local/bin/cloudflared tunnel --no-autoupdate --url http://127.0.0.1:8188 > /content/tunnel.log 2>&1 &

for i in $(seq 1 20); do
  sleep 3
  URL=$(grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' /content/tunnel.log | head -1)
  if [ -n "$URL" ]; then
    echo
    echo "##############################################"
    echo "  LINK NOVO: $URL"
    echo "##############################################"
    echo
    echo "Confira os nos novos com:"
    echo "  curl -s \"$URL/object_info\" | python3 -c \"import json,sys; d=json.load(sys.stdin); print([n for n in d if 'ulid' in n or 'atentSync' in n])\""
    exit 0
  fi
done

echo "ERRO: o tunel nao abriu. Veja /content/tunnel.log"
tail -5 /content/tunnel.log
exit 1
