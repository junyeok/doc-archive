"""Swapping the local AI model (docarchive set-model, used by change-model.ps1)."""
from __future__ import annotations

import subprocess
from pathlib import Path

from docarchive import config as config_mod
from docarchive.cli import main
from docarchive.firstrun import choose_ai, needs_full_mib, set_llm_section, set_model

GPU_6G = "Available devices:\n  CUDA0: NVIDIA GeForce GTX 1060 6GB (6144 MiB, 5900 MiB free)\n"
GPU_2G = "Available devices:\n  CUDA0: NVIDIA GeForce GTX 1050 (2048 MiB, 1724 MiB free)\n"
GPU_8G = "Available devices:\n  CUDA0: NVIDIA GeForce RTX 3060 Ti (8192 MiB, 7900 MiB free)\n"

CONFIG = """# 내 설정 (손으로 쓴 메모)
app_dir = "data"
vault = "C:/vault"

[[roots]]   # 문서함
name = "문서함"
path = "C:/docs"
mode = "target"

[llm]
enabled = true
base_url = "http://127.0.0.1:8081/v1"   # 그대로 남아야 함
model = "old"
timeout = 90
server_exe = "C:/old/llama-server.exe"
model_path = "C:/old/old.gguf"
server_args = [
  "-c", "4096",
  "-ngl", "99",
]

[organize]
enabled = true   # AI 정리
"""


def _gguf_head(layers: int) -> bytes:
    import struct

    def s(x: str) -> bytes:
        return struct.pack("<Q", len(x.encode())) + x.encode()
    kvs = (s("general.architecture") + struct.pack("<I", 8) + s("qwen35") +
           s("tokenizer.ggml.tokens") + struct.pack("<IIQ", 9, 8, 2) + s("a") + s("b") +
           s("qwen35.block_count") + struct.pack("<II", 4, layers))
    return b"GGUF" + struct.pack("<IQQ", 3, 0, 3) + kvs


def _model(d: Path, name: str, mib: int, layers: int | None = None) -> Path:
    p = d / name
    with open(p, "wb") as f:  # sparse: as big as the real file without writing it
        f.write(_gguf_head(layers) if layers else b"GGUF")
        f.seek(mib * 1024 * 1024 - 1)
        f.write(b"\0")
    return p


def _llm_dir(tmp_path: Path) -> Path:
    d = tmp_path / "llm"
    d.mkdir()
    (d / "llama-server.exe").write_bytes(b"MZ")
    return d


def _run(text: str):
    def run(cmd, **kw):
        assert cmd[1] == "--list-devices"
        return subprocess.CompletedProcess(cmd, 0, stdout=text, stderr="")
    return run


def test_whole_gpu_or_part_depends_on_the_model_size(tmp_path):
    d = _llm_dir(tmp_path)
    small = _model(d, "Qwen3.5-2B-Q4_K_M.gguf", 1222)
    big = _model(d, "Qwen3.5-9B-Q4_K_M.gguf", 5400)
    assert needs_full_mib(small) < 3000 and needs_full_mib(big) > 6144
    ai, _ = choose_ai(d, _run(GPU_6G), model=small)
    assert ai.full and ai.timeout == 60 and ai.model_path == small
    ai, msg = choose_ai(d, _run(GPU_6G), model=big)  # 9B on 6 GB: part on the CPU
    assert not ai.full and ai.timeout == 90 and "일부를 CPU" in msg
    ai, _ = choose_ai(d, _run(GPU_2G), model=small)  # 2B on 2 GB: does not fit whole either
    assert not ai.full


def test_set_model_rewrites_only_the_llm_keys(tmp_path):
    d = _llm_dir(tmp_path)
    m = _model(d, "Qwen3.5-2B-Q4_K_M.gguf", 1222)
    cfg = tmp_path / "config.toml"
    cfg.write_text(CONFIG, encoding="utf-8")
    out = []
    assert set_model(cfg, m, d, run=_run(GPU_6G), out=out.append) == 0
    text = cfg.read_text(encoding="utf-8")
    assert (tmp_path / "config.toml.bak").read_text(encoding="utf-8") == CONFIG
    assert "# 내 설정 (손으로 쓴 메모)" in text and '# 그대로 남아야 함' in text and "enabled = true   # AI 정리" in text
    c = config_mod.load(cfg)
    assert c.llm.model == "Qwen3.5-2B-Q4_K_M" and Path(c.llm.model_path) == m and c.llm.timeout == 60
    assert c.llm.server_args == ["-c", "8192", "-np", "2", "-kvu", "-fitt", "512"]  # the old 3-line array replaced whole
    assert Path(c.llm.server_exe) == d / "llama-server.exe" and c.llm.base_url == "http://127.0.0.1:8081/v1"
    assert [r.name for r in c.roots] == ["문서함"] and c.organize.enabled
    assert text.count("server_args") == 1 and any("모델 전체를 GPU" in o for o in out)


def test_set_model_fills_commented_keys_or_adds_the_table(tmp_path):
    d = _llm_dir(tmp_path)
    m = _model(d, "small.gguf", 300)
    cfg = tmp_path / "config.toml"
    cfg.write_text(config_mod.EXAMPLE, encoding="utf-8")  # [llm] with '# server_exe = ...' lines
    assert set_model(cfg, m, d, run=_run(GPU_2G), out=lambda *_: None) == 0
    c = config_mod.load(cfg)
    assert c.llm.enabled and Path(c.llm.model_path) == m
    assert cfg.read_text(encoding="utf-8").count("server_exe") == 1  # the commented line became the setting
    no_llm = 'app_dir = "data"\nvault = "C:/v"\n\n[[roots]]\nname = "a"\npath = "C:/a"\n'
    cfg.write_text(no_llm, encoding="utf-8")
    assert set_model(cfg, m, d, run=_run(GPU_2G), out=lambda *_: None) == 0
    c = config_mod.load(cfg)
    assert c.llm.enabled and Path(c.llm.server_exe) == d / "llama-server.exe"
    assert set_llm_section("", {"enabled": True}).strip() == "[llm]\nenabled = true"


def test_set_model_refuses_what_is_not_a_gguf_model(tmp_path, capsys):
    d = _llm_dir(tmp_path)
    cfg = tmp_path / "config.toml"
    cfg.write_text(CONFIG, encoding="utf-8")
    fake = d / "model.gguf"
    fake.write_bytes(b"PK\x03\x04 not a model")
    out = []
    assert set_model(cfg, fake, d, run=_run(GPU_6G), out=out.append) == 1
    assert "GGUF 모델 파일이 아닙니다" in out[-1] and cfg.read_text(encoding="utf-8") == CONFIG
    assert set_model(cfg, d / "없음.gguf", d, run=_run(GPU_6G), out=out.append) == 1 and "없습니다" in out[-1]
    assert not (tmp_path / "config.toml.bak").exists()
    # through the command line, with the AI server that does not run: the config is left alone
    m = _model(d, "ok.gguf", 200)
    (d / "llama-server.exe").unlink()
    assert main(["-c", str(cfg), "set-model", str(m), "--llm-dir", str(d)]) == 1
    assert cfg.read_text(encoding="utf-8") == CONFIG


def _fit_run(devices: str, fits: dict):
    """--list-devices -> devices; llama-fit-params -m <model> -> "-ngl -1" when fits[model name] else a layer count."""
    calls = []

    def run(cmd, **kw):
        if cmd[1] == "--list-devices":
            return subprocess.CompletedProcess(cmd, 0, stdout=devices, stderr="")
        assert Path(cmd[0]).stem == "llama-fit-params" and cmd[1] == "-m" and "-fitt" in cmd
        name = Path(cmd[2]).name
        calls.append(name)
        v = fits[name]
        ngl = "-1" if v is True else ("20" if v is False else str(v))  # a number: that many layers fit
        return subprocess.CompletedProcess(cmd, 0, stdout="-c 4096 -ngl " + ngl, stderr="")
    run.calls = calls
    return run


def test_setup_picks_the_biggest_model_that_fits_whole(tmp_path):
    d = _llm_dir(tmp_path)
    (d / "llama-fit-params.exe").write_bytes(b"MZ")
    small = _model(d, "Qwen3.5-4B-Q4_K_M.gguf", 2614)
    big = _model(d, "Qwen3.5-9B-IQ4_XS.gguf", 4929)
    _model(d, "mmproj-F16.gguf", 876)  # a vision add-on, not a model
    run = _fit_run(GPU_6G, {big.name: True, small.name: True})
    ai, msg = choose_ai(d, run)
    assert ai.model_path == big and ai.full and ai.timeout == 60 and "9B" in msg
    assert run.calls == [big.name]  # biggest first; stops at the first that fits
    run = _fit_run(GPU_6G, {big.name: False, small.name: True})  # the screen keeps more of the GPU on this PC
    ai, _ = choose_ai(d, run)
    assert ai.model_path == small and ai.full and run.calls == [big.name, small.name]
    ai, msg = choose_ai(d, _fit_run(GPU_2G, {big.name: False, small.name: False}))
    assert ai.model_path == small and not ai.full and "일부를 CPU" in msg  # nothing fits: the smallest
    # no llama-fit-params (an older llama.cpp): judged by the file sizes
    (d / "llama-fit-params.exe").unlink()
    ai, _ = choose_ai(d, _run(GPU_6G))
    assert ai.model_path == small and ai.full  # 9B: 4929 + 1700 > 6144
    ai, _ = choose_ai(d, _run(GPU_8G))
    assert ai.model_path == big and ai.full


def test_a_bigger_model_nearly_all_on_the_gpu_is_still_chosen(tmp_path):
    from docarchive.firstrun import gguf_layers
    d = _llm_dir(tmp_path)
    (d / "llama-fit-params.exe").write_bytes(b"MZ")
    small = _model(d, "Qwen3.5-4B-Q4_K_M.gguf", 2614, layers=32)
    big = _model(d, "Qwen3.5-9B-IQ4_XS.gguf", 4929, layers=32)
    assert gguf_layers(big) == 32 and gguf_layers(d / "llama-server.exe") is None
    ai, msg = choose_ai(d, _fit_run(GPU_6G, {big.name: 31, small.name: True}))  # one layer on the CPU
    assert ai.model_path == big and not ai.full and ai.timeout == 90 and "일부를 CPU" in msg
    ai, _ = choose_ai(d, _fit_run(GPU_6G, {big.name: 26, small.name: True}))  # six layers: the 4B whole is faster
    assert ai.model_path == small and ai.full


def test_set_model_turns_organizing_on_and_setup_ai_adds_a_missing_ai(tmp_path):
    """Installed without an AI (no Visual C++ runtime): set-model and a re-install (setup-ai) turn the AI and the
    organizing on; a config whose AI is set up is left alone."""
    from docarchive.firstrun import setup_ai
    from docarchive.server.control import save_switch, saved_switches
    d = _llm_dir(tmp_path)
    m = _model(d, "Qwen3.5-4B-Q4_K_M.gguf", 2614)
    cfg = tmp_path / "config.toml"
    no_ai = ('app_dir = "data"\nvault = "C:/v"\n\n[[roots]]\nname = "a"\npath = "C:/a"\nmode = "target"\n\n'
             '[llm]\nenabled = false\n\n[organize]\nenabled = false\n')
    cfg.write_text(no_ai, encoding="utf-8")
    (tmp_path / "data").mkdir()
    save_switch(tmp_path / "data", "ai", False)  # the user had switched the AI off
    out: list[str] = []
    assert setup_ai(cfg, d, run=_run(GPU_6G), out=out.append) == 0
    c = config_mod.load(cfg)
    assert c.llm.enabled and Path(c.llm.model_path) == m and c.organize.enabled
    assert "ai" not in saved_switches(tmp_path / "data")  # a newly set up AI runs
    assert any("AI를 켰습니다" in o for o in out)
    before = cfg.read_text(encoding="utf-8")
    assert setup_ai(cfg, d, run=_run(GPU_6G), out=out.append) == 0 and cfg.read_text(encoding="utf-8") == before
    cfg.write_text(no_ai, encoding="utf-8")
    assert set_model(cfg, m, d, run=_run(GPU_2G), out=lambda *_: None) == 0
    assert config_mod.load(cfg).organize.enabled


def test_fit_tool_that_fails_is_no_answer(tmp_path):
    from docarchive.firstrun import gpu_share
    d = _llm_dir(tmp_path)
    (d / "llama-fit-params.exe").write_bytes(b"MZ")
    m = _model(d, "a.gguf", 300)

    def run(cmd, **kw):  # out of memory: it may still print something that looks like an answer
        return subprocess.CompletedProcess(cmd, 1, stdout="-c 4096 -ngl -1", stderr="cudaMalloc failed")
    assert gpu_share(d / "llama-server.exe", m, run) is None
