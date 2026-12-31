"""Lower memory and CPU use in the engine: lean model load, fewer library threads, freed memory given back.

The engine file imports torch, which the app's test environment does not have, so its functions are read from the source
and run against stand-ins (as test_w1213_sdpa_fp16.py does)."""
import ast
import contextlib
import os
import sys
import types
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "indextts2_worker.py"
NAMES = ("lean_load_enabled", "lean_load")
CONSTS = ("W2V_LAYERS",)


def _funcs(torch_mod=None):
    ns = {"os": os, "contextlib": contextlib, "torch": torch_mod}
    for node in ast.parse(SRC.read_text(encoding="utf-8")).body:
        named = isinstance(node, ast.FunctionDef) and node.name in NAMES
        const = isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) in CONSTS
        if named or const:
            exec(compile(ast.Module([node], []), str(SRC), "exec"), ns)
    assert all(n in ns for n in NAMES + CONSTS)
    return ns


def test_switch_defaults_on_and_only_zero_turns_it_off():
    f, var = _funcs()["lean_load_enabled"], "IDX2_LEAN_LOAD"
    assert f({}) is True and f({var: ""}) is True and f({var: "1"}) is True
    assert f({var: " 0 "}) is False


def test_library_threads_are_capped_before_numpy_and_a_set_value_wins():
    src = SRC.read_text(encoding="utf-8")
    head = src[:src.index("import numpy")]
    code = head[head.index("for _k, _v in"):head.index("import random")]
    for given, want in (({}, "1"), ({"OPENBLAS_NUM_THREADS": "6"}, "6")):
        fake = types.SimpleNamespace(environ=dict(given))
        exec(code, {"os": fake})
        assert fake.environ["OPENBLAS_NUM_THREADS"] == want and fake.environ["OMP_NUM_THREADS"] == "2"
        assert fake.environ["MIMALLOC_PURGE_DELAY"] == "0"


@pytest.fixture
def engine(monkeypatch):
    calls = types.SimpleNamespace(load=[], ckpt=[], w2v=[])

    class W2v:
        @classmethod
        def from_pretrained(cls, name, **kw):
            calls.w2v.append((name, kw))
            return "encoder"

    def torch_load(f, *a, **kw):
        calls.load.append((f, kw))
        if kw.get("mmap") and str(f).startswith("old"):
            raise RuntimeError("mmap can only be used with files saved with the zip format")
        return "weights"

    torch = types.SimpleNamespace(load=torch_load)
    iv, mu = types.ModuleType("indextts.infer_v2"), types.ModuleType("indextts.utils.maskgct_utils")
    iv.load_checkpoint = lambda model, path: calls.ckpt.append((model, path))
    mu.Wav2Vec2BertModel = W2v
    pkg, utils = types.ModuleType("indextts"), types.ModuleType("indextts.utils")
    pkg.infer_v2, pkg.utils, utils.maskgct_utils = iv, utils, mu
    for name, mod in (("indextts", pkg), ("indextts.infer_v2", iv), ("indextts.utils", utils),
                      ("indextts.utils.maskgct_utils", mu)):
        monkeypatch.setitem(sys.modules, name, mod)
    return types.SimpleNamespace(torch=torch, iv=iv, mu=mu, calls=calls, lean=_funcs(torch)["lean_load"],
                                 orig=(torch.load, iv.load_checkpoint, W2v))


def _now(e):
    return e.torch.load, e.iv.load_checkpoint, e.mu.Wav2Vec2BertModel


def test_checkpoints_are_mapped_and_other_loads_are_left_alone(engine):
    with engine.lean(True):
        assert engine.torch.load("gpt.pth", map_location="cpu") == "weights"
        engine.torch.load("feat1.pt")                                # no map_location: goes to its own device, untouched
        engine.torch.load(object(), map_location="cpu")              # an open file cannot be mapped
    assert [kw.get("mmap") for _, kw in engine.calls.load] == [True, None, None]


def test_an_old_format_checkpoint_is_read_the_old_way(engine):
    with engine.lean(True):
        assert engine.torch.load("old.bin", map_location="cpu") == "weights"
    assert [kw.get("mmap") for _, kw in engine.calls.load] == [True, None]


@pytest.mark.parametrize("half,want", [(True, "half"), (False, "full")])
def test_gpt_is_narrowed_before_its_weights_only_with_fp16(engine, half, want):
    model = types.SimpleNamespace(name="full", half=lambda: types.SimpleNamespace(name="half"))
    with engine.lean(half):
        engine.iv.load_checkpoint(model, "gpt.pth")
    assert engine.calls.ckpt[0][0].name == want


def test_voice_encoder_stops_at_the_layer_the_engine_reads(engine):
    with engine.lean(True):
        assert engine.mu.Wav2Vec2BertModel.from_pretrained("facebook/w2v-bert-2.0") == "encoder"
    assert engine.calls.w2v == [("facebook/w2v-bert-2.0", {"num_hidden_layers": 17})]


def test_everything_is_put_back_even_after_a_failed_load(engine):
    with engine.lean(True):
        assert _now(engine) != engine.orig
    assert _now(engine) == engine.orig
    with pytest.raises(RuntimeError):
        with engine.lean(True):
            raise RuntimeError("offline miss")
    assert _now(engine) == engine.orig
