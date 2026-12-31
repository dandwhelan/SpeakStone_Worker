#!/usr/bin/env python3
"""
indextts2_worker.py - IndexTTS-2 voice-line worker, run as a subprocess by net_worker.py.

Input   rows (a JSON batch file) whose model_engine is "indextts2".
Output  <sound_file>.ogg, 24 kHz mono Vorbis @ 32 kbps, levelled and encoded by runpod_worker.apply_post_fx_and_encode
        (imported: one level recipe for every clip), and the quality gate runpod_worker.qc_clip.
Resume  generation_provenance.jsonl with a recipe fingerprint; a clip with a valid file and a matching record is skipped.
Seed    the row's generation_seed, so a remake of unchanged text reproduces the same take (seed_salt changes it).
Modes   one batch per process (--batch-file ...), or --serve: load the model once and make one batch per request read
        from stdin (see serve()), so a run of jobs does not reload several GB of weights each time.

Run it in the IndexTTS-2 Python environment; it needs the weights in INDEXTTS2_DIR (a plain folder, not the
Hugging Face cache: that cache wants Windows symlinks, which an ordinary account may not create).
"""
import argparse
import contextlib
import hashlib
import json
import os
os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")   # less fragmentation: matters on an 8 GB card
# The graphics card does the work, so the CPU libraries need no thread per core. Each OpenBLAS thread sets memory aside
# when numpy is imported (about 1 GB in all on a 16-thread PC), and idle OpenMP threads spin for a while after every
# small job. Read once, at import: these lines must stay above numpy and torch. A value already set wins.
# MIMALLOC_PURGE_DELAY: on Windows torch's allocator keeps memory it has freed, so about 1 GB that only the model load
# needed stayed with the engine for good (measured 2026-12-31). 0 gives freed memory back to Windows at once.
for _k, _v in (("OPENBLAS_NUM_THREADS", "1"), ("OMP_NUM_THREADS", "2"), ("MKL_NUM_THREADS", "2"),
               ("MIMALLOC_PURGE_DELAY", "0")):
    os.environ.setdefault(_k, _v)
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import numpy as np
import soundfile as sf
import torch

import runpod_worker as rw   # shared helpers: level + encode, quality gate, seeds, validity check


def hf_cache_dir(env):
    """The folder the extra model files are kept in. An explicit HF_HUB_CACHE wins, then <HF_HOME>/hub, then the
    library's own default (None)."""
    if env.get("HF_HUB_CACHE"):
        return env["HF_HUB_CACHE"]
    if env.get("HF_HOME"):
        return str(Path(env["HF_HOME"]) / "hub")
    return None


def pin_hf_cache(env=None):
    """The engine sets HF_HUB_CACHE to './checkpoints/hf_cache' when it is imported: a path relative to the current
    folder. The worker runs each job in that job's own folder, so every job looked in an empty folder, fetched several
    GB again and deleted them with the job. huggingface_hub reads the setting once, when it is first imported, so
    importing it here, with an absolute path, makes the engine's later change harmless."""
    env = os.environ if env is None else env
    cache = hf_cache_dir(env)
    if cache:
        cache = str(Path(cache).resolve())
        env["HF_HUB_CACHE"] = cache
    if env is os.environ:
        try:
            # the package loads its parts lazily: name the constants module, or the setting is still unread
            import huggingface_hub.constants  # noqa: F401  (must happen before indextts.infer_v2 is imported)
        except ImportError:
            pass
    return cache


HF_CACHE = pin_hf_cache()

ENGINE = "indextts2"
MODEL_REPO = "IndexTeam/IndexTTS-2"
MODEL_DIR = Path(os.environ.get("INDEXTTS2_DIR", str(Path(__file__).resolve().parent / "models" / "IndexTTS-2")))
# IndexTTS-2's accel engine uses flash-attn and samples with temperature only. It ignores num_beams, top_k, top_p and
# repetition_penalty (gpt/model_v2.py inference_speech at commit 830f6f8), so its takes do not follow the recipe.
USE_ACCEL = os.environ.get("IDX2_USE_ACCEL") == "1"
EMO_ALPHA = 1.0          # the table below is the effective strength: the vector goes in as written (total capped at 0.8)

# The row's line_emotion -> IndexTTS-2's emotion vector
# [happy, angry, sad, afraid, disgusted, melancholic, surprised, calm]. Tuned by ear (2026-11-02): one clip, all eight emotions at 0.8 were usable, at 0.4 none
# were ("mild" was too close to no emotion); all four mixes were usable (urgent = angry .3 + afraid .3 + surprised .2,
# excited = happy .5 + surprised .3, grim, warm); the sentence mode worked for 2 of 4 (not used here). So single strong
# emotions sit at 0.7-0.8, soft ones lower, and anger stays at 0.7: no shouted or strained lines.
# Surprised is toned down ("too manic" at 0.7): 0.4 alone, and its share in the mixes
# scaled by 0.6875, the factor the model authors' own web UI applies to it. An emotion not listed (neutral, questioning, curious, ...) gets calm 0.5 only (NEUTRAL_CALM, see
# emotion_vector): with no vector the model copies the source clip's own energy, which sounded like exclaiming.
_H, _A, _S, _F, _D, _M, _U, _C = range(8)


def _vec(**kw):
    v = [0.0] * 8
    for k, x in kw.items():
        v[{"happy": _H, "angry": _A, "sad": _S, "afraid": _F, "disgusted": _D, "melancholic": _M,
           "surprised": _U, "calm": _C}[k]] = x
    return v


EMOTION_VECTORS = {
    # happy family
    "happy": _vec(happy=0.8), "joy": _vec(happy=0.8), "warm": _vec(happy=0.4, calm=0.3), "proud": _vec(happy=0.6),
    "amusement": _vec(happy=0.7), "excitement": _vec(happy=0.5, surprised=0.2), "optimism": _vec(happy=0.5),
    "admiration": _vec(happy=0.5), "gratitude": _vec(happy=0.4, calm=0.3), "love": _vec(happy=0.5, calm=0.3),
    "caring": _vec(happy=0.3, calm=0.4), "relief": _vec(happy=0.3, calm=0.4), "approval": _vec(happy=0.3),
    # angry family (firm, not screamed)
    "angry": _vec(angry=0.7), "threat": _vec(angry=0.5, calm=0.2), "forceful": _vec(angry=0.5),
    "annoyance": _vec(angry=0.4), "spiteful": _vec(angry=0.4, disgusted=0.2), "disapproval": _vec(angry=0.3),
    "sarcasm": _vec(disgusted=0.2, happy=0.2),
    # sad family
    "sad": _vec(sad=0.8), "grief": _vec(sad=0.8), "dismay": _vec(sad=0.5, afraid=0.2), "weary": _vec(melancholic=0.6),
    "disappointment": _vec(sad=0.6), "remorse": _vec(sad=0.6), "solemn": _vec(melancholic=0.5, calm=0.3),
    "ominous": _vec(melancholic=0.4, angry=0.2, calm=0.2),   # the "grim" mix
    # afraid / urgent
    "terrified": _vec(afraid=0.8), "distress": _vec(afraid=0.5, sad=0.3), "nervous": _vec(afraid=0.5),
    "embarrassment": _vec(afraid=0.3),
    "urgent": _vec(angry=0.3, afraid=0.3, surprised=0.14),   # the "urgent" mix
    # the rest
    "surprise": _vec(surprised=0.4), "disgust": _vec(disgusted=0.8), "confusion": _vec(surprised=0.27, afraid=0.2),
}


NEUTRAL_CALM = 0.5   # a plain line gets this much "calm" (calm test 2026-11-02: base was "exclaiming too much")
MAX_SPLIT_WORDS = 45 # split long passages into <=45-word sentence/clause pieces with 0.0s gap


def split_long_text(text, max_words=MAX_SPLIT_WORDS):
    """Split passages over max_words at sentence boundaries, then clause boundaries, then words."""
    sents = re.split(r'(?<=[.!?])\s+', (text or '').strip())
    out, cur = [], ''
    for s in sents:
        subs = [s] if len(s.split()) <= max_words else re.split(r'(?<=[,;:])\s+', s)
        for sub in subs:
            while len(sub.split()) > max_words:
                w = sub.split()
                out.append(' '.join(w[:max_words]))
                sub = ' '.join(w[max_words:])
            if cur and len(cur.split()) + len(sub.split()) > max_words:
                out.append(cur)
                cur = sub
            else:
                cur = (cur + ' ' + sub).strip()
    if cur:
        out.append(cur)
    return out or [text]


def emotion_vector(row):
    """The emotion vector for a row. A row can carry its own "emo_vector" (a list of 8). A line with no mapped emotion
    (neutral, questioning, curious, desire, realization, or untagged) gets calm only: with no vector the model copies the
    source clip's own energy, which made every base take sound like it was exclaiming (in the calm test no base take
    was accepted and calm 0.3 to 0.7 all were; 0.5 was the middle)."""
    v = row.get("emo_vector")
    if not (isinstance(v, (list, tuple)) and len(v) == 8):
        v = EMOTION_VECTORS.get((row.get("line_emotion") or "").strip().lower())
    if not v:
        v = _vec(calm=NEUTRAL_CALM)
    v = [float(x) for x in v]
    # IndexTTS-2's own rule (infer_v2.normalize_emo_vec): the emotions' total, after the alpha scale, stays at 0.8 or less;
    # beyond that the speaker's own emotion weight (1 - sum) would go negative and the voice distorts.
    total = sum(v) * EMO_ALPHA
    if total > 0.8:
        v = [x * 0.8 / total for x in v]
    return v


STRONG_EMOTION_AT = 0.5   # an emotion value (first seven slots, not calm) at or above this is a "strong" line
ENGINE_DEFAULT_BEAMS = 3  # infer_v2's own default


def beams_for(vec, environ=None):
    """num_beams for one line (blind A/B of 131 lines, 2026-11-07): 1 beam when the
    emotion vector carries a strong non-calm emotion (any of the first seven values >= 0.5), else 3 (neutral / calm-only /
    no vector). Env IDX2_NUM_BEAMS overrides everything (A/B runs); IDX2_BEAMS_BY_EMOTION=0 turns the rule off (engine
    default 3). Returns an int."""
    env = os.environ if environ is None else environ
    forced = (env.get("IDX2_NUM_BEAMS") or "").strip()
    if forced:
        return int(forced)
    if (env.get("IDX2_BEAMS_BY_EMOTION") or "1").strip() == "0":
        return ENGINE_DEFAULT_BEAMS
    try:
        strong = bool(vec) and any(float(x) >= STRONG_EMOTION_AT for x in list(vec)[:7])
    except (TypeError, ValueError):
        strong = False
    return 1 if strong else ENGINE_DEFAULT_BEAMS


def model_revision():
    """The weights are a plain folder, so there is no commit hash: fingerprint config.yaml (it names every file)."""
    cfg = MODEL_DIR / "config.yaml"
    h = hashlib.sha256(cfg.read_bytes()).hexdigest()[:12] if cfg.exists() else "missing"
    return f"{MODEL_REPO}@cfg-{h}"


def fp_bitrate(bitrate):
    """"lossless" counts as 32k: the clip that ships is the same 32k Vorbis, encoded once at install instead of here
    (2026-11-16), so a clip made either way is not remade."""
    b = str(bitrate).lower()
    return "32k" if b == "lossless" else b


def recipe_fingerprint(row, revision, bitrate):
    vec = emotion_vector(row)
    payload = "|".join(str(x) for x in (
        row["text_hash"], row["profile_key"], row["canonical_reference_clip"], ENGINE, revision,
        json.dumps(vec) if vec else "", EMO_ALPHA if vec else "", rw.compute_generation_seed(row),
        row.get("post_af", "") or "", fp_bitrate(bitrate), rw.OUTPUT_SAMPLE_RATE, rw.OUTPUT_CHANNELS))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


HEADROOM_PEAK = 0.98      # a clip whose float peak is over this is scaled to exactly this (plain gain, no limiter)
HEADROOM_PRESCALE = 0.5   # infer_v2 hands back int16 after clamp(32767*wav); the wave is halved first so peaks up to +6 dB survive
_HEADROOM_HOOKED = False


def headroom_enabled(environ=None):
    """The clipping fix (owner 2026-11-16, ten loud lines A/B: the headroom take "is better"; "Yes, ship it"). ON by
    default since worker 1.2.21; IDX2_HEADROOM=0 turns it off. Until then loud takes (shouts, deep voices) were clamped
    at full scale twice inside the model, measured 0.01-0.8% of samples cut on takes peaking at 1.05-1.49x."""
    env = os.environ if environ is None else environ
    return (env.get("IDX2_HEADROOM") or "1").strip() != "0"


def headroom_scale(arr, target=HEADROOM_PEAK):
    """Whole-clip gain so the peak is at most `target`. Returns (array, gain). No limiter, no change when already under."""
    peak = float(np.max(np.abs(arr))) if len(arr) else 0.0
    if peak > target:
        gain = target / peak
        return (arr * gain).astype(np.float32), gain
    return arr, 1.0


def int16_to_float(w, prescale=1.0):
    """The model's int16 output as float. With the headroom hook the model output was halved (prescale=0.5) before the
    int16 clamp, so dividing it back recovers the float wave from BEFORE infer_v2's clamp (values over 1.0 intact)."""
    arr = np.asarray(w).astype(np.float32) / 32768.0
    return arr / prescale if prescale != 1.0 else arr


def _bounds(args, kw):
    lo = args[0] if len(args) > 0 else kw.get("min")
    hi = args[1] if len(args) > 1 else kw.get("max")
    return lo, hi


def install_headroom_hook():
    """Keep the loud peaks the model makes, without editing the installed package. Two clamps cut them:
      1. BigVGAN's last step, torch.clamp(x, -1, 1) (its config has use_tanh_at_final=false): let that one call through;
      2. infer_v2's torch.clamp(32767 * wav, -32767, 32767): halve the wave first (HEADROOM_PRESCALE).
    Each module gets a thin torch proxy whose clamp changes only that exact call; every other attribute is the real torch.
    The A/B of 2026-11-16 found that hooking only (2) changed nothing: (1) had already cut every peak to 1.0."""
    global _HEADROOM_HOOKED
    import indextts.infer_v2 as iv
    import indextts.s2mel.modules.bigvgan.bigvgan as bv

    def proxy(real, match, scale):
        if getattr(real, "_idx2_headroom", False):
            return real

        class _TorchProxy:
            _idx2_headroom = True

            def __getattr__(self, name):
                return getattr(real, name)

            def clamp(self, x, *args, **kw):
                if match(*_bounds(args, kw)):
                    if scale is None:
                        return x
                    x = x * scale
                return real.clamp(x, *args, **kw)

        return _TorchProxy()

    bv.torch = proxy(bv.torch, lambda lo, hi: lo == -1.0 and hi == 1.0, None)
    iv.torch = proxy(iv.torch, lambda lo, hi: lo == -32767.0 and hi == 32767.0, HEADROOM_PRESCALE)
    _HEADROOM_HOOKED = True
    return True


def headroom_prescale():
    """What the model output was scaled by before its int16 clamp: HEADROOM_PRESCALE once the hook is in, else 1."""
    return HEADROOM_PRESCALE if _HEADROOM_HOOKED else 1.0


def gpt_sdpa_enabled(environ=None):
    """Use PyTorch's built-in SDPA/FlashAttention for GPT-2 instead of eager attention (same weights, no extra
    packages; A/B approved 2026-12-13). IDX2_GPT_SDPA=0 turns it off."""
    env = os.environ if environ is None else environ
    return (env.get("IDX2_GPT_SDPA") or "1").strip() != "0"


def s2mel_fp16_enabled(environ=None):
    """Run s2mel's CFM diffusion in float16 (10-bit precision, matches FP32 >4 kHz clarity and LUFS while halving
    diffusion VRAM and speeding up 8 GB cards by up to +47%; A/B approved 2026-12-13). IDX2_S2MEL_FP16=0 turns it off."""
    env = os.environ if environ is None else environ
    return (env.get("IDX2_S2MEL_FP16") or "1").strip() != "0"


def install_s2mel_fp16_hook(tts):
    """Cast s2mel's CFM module directly to float16 and run its inference under autocast(float16, cache_enabled=False).
    Casting the weights directly avoids duplicating FP32 + FP16 weights in VRAM (which caused 8 GB spill under plain
    autocast). Includes an automatic FP32 fallback if any clip ever produces NaN/Inf."""
    s2mel = getattr(tts, "s2mel", None)
    models = getattr(s2mel, "models", None)
    cfm = models.get("cfm") if isinstance(models, dict) else None
    if cfm is None or getattr(cfm, "_idx2_s2mel_fp16", False):
        return False
    cfm.to(torch.float16)
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    orig_infer = cfm.inference
    state = {"fp16": True}

    def wrapped_infer(*args, **kwargs):
        if state["fp16"]:
            with torch.amp.autocast("cuda", dtype=torch.float16, cache_enabled=False):
                out = orig_infer(*args, **kwargs)
            if torch.is_tensor(out) and not torch.isfinite(out).all():
                print("[warn] s2mel fp16 produced non-finite values; falling back to fp32 for this and future clips",
                      file=sys.stderr, flush=True)
                state["fp16"] = False
                cfm.to(torch.float32)
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                return orig_infer(*args, **kwargs)
            return out
        return orig_infer(*args, **kwargs)

    cfm.inference = wrapped_infer
    cfm._idx2_s2mel_fp16 = True
    return True


def _build_indextts2(IndexTTS2, kw, use_sdpa):
    """Instantiate IndexTTS2, temporarily defaulting transformers.GPT2Config to attn_implementation='sdpa' when
    use_sdpa is True, and always restoring the original class afterwards."""
    if not use_sdpa:
        return IndexTTS2(**kw)
    import transformers
    import indextts.gpt.model_v2 as mv2
    orig_t = transformers.GPT2Config
    orig_m = getattr(mv2, "GPT2Config", orig_t)

    class _SdpaGPT2Config(orig_t):
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("attn_implementation", "sdpa")
            super().__init__(*args, **kwargs)

    transformers.GPT2Config = _SdpaGPT2Config
    mv2.GPT2Config = _SdpaGPT2Config
    try:
        return IndexTTS2(**kw)
    finally:
        transformers.GPT2Config = orig_t
        mv2.GPT2Config = orig_m


W2V_LAYERS = 17      # infer_v2.get_emb reads hidden_states[17] of the voice encoder: the output of its 17th layer of 24


def lean_load_enabled(environ=None):
    """Load the model with less memory (lean_load). IDX2_LEAN_LOAD=0 turns it off."""
    env = os.environ if environ is None else environ
    return (env.get("IDX2_LEAN_LOAD") or "1").strip() != "0"


@contextlib.contextmanager
def lean_load(half_gpt):
    """While the model is built, use less memory for the same weights:
      * checkpoints are mapped from disk instead of read into memory whole, next to the model they are copied into;
      * the GPT is narrowed to float16 before its weights go in, not after it is on the card (`half_gpt`, as use_fp16):
        the same rounding of the same numbers, without the full-size copy;
      * the voice encoder is built without its last 7 layers. The engine reads the output of layer 17 and nothing after
        it, so those layers only took memory and time.
    Everything is put back afterwards."""
    import indextts.infer_v2 as iv
    import indextts.utils.maskgct_utils as mu
    orig_load, orig_ckpt, orig_w2v = torch.load, iv.load_checkpoint, mu.Wav2Vec2BertModel

    def load(f, *args, **kw):
        if isinstance(f, (str, os.PathLike)) and kw.get("map_location") == "cpu" and "mmap" not in kw:
            try:
                return orig_load(f, *args, mmap=True, **kw)
            except (RuntimeError, ValueError, OSError):
                pass                             # a file in the old format cannot be mapped: read it as before
        return orig_load(f, *args, **kw)

    def checkpoint(model, path):
        return orig_ckpt(model.half() if half_gpt else model, path)

    class ShortW2v(orig_w2v):
        _keys_to_ignore_on_load_unexpected = [r"^encoder\.layers\.(1[7-9]|2\d)\."]   # left out on purpose: no warning

        @classmethod
        def from_pretrained(cls, name, **kw):
            return super().from_pretrained(name, num_hidden_layers=W2V_LAYERS, **kw)

    torch.load, iv.load_checkpoint, mu.Wav2Vec2BertModel = load, checkpoint, ShortW2v
    try:
        yield
    finally:
        torch.load, iv.load_checkpoint, mu.Wav2Vec2BertModel = orig_load, orig_ckpt, orig_w2v


HF_REQUIRED_REPOS = (
    "models--amphion--MaskGCT",
    "models--facebook--w2v-bert-2.0",
    "models--funasr--campplus",
    "models--nvidia--bigvgan_v2_22khz_80band_256x",
)


def _hf_cache_complete(cache_dir):
    """True when all four HF repos IndexTTS-2 loads are already cached locally, so load_model() can skip per-file
    network metadata checks and fall back to online only if a file is missing."""
    if not cache_dir:
        return False
    root = Path(cache_dir)
    for repo in HF_REQUIRED_REPOS:
        snaps = root / repo / "snapshots"
        try:
            if not snaps.is_dir() or not any(snaps.iterdir()):
                return False
        except OSError:
            return False
    return True


def _set_hf_offline(enabled):
    if enabled:
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
    else:
        os.environ.pop("HF_HUB_OFFLINE", None)
        os.environ.pop("TRANSFORMERS_OFFLINE", None)
    try:
        import huggingface_hub.constants as _hfc
        _hfc.HF_HUB_OFFLINE = bool(enabled)
    except ImportError:
        pass
    try:
        import transformers.utils.hub as _tuh
        if hasattr(_tuh, "_is_offline_mode"):
            _tuh._is_offline_mode = bool(enabled)
    except ImportError:
        pass


def load_model(device):
    if not (MODEL_DIR / "config.yaml").exists():
        print(f"[FATAL] IndexTTS-2 weights not found in {MODEL_DIR} (set INDEXTTS2_DIR, or download "
              f"{MODEL_REPO} there with snapshot_download(local_dir=...)).", file=sys.stderr)
        sys.exit(1)
    try_offline = _hf_cache_complete(HF_CACHE)
    if try_offline:
        # Set before importing indextts.infer_v2 so transformers reads TRANSFORMERS_OFFLINE at import time too.
        _set_hf_offline(True)
    import indextts.infer_v2
    class DummyQwenEmotion:
        def __init__(self, *args, **kwargs):
            pass
        def inference(self, *args, **kwargs):
            return {}
    indextts.infer_v2.QwenEmotion = DummyQwenEmotion
    if HF_CACHE:
        os.environ["HF_HUB_CACHE"] = HF_CACHE          # the import above overwrote it; put the real folder back
    try:
        from huggingface_hub import constants as _hfc
        print(f"[IndexTTS-2] model cache: {_hfc.HF_HUB_CACHE}", flush=True)
    except ImportError:
        pass
    from indextts.infer_v2 import IndexTTS2
    kw = dict(cfg_path=str(MODEL_DIR / "config.yaml"), model_dir=str(MODEL_DIR), use_fp16=(device == "cuda"),
              device=device, use_cuda_kernel=os.environ.get("IDX2_CUDA_KERNEL") == "1",
              use_deepspeed=os.environ.get("IDX2_DEEPSPEED") == "1",
              use_accel=USE_ACCEL)   # needs flash-attn; timing test 2026-11-07
    use_sdpa = (device == "cuda") and gpt_sdpa_enabled()

    def build():
        with lean_load(kw["use_fp16"]) if lean_load_enabled() else contextlib.nullcontext():
            return _build_indextts2(IndexTTS2, kw, use_sdpa)

    tts = None
    offline_err = None
    if try_offline:
        try:
            tts = build()
        except Exception as e:
            offline_err = str(e)
        finally:
            _set_hf_offline(False)
    if tts is None:
        if offline_err is not None:
            # Retry outside the except block so the traceback no longer holds any half-built model on the GPU.
            print(f"[IndexTTS-2] offline cache load fell back to online: {offline_err}", flush=True)
            import gc
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        tts = build()
    if use_sdpa:
        print("[IndexTTS-2] GPT SDPA attention on", flush=True)
    if USE_ACCEL:
        print("[warn] IDX2_USE_ACCEL=1: the accel engine ignores num_beams and repetition_penalty", file=sys.stderr)
    # The text-emotion model (Qwen 0.6B, ~1.2 GB on the GPU) is only used for emo_text; we always give an emotion VECTOR, so it
    # sits idle. On an 8 GB RunPod RTX 3070 the worker died with CUDA out of memory on the first long line (2026-11-04: beam-search
    # cache, 7.64 GiB in use); on Windows the driver spills into system RAM, which hid it here. Freeing it changes no output.
    try:
        import gc
        import torch
        if getattr(tts, "qwen_emo", None) is not None:
            tts.qwen_emo.model = None
            tts.qwen_emo = None
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception as e:
        print(f"[warn] could not free the text-emotion model: {e}", file=sys.stderr)
    if device == "cuda" and s2mel_fp16_enabled():
        if install_s2mel_fp16_hook(tts):
            print("[IndexTTS-2] s2mel fp16 on: CFM diffusion in float16 (cache_enabled=False, FP32 NaN fallback)",
                  flush=True)
    if headroom_enabled():
        install_headroom_hook()
        print("[IndexTTS-2] headroom on: loud peaks kept, clip peak held at <= 0.98 before levelling", flush=True)
    return tts


# References are 5 to 10 seconds. A hostile queue could send a 20 MB clip that expands to hundreds of MB of wav, so the
# conversion stops reading after this many seconds (2026-11-14 review).
REF_MAX_SECONDS = 30


def prepare_reference(refs_dir, ref_clip, cache_dir):
    """IndexTTS-2 reads a wav and the references are mostly Ogg, so each clip is converted once (24 kHz mono) and
    reused. In serve mode cache_dir outlives the job, so the next job with the same voice does not convert it again.
    The name carries the source file's size and modification time, so a changed source never reuses an old wav. The
    wav is written under a temporary name first, so a process killed mid-convert leaves no half file in the cache."""
    src = Path(refs_dir) / ref_clip
    st = src.stat()
    cache_dir.mkdir(parents=True, exist_ok=True)
    out = cache_dir / f"{Path(ref_clip).stem}_{st.st_size}_{st.st_mtime_ns}.wav"
    if not out.exists():
        part = out.with_name(out.stem + f".{os.getpid()}.part.wav")
        r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-ac", "1", "-ar", "24000",
                            "-t", str(REF_MAX_SECONDS), str(part)], capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            try:
                part.unlink()
            except OSError:
                pass
            raise RuntimeError(f"reference convert failed for {ref_clip}: {r.stderr[-300:]}")
        os.replace(str(part), str(out))
    return out


# Network jobs hand the engine its voice samples as bytes, never as files: a donor's voice is not left on a volunteer's
# disk. The clip is decoded through ffmpeg's pipes to the same 16-bit 24 kHz mono a converted wav holds, and the engine
# reads it through MEM_PREFIX names that install_memory_loader() resolves, so a take is made from the same samples
# either way.
MEM_PREFIX = "mem:"
REF_SR = 24000


def decode_reference(data, name="reference"):
    """Clip bytes (Ogg or wav) -> float32 mono samples at REF_SR, the values soundfile reads from a pcm_s16le wav."""
    r = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-ac", "1", "-ar", str(REF_SR),
                        "-t", str(REF_MAX_SECONDS), "-f", "s16le", "pipe:1"], input=data, capture_output=True, timeout=60)
    if r.returncode != 0 or not r.stdout:
        raise RuntimeError(f"reference convert failed for {name}: {r.stderr.decode('utf-8', 'replace')[-300:]}")
    pcm = r.stdout[:len(r.stdout) - len(r.stdout) % 2]
    out = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    out /= 32768.0                                       # in place: the same values, one array to pin and wipe
    pin(out)
    return out


def install_memory_loader(tts):
    """Let tts read a MEM_PREFIX name from its one store (name -> samples at REF_SR), and return that store. Installed
    once per loaded model: a serve process runs many batches, and wrapping again each time would stack a wrapper per
    batch for the life of the process. Mirrors infer_v2._load_and_cut_audio at 830f6f8: librosa.load(path) resamples
    to librosa's default 22050 Hz, or to `sr` when given, and librosa.resample is the same soxr_hq step load() uses, so
    the conditioning matches what reading the converted wav gave."""
    store = getattr(tts, "_ss_mem_store", None)
    if store is not None:
        return store
    store = {}
    orig = tts._load_and_cut_audio

    def load(audio_path, max_audio_length_seconds, verbose=False, sr=None):
        if not (isinstance(audio_path, str) and audio_path.startswith(MEM_PREFIX)):
            return orig(audio_path, max_audio_length_seconds, verbose, sr)
        import librosa
        target = sr or 22050
        audio = librosa.resample(store[audio_path], orig_sr=REF_SR, target_sr=target) if target != REF_SR \
            else store[audio_path]
        audio = torch.tensor(np.ascontiguousarray(audio, dtype=np.float32)).unsqueeze(0)
        cap = int(max_audio_length_seconds * target)
        return (audio[:, :cap] if audio.shape[1] > cap else audio), target

    tts._load_and_cut_audio = load
    tts._ss_mem_store = store
    return store


# ----------------------------------------------------------------------------------------------- voices kept off disk
# A reference clip is a person's voice and lives only in memory for its job (1.2.27). The OS may still write memory to
# disk: to swap when RAM runs short, or as a core dump when a process crashes. pin() asks it to keep a buffer in RAM
# (mlock / VirtualLock) and release() wipes and unpins it when the job ends. Python makes passing copies this cannot
# reach (a base64 string on its way to the engine, ffmpeg's pipe), so this narrows the window rather than closing it;
# every call is best effort and never raises. The same helpers live in net_worker.py; change both together.
_PINNED = {}


def no_core_dumps():
    """A crash must not write the process's memory, voices included, to a core file. RLIMIT_CORE, not
    PR_SET_DUMPABLE: a non-dumpable process hides /proc/<pid>/exe, which the app reads to know its worker is running."""
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ImportError, ValueError, OSError):
        pass


def _span(buf):
    import ctypes
    if isinstance(buf, bytearray):
        n = len(buf)
        return (ctypes.addressof((ctypes.c_char * n).from_buffer(buf)) if n else 0), n
    return int(buf.ctypes.data), int(buf.nbytes)          # a numpy array


def pin(buf):
    """Keep buf (a bytearray or numpy array) out of swap. -> True when the OS agreed."""
    try:
        import ctypes
        addr, n = _span(buf)
        if not n:
            return False
        if os.name == "nt":
            from ctypes import wintypes
            k = ctypes.WinDLL("kernel32")
            k.VirtualLock.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            k.VirtualLock.restype = wintypes.BOOL
            ok = bool(k.VirtualLock(ctypes.c_void_p(addr), ctypes.c_size_t(n)))
            if not ok:                                   # the working-set minimum is too small: grow it, try once more
                k.GetCurrentProcess.restype = wintypes.HANDLE
                k.GetProcessWorkingSetSize.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_size_t),
                                                       ctypes.POINTER(ctypes.c_size_t)]
                k.GetProcessWorkingSetSize.restype = wintypes.BOOL
                k.SetProcessWorkingSetSize.argtypes = [wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t]
                k.SetProcessWorkingSetSize.restype = wintypes.BOOL
                lo, hi = ctypes.c_size_t(), ctypes.c_size_t()
                h = k.GetCurrentProcess()
                if k.GetProcessWorkingSetSize(h, ctypes.byref(lo), ctypes.byref(hi)):
                    k.SetProcessWorkingSetSize(h, ctypes.c_size_t(lo.value + n + (1 << 20)),
                                               ctypes.c_size_t(max(hi.value, lo.value + n + (1 << 21))))
                    ok = bool(k.VirtualLock(ctypes.c_void_p(addr), ctypes.c_size_t(n)))
        else:
            libc = ctypes.CDLL(None, use_errno=True)
            libc.mlock.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            ok = libc.mlock(ctypes.c_void_p(addr), ctypes.c_size_t(n)) == 0
        if ok:
            _PINNED[id(buf)] = (addr, n)
        return ok
    except Exception:                                    # noqa: BLE001 - best effort by design
        return False


def release(buf):
    """Overwrite buf with zeros and unpin it. Safe on a buffer that was never pinned."""
    try:
        if isinstance(buf, bytearray):
            buf[:] = bytes(len(buf))
        else:
            buf.fill(0)
    except Exception:                                    # noqa: BLE001
        pass
    span = _PINNED.pop(id(buf), None)
    if not span:
        return
    try:
        import ctypes
        if os.name == "nt":
            k = ctypes.windll.kernel32
            k.VirtualUnlock.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            k.VirtualUnlock(ctypes.c_void_p(span[0]), ctypes.c_size_t(span[1]))
        else:
            libc = ctypes.CDLL(None)
            libc.munlock.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            libc.munlock(ctypes.c_void_p(span[0]), ctypes.c_size_t(span[1]))
    except Exception:                                    # noqa: BLE001
        pass


def seed_all(seed):
    """Every RNG the engine may draw from, set right before a line (or a piece of a split line) is made."""
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def by_voice(pending):
    """Lines that share a voice sample next to each other, first-seen voice first, each voice's lines in their own
    order. The engine keeps the last voice sample's setup and redoes it whenever the sample changes, so a batch that
    jumps between voices pays for that setup again and again. The seed is set per line, so the order changes no take."""
    first = {}
    for i, (r, _) in enumerate(pending):
        first.setdefault(r["canonical_reference_clip"], i)
    return sorted(pending, key=lambda p: first[p[0]["canonical_reference_clip"]])


def run_batch(tts, batch_file, output_dir, references, bitrate="32k", device="cuda", ref_cache=None):
    """Make one batch file. -> exit code (0 all made or held, 1 a failure). `tts` is a loaded model, or None to load
    one only if a line needs making (the one-shot command). `references` is a folder of clips, or a dict of clip name
    -> bytes held in memory (network jobs), in which case nothing about a reference is written to disk. `ref_cache` is a folder that keeps converted references
    between batches (serve mode); None keeps them in the batch's own temporary folder, as the one-shot command always
    did. Paths are made absolute first: in serve mode the process does not run in the job's folder."""
    batch = Path(batch_file).resolve()
    out = Path(output_dir).resolve()
    in_memory = isinstance(references, dict)
    refs = None if in_memory else Path(references).resolve()
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / ".tmp_indextts2"
    tmp.mkdir(exist_ok=True)
    all_rows = json.loads(batch.read_text(encoding="utf-8"))
    rows = [r for r in all_rows if r.get("model_engine") == ENGINE]
    print(f"[IndexTTS-2] {batch.name}: {len(rows)} of {len(all_rows)} rows are this engine's", flush=True)
    if not rows:
        return 0

    if in_memory:
        missing = sorted({r["canonical_reference_clip"] for r in rows if r["canonical_reference_clip"] not in references})
    else:
        missing = sorted({r["canonical_reference_clip"] for r in rows
                          if not (refs / r["canonical_reference_clip"]).exists()})
    if missing:
        where = "the job's memory" if in_memory else refs
        print(f"[FATAL] Missing {len(missing)} reference files in {where}: {missing[:10]}", file=sys.stderr)
        return 1
    mem = {}           # this batch's decoded voices, made on first use and emptied when the batch ends

    revision = model_revision()
    prov_path = out / "generation_provenance.jsonl"
    prov = {}
    if prov_path.exists():
        for line in prov_path.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                prov[rec["sound_file"]] = rec
            except (ValueError, KeyError):
                pass
    qc_log = out / rw.QC_LOG
    qc_held = {}
    if qc_log.exists():
        for line in qc_log.read_text(encoding="utf-8").splitlines():
            try:
                k = json.loads(line).get("sound_file")
            except ValueError:
                continue
            if k:
                qc_held[k] = qc_held.get(k, 0) + 1

    pending, skipped, held = [], 0, 0
    for r in rows:
        sf_name = r["sound_file"]
        fp = recipe_fingerprint(r, revision, bitrate)
        final = out / sf_name
        if final.exists() and rw.is_valid_output(final) and prov.get(sf_name, {}).get("recipe_fingerprint") == fp:
            skipped += 1
            continue
        if qc_held.get(sf_name, 0) >= rw.QC_TRIES:
            held += 1
            continue
        pending.append((r, fp))
    pending = by_voice(pending)
    print(f"[IndexTTS-2] {len(pending)} to make, {skipped} already made, {held} held by QC", flush=True)

    done = failed = 0
    failures = []
    t_start = time.time()
    if pending:
        if tts is None:
            if device == "cuda" and not torch.cuda.is_available():
                print("[FATAL] CUDA requested but not available.", file=sys.stderr)
                return 1
            tts = load_model(device)
        if in_memory:
            mem = install_memory_loader(tts)
            mem.clear()
        host = socket.gethostname()
        with open(prov_path, "a", encoding="utf-8") as pf:
            lock = threading.Lock()
            stats = {"done": 0, "held": 0, "failed": 0}
            # Post-processing (wav write, ffmpeg level + Ogg encode, QC) runs on two helper threads while the GPU makes the
            # next line. The seed is set per line right before infer, so the order lines finish in changes nothing in a take.
            pool = ThreadPoolExecutor(max_workers=2)
            futs = []

            def finish(row, fp, seed, vec, beams, sr, w, wav_path, ogg_path, t_infer):
                sf_name = row["sound_file"]
                text = row["cleaned_text"]
                t_fin = time.time()
                try:
                    arr = int16_to_float(w, headroom_prescale())
                    if arr.ndim > 1:
                        arr = arr.reshape(arr.shape[0], -1).mean(axis=1)
                    if headroom_prescale() != 1.0:
                        arr, _gain = headroom_scale(arr)
                    else:
                        peak = float(np.max(np.abs(arr))) if len(arr) else 0.0
                        if peak > 1.0:
                            arr = arr / peak * 0.98
                    sf.write(str(wav_path), arr, sr)
                    level = rw.apply_post_fx_and_encode(wav_path, ogg_path, row.get("post_af", ""), bitrate=bitrate,
                                                        shout="!" in (text or ""))
                    dur, osr, och = rw.get_audio_info(ogg_path)
                    if dur <= 0.05 or osr != rw.OUTPUT_SAMPLE_RATE or och != rw.OUTPUT_CHANNELS:
                        raise ValueError(f"encoded audio failed validation (duration={dur}s, sr={osr}, channels={och})")
                    why = rw.qc_clip(dur, text)
                    if not why and (level or {}).get("silent"):
                        why = "silent clip (no sound to measure)"
                    if why:      # a loop, a runaway or a sliver: waits in _held_qc/ for a listen, next run uses the next seed
                        held_dir = out / rw.QC_HELD_DIR
                        held_dir.mkdir(exist_ok=True)
                        os.replace(str(ogg_path), str(held_dir / sf_name))
                        rec = json.dumps({"sound_file": sf_name, "why": why, "duration_sec": round(dur, 3),
                                          "generation_seed": seed, "profile_key": row["profile_key"],
                                          "npc_name": row.get("npc_name", ""), "hostname": host, "engine": ENGINE,
                                          "timestamp": datetime.now(timezone.utc).isoformat()}, ensure_ascii=False)
                        with lock:      # two finish threads can hold lines at the same moment, so writes take the lock
                            with open(qc_log, "a", encoding="utf-8") as qf:
                                qf.write(rec + "\n")
                            stats['held'] += 1
                        print(f"[QC] held {sf_name}: {why}", flush=True)
                        return
                    os.replace(str(ogg_path), str(out / sf_name))
                    gen = t_infer + (time.time() - t_fin)
                    rec = {"sound_file": sf_name, "text_hash": row["text_hash"], "recipe_fingerprint": fp,
                           "profile_key": row["profile_key"], "npc_name": row.get("npc_name", ""),
                           "canonical_reference_clip": row["canonical_reference_clip"], "ref_text": row.get("ref_text", ""),
                           "model_engine": ENGINE, "model_revision": revision, "generation_seed": seed,
                           "line_emotion": row.get("line_emotion", ""), "emo_vector": vec, "emo_alpha": EMO_ALPHA if vec else None,
                           "num_beams": 1 if USE_ACCEL else beams,   # the accel engine ignores num_beams
                           "post_af": row.get("post_af", ""), "bitrate": bitrate, "headroom": headroom_prescale() != 1.0,
                           "measured_lufs": (level or {}).get("measured_lufs"), "level": (level or {}).get("level"),
                           "level_recipe": (level or {}).get("level_recipe"), "duration_sec": round(dur, 3),
                           "gen_time_sec": round(gen, 3), "rtf": round(gen / dur, 3) if dur > 0 else 0.0,
                           "timestamp": datetime.now(timezone.utc).isoformat(), "hostname": host,
                           "torch_version": torch.__version__}
                    with lock:
                        pf.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        pf.flush()
                        prov[sf_name] = rec
                        stats['done'] += 1
                except Exception as e:
                    with lock:
                        stats["failed"] += 1
                        failures.append({"sound_file": sf_name, "error": str(e)})
                    print(f"[Error] Failed {sf_name}: {e}", file=sys.stderr)
                finally:
                    for p_ in (wav_path, ogg_path):
                        if p_.exists():
                            p_.unlink()

            for i, (row, fp) in enumerate(pending, start=1):
                sf_name = row["sound_file"]
                text = row["cleaned_text"]
                seed = rw.compute_generation_seed(row) + qc_held.get(sf_name, 0)   # a held take retries on the next seed
                vec = emotion_vector(row)
                beams = int(row["num_beams"]) if row.get("num_beams") else beams_for(vec)
                # Named by the line's place in the batch, not the clock. Two lines made close together could get the
                # same time_ns() on Windows, and the two finish threads then wrote and moved each other's files.
                wav_path = tmp / f"t_{os.getpid()}_{i}.wav"
                ogg_path = tmp / f"t_{os.getpid()}_{i}.ogg"
                t0 = time.time()
                try:
                    seed_all(seed)
                    clip = row["canonical_reference_clip"]
                    if in_memory:
                        ref = MEM_PREFIX + clip
                        if ref not in mem:
                            mem[ref] = decode_reference(references[clip], clip)
                    else:
                        ref = prepare_reference(refs, clip, Path(ref_cache) if ref_cache is not None else tmp / "refs")
                    # 2026-11-07: beams by emotion (beams_for); infer_v2 defaults to 3
                    kw = dict(spk_audio_prompt=str(ref), output_path=None, verbose=False, num_beams=beams)
                    if row.get("temperature") is not None:
                        kw["temperature"] = float(row["temperature"])
                    if row.get("repetition_penalty") is not None:
                        kw["repetition_penalty"] = float(row["repetition_penalty"])
                    if vec and any(vec):
                        kw.update(emo_vector=vec, emo_alpha=EMO_ALPHA)
                    parts = split_long_text(text)
                    if len(parts) <= 1:
                        sr, w = tts.infer(text=text, **kw)
                    else:
                        part_waves = []
                        for p_idx, part_text in enumerate(parts, start=1):
                            seed_all(int(hashlib.sha1(f"{seed}|split|{p_idx}".encode("utf-8")).hexdigest(), 16)
                                     % 2_000_000_000)
                            sr, p_w = tts.infer(text=part_text, **kw)
                            part_waves.append(np.asarray(p_w).reshape(-1))
                        w = np.concatenate(part_waves, axis=0)
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                except Exception as e:
                    with lock:
                        stats["failed"] += 1
                        failures.append({"sound_file": sf_name, "error": str(e)})
                    print(f"[Error] Failed {sf_name}: {e}", file=sys.stderr)
                    if rw.is_gpu_fatal(e):
                        print("[FATAL] GPU state is unsafe; stopping so the shard can resume in a fresh process.",
                              file=sys.stderr)
                        pool.shutdown(wait=True)
                        raise
                    continue
                futs.append(pool.submit(finish, row, fp, seed, vec, beams, sr, w, wav_path, ogg_path, time.time() - t0))
                if len(futs) > 8:                 # keep the backlog (and held audio arrays) small
                    futs.pop(0).result()
                if i % 25 == 0:
                    rate = stats["done"] / (time.time() - t_start) * 3600
                    print(f"[{ENGINE}] Progress: {i}/{len(pending)} | Done: {stats['done']} | Rate: {rate:.1f} clips/hr", flush=True)
            pool.shutdown(wait=True)
            done, failed, held = stats["done"], stats["failed"], held + stats["held"]
    for arr in mem.values():
        release(arr)
    mem.clear()
    if in_memory:
        for data in references.values():
            release(data)
    if in_memory and tts is not None:
        # the engine keeps the last voice's conditioning (and its prompt name) between calls; a network voice must not
        # stay in a long-lived process after its job
        for attr in ("cache_spk_cond", "cache_s2mel_style", "cache_s2mel_prompt", "cache_spk_audio_prompt",
                     "cache_emo_cond", "cache_emo_audio_prompt", "cache_mel"):
            if hasattr(tts, attr):
                setattr(tts, attr, None)
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    shutil.rmtree(tmp, ignore_errors=True)
    summary = {"batch_file": str(batch.resolve()), "output_dir": str(out.resolve()), "engine": ENGINE,
               "total_items": len(rows), "newly_generated": done, "skipped_valid": skipped, "failed": failed,
               "held_qc": held, "walltime_sec": round(time.time() - t_start, 3),
               "completed": failed == 0 and done + skipped + held == len(rows),
               "timestamp": datetime.now(timezone.utc).isoformat()}
    (out / f"summary_{batch.stem}_{ENGINE}.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"[IndexTTS-2] made {done}, skipped {skipped}, held {held}, failed {failed}", flush=True)
    if failures:
        (out / f"failed_{batch.stem}_{ENGINE}.json").write_text(json.dumps(failures, indent=2), encoding="utf-8")
        return 1
    return 0


READY_MARKER = "[ENGINE-READY]"
DONE_MARKER = "[JOB-DONE]"
REF_CACHE_DAYS = 14          # converted references unused this long are removed when the engine starts


def _prune_ref_cache(cache_dir, days=REF_CACHE_DAYS):
    """Keep the serve-mode reference cache from growing for ever: drop wavs not touched for `days` and any half-written
    file a killed process left behind."""
    cutoff = time.time() - days * 86400
    try:
        for e in os.scandir(cache_dir):
            if e.is_file() and (".part." in e.name or e.stat().st_mtime < cutoff):
                try:
                    os.unlink(e.path)
                except OSError:
                    pass
    except OSError:
        pass


def serve(device="cuda", ref_cache=None, stdin=None, load=None, runner=None):
    """Load the model once, then make one batch per request line read from stdin, so a run of jobs does not pay the
    several-GB model load each time. Protocol (one JSON object per line):
        {"batch_file": ..., "output_dir": ..., "references": <folder>, "bitrate": ...}
    or, for a network job, "refs": {clip name: base64 bytes} in place of "references", so the clips stay in memory.
    Prints READY_MARKER once the model is loaded and "[JOB-DONE] rc=<n>" after each request; end of stdin is a clean
    exit (0). Any exception that escapes a batch (a GPU fault, or anything unforeseen) ends the process (exit 3) after
    its marker: the caller starts a fresh one for the next job, as the one-process-per-job mode always did.
    `stdin`, `load` and `runner` are for tests."""
    stdin = sys.stdin.buffer if stdin is None else stdin
    runner = run_batch if runner is None else runner
    cache = Path(ref_cache).resolve() if ref_cache else (Path.cwd() / "ref_wav_cache").resolve()
    _prune_ref_cache(cache)      # made by prepare_reference only when a request names a folder of clips
    if load is None:
        if device == "cuda" and not torch.cuda.is_available():
            print("[FATAL] CUDA requested but not available.", file=sys.stderr, flush=True)
            return 1
        tts = load_model(device)
    else:
        tts = load()
    print(READY_MARKER, flush=True)

    def done(rc):
        sys.stderr.flush()                       # everything the batch printed comes before its marker
        print(f"{DONE_MARKER} rc={rc}", flush=True)

    for raw in iter(stdin.readline, b""):
        line = raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) else str(raw).strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if not isinstance(req, dict) or not all(isinstance(req.get(k), str) and req.get(k)
                                                    for k in ("batch_file", "output_dir")):
                raise ValueError("batch_file, output_dir and references are required")
            references = refs_from_json(req["refs"]) if "refs" in req else req.get("references")
            if not references or not isinstance(references, (str, dict)):
                raise ValueError("batch_file, output_dir and references are required")
        except ValueError as e:
            print(f"[serve] request refused: {e}", file=sys.stderr)
            done(2)
            continue
        try:
            rc = runner(tts, req["batch_file"], req["output_dir"], references, str(req.get("bitrate") or "32k"),
                        device=device, ref_cache=cache)
            references = req = None
        except BaseException:
            import traceback
            traceback.print_exc()
            done(1)
            return 3
        done(int(rc or 0))
    return 0


# gpt.pth ships as float32 (3.5 GB), and with use_fp16 (always, on a CUDA card) infer_v2 calls gpt.half() straight after
# loading it, so the model only ever runs on the float16 rounding of those weights. Storing that rounding instead halves
# the file and makes the same model: load_state_dict widens each float16 value exactly, and .half() narrows it back to
# the same float16. The other checkpoints (s2mel, w2v-bert, BigVGAN, ...) run in float32 and are left alone.
# FP16_NOTE (a dot file, so it is outside the model hash's file list) records the float32 file's sha256 and size, which
# net_worker.compute_model_hash reports in place of the converted file's, so the hash every job is pinned to holds.
FP16_NOTE = ".fp16.json"
SHRINK_FILES = ("gpt.pth",)
# Only one conversion at a time per model folder. Two workers on one install used to convert together: torch.save names
# the records inside the file after the file it writes (gpt.pth.<pid>.part), so each run made different bytes, and the
# note could end up describing the other run's file. The model hash then no longer matched and the queue served nothing
# (2026-11-29, two workers on one laptop). A lock older than SHRINK_LOCK_STALE is left by a run that died and is taken.
SHRINK_LOCK = ".shrink.lock"
SHRINK_LOCK_STALE = 2 * 3600


def _take_shrink_lock(d):
    """-> (lock path, None) when this process now holds it, else (None, "busy" | "unwritable"). A stale lock is taken
    over, and the temp folders its run left are removed. Never raises."""
    lock = d / SHRINK_LOCK
    for _ in range(2):
        try:
            fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - lock.stat().st_mtime > SHRINK_LOCK_STALE:
                    lock.unlink()
                    for old in d.glob(".shrink.*"):
                        if old.is_dir():
                            shutil.rmtree(old, ignore_errors=True)
                    continue
            except OSError:
                pass
            return None, "busy"
        except OSError:
            return None, "unwritable"
        with os.fdopen(fd, "w") as f:
            f.write(f"{os.getpid()} {int(time.time())}\n")
        return lock, None
    return None, "busy"


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def shrink_model(model_dir):
    """Store SHRINK_FILES as float16, once. -> 0 when converted or nothing to do, 1 on a failure (the float32 file is
    then untouched). Every converted tensor is read back and compared with the float16 rounding of the original before
    the original is replaced, and the note is written before the replace, so a stop at any point leaves a model that
    works and hashes as it should."""
    d = Path(model_dir).resolve()
    note_path = d / FP16_NOTE
    try:
        note = json.loads(note_path.read_text(encoding="utf-8"))
        if not isinstance(note, dict):
            note = {}
    except (OSError, ValueError):
        note = {}
    if all(not (d / n).is_file() or (note.get(n) or {}).get("fp16_size") == (d / n).stat().st_size
           for n in SHRINK_FILES):
        print("[shrink] already float16", flush=True)
        return 0
    lock, why = _take_shrink_lock(d)
    if lock is None:
        print("[shrink] another worker is converting this model; left to it" if why == "busy"
              else "[shrink] cannot write in the model folder; left as it is", flush=True)
        return 0
    try:
        return _shrink_locked(d, note_path)
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


def _shrink_locked(d, note_path):
    # Read the note again under the lock: another worker may have finished converting since the first look.
    try:
        note = json.loads(note_path.read_text(encoding="utf-8"))
        if not isinstance(note, dict):
            note = {}
    except (OSError, ValueError):
        note = {}
    rc = 0
    for name in SHRINK_FILES:
        src = d / name
        if not src.is_file():
            continue
        size = src.stat().st_size
        if (note.get(name) or {}).get("fp16_size") == size:
            print(f"[shrink] {name} is already float16", flush=True)
            continue
        if shutil.disk_usage(d).free < size * 0.6 + 512 * 1024 ** 2:
            print(f"[shrink] {name}: not enough free space to convert, left as it is", flush=True)
            continue
        # Written under its own name in a private folder (a dot folder, outside the model hash): torch.save names the
        # records inside after the file, so a fixed name makes every conversion of the same weights the same bytes.
        tmpdir = d / f".shrink.{os.getpid()}"
        part = tmpdir / name
        try:
            orig_sha = _sha256(src)
            try:
                ck = torch.load(str(src), map_location="cpu", mmap=True)
            except (RuntimeError, TypeError):
                ck = torch.load(str(src), map_location="cpu")
            sd = ck["model"] if isinstance(ck, dict) and "model" in ck else ck
            if not isinstance(sd, dict) or not all(torch.is_tensor(v) for v in sd.values()):
                print(f"[shrink] {name}: not a plain state dict, left as it is", flush=True)
                continue
            # clone: a tensor still backed by the mmap would keep gpt.pth open, and Windows cannot replace an open file
            half = {k: (v.half() if v.dtype == torch.float32 else v.clone()) for k, v in sd.items()}
            if not any(v.dtype == torch.float32 for v in sd.values()):
                print(f"[shrink] {name}: holds no float32 weights, left as it is", flush=True)
                continue
            out = dict(ck, model=half) if sd is not ck else half
            tmpdir.mkdir(exist_ok=True)
            torch.save(out, str(part))
            del ck, sd, out
            back = torch.load(str(part), map_location="cpu")
            back = back["model"] if isinstance(back, dict) and "model" in back else back
            if back.keys() != half.keys() or not all(back[k].dtype == half[k].dtype and torch.equal(back[k], half[k])
                                                     for k in half):
                raise RuntimeError("the float16 file does not read back as written")
            del back, half
            import gc
            gc.collect()
            note[name] = {"sha256": orig_sha, "size": size, "fp16_sha256": _sha256(part), "fp16_size": part.stat().st_size}
            tmp = note_path.with_name(note_path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(note, indent=2), encoding="utf-8")
            os.replace(str(tmp), str(note_path))
            os.replace(str(part), str(src))
            print(f"[shrink] {name}: {size / 1e9:.2f} GB -> {note[name]['fp16_size'] / 1e9:.2f} GB", flush=True)
        except Exception as e:              # noqa: BLE001 - any failure leaves the float32 file in place
            print(f"[shrink] {name}: not converted: {e}", file=sys.stderr, flush=True)
            rc = 1
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    return rc


def refs_from_json(obj):
    """{clip name: base64} -> {clip name: bytes}. Raises ValueError on any other shape. Names are bare file names."""
    import base64
    import binascii
    if not isinstance(obj, dict) or not obj:
        raise ValueError("refs must be an object of clip name -> base64")
    out = {}
    for name, b64 in obj.items():
        if not isinstance(name, str) or not re.fullmatch(r"[0-9a-f]{64}\.(ogg|wav)", name) or not isinstance(b64, str):
            raise ValueError("refs must be an object of clip name -> base64")
        try:
            out[name] = bytearray(base64.b64decode(b64, validate=True))
            pin(out[name])
        except (binascii.Error, ValueError):
            raise ValueError(f"refs[{name[:12]}] is not base64") from None
    return out


def no_error_boxes():
    """Windows only: a crashing program must not open a modal error box nobody is there to click (the job would sit
    behind it for ever). Children inherit the setting. Never raises."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        # SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)
    except Exception:
        pass


def main():
    no_error_boxes()
    no_core_dumps()
    ap = argparse.ArgumentParser(description="IndexTTS-2 worker")
    ap.add_argument("--batch-file")
    ap.add_argument("--output-dir")
    ap.add_argument("--references", default=str(rw.DEFAULT_REFS))
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--bitrate", default="32k")
    ap.add_argument("--serve", action="store_true", help="keep the model loaded; read one batch request per stdin line")
    ap.add_argument("--ref-cache", help="serve mode: folder that keeps converted references between batches")
    ap.add_argument("--shrink-model", metavar="DIR", help="store gpt.pth as float16 (the same model, half the size)")
    ap.add_argument("--refs-stdin", action="store_true",
                    help="read the clips as one JSON line {name: base64} from stdin and keep them in memory")
    a = ap.parse_args()
    if a.shrink_model:
        return shrink_model(a.shrink_model)
    if a.serve:
        return serve(a.device, a.ref_cache)
    if not a.batch_file or not a.output_dir:
        ap.error("--batch-file and --output-dir are required (or --serve)")
    references = a.references
    if a.refs_stdin:
        try:
            references = refs_from_json(json.loads(sys.stdin.buffer.readline().decode("utf-8")))
        except ValueError as e:
            print(f"[FATAL] --refs-stdin: {e}", file=sys.stderr)
            return 1
    return run_batch(None, a.batch_file, a.output_dir, references, a.bitrate, device=a.device)


if __name__ == "__main__":
    sys.exit(main())
