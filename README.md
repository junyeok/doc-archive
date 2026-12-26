# doc-archive

Offline document archive for one Windows user: Word/PPT/TXT/PDF -> Obsidian notes (one note per original, original
path in YAML), Korean keyword search + clue search (local LLM optional), AI folder organizer with approval + undo.
**Start with [CLAUDE.md](CLAUDE.md)** (architecture, rules, how to test and build; Korean).
User guide: [docs/사용설명서.md](docs/사용설명서.md). AI server operation: [docs/AI-서버-운영.md](docs/AI-서버-운영.md).

## Develop

```bash
pixi install
pixi run test                                   # full test suite (fake LLM, no network)
pixi run python -m docarchive init-config       # writes config.toml (edit paths)
pixi run python -m docarchive check             # config / folders / tools
pixi run python -m docarchive scan              # index all roots
pixi run python -m docarchive inbox             # process the inbox once
pixi run python -m docarchive serve             # web UI on 127.0.0.1:8765 (+ watcher, inbox, nightly scan)
pixi run python -m docarchive search "출장비"
pixi run python -m docarchive rebuild [--from-vault]
pixi run python -m docarchive eval 질의.tsv --out result.json
```

## Layout

| path | role |
|---|---|
| `src/docarchive/convert/` | docx / pptx / txt / pdf (+OCR) / legacy (LibreOffice) -> sections; runs in a child process |
| `src/docarchive/ingest/` | scanner (link roots, moves by file id, missing), inbox flow (journaled moves), background service |
| `src/docarchive/vault/` | note rendering and atomic writes |
| `src/docarchive/search/` | Kiwi morphemes + char bigrams + codes in SQLite FTS5, RRF, glossary; clue search |
| `src/docarchive/organize/` | metadata, rules (sentence -> JSON), plan/execute/undo, inbox placer, 분류대기, project notes |
| `src/docarchive/server/` | FastAPI (token + Host check), opener, single instance, optional llama-server process |
| `src/docarchive/llm/` | the one AI call (OpenAI-compatible llama-server, JSON schema, screen requests first) |
| `src/docarchive/chat.py` | 'AI와 대화': find, answer from documents, summarize, move, take out, status |
| `src/docarchive/web/` | static UI (`index.html`, `chat.js`, `organize.js`, Pretendard font) |
| `packaging/` | offline Windows bundle builder, install/uninstall scripts, hidden launcher |

## Offline Windows bundle

On a machine with internet: `packaging/build-offline-bundle.sh` then `packaging/add-llm.sh [--big|--big-only] <cache>`
-> `dist/doc-archive-win64/` (pixi-pack environment, wheels, scripts, guides, llama.cpp CUDA 12.4 + Vulkan, Qwen3.5 GGUF,
SHA256SUMS). `packaging/mkzip.py` and `packaging/split_parts.py` make the zip and the mail-sized parts with their guide.
On the target PC: join, `Expand-Archive`, then `install.ps1` (details in CLAUDE.md, section 8).
