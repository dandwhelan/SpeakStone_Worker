# Open decision: pin the Hugging Face model downloads

Status: **open**, noted 2026-12-12 (second review, PR #18). Nothing is changed yet. The owner decides when and how.

## The problem

Every other download is now pinned: uv and ffmpeg by their sha256 (`setup.PINNED_SHA256`, 1.2.39), index-tts by its full
commit (PR #18), and the app's own update by the fingerprint file in its release. The voice model files are not. They
come from Hugging Face by the moving `main` revision:

| Repo | Files | Loaded with |
| --- | --- | --- |
| `IndexTeam/IndexTTS-2` | `gpt.pth`, `s2mel.pth` (+ `config.yaml`, `bpe.model`) | `torch.load` (pickle) |
| `nvidia/bigvgan_v2_22khz_80band_256x` | `bigvgan_generator.pt` | `torch.load` (pickle) |
| `funasr/campplus` | `campplus_cn_common.bin` | `torch.load` (pickle) |
| `facebook/w2v-bert-2.0` | `model.safetensors` | safetensors (no code) |
| `amphion/MaskGCT` | `semantic_codec/model.safetensors` | safetensors (no code) |

A pickle can run any code when it is loaded. If one of the three upstream repos were taken over and a new `main` pushed:

- New installs would fetch it at setup (`setup.step_model` / `step_extras`) and in a Docker build (`docker/fetch_models.py`).
- `indextts2_worker.py --shrink-model` runs `torch.load` on `gpt.pth` before any check.
- **Installed PCs too:** the engine runs online on purpose (`runner.py` drops `HF_HUB_OFFLINE`, "a cached one only
  checked"), so its own `hf_hub_download` calls for the extras look at `main` again whenever it starts.

The model hash the site pins jobs to (`net_worker.compute_model_hash`) covers only the `IndexTTS-2` folder, and it is
computed on files that are loaded whether or not it matches. It keeps a wrong model from making lines; it does not stop
a bad file from being loaded.

## Why it was not a quick fix

- `revision=<commit>` in our own `snapshot_download` / `hf_hub_download` calls stores the files under
  `snapshots/<commit>/`, but the engine's own calls ask for `main`. Online, they would fetch `main` again anyway.
- Going offline (`HF_HUB_OFFLINE=1`) would stop that, but then the engine can only find a file through
  `refs/main`, which a pinned download does not write. A PC whose cache was filled by the engine itself keeps working
  only if `refs/main` points at the pinned commit.
- The pinned commits must be the ones the network's model hash was made from, or every PC would idle with
  `model_mismatch`.

## Options

1. **Pin and go offline (recommended).** Record the five commit ids (and the sha256 of the three pickle files) in
   `setup.py` and `docker/fetch_models.py`. Download with `revision=`, write `refs/main` to the pinned commit, check the
   pickle files' sha256 before first use, and start the engine with `HF_HUB_OFFLINE=1`. Installed PCs keep their files
   if the hashes match, and fetch the pinned ones once if not.
2. **Pin our downloads only.** Add `revision=` and the sha256 check to setup and the Docker build, and leave the engine
   online. This covers new installs, but installed PCs still follow `main`.
3. **Check, don't pin.** Keep `main`, but compare the three pickle files with a known sha256 before the engine starts,
   and refuse to start on a mismatch. Small change; a legitimate upstream update then needs a release here.
4. **Leave as is.** Accept the risk; the upstream repos are large organisations' official ones.

## What is needed first

The current commit ids of the five repos, and the sha256 of `gpt.pth`, `s2mel.pth`, `bigvgan_generator.pt` and
`campplus_cn_common.bin` as fetched today (`net_worker.KNOWN_FP16_CONTENT` already lists the float32 `gpt.pth`).
huggingface.co is not reachable from the review environment, so these come from a PC that has the files.
