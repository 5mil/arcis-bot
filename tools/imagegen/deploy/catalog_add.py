#!/usr/bin/env python3
"""t391u: add a top-level "image" list entry for sd-turbo to /opt/llama/models/catalog.json (modelhub only edits
"models", so this list is preserved and never treated as a llama@ instance). Idempotent; keeps owner/mode."""
import json, os, sys
P = "/opt/llama/models/catalog.json"
meta = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
c = json.load(open(P))
entry = {
    "instance": "sd-turbo", "kind": "image", "file": "image/sd_turbo-f16-q8_0.gguf",
    "source": "https://huggingface.co/Green-Sky/SD-Turbo-GGUF", "hf_repo": "Green-Sky/SD-Turbo-GGUF",
    "hf_file": "sd_turbo-f16-q8_0.gguf", "hf_revision": "19a31586d02d64a73b4419bc193b3ecfaf38e1f0",
    "sha256": "d50be7655f0a554cf8041c145d88b210bd5f3c545423119dee62ae08cae51580", "size_bytes": 2023745376,
    "aux": [{"role": "taesd decoder", "file": "image/taesd/diffusion_pytorch_model.safetensors",
             "hf_repo": "madebyollin/taesd", "hf_file": "diffusion_pytorch_model.safetensors",
             "hf_revision": "614f76814bbe30edbe2e627ace1c2234c81a2c0e",
             "sha256": "db169d69145ec4ff064e49d99c95fa05d3eb04ee453de35824a6d0f325513549", "size_bytes": 9793292}],
    "base_model": "stabilityai/sd-turbo", "license": "Stability AI license for sd-turbo (see model card)",
    "quant": "q8_0 (f16 mixed)", "size_gb": 2.02,
    "runner": "/opt/llama/sdcpp/bin/sd-cli (stable-diffusion.cpp master-1127-79dc7ca, built from source)",
    "service": "arcis-imagegen 127.0.0.1:8153 (per-job sd-cli, CPUs 0-2,4-6)",
    "args": "--taesd <aux> --cfg-scale 1 --steps 1 -W 512 -H 512 -t 6",
    "role": "Discord /imagine (t391u)", "verified": True,
}
entry.update(meta)
lst = c.setdefault("image", [])
lst[:] = [e for e in lst if not (isinstance(e, dict) and e.get("instance") == "sd-turbo")] + [entry]
st = os.stat(P)
tmp = P + ".t391u-tmp"
with open(tmp, "w") as f:
    json.dump(c, f, indent=2); f.write("\n")
os.chown(tmp, st.st_uid, st.st_gid); os.chmod(tmp, st.st_mode & 0o777)
os.replace(tmp, P)
print("catalog image entries:", [e.get("instance") for e in c["image"]])
