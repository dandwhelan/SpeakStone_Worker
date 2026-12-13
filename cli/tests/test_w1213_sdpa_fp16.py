"""Tests for the 2026-12-13 sdpa_fp16 engine switches in indextts2_worker.py (GPT SDPA attention, s2mel CFM in
float16 with an FP32 fallback, offline-first HF cache check). The engine module needs torch, which the CLI test
environment does not have, so the functions are lifted out of the source with ast and run against small fakes."""
import ast
import contextlib
import os
import sys
import types
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "indextts2_worker.py"
NAMES = ("gpt_sdpa_enabled", "s2mel_fp16_enabled", "install_s2mel_fp16_hook", "_build_indextts2",
         "_hf_cache_complete")


class FakeTensor:
    def __init__(self, finite=True):
        self.finite = finite


def _fake_torch(log):
    class _Finite:
        def __init__(self, ok):
            self.ok = ok

        def all(self):
            return self.ok

    @contextlib.contextmanager
    def autocast(device, dtype=None, cache_enabled=True):
        log.append(("autocast", device, dtype, cache_enabled))
        yield

    return types.SimpleNamespace(
        float16="f16", float32="f32",
        cuda=types.SimpleNamespace(is_available=lambda: False, empty_cache=lambda: None),
        amp=types.SimpleNamespace(autocast=autocast),
        is_tensor=lambda x: isinstance(x, FakeTensor),
        isfinite=lambda t: _Finite(t.finite))


def _funcs(torch_mod=None):
    tree = ast.parse(SRC.read_text(encoding="utf-8"))
    ns = {"os": os, "sys": sys, "Path": Path, "torch": torch_mod}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name in NAMES:
            exec(compile(ast.Module([node], []), str(SRC), "exec"), ns)
        elif isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "HF_REQUIRED_REPOS" for t in node.targets):
            exec(compile(ast.Module([node], []), str(SRC), "exec"), ns)
    assert all(n in ns for n in NAMES) and "HF_REQUIRED_REPOS" in ns
    return ns


@pytest.mark.parametrize("fn,var", [("gpt_sdpa_enabled", "IDX2_GPT_SDPA"), ("s2mel_fp16_enabled", "IDX2_S2MEL_FP16")])
def test_switches_default_on_and_only_zero_turns_them_off(fn, var):
    f = _funcs()[fn]
    assert f({}) is True
    assert f({var: ""}) is True
    assert f({var: "1"}) is True
    assert f({var: " 0 "}) is False


class FakeCfm:
    def __init__(self, outs):
        self.outs = list(outs)
        self.dtypes = []
        self.calls = 0

    def to(self, dtype):
        self.dtypes.append(dtype)
        return self

    def inference(self, *a, **k):
        self.calls += 1
        return self.outs.pop(0)


def _tts(cfm):
    return types.SimpleNamespace(s2mel=types.SimpleNamespace(models={"cfm": cfm}))


def test_s2mel_hook_casts_once_and_runs_under_fp16_autocast_without_cache():
    log = []
    ns = _funcs(_fake_torch(log))
    cfm = FakeCfm([FakeTensor(), FakeTensor()])
    tts = _tts(cfm)
    assert ns["install_s2mel_fp16_hook"](tts) is True
    assert ns["install_s2mel_fp16_hook"](tts) is False          # idempotent: never wraps twice
    assert cfm.dtypes == ["f16"]
    out = cfm.inference(1, x=2)
    assert isinstance(out, FakeTensor) and log == [("autocast", "cuda", "f16", False)]


def test_s2mel_hook_falls_back_to_fp32_for_good_on_non_finite_output(capsys):
    log = []
    ns = _funcs(_fake_torch(log))
    good = FakeTensor()
    cfm = FakeCfm([FakeTensor(finite=False), good, FakeTensor()])
    ns["install_s2mel_fp16_hook"](_tts(cfm))
    assert cfm.inference() is good                            # the bad clip is re-run in fp32
    assert cfm.dtypes == ["f16", "f32"]
    assert "falling back to fp32" in capsys.readouterr().err
    cfm.inference()                                           # later clips: no autocast any more
    assert len(log) == 1 and cfm.calls == 3


def test_s2mel_hook_skips_a_model_without_cfm():
    ns = _funcs(_fake_torch([]))
    assert ns["install_s2mel_fp16_hook"](types.SimpleNamespace()) is False
    assert ns["install_s2mel_fp16_hook"](types.SimpleNamespace(s2mel=types.SimpleNamespace(models={}))) is False


def _fake_gpt2(monkeypatch):
    class GPT2Config:
        def __init__(self, *a, **kw):
            self.kw = kw

    transformers = types.ModuleType("transformers")
    transformers.GPT2Config = GPT2Config
    mv2 = types.ModuleType("indextts.gpt.model_v2")
    mv2.GPT2Config = GPT2Config
    indextts = types.ModuleType("indextts")
    gpt = types.ModuleType("indextts.gpt")
    indextts.gpt, gpt.model_v2 = gpt, mv2
    for name, mod in (("transformers", transformers), ("indextts", indextts), ("indextts.gpt", gpt),
                      ("indextts.gpt.model_v2", mv2)):
        monkeypatch.setitem(sys.modules, name, mod)
    return GPT2Config, transformers, mv2


def test_build_defaults_gpt2_to_sdpa_and_restores_the_class(monkeypatch):
    orig, transformers, mv2 = _fake_gpt2(monkeypatch)
    build = _funcs()["_build_indextts2"]
    seen = {}

    def IndexTTS2(**kw):
        seen["cfg"] = mv2.GPT2Config(n_layer=2)
        seen["explicit"] = transformers.GPT2Config(attn_implementation="eager")
        return kw

    assert build(IndexTTS2, {"a": 1}, True) == {"a": 1}
    assert seen["cfg"].kw["attn_implementation"] == "sdpa"
    assert seen["explicit"].kw["attn_implementation"] == "eager"   # an explicit choice still wins
    assert transformers.GPT2Config is orig and mv2.GPT2Config is orig


def test_build_restores_the_class_when_the_model_fails(monkeypatch):
    orig, transformers, mv2 = _fake_gpt2(monkeypatch)
    build = _funcs()["_build_indextts2"]

    def boom(**kw):
        raise RuntimeError("offline miss")

    with pytest.raises(RuntimeError):
        build(boom, {}, True)
    assert transformers.GPT2Config is orig and mv2.GPT2Config is orig


def test_build_without_sdpa_touches_nothing(monkeypatch):
    monkeypatch.setitem(sys.modules, "transformers", None)       # importing it would raise
    build = _funcs()["_build_indextts2"]
    assert build(lambda **kw: "ok", {}, False) == "ok"


def test_hf_cache_complete_needs_every_repo_snapshot(tmp_path):
    ns = _funcs()
    f, repos = ns["_hf_cache_complete"], ns["HF_REQUIRED_REPOS"]
    assert f(None) is False and f(str(tmp_path)) is False
    for r in repos[:-1]:
        (tmp_path / r / "snapshots" / "abc").mkdir(parents=True)
    assert f(str(tmp_path)) is False
    (tmp_path / repos[-1] / "snapshots").mkdir(parents=True)     # empty snapshots folder = not cached
    assert f(str(tmp_path)) is False
    (tmp_path / repos[-1] / "snapshots" / "abc").mkdir()
    assert f(str(tmp_path)) is True
