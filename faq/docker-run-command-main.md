docker run --rm -it --gpus all \
  -p 7860:7860 -p 8188:8188 \
  -v comfy-local-data:/workspace \
  -e PANEL_USER=Dizzle -e PANEL_PASS=HH1NJmvjPpE9qojcX0W5mMsh/n/MUPU9 \
  -e RUNPOD_BASE_SERVICES=0 \
  dizzle550/comfyui-runpod:v1.5.0



Через openssl (hex, 64 символа):


openssl rand -hex 32

Через openssl (base64, компактнее, 32 символа):


openssl rand -base64 24


python3 -c "import secrets; print(secrets.token_urlsafe(24))"