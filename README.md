# VELOX

**Fast, exact, verified multi-job backup TUI — one Python file, zero dependencies.**

VELOX is a terminal app that copies and verifies **many jobs in parallel** from many sources to many destinations. Every job has its own progress bar, sent / left size, file count, speed, elapsed time, ETA, current item, activity log and verification report.

![Python](https://img.shields.io/badge/python-3.8%2B-blue)
![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen)
![Platforms](https://img.shields.io/badge/platforms-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey)
![License](https://img.shields.io/badge/license-MIT-green)

> 📘 **آموزش کامل فارسی:** [آموزش_VELOX.md](%D8%A2%D9%85%D9%88%D8%B2%D8%B4_VELOX.md) — یا داخل برنامه کلید `F1` را بزنید.

---

## Highlights

- **Multi-job queue** — add as many source → destination jobs as you like; each keeps its own options.
- **Whole folder or contents only** — the **Folder** option decides whether the source folder itself lands inside Destination (`ON`) or only what is inside it (`OFF`, default).
- **Truly parallel** — every job runs in its own thread; cancel one job or all of them at any time.
- **Verified twice** — after copying, the tree is re-scanned (must need zero copies) and, by default, every file is hashed with **SHA-256** on both sides and compared.
- **Safe by default** — Mirror is **OFF**, so nothing in the destination is ever deleted unless you explicitly enable it.
- **Live destination preview** — as soon as both paths are valid, a `→` line shows exactly where the files will land, e.g. `Contents of App → D:\Backup` or `Folder App → D:\Backup\App`.
- **Zero friction** — after adding jobs, press `Enter` on the empty Source field to start everything.
- **Calm, centered interface** — a focused work column, quiet badges, a guided empty state and a hairline footer; crisp from 64×16 up to ultrawide.
- **Conflict-safe** — overlapping jobs and file/folder name conflicts in the destination are rejected with clear errors.
- **Built-in guide** — press `F1` (or `?` outside text fields) anywhere; jobs keep running while you read it.
- **Single file** — only Python 3.8+ standard library; nothing to install.

## Preview

Start screen — the Queue panel teaches the three-step flow until the first job arrives:

```
 ▌ VELOX  │  Multi-job backup                                       ● robocopy
 ──────────────────────────────────────────────────────────────────────────────

 ╭─ New job ──────────────────────────────────────────────────────────────────╮
 │ ▸ Source          Folder or file path                                      │
 │   Destination   Target folder path                                         │
 │                                                                            │
 │   Mirror OFF     SHA-256 ON     Threads −16 +     Folder OFF               │
 │   Start all   ·   no jobs yet                                              │
 ╰────────────────────────────────────────────────────────────────────────────╯

 ╭─ Queue ────────────────────────────────────────────────────────────────────╮
 │   ◌  No jobs yet — add as many as you like.                                │
 │     1 Source  →   2 Destination  →   3 Enter to start                      │
 │    Tab completes  ·  Ctrl+V pastes  ·  SHA-256 deep verify ON              │
 ╰────────────────────────────────────────────────────────────────────────────╯

 ──────────────────────────────────────────────────────────────────────────────
  Enter next  ·  Tab complete path  ·  Ctrl+V paste  ·  F1 help  ·  Esc quit
```

Typing the next job with **Folder ON** — the preview line shows the folder itself being nested, while the queued job keeps its own options:

```
 ▌ VELOX  │  Multi-job backup                                       ● robocopy
 ──────────────────────────────────────────────────────────────────────────────

 ╭─ New job ──────────────────────────────────────────────────────────────────╮
 │ ▸ Source        E:\Vaumis-Media                                            │
 │   Destination   G:\Archive                                                 │
 │   →  Folder Vaumis-Media → G:\Archive\Vaumis-Media                         │
 │                                                                            │
 │   Mirror OFF     SHA-256 ON     Threads −16 +     Folder ON                │
 │   Start all   ·   1 job                                             Enter  │
 ╰────────────────────────────────────────────────────────────────────────────╯
  ✔  Job #1 added — press Enter on the empty Source to start 1 job.

 ╭─ Queue ───────────────────────────────────────────────────────────── 1 job ╮
 │    1  E:\Projects\App → D:\Backup                     ADD  FLAT  SHA   T16 │
 ╰────────────────────────────────────────────────────────────────────────────╯

 ──────────────────────────────────────────────────────────────────────────────
  Enter next  ·  Tab complete path  ·  Ctrl+V paste  ·  F1 help  ·  Esc quit
```

## Requirements

- **Python 3.8+** on Windows, Linux or macOS
- A terminal of at least **64 × 16** (larger — 80×24, 100×30, 110×34 — looks best)
- No third-party Python packages
- **Engines:** Windows uses the built-in **robocopy**; Linux/macOS use **rsync** when installed, otherwise the built-in native engine. Neither is required to install separately.

## Install from the terminal

VELOX is a single Python file — there is no package manager, virtual environment or build step. Download it and run it. Pick your platform below.

### Windows (PowerShell)

Install Python once (skip if `py --version` already prints 3.8 or newer):

```powershell
winget install -e --id Python.Python.3.12
```

Close and reopen the terminal, then download VELOX and start it:

```powershell
mkdir "$env:USERPROFILE\velox" -Force
cd "$env:USERPROFILE\velox"
curl.exe -L -o velox.py https://raw.githubusercontent.com/Vaumis/velox/main/velox.py
py velox.py
```

Want the README and Persian guide too? Clone the repository instead:

```powershell
git clone https://github.com/Vaumis/velox.git "$env:USERPROFILE\velox"
cd "$env:USERPROFILE\velox"
py velox.py
```

> If `py` is not recognized, use `python velox.py`. You can also install Python from [python.org](https://www.python.org/downloads/) and tick **Add python.exe to PATH**. For the best rendering use **Windows Terminal**.

To update a one-file download later, run the `curl.exe` line again.

### Linux (bash / zsh)

Install Python plus **curl** (and optionally **git** and **rsync**):

```bash
# Debian / Ubuntu
sudo apt update && sudo apt install -y python3 curl git rsync

# Fedora
sudo dnf install -y python3 curl git rsync

# Arch Linux
sudo pacman -S --needed python curl git rsync
```

Download VELOX and run it:

```bash
mkdir -p ~/velox && cd ~/velox
curl -L -O https://raw.githubusercontent.com/Vaumis/velox/main/velox.py
python3 velox.py
```

Or clone the full repository:

```bash
git clone https://github.com/Vaumis/velox.git ~/velox
cd ~/velox
python3 velox.py
```

Optional — install it as a normal `velox` command:

```bash
mkdir -p ~/.local/bin
ln -sf "$HOME/velox/velox.py" ~/.local/bin/velox
velox
```

If the shell cannot find `velox`, add `~/.local/bin` to your PATH:

```bash
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc   # or ~/.zshrc
source ~/.bashrc                                            # or source ~/.zshrc
```

> `rsync` is optional: without it VELOX automatically uses its built-in native engine. If `curl` is missing, use `wget -O velox.py https://raw.githubusercontent.com/Vaumis/velox/main/velox.py` instead.

### macOS (zsh)

Install Python 3 and (recommended) rsync with [Homebrew](https://brew.sh/):

```bash
# Only if Homebrew is not installed yet
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"

brew install python rsync
```

Download VELOX and run it:

```bash
mkdir -p ~/velox && cd ~/velox
curl -L -O https://raw.githubusercontent.com/Vaumis/velox/main/velox.py
python3 velox.py
```

Or clone the full repository:

```bash
git clone https://github.com/Vaumis/velox.git ~/velox
cd ~/velox
python3 velox.py
```

Optional — install it as a normal `velox` command:

```bash
mkdir -p ~/.local/bin
ln -sf "$HOME/velox/velox.py" ~/.local/bin/velox
echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.zshrc
source ~/.zshrc
velox
```

> If Homebrew is not available, macOS's Command Line Tools (`xcode-select --install`) provide `python3`; `rsync` is optional because VELOX falls back to its native engine.

### Check the installation

```bash
py velox.py --version        # Windows
python3 velox.py --version   # Linux / macOS
# → VELOX 2.1.0
```

## Quick start

```bash
py velox.py        # Windows
python3 velox.py   # Linux / macOS
```

1. Type or paste a **Source** (folder or single file) → `Enter`
2. Type the **Destination** → `Enter` — the job is added to the queue
3. Repeat for as many jobs as you need; tune **Mirror**, **SHA-256**, **Threads** and **Folder** per job before adding
4. Press **`Enter` on the empty Source** → all queued jobs start at once

Then watch **Overview**, **Jobs**, **Job n** and **Job n activity** live. When everything finishes, the **Batch report** opens: `↑/↓` to inspect a job, `E` open destination, `L` open logs, `R` run the batch again (incremental), `N` new batch, `Q` quit.

## Destination semantics — Folder ON / OFF

For a **folder source**, the **Folder** option chooses between two clean, predictable layouts:

| Folder | Source | Destination | Result |
|---|---|---|---|
| **OFF** (default) | `E:\Projects\App` | `D:\Backup` | Destination is the exact target folder and receives **only the contents** of `App`: `D:\Backup\...` (no extra folder level) |
| **ON** | `E:\Projects\App` | `D:\Backup` | Destination is the parent: the **whole folder itself** is copied inside it → `D:\Backup\App\...` |
| **ON** | `E:\Projects\App` | `D:\Backup\App` | nests one level deeper, exactly as asked → `D:\Backup\App\App\...` |
| either | File `report.pdf` | `F:\Docs` (folder) | `F:\Docs\report.pdf` (the Folder option only applies to folder sources) |
| either | File `report.pdf` | `F:\Docs\report.pdf` | `F:\Docs\report.pdf` |

Turn **Folder** on when you want the folder itself copied/kept as a folder; leave it **off** when you want only what is inside the folder copied into Destination. The live preview line always tells you which layout you will get:

```
→ Contents of App → D:\Backup   ·   Folder ON copies the whole folder     (Folder OFF)
→ Folder App → D:\Backup\App                                             (Folder ON)
→ File report.pdf → F:\Docs\report.pdf
```

How to toggle it:
- **Before adding a job:** move to the `Folder` option and press `←` / `→` / `Space`, or press `F` from any non-text row.
- **On a queued job:** focus the row and press `F` (the row badge switches between `FLAT` and `NEST`), or press `Space` / `←` / `→` to toggle Mirror, `D` for SHA-256, `+` / `-` for threads.
- **From the command line:** `--folder` / `--no-folder`.

Drive roots cannot be sources. With Folder OFF, a destination equal to or inside the source (or a source inside the destination) is rejected; with Folder ON, picking the source itself as the parent is rejected too. Overlapping jobs are rejected before anything runs.

## Options (per job)

| Option | Default | ON | OFF |
|---|---|---|---|
| **Mirror** | OFF | Delete files/folders in the destination that are not in the source | Add & update only — nothing in the destination is deleted |
| **SHA-256** | ON | Hash every file on both sides after copying and compare | Quick verify only (tree re-scan: names, sizes, timestamps) |
| **Threads** | auto (`min(16, max(4, cores))`, 1–64) | Workers per job | — |
| **Folder** | OFF | Copy the **whole source folder itself** inside Destination (`Destination\FolderName`) | Copy **only the contents** of the source folder into Destination (no extra folder level) |

Options apply to jobs added next; they can also be changed per row on an already queued job.

## Verification pipeline

```
1) Scan  →  2) free-space check  →  3) Copy  →  4) Verify (tree re-scan)  →  5) SHA-256 (when ON)
```

- **Scan** builds the plan and detects destination name conflicts.
- **Free-space check** stops the job *before copying* if the destination drive cannot hold the planned bytes.
- **Verify** re-scans both sides after copying and requires **zero files still needing copy**.
- **SHA-256** compares the hash of every file on both sides and lists any differing/missing files.
- A file where the source has a folder (or vice versa) fails with an explicit conflict error — never a false success.

Final statuses:

| Status | Meaning |
|---|---|
| **Complete** `✔` | copied, tree verification clean, SHA-256 matched (when enabled) |
| **Up to date** `≡` | nothing needed copying; existing files were verified |
| **Failed** `✖` | copy, tree verification or SHA-256 reported a problem — details under *Needs attention* |
| **Cancelled** `■` | stopped by you before finishing — no verification is claimed |

## Keyboard reference

**Form & queue**

| Key | Action |
|---|---|
| `↑` / `↓` | move between Source, Destination, options, Start all and queued jobs |
| `Tab` / `Shift+Tab` | complete path (in text fields) or move focus |
| `Enter` | next field · add job on Destination · **start all on empty Source/Destination when jobs are queued** · toggle on options · start on Start all / queued row |
| `←` / `→` / `Space` | toggle Mirror / SHA-256 / Folder, adjust Threads (on a queued row: Mirror) |
| `M` / `D` / `F` | toggle Mirror / SHA-256 / Folder (outside text fields or on a queued row) |
| `+` / `-` | adjust workers (Threads row or a queued row) |
| `S` | start the whole queue (outside text fields) |
| `Del` / `Backspace` / `X` | remove the focused queued job |
| `Ctrl+V` / `Ctrl+U` | paste clipboard / clear field |
| `Esc` | clear field · back from a queued row · quit |
| `F1` / `?` | built-in guide (`?` only outside text fields) |

**Running**

| Key | Action |
|---|---|
| `↑` / `↓` or `Tab` / `Shift+Tab`, `Home` / `End` | select a job |
| `X` / `Delete` | cancel selected job — confirm with `Y` or `Enter` |
| `Esc` / `Ctrl+C` / `Q` | cancel **all** running jobs — confirm with `Y` or `Enter` |
| `F1` / `?` | open the guide (jobs keep running) |

**Results**

| Key | Action |
|---|---|
| `↑` / `↓` or `Tab` / `Shift+Tab` | select a job |
| `E` / `L` | open destination folder / logs folder |
| `R` | rerun the same batch (incremental resume) |
| `N` | new batch |
| `Q` / `Esc` | quit |
| `F1` / `?` | built-in guide |

**Help**: `↑/↓` scroll · `PgUp/PgDn` page · `Home/End` top/bottom · `Esc`, `F1`, `?`, `Q` or `Backspace` close.

## Command line

```bash
python velox.py [SOURCE DESTINATION] [options]
```

| Option | Description |
|---|---|
| `--mirror` / `--no-mirror` | start with Mirror ON / OFF (default OFF) |
| `--deep` / `--no-deep` | enable / disable SHA-256 deep verification (default ON) |
| `--threads N` | workers per job, clamped to 1–64 |
| `--folder` / `--no-folder` | copy the whole source folder itself inside Destination (ON) or only its contents (OFF, default) |
| `--guide` | print the full path of the Persian tutorial |
| `-h`, `--help` | command-line summary |
| `-V`, `--version` | print version |

```bash
# interactive
python velox.py

# pre-fill one job and focus "Start all"
python velox.py "E:\Projects" "D:\Projects"

# mirror with 32 workers
python velox.py "E:\Projects" "D:\Projects" --mirror --threads 32

# quick backup without SHA-256
python velox.py "E:\Media" "F:\Backup\Media" --no-deep

# copy the whole folder itself inside F:\Backup -> F:\Backup\Media\...
python velox.py "E:\Media" "F:\Backup" --folder

# path of the Persian tutorial
python velox.py --guide
```

## Engines

| Platform | Engine | Notes |
|---|---|---|
| Windows | **robocopy** | multi-threaded `/MT`, long-path safe, Unicode logs |
| Linux / macOS | **rsync** (when installed) | fast incremental transfers with standard logs |
| Linux / macOS (no rsync) | **native** | built-in Python thread-pool engine, zero dependencies |

The active engine is shown as a quiet pill in the top-right corner of every screen (`● robocopy`, `● rsync`, `● native`).

## Logs, history & paths

| What | Windows | Linux / macOS |
|---|---|---|
| Logs | `%LOCALAPPDATA%\Velox\logs\<timestamp>\` | `$XDG_STATE_HOME/velox/logs/` or `~/.local/state/velox/logs/` |
| History | `%LOCALAPPDATA%\Velox\history.json` | same state folder as logs |

Each job gets its own timestamped log folder. Finished jobs (except cancelled ones) are recorded in `history.json` — up to 12 entries, de-duplicated by source + destination.

## Help & tutorials

- **In-app guide:** press `F1` on any screen, or `?` outside text fields. Scroll with `↑/↓`, `PgUp/PgDn`, `Home/End`; close with `Esc`.
- **Full Persian tutorial:** [آموزش_VELOX.md](%D8%A2%D9%85%D9%88%D8%B2%D8%B4_VELOX.md) sits next to `velox.py`; `python velox.py --guide` prints its exact path.
- **Troubleshooting:** see the troubleshooting table in the Persian guide, or the built-in guide's *Logs, history & troubleshooting* section.

## Notes

- VELOX **copies**; it never deletes source files. Run the same batch again (`R`) for a fast incremental resume.
- Mirror ON deletes extra items in the **destination** only.
- Windows legacy consoles (`conhost`) may not deliver `F1`; use `?` or run in **Windows Terminal** for the crispest rendering.

## License

[MIT](LICENSE) © 2026 Vaumis
