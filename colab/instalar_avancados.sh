#!/usr/bin/env bash
# Instala os nos avancados no ComfyUI do Colab:
#   - PuLID para FLUX  -> trava a identidade do personagem entre imagens
#   - LatentSync       -> lip-sync (boca acompanhando a fala)
#
# Uso (no Colab, com o ComfyUI ja instalado):
#   bash /content/Rvideos/colab/instalar_avancados.sh
#
# Variavel opcional: COMFY=/content/ComfyUI

set -u

COMFY="${COMFY:-/content/ComfyUI}"

if [ ! -d "$COMFY/custom_nodes" ]; then
  echo "ERRO: nao achei $COMFY/custom_nodes."
  echo "Ajuste o caminho: COMFY=/caminho/do/ComfyUI bash $0"
  exit 1
fi

cd "$COMFY/custom_nodes" || exit 1

baixar() {  # baixar <url> <destino>
  if [ -f "$2" ]; then
    echo "   ja existe: $(basename "$2")"
  else
    echo "   baixando $(basename "$2")..."
    wget -c -q --show-progress -O "$2" "$1" || echo "   FALHOU: $1"
  fi
}

echo "== 1/5 PuLID (identidade no FLUX) =="
[ -d ComfyUI_PuLID_Flux ] || git clone --depth 1 https://github.com/cubiq/ComfyUI_PuLID_Flux.git
[ -f ComfyUI_PuLID_Flux/requirements.txt ] && pip install -q -r ComfyUI_PuLID_Flux/requirements.txt

echo "== 2/5 LatentSync (lip-sync) =="
[ -d ComfyUI-LatentSyncWrapper ] || git clone --depth 1 https://github.com/ShmuelRonen/ComfyUI-LatentSyncWrapper.git
[ -f ComfyUI-LatentSyncWrapper/requirements.txt ] && pip install -q -r ComfyUI-LatentSyncWrapper/requirements.txt

echo "== 3/5 pastas de pesos =="
mkdir -p "$COMFY/models/pulid" "$COMFY/models/insightface/models" "$COMFY/models/clip"

echo "== 4/5 pesos do PuLID =="
baixar "https://huggingface.co/guozinan/PuLID/resolve/main/pulid_flux_v0.9.1.safetensors" \
       "$COMFY/models/pulid/pulid_flux_v0.9.1.safetensors"
baixar "https://huggingface.co/QuanSun/EVA-CLIP/resolve/main/EVA02_CLIP_L_336_psz14_s6B.pt" \
       "$COMFY/models/clip/EVA02_CLIP_L_336_psz14_s6B.pt"
if [ ! -d "$COMFY/models/insightface/models/antelopev2" ]; then
  echo "   baixando antelopev2 (rosto do PuLID)..."
  wget -q -O /tmp/antelopev2.zip "https://huggingface.co/MonsterMMORPG/tools/resolve/main/antelopev2.zip" \
    && unzip -o -q /tmp/antelopev2.zip -d "$COMFY/models/insightface/models/" \
    || echo "   FALHOU antelopev2 (o PuLID avisa qual arquivo falta ao rodar)"
else
  echo "   ja existe: antelopev2"
fi

echo "== 5/5 LatentSync =="
echo "   os pesos do LatentSync sao baixados pelo proprio no no primeiro uso."

echo
echo "== AGORA REINICIE O COMFYUI =="
echo "   (no Colab: pare a celula do servidor e rode de novo)"
echo "   depois confira os nos novos:"
echo "   curl -s \"\$COMFYUI_URL/object_info\" | python3 -c \"import json,sys; d=json.load(sys.stdin); print([n for n in d if 'ulid' in n or 'atentSync' in n or 'ipsync' in n])\""
