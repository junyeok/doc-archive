"""Configuration loading (TOML)."""
from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import asdict, dataclass, field
from pathlib import Path

CONVERTER_VERSION = "2"  # 2: notes named '보고서 (docx).md', other files archived by name


# llama-server arguments setup writes (firstrun.SERVER_ARGS): two requests at a time sharing 8192 tokens
SERVER_ARGS = ["-c", "8192", "-np", "2", "-kvu", "-fitt", "512"]
# earlier defaults, replaced on load: "-c 4096 -np 2" gave each request only 2048 tokens and long prompts failed
OLD_SERVER_ARGS = [["-c", "4096", "-np", "2", "-fitt", "512"]]


@dataclass
class Root:
    name: str
    path: Path
    mode: str = "link"  # link: watch in place | target: also receives inbox files


@dataclass
class LLMConfig:
    enabled: bool = False
    base_url: str = "http://127.0.0.1:8081/v1"
    model: str = "local"
    api_key: str = "none"
    timeout: float = 30.0
    # optional: start llama-server together with the app (otherwise run it yourself)
    server_exe: str | None = None
    model_path: str | None = None
    # -fitt: llama.cpp puts as many layers on the GPU as fit, leaving 512 MiB (a 2 GB card works too)
    server_args: list = field(default_factory=lambda: list(SERVER_ARGS))


@dataclass
class Policy:
    include_hidden_slides: bool = False
    include_speaker_notes: bool = True
    # accept: inserted text kept, deleted text dropped (what the reader sees after "accept all")
    track_changes: str = "accept"


@dataclass
class OrganizeConfig:
    enabled: bool = False          # off: inbox files go to <target>/_신규/... (no AI placement)
    auto_threshold: float = 0.75   # below this the file is archived in 분류대기 (searchable) with the AI's suggestion
    similar_docs: int = 10         # similar documents shown to the placer
    min_group: int = 2             # documents of one subject before the grouping step makes their folder (1: any)


@dataclass
class Config:
    app_dir: Path
    vault: Path
    roots: list[Root]
    inbox: Path | None = None
    inbox_target_root: str | None = None
    inbox_default_folder: str = "_신규"
    stable_seconds: float = 3.0
    convert_timeout: float = 180.0
    convert_isolated: bool = True
    soffice: str | None = None
    ocr: str = "none"  # none | rapidocr
    host: str = "127.0.0.1"
    port: int = 8765
    vault_name: str | None = None  # Obsidian vault name for obsidian:// links
    llm: LLMConfig = field(default_factory=LLMConfig)
    policy: Policy = field(default_factory=Policy)
    organize: OrganizeConfig = field(default_factory=OrganizeConfig)

    @property
    def db_path(self) -> Path:
        return self.app_dir / "archive.db"

    def root(self, name: str) -> Root:
        for r in self.roots:
            if r.name == name:
                return r
        raise KeyError(f"unknown root: {name}")

    @property
    def convert_signature(self) -> str:
        """Changes when converter code or conversion policy changes -> re-convert."""
        blob = json.dumps({"v": CONVERTER_VERSION, "policy": asdict(self.policy), "ocr": self.ocr}, sort_keys=True)
        return hashlib.sha256(blob.encode()).hexdigest()[:16]

    @property
    def obsidian_vault_name(self) -> str:
        return self.vault_name or self.vault.name


def _p(base: Path, value: str | None) -> Path | None:
    if value is None:
        return None
    p = Path(value).expanduser()
    return p if p.is_absolute() else (base / p).resolve()


def load(path: str | Path) -> Config:
    path = Path(path).resolve()
    data = tomllib.loads(path.read_text(encoding="utf-8-sig"))  # old Notepad saves UTF-8 with a BOM
    base = path.parent
    roots = [Root(name=r["name"], path=_p(base, r["path"]), mode=r.get("mode", "link")) for r in data.get("roots", [])]
    if not roots:
        raise ValueError("config: at least one [[roots]] entry is required")
    names = [r.name for r in roots]
    if len(set(names)) != len(names):
        raise ValueError("config: root names must be unique")
    llm = LLMConfig(**data.get("llm", {}))
    if llm.server_args in OLD_SERVER_ARGS:  # written by an earlier setup: today's default (each request had 2048 tokens)
        llm.server_args = list(SERVER_ARGS)
    policy = Policy(**data.get("policy", {}))
    # automatic filing is always on: the screen's 자동 정리 switch pauses it. An old config's enabled = false would
    # send new files to _신규 with no way to see why (without the AI, files wait in 분류 대기 instead)
    organize = OrganizeConfig(**(data.get("organize", {}) | {"enabled": True}))
    if isinstance(organize.min_group, bool) or not isinstance(organize.min_group, int) or organize.min_group < 1:
        raise ValueError("config: organize.min_group은 1 이상의 정수여야 합니다")
    cfg = Config(
        app_dir=_p(base, data.get("app_dir", "data")),
        vault=_p(base, data["vault"]),
        roots=roots,
        inbox=_p(base, data.get("inbox")),
        inbox_target_root=data.get("inbox_target_root"),
        inbox_default_folder=data.get("inbox_default_folder", "_신규"),
        stable_seconds=float(data.get("stable_seconds", 3.0)),
        convert_timeout=float(data.get("convert_timeout", 180.0)),
        convert_isolated=bool(data.get("convert_isolated", True)),
        soffice=data.get("soffice"),
        ocr=data.get("ocr", "none"),
        host=data.get("host", "127.0.0.1"),
        port=int(data.get("port", 8765)),
        vault_name=data.get("vault_name"),
        llm=llm,
        policy=policy,
        organize=organize,
    )
    for what, p in [("app_dir", cfg.app_dir), ("vault", cfg.vault), ("inbox", cfg.inbox), ("soffice", cfg.soffice),
                     ("inbox_default_folder", cfg.inbox_default_folder), ("llm.server_exe", llm.server_exe),
                     ("llm.model_path", llm.model_path), *((f"roots '{r.name}'", r.path) for r in roots)]:
        if p is not None and any(ord(ch) < 32 for ch in str(p)):
            raise ValueError(f"config: {what} 경로에 제어 문자가 있습니다. 역슬래시(\\) 대신 / 를 쓰세요"
                             " (예: \"D:/문서함\")")
    validate(cfg)
    return cfg


def _inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def validate(cfg: Config) -> None:
    """Reject layouts that could delete or loop over originals. Fills in inbox_target_root."""
    if cfg.inbox is None:
        return
    for r in cfg.roots:
        # inbox == root or root inside inbox: inbox processing would treat archived originals as new arrivals
        if _inside(r.path, cfg.inbox):
            raise ValueError(f"config: 입력 폴더({cfg.inbox})가 문서함 '{r.name}'과 같거나 그 상위 폴더입니다")
        # inbox in a waiting place of a root (문서함/분류대기): what waits there would be taken in again and again
        for waiting in ("분류대기", "_신규", cfg.inbox_default_folder):
            if _inside(cfg.inbox, r.path / waiting):
                raise ValueError(f"config: 입력 폴더({cfg.inbox})가 문서함 '{r.name}'의 {waiting} 안에 있습니다")
    if _inside(cfg.inbox, cfg.vault) or _inside(cfg.vault, cfg.inbox):
        raise ValueError("config: 입력 폴더와 Obsidian 보관함은 서로 겹치면 안 됩니다")
    targets = [r for r in cfg.roots if r.mode == "target"]
    if cfg.inbox_target_root is None:
        if len(targets) != 1:
            raise ValueError("config: 입력 폴더를 쓰려면 mode = \"target\"인 문서함이 하나 있어야 합니다"
                             " (여럿이면 inbox_target_root로 지정)")
        cfg.inbox_target_root = targets[0].name
    elif cfg.root(cfg.inbox_target_root).mode != "target":
        raise ValueError(f"config: inbox_target_root '{cfg.inbox_target_root}'는 mode = \"target\"이어야 합니다"
                         " (link 문서함에는 파일을 옮겨 넣지 않음)")


EXAMPLE = """\
# doc-archive 설정 예시 (Windows)
app_dir = "C:/DocArchive/data"      # archive.db, 로그
vault = "D:/문서노트"                 # 노트 폴더 (Obsidian에서 보관함으로 여는 곳)
vault_name = "문서노트"                # Obsidian에서 보이는 보관함 이름

inbox = "D:/입력"                      # 새 문서를 넣는 폴더 (비워도 됨)
inbox_target_root = "문서함"            # 입력 폴더 문서를 옮겨 넣을 문서함

soffice = "C:/Program Files/LibreOffice/program/soffice.exe"   # .doc/.ppt 변환용 (없으면 주석)

[[roots]]
name = "문서함"
path = "D:/문서함"
mode = "target"                         # link: 그 자리에서 연결만 | target: 입력 폴더 문서도 받음

[llm]
enabled = false
base_url = "http://127.0.0.1:8081/v1"   # llama-server (OpenAI 호환)
model = "qwen3.5-4b"
timeout = 30
# 앱과 함께 llama-server를 켜려면 (없으면 직접 실행)
# server_exe = "C:/DocArchive/llm/llama-server.exe"
# model_path = "C:/DocArchive/llm/Qwen3.5-4B-Q4_K_M.gguf"
# server_args = ["-c", "8192", "-np", "2", "-kvu", "-fitt", "512"]   # GPU에 들어가는 만큼만 올림(512MB 남김)

[policy]
include_hidden_slides = false
include_speaker_notes = true

[organize]
enabled = true                          # AI가 노트를 분류 폴더에 정리(AI가 없으면 입력 문서는 문서함/분류대기에서 기다림)
"""
