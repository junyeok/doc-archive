"""First-run setup: a few questions instead of editing config.toml by hand, and the local AI settings chosen
from what this PC's GPU can do. install.ps1 runs `docarchive -c config.toml setup` when there is no config yet."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from . import config as config_mod

# llama.cpp common_print_available_devices(): "  CUDA0: NVIDIA GeForce GTX 1050 (2048 MiB, 1724 MiB free)"
_DEVICE = re.compile(r"^\s*((CUDA|Vulkan)\d+):\s*(.+?)\s*\((\d+) MiB, (\d+) MiB free\)\s*$")
# -fitt: as many layers on the GPU as fit, leaving 512 MiB. -np 2: one request from the background work and one
# from the screen at a time (the default 4 slots only take memory that could hold more of the model).
# -c 8192 shared by the two (-kvu): with -c 4096 split in two, a filing prompt listing many folders ran past its
# 2048 tokens and every request failed (the test PC). llama-fit-params takes no -kvu: the same total is checked.
FIT_ARGS = ["-c", "8192", "-np", "2", "-fitt", "512"]
SERVER_ARGS = config_mod.SERVER_ARGS  # what llama-server gets (the same total with -kvu)
FULL_GPU_MIB = 5000      # whole-GPU bar when the model size is unknown (a 4B Q4 model fits whole from about 6 GB)
# Without llama-fit-params: graphics memory that holds a model whole = file + context and work buffers (measured
# 200-750 MiB with FIT_ARGS) + the 512 MiB margin + what Windows keeps on the GPU for the screen (about 400 MiB)
FULL_EXTRA_MIB = 1700
MIN_MODEL_MIB = 100      # a real chat model is bigger; a smaller file says nothing about the memory it needs
SOFFICE = "C:/Program Files/LibreOffice/program/soffice.exe"


@dataclass
class Device:
    backend: str
    desc: str
    total_mib: int


@dataclass
class AIChoice:
    server_exe: Path
    model_path: Path
    backend: str            # CUDA | Vulkan | CPU
    device: str             # what the user sees
    vram_mib: int
    timeout: int
    server_args: list
    full: bool = False      # the whole model fits in graphics memory


def parse_devices(text: str) -> list[Device]:
    out = []
    for line in text.splitlines():
        m = _DEVICE.match(line)
        if m:
            out.append(Device(backend=m.group(2), desc=m.group(3), total_mib=int(m.group(4))))
    return out


def list_devices(exe: Path, run=subprocess.run) -> list[Device] | None:
    """None when the program does not run at all (missing DLL or runtime), [] when it runs and sees no GPU."""
    flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
    try:
        p = run([str(exe), "--list-devices"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=120, creationflags=flags)
    except (OSError, subprocess.SubprocessError):
        return None
    text = (p.stdout or "") + (p.stderr or "")
    if "Available devices" not in text:
        return None
    return parse_devices(text)


def needs_full_mib(model: Path) -> int:
    """Graphics memory (MiB) that holds the whole model with its context and compute buffers."""
    try:
        size = os.path.getsize(model) / (1024 * 1024)
    except OSError:
        size = 0
    return FULL_GPU_MIB if size < MIN_MODEL_MIB else int(size + FULL_EXTRA_MIB)


NEARLY = 0.93  # a bigger model with all but a layer or two on the GPU (~10% slower) still beats a smaller one


def gguf_layers(model: Path) -> int | None:
    """The model's layer count (<arch>.block_count in the GGUF header), None when it cannot be read."""
    import struct
    sizes = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
    try:
        with open(model, "rb") as f:
            def u(fmt):
                return struct.unpack("<" + fmt, f.read(struct.calcsize(fmt)))[0]

            def skip(t):
                if t == 8:
                    f.seek(u("Q"), 1)
                elif t == 9:
                    it, n = u("I"), u("Q")
                    if it in sizes:
                        f.seek(sizes[it] * n, 1)
                    else:
                        for _ in range(n):
                            skip(it)
                else:
                    f.seek(sizes[t], 1)
            if f.read(4) != b"GGUF" or u("I") < 2:
                return None
            u("Q")
            for _ in range(min(u("Q"), 10000)):
                key = f.read(u("Q")).decode("utf-8", "replace")
                t = u("I")
                if key.endswith(".block_count") and t in (4, 5, 10, 11):
                    return int(u({4: "I", 5: "i", 10: "Q", 11: "q"}[t]))
                skip(t)
    except (OSError, struct.error, KeyError, ValueError, MemoryError):
        return None
    return None


def gpu_share(server_exe: Path, model: Path, run=subprocess.run) -> float | None:
    """Ask llama.cpp itself (llama-fit-params, next to the server) how much of the model goes on the GPU with our
    settings and the graphics memory free now: 1.0 = all of it. None when the tool is missing or says nothing."""
    tool = server_exe.with_name("llama-fit-params" + server_exe.suffix)
    if not tool.is_file():
        return None
    flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
    try:
        p = run([str(tool), "-m", str(model), *FIT_ARGS], capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=180, creationflags=flags)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(p, "returncode", 0) != 0:
        return None  # it failed (out of memory, a broken file): what it printed is no answer
    m = re.search(r"-ngl (-?\d+)", p.stdout or "")  # it prints the arguments it would use: "-c 4096 -ngl -1"
    if m is None:
        return None
    ngl, layers = int(m.group(1)), gguf_layers(model)
    if ngl < 0:
        return 1.0
    return min(ngl / layers, 0.99) if layers else 0.0


def models_in(llm_dir: Path) -> list[Path]:
    """Chat models in llm_dir, smallest first (vision add-ons, mmproj-*.gguf, are not models)."""
    out = [p for p in llm_dir.glob("*.gguf") if p.is_file() and not p.name.lower().startswith("mmproj")]
    return sorted(out, key=lambda p: (p.stat().st_size, p.name))


def choose_ai(llm_dir: Path, run=subprocess.run, model: Path | None = None) -> tuple[AIChoice | None, str]:
    """(choice, message). CUDA build first; when it sees no NVIDIA GPU (none, or a driver too old for it) the Vulkan
    build; otherwise the CPU. Intel graphics are skipped: slower than the CPU for this.
    model: the .gguf to use (set-model). By default (setup) the biggest model in llm_dir that fits whole on the GPU
    (the best judgement at full speed), else the smallest (a model that does not fit runs partly on the CPU, slowly).
    """
    models = [Path(model)] if model is not None else models_in(llm_dir)
    exe = llm_dir / "llama-server.exe"
    if not models or not models[0].is_file() or not exe.is_file():
        return None, f"AI 파일이 없어 AI 없이 설치합니다({llm_dir})"
    cuda = list_devices(exe, run)
    vk_exe = llm_dir / "vulkan" / "llama-server.exe"
    vk = list_devices(vk_exe, run) if vk_exe.is_file() and not any(d.backend == "CUDA" for d in cuda or []) else None
    if cuda is None and vk is None:
        return None, ("AI 서버(llama-server)가 실행되지 않아 AI 없이 설치합니다. Microsoft Visual C++ 재배포 패키지가"
                      " 없으면 이렇게 됩니다. 설치한 뒤 install.ps1을 다시 실행하세요")
    gpus = [d for d in cuda or [] if d.backend == "CUDA"]
    if gpus:
        server, backend = exe, "CUDA"
    else:
        gpus = [d for d in vk or [] if d.backend == "Vulkan" and "intel" not in d.desc.lower()]
        server, backend = (vk_exe, "Vulkan") if gpus else (exe if cuda is not None else vk_exe, "CPU")
    best = max(gpus, key=lambda d: d.total_mib) if gpus else None
    vram = best.total_mib if best else 0
    pick, full = models[0], False
    if best:
        for m in reversed(models):  # biggest first
            share = gpu_share(server, m, run)
            if share is None:  # by the model's size: a 4B model fits whole where a 9B does not
                share = 1.0 if vram >= needs_full_mib(m) else 0.0
            if share >= 1.0 or (share >= NEARLY and m != models[0]):
                pick, full = m, share >= 1.0
                break
    choice = AIChoice(server_exe=server, model_path=pick, backend=backend,
                      device=f"{best.desc} ({vram} MiB, {backend})" if best else "GPU 없음(CPU)",
                      vram_mib=vram, timeout=60 if full else 90, server_args=list(SERVER_ARGS), full=full)
    name = f" 모델 {pick.stem}"  # always named: the test sheet tells a 2 GB from a 6 GB PC by it
    if full:
        msg = f"AI: {choice.device} —{name or ' 모델'} 전체를 GPU에 올립니다"
    elif best:
        msg = (f"AI: {choice.device}{' —' + name if name else ''} — 그래픽 메모리가 작아 일부를 CPU로 돌립니다."
               " 단서 검색이 느릴 수 있어 답을 90초까지 기다립니다")
    else:
        msg = (f"AI: 쓸 수 있는 GPU가 없어 CPU로 돌립니다{f'({name.strip()})' if name else ''}."
               " 단서 검색이 느릴 수 있어 답을 90초까지 기다립니다")
    return choice, msg


def _norm(p: str) -> str:
    p = os.path.expandvars(p.strip().strip('"').strip("'").strip()).replace("\\", "/")
    p = p.rstrip("/") or p
    return p + "/" if re.fullmatch(r"[A-Za-z]:", p) else p  # "D:" alone means D:'s current folder, not the drive


def _q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unique(name: str, used: set[str]) -> str:
    base, n = name or "문서함", 2
    out = base
    while out in used:
        out, n = f"{base} {n}", n + 1
    used.add(out)
    return out


def render(target: str, links: list[str], vault: str, inbox: str, ai: AIChoice | None, soffice: str | None) -> str:
    used: set[str] = set()
    tname = _unique(Path(target).name, used)
    lines = ["# 문서 검색 설정. 설치할 때 만들었습니다. 고친 뒤에는 화면의 처리 현황 > 프로그램 끄기를 누르고",
             "# 바탕화면의 '문서 검색'으로 다시 켜세요.",
             "# 경로는 D:/문서함 처럼 / 로 적습니다.",
             'app_dir = "data"',
             f"vault = {_q(vault)}",
             f"inbox = {_q(inbox)}",
             f"inbox_target_root = {_q(tname)}",
             f"soffice = {_q(soffice)}" if soffice else f"# soffice = {_q(SOFFICE)}   # .doc/.ppt 변환이 필요하면 LibreOffice 설치 후",
             "",
             "[[roots]]   # 새 문서가 정리돼 들어가는 문서함",
             f"name = {_q(tname)}", f"path = {_q(target)}", 'mode = "target"']
    for link in links:
        lines += ["", "[[roots]]   # 원래 있던 문서 폴더: 옮기지 않고 그 자리에서 노트만 만듦",
                  f"name = {_q(_unique(Path(link).name, used))}", f"path = {_q(link)}", 'mode = "link"']
    lines += ["", "[llm]"]
    if ai:
        args = ", ".join(_q(a) for a in ai.server_args)
        lines += ["enabled = true", 'base_url = "http://127.0.0.1:8081/v1"', f"model = {_q(ai.model_path.stem)}",
                  f"timeout = {ai.timeout}", f"server_exe = {_q(ai.server_exe.as_posix())}",
                  f"model_path = {_q(ai.model_path.as_posix())}", f"server_args = [{args}]",
                  f"# 설치할 때 찾은 장치: {ai.device}"]
    else:
        lines += ["enabled = false"]
    # on with or without the AI: without it new documents wait in 문서함/분류대기 (searchable) until it is added
    lines += ["", "[organize]", "enabled = true",
              "min_group = 2   # 같은 주제 문서가 이 개수 이상 모이면 폴더를 만듦(1: 문서 하나여도)"]
    return "\n".join(lines) + "\n"


class _Answers:
    """Reads answers; remembers whether input ran out (no console), so a bad layout is not asked forever."""

    def __init__(self, read, out):
        self.read, self.out, self.eof = read, out, False

    def __call__(self, prompt: str, default: str) -> str:
        self.out(prompt)
        try:
            ans = self.read(f"  [Enter = {default or '없음'}]: ")
        except EOFError:  # no console (run from a script): take the default
            self.eof, ans = True, ""
        return _norm(ans) if ans.strip() else default


def run_setup(cfg_path: Path, *, home: Path, desktop: Path | None = None, llm_dir: Path | None = None,
              read=None, out=print, run=subprocess.run, soffice: str | None = None) -> int:
    cfg_path = Path(cfg_path)
    ask = _Answers(read or input, out)
    desktop = desktop or home / "Desktop"
    target, vault, inbox = (home / "문서함").as_posix(), (home / "문서노트").as_posix(), (desktop / "입력").as_posix()
    links: list[str] = []
    out("처음 설정입니다. 폴더 경로를 적거나 Enter를 눌러 [ ] 안의 기본값을 씁니다. 없는 폴더는 만들어 둡니다.")
    out("탐색기 주소창에서 복사한 경로(D:\\문서함)를 그대로 붙여 넣어도 됩니다.\n")
    while True:
        target = ask("1) 새 문서를 보관할 문서함 (입력 폴더에 넣은 문서가 여기로 정리돼 들어갑니다)", target)
        out("2) 이미 문서가 있는 폴더를 연결할까요? 원본은 옮기지 않고 그 자리에서 노트만 만듭니다.")
        links = []
        while True:
            link = ask("   연결할 폴더 경로 (없거나 다 적었으면 Enter)", "")
            if not link:
                break
            if not Path(link).is_dir():
                out(f"   폴더가 없습니다: {link}")
            elif link not in links:
                links.append(link)
        vault = ask("3) 노트 폴더 (Obsidian에서 보관함으로 여는 곳. 원본이 아니라 노트가 쌓입니다)", vault)
        inbox = ask("4) 입력 폴더 (새 문서를 여기에 넣으면 노트로 만들고 문서함으로 옮깁니다)", inbox)
        problem = _layout_problem(target, links, vault, inbox)
        if not problem:
            break
        if ask.eof:  # nobody to answer: asking again would repeat the same defaults forever
            out(f"\n[X] {problem}")
            return 1
        out(f"\n[X] {problem}\n처음부터 다시 묻습니다(방금 적은 값이 기본값).\n")
    ai, msg = (None, "AI 파일이 없어 AI 없이 설치합니다")
    if llm_dir:
        out("\nGPU를 확인하는 중... (1분 안쪽)")
        ai, msg = choose_ai(Path(llm_dir), run)
    out(msg)
    if ai:
        out(READING_TIME)
    sof = soffice if soffice is not None else (SOFFICE if os.path.isfile(SOFFICE) else None)
    text = render(target, links, vault, inbox, ai, sof)
    tmp = cfg_path.with_name(cfg_path.name + ".new")
    tmp.write_text(text, encoding="utf-8")
    try:
        config_mod.load(tmp)
    except Exception as e:  # render() and _layout_problem() should prevent this; never leave a broken config
        tmp.unlink(missing_ok=True)
        out(f"[X] 설정을 만들지 못했습니다: {e}")
        return 1
    os.replace(tmp, cfg_path)
    out(f"\n설정 파일을 만들었습니다: {cfg_path}")
    return 0


def _layout_problem(target: str, links: list[str], vault: str, inbox: str) -> str | None:
    t, v, i = Path(target), Path(vault), Path(inbox)
    roots = [t, *map(Path, links)]
    inside = config_mod._inside
    for r in roots:
        if inside(r, i):
            return f"입력 폴더({inbox})가 문서함({r.as_posix()})과 같거나 그 상위 폴더입니다. 입력 폴더를 다른 곳으로 정하세요"
        if any(inside(i, r / w) for w in ("분류대기", "_신규")):
            return f"입력 폴더({inbox})가 문서함의 대기 폴더 안에 있습니다. 입력 폴더를 다른 곳으로 정하세요"
        if inside(v, r) and inside(r, v):
            return f"문서함과 Obsidian 보관함이 같은 폴더입니다({vault})"
        if inside(r, v):
            return f"문서함({r.as_posix()})이 Obsidian 보관함 안에 있습니다. 노트와 원본이 섞입니다"
    if inside(i, v) or inside(v, i):
        return "입력 폴더와 Obsidian 보관함은 서로 겹치면 안 됩니다"
    for a in roots:
        for b in roots:
            if a is not b and inside(a, b):
                return f"문서함이 서로 겹칩니다({a.as_posix()}, {b.as_posix()})"
    return None


# ---------------------------------------------------------------- set-model: another model for this PC

def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    return _q(str(v))


_TABLE = re.compile(r"^\s*\[")


def set_llm_section(text: str, values: dict) -> str:
    """Set these keys of the [llm] table and leave everything else as it was (other tables, comments, other [llm]
    keys such as base_url). An active line is replaced; otherwise a commented-out '# key = ...' line; otherwise
    the key is added at the end of the table. No [llm] table: one is appended."""
    return set_section(text, "llm", values)


def set_section(text: str, table: str, values: dict) -> str:
    """set_llm_section for any [table]."""
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if re.match(rf"^\s*\[{re.escape(table)}\]\s*(#.*)?$", ln)), None)
    if start is None:
        body = ["", f"[{table}]"] + [f"{k} = {_toml_value(v)}" for k, v in values.items()]
        return "\n".join(lines).rstrip("\n") + "\n" + "\n".join(body) + "\n"
    end = next((i for i in range(start + 1, len(lines)) if _TABLE.match(lines[i])), len(lines))
    section = lines[start + 1:end]
    for key, v in values.items():
        new = f"{key} = {_toml_value(v)}"
        active = [i for i, ln in enumerate(section) if re.match(rf"^\s*{re.escape(key)}\s*=", ln)]
        commented = [i for i, ln in enumerate(section) if re.match(rf"^\s*#\s*{re.escape(key)}\s*=", ln)]
        at = active[0] if active else (commented[0] if commented else None)
        same = at is not None and at in active and re.match(
            rf"^\s*{re.escape(key)}\s*=\s*{re.escape(_toml_value(v))}\s*(#.*)?$", section[at])
        if same:
            continue  # already so: the line and the user's comment on it stay
        if at is None:
            last = max((i for i, ln in enumerate(section) if ln.strip()), default=-1)
            section.insert(last + 1, new)
            continue
        stop = at  # a value spread over several lines ([\n "-c",\n ...]) is replaced whole
        if at in active and section[at].count("[") > section[at].count("]"):
            while stop + 1 < len(section) and "]" not in section[stop]:
                stop += 1
        section[at:stop + 1] = [new]
    out = lines[:start + 1] + section + lines[end:]
    return "\n".join(out) + ("\n" if text.endswith("\n") or not text else "")


def set_model(cfg_path: Path, model: Path, llm_dir: Path | None = None, run=subprocess.run,
              out=print) -> int:
    """Point the config at another GGUF model and pick GPU settings for it on this PC. The old file stays as .bak."""
    cfg_path, model = Path(cfg_path), Path(model)
    if not model.is_file():
        out(f"[X] 모델 파일이 없습니다: {model}")
        return 1
    try:
        with open(model, "rb") as f:
            magic = f.read(4)
    except OSError as e:
        out(f"[X] 모델 파일을 읽을 수 없습니다: {e}")
        return 1
    if magic != b"GGUF":
        out(f"[X] GGUF 모델 파일이 아닙니다(llama.cpp용 .gguf가 필요): {model}")
        return 1
    if not cfg_path.is_file():
        out(f"[X] 설정 파일이 없습니다: {cfg_path}. 먼저 install.ps1로 설치하세요")
        return 1
    llm_dir = Path(llm_dir) if llm_dir else model.parent
    out("GPU를 확인하는 중... (1분 안쪽)")
    ai, msg = choose_ai(llm_dir, run, model=model)
    if ai is None:
        out(f"[X] {msg}")
        return 1
    bak = _write_ai(cfg_path, ai, out)
    if bak is None:
        return 1
    whole = "모델 전체를 GPU에서" if ai.full else ("일부는 CPU에서(느림)" if ai.backend != "CPU" else "CPU에서(느림)")
    out(f"모델: {model.name}")
    out(f"장치: {ai.device} · {whole} · 답을 {ai.timeout}초까지 기다림")
    out(f"설정을 바꿨습니다: {cfg_path} (이전 설정은 {bak.name})")
    out("프로그램을 다시 켜면 새 모델로 돌아갑니다.")
    return 0


READING_TIME = ("기존 문서는 AI가 하나씩 읽어 분류합니다. 문서 1,000개에 GPU에 따라 2~4시간, GPU 없이 CPU로만 돌리면"
                " 더 오래 걸립니다. 그동안에도 검색은 됩니다.")


def _write_ai(cfg_path: Path, ai: AIChoice, out) -> Path | None:
    """Put the AI settings into the config ([llm], and [organize] on), keep the old file as .bak, forget a saved
    'AI off' switch (a newly set up model should run). The backup path, or None when it was rolled back."""
    old = cfg_path.read_text(encoding="utf-8-sig")
    new = set_llm_section(old, {"enabled": True, "model": ai.model_path.stem, "model_path": ai.model_path.as_posix(),
                                "server_exe": ai.server_exe.as_posix(), "server_args": ai.server_args,
                                "timeout": ai.timeout})
    new = set_section(new, "organize", {"enabled": True})
    bak = cfg_path.with_name(cfg_path.name + ".bak")
    bak.write_text(old, encoding="utf-8")
    cfg_path.write_text(new, encoding="utf-8")
    try:
        cfg = config_mod.load(cfg_path)
    except Exception as e:  # never leave a config the app cannot read
        cfg_path.write_text(old, encoding="utf-8")
        out(f"[X] 바꾼 설정을 읽을 수 없어 되돌렸습니다: {e}")
        return None
    from .server.control import save_switch
    save_switch(cfg.app_dir, "ai", None)
    return bak


def setup_ai(cfg_path: Path, llm_dir: Path, run=subprocess.run, out=print) -> int:
    """install.ps1 on an existing config: when it has no working AI yet (installed without one, e.g. the Visual C++
    runtime was missing) and the bundle brings one, pick the model for this GPU and turn the AI on. A config whose
    AI is set up already is left alone (models are changed with set-model). 0 also when nothing was done."""
    cfg_path, llm_dir = Path(cfg_path), Path(llm_dir)
    try:
        cfg = config_mod.load(cfg_path)
    except Exception as e:
        out(f"[X] 설정 파일을 읽을 수 없습니다: {e}")
        return 1
    c = cfg.llm
    if c.enabled and c.model_path and Path(c.model_path).is_file() and (not c.server_exe or Path(c.server_exe).is_file()):
        return 0  # set up and its files are there
    if not models_in(llm_dir):
        return 0
    out("AI 설정이 없어 GPU를 확인합니다... (1분 안쪽)")
    ai, msg = choose_ai(llm_dir, run)
    out(msg)
    if ai is None:
        return 0
    bak = _write_ai(cfg_path, ai, out)
    if bak is None:
        return 1
    out(READING_TIME)
    out(f"AI를 켰습니다: {cfg_path} (이전 설정은 {bak.name})")
    return 0
