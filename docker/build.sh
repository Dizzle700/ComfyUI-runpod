#!/usr/bin/env bash
set -Eeuo pipefail
comfy_commit=${1:?ComfyUI SHA is required}
manager_commit=${2:?Manager SHA is required}
[[ "$comfy_commit" =~ ^[0-9a-f]{40}$ && "$manager_commit" =~ ^[0-9a-f]{40}$ ]]

# HTTP/1.1 + abort on stalled transfer + retries: HTTP/2 streams to GitHub can
# hang for many minutes on some networks and break the whole image build.
git_net() {
    git -c http.version=HTTP/1.1 -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=30 "$@"
}

checkout() {
    local repo=$1 destination=$2 commit=$3 attempt
    mkdir -p "$destination"
    git -C "$destination" init
    git -C "$destination" remote add origin "$repo"
    for attempt in 1 2 3 4 5; do
        git_net -C "$destination" fetch --depth 1 origin "$commit" && break
        [[ $attempt -lt 5 ]] || { echo "git fetch failed after $attempt attempts" >&2; return 1; }
        echo "git fetch attempt $attempt failed; retrying..." >&2
        sleep $((attempt * 3))
    done
    git -C "$destination" checkout --detach FETCH_HEAD
    [[ "$(git -C "$destination" rev-parse HEAD)" == "$commit" ]]
}
checkout https://github.com/Comfy-Org/ComfyUI.git "$COMFY_DIR" "$comfy_commit"
checkout https://github.com/Comfy-Org/ComfyUI-Manager.git \
    "$COMFY_DIR/custom_nodes/comfyui-manager" "$manager_commit"
bash /opt/runpod-scripts/comfy_install_runpod.sh --no-start
python3 -m compileall -q "$COMFY_DIR" || true
python3 -m pip freeze --all > /opt/python-packages.txt
python3 - "$comfy_commit" "$manager_commit" <<'PY'
import json, sys
from pathlib import Path
Path('/opt/image-versions.json').write_text(json.dumps({
    'comfy_commit': sys.argv[1], 'manager_commit': sys.argv[2],
    'python_packages': '/opt/python-packages.txt',
}, indent=2) + '\n')
PY
