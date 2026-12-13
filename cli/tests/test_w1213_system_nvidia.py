"""Setup copies the NVIDIA libraries torch 2.8.0+cu128 needs from a system Python that already has them, instead of
downloading about 3 GB (2026-12-13: rented boxes charge up to $0.053/GB and their images carry these exact versions).
No network and no real system folders: a fake system site-packages in tmp_path."""
import hashlib
import types
from pathlib import Path

from speakstone_worker import setup

NAME = setup.TORCH_NVIDIA[0]                       # nvidia_cublas_cu12-12.8.4.1


def _system(tmp_path, names=(NAME,), break_size=False):
    site = tmp_path / "sys" / "lib" / "python3.12" / "dist-packages"
    for i, name in enumerate(names):
        pkg = name.split("-")[0].replace("nvidia_", "").replace("_cu12", "")
        files = {f"nvidia/{pkg}/lib/lib{pkg}.so.12": b"L" * (100 + i), f"nvidia/{pkg}/__init__.py": b"",
                 "nvidia/__init__.py": b""}                 # shared by every package, as in the real wheels
        di = site / f"{name}.dist-info"
        di.mkdir(parents=True)
        (di / "METADATA").write_text("Name: x\n")
        rows = []
        for rel, data in files.items():
            (site / rel).parent.mkdir(parents=True, exist_ok=True)
            (site / rel).write_bytes(data)
            size = len(data) + (1 if break_size else 0)
            rows.append(f"{rel},sha256={hashlib.sha256(data).hexdigest()},{size}")
        rows += [f"{name}.dist-info/METADATA,,", f"{name}.dist-info/RECORD,,"]
        (di / "RECORD").write_text("\n".join(rows) + "\n")
    return str(tmp_path / "sys" / "lib" / "python3*" / "dist-packages")


def _env(tmp_path, is_win=False):
    venv = tmp_path / "venv"
    (venv / "lib" / "python3.11" / "site-packages").mkdir(parents=True)
    said = []
    return types.SimpleNamespace(is_win=is_win, venv=venv, progress=lambda *a: said.append(a)), said


def test_a_matching_package_is_copied_with_every_file(tmp_path):
    g = _system(tmp_path)
    env, said = _env(tmp_path)
    assert setup.copy_system_nvidia(env, globs=(g,)) == [NAME]
    dest = env.venv / "lib" / "python3.11" / "site-packages"
    assert (dest / f"{NAME}.dist-info" / "RECORD").is_file()
    assert (dest / "nvidia" / "cublas" / "lib" / "libcublas.so.12").read_bytes() == b"L" * 100
    assert said and "1 graphics libraries" in said[-1][2]
    assert setup.copy_system_nvidia(env, globs=(g,)) == []          # already there: nothing done again


def test_only_the_exact_versions_torch_needs_are_taken(tmp_path):
    g = _system(tmp_path, names=("nvidia_cublas_cu12-12.9.1.4",))    # a newer cuBLAS than torch 2.8.0+cu128 asks for
    env, _ = _env(tmp_path)
    assert setup.copy_system_nvidia(env, globs=(g,)) == []


def test_an_incomplete_package_is_left_for_the_download(tmp_path):
    g = _system(tmp_path, break_size=True)                           # a file is not the size its RECORD says
    env, _ = _env(tmp_path)
    assert setup.copy_system_nvidia(env, globs=(g,)) == []
    assert not (env.venv / "lib" / "python3.11" / "site-packages" / "nvidia").exists()


def test_a_record_pointing_outside_site_packages_is_refused(tmp_path):
    g = _system(tmp_path)
    rec = next(Path(tmp_path / "sys").rglob("RECORD"))
    rec.write_text(rec.read_text() + "../../../bin/evil,,\n")
    env, _ = _env(tmp_path)
    assert setup.copy_system_nvidia(env, globs=(g,)) == []


def test_windows_never_looks(tmp_path):
    g = _system(tmp_path)
    env, _ = _env(tmp_path, is_win=True)
    assert setup.copy_system_nvidia(env, globs=(g,)) == []


def test_all_fourteen_are_taken_when_all_are_there(tmp_path):
    g = _system(tmp_path, names=setup.TORCH_NVIDIA)
    env, _ = _env(tmp_path)
    assert setup.copy_system_nvidia(env, globs=(g,)) == list(setup.TORCH_NVIDIA)


def test_step_torch_copies_before_it_installs(tmp_path, monkeypatch):
    order = []
    monkeypatch.setattr(setup, "torch_version", lambda env: None)
    monkeypatch.setattr(setup, "copy_system_nvidia", lambda env: order.append("copy") or [])
    monkeypatch.setattr(setup, "_pip", lambda env, *a, **k: list(a))
    monkeypatch.setattr(setup, "_run", lambda env, step, cmd, **k: order.append(cmd[0]))
    setup.step_torch(types.SimpleNamespace())
    assert order[:2] == ["copy", setup.TORCH_PINS[0]]


def test_a_failed_package_does_not_remove_a_file_another_one_shares(tmp_path, monkeypatch):
    g = _system(tmp_path, names=setup.TORCH_NVIDIA[:2])
    env, _ = _env(tmp_path)
    real = setup._link_or_copy

    def fail_second(src, dst):
        if "cuda_cupti" in str(dst) or "cupti" in str(src):
            raise OSError("disk full")
        return real(src, dst)
    monkeypatch.setattr(setup, "_link_or_copy", fail_second)
    assert setup.copy_system_nvidia(env, globs=(g,)) == [setup.TORCH_NVIDIA[0]]
    dest = env.venv / "lib" / "python3.11" / "site-packages"
    assert (dest / "nvidia" / "__init__.py").is_file()               # still there for the package that was copied
