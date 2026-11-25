cd /home/dizzle/Documents/Code_Runpod/ComfyUI-runpod

# 1. Сборка образа
docker build --platform=linux/amd64 \
  --build-arg SOURCE_REVISION="$(git rev-parse --short HEAD 2>/dev/null || echo local)" \
  -t dizzle550/comfyui-runpod:v1.5.0 .

# 2. Загрузка в Docker Hub
docker push dizzle550/comfyui-runpod:v1.5.0


С GPU (если на ПК есть NVIDIA + nvidia-container-toolkit):

docker run --rm -it --gpus all \
  -p 7860:7860 -p 8188:8188 \
  -v comfy-local-data:/workspace \
  -e PANEL_USER=admin -e PANEL_PASS=admin123 \
  -e RUNPOD_BASE_SERVICES=0 \
  dizzle550/comfyui-runpod:v1.5.0

Без GPU (в CPU-режиме, только проверить интерфейс):

docker run --rm -it \
  -p 7860:7860 -p 8188:8188 \
  -v comfy-local-data:/workspace \
  -e PANEL_USER=admin -e PANEL_PASS=admin123 \
  -e RUNPOD_BASE_SERVICES=0 \
  -e 'COMFY_ARGS=--cpu --listen 0.0.0.0 --port 8188' \
  dizzle550/comfyui-runpod:v1.5.0



  Панель управления: http://127.0.0.1:7860 (admin / admin123)
ComfyUI: http://127.0.0.1:8188


Как перенести на другой компьютер?

Есть два рабочих варианта:

Способ А — через Docker Hub (лучший, если есть интернет): На текущем ПК:

bash
docker push dizzle550/comfyui-runpod:v1.5.0

На другом ПК:

bash
docker pull dizzle550/comfyui-runpod:v1.5.0

(Догружаются только изменённые слои, и этот же образ сразу готов для RunPod.)

Способ Б — файлом на флешку / по локальной сети (без интернета): Сохранить образ в сжатый архив (~15–20 ГБ вместо 33 ГБ):

bash
docker save dizzle550/comfyui-runpod:v1.5.0 | gzip > comfyui-runpod-v1.5.0.tar.gz

На другом ПК загрузить обратно:

bash
docker load -i comfyui-runpod-v1.5.0.tar.gz