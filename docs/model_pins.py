"""Print what docs/model-download-pinning.md needs: each Hugging Face repo's commit and the sha256 of every model file,
as this PC has them. Only reads; changes nothing and sends nothing.

Run with the worker's own Python (Windows PowerShell):
    & "$env:LOCALAPPDATA\\SpeakStoneWorker\\venv\\Scripts\\python.exe" model_pins.py
Linux:
    ~/.local/share/speakstone-worker/venv/bin/python model_pins.py
"""
import hashlib
import json
import os
import sys
from pathlib import Path


def install_dir():
    if len(sys.argv) > 1:
        return Path(sys.argv[1])
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "SpeakStoneWorker"
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "speakstone-worker"


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    root = install_dir()
    out = {"install": str(root), "model": {}, "extras": {}}
    model = root / "IndexTTS-2"
    meta = model / ".cache" / "huggingface" / "download"
    for f in sorted(model.glob("*")):
        if f.is_file():
            m = meta / (f.name + ".metadata")
            commit = m.read_text().splitlines()[0] if m.is_file() else None
            out["model"][f.name] = {"commit": commit, "sha256": sha256(f), "size": f.stat().st_size}
    note = model / ".fp16.json"
    if note.is_file():
        out["model_fp16_note"] = json.loads(note.read_text())
    hub = root / "hf" / "hub"
    for repo in sorted(hub.glob("models--*")):
        ref = repo / "refs" / "main"
        entry = {"refs_main": ref.read_text().strip() if ref.is_file() else None, "snapshots": {}}
        for snap in sorted((repo / "snapshots").glob("*")):
            entry["snapshots"][snap.name] = {str(p.relative_to(snap)).replace("\\", "/"): sha256(p)
                                             for p in sorted(snap.rglob("*")) if p.is_file()}
        out["extras"][repo.name[len("models--"):].replace("--", "/")] = entry
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
