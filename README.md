<img src="cli/speakstone_worker/assets/icon.png" alt="SpeakStone icon: a gold exclamation mark and sound bars rising from an open book" width="128">

# SpeakStone Worker: companion app for the WoW quest voiceover addon

**The companion app for [SpeakStone Narration](https://speakstone.beanw.co.uk), the World of Warcraft add-on that
reads quests, books and conversations aloud in voices similar to the in-game characters.**

[![Latest release](https://img.shields.io/github/v/release/dandwhelan/SpeakStone_Worker?label=latest)](https://github.com/dandwhelan/SpeakStone_Worker/releases/latest)
[![Build](https://github.com/dandwhelan/SpeakStone_Worker/actions/workflows/build.yml/badge.svg)](https://github.com/dandwhelan/SpeakStone_Worker/actions/workflows/build.yml)

**[⬇ Download for Windows](https://github.com/dandwhelan/SpeakStone_Worker/releases/latest/download/SpeakStoneWorker-windows.exe)**
· [Linux and all downloads](https://github.com/dandwhelan/SpeakStone_Worker/releases/latest)
· [See the network live](https://speakstone.beanw.co.uk/network)
· [The SpeakStone add-on](https://github.com/dandwhelan/SpeakStone_Main)

Unofficial; not affiliated with Blizzard Entertainment. Free, and it always will be.

![The Worker making voice lines](docs/images/board.svg)

## What it does

The Worker does three jobs, all on its own once it is set up.

### 1. Keeps your SpeakStone add-ons up to date

It looks at the SpeakStone add-on and voice packs you already have installed, in every WoW game folder it finds
(retail, WoW Forever, ...), and installs new releases for you **while the game is closed**. It only updates what you
already have: it never adds a pack you did not install, never goes back to an older version, and leaves a folder
alone if you have marked it as your own copy.

![Add-on updates](docs/images/addon-update.svg)

### 2. Sends the text you read in game

SpeakStone notes the quest text, gossip and book pages it has no voice for yet. Players used to have to type
`/ssharvest export`, copy the window and paste it on the website. The Worker does that for you after you play: it
reads what the add-on saved, sends what is new, and once the website confirms it has it, the add-on clears those
lines at your next login. Every upload is in the Worker's log with a link to its page on the website, so you can see
exactly what went and what became of it.

![What it found, and the upload log](docs/images/settings.svg)

### 3. Lends your graphics card to the voice-line queue

Every SpeakStone voice line is made on a graphics card. So far that has mostly meant renting them, and that is where
donations went. With the Worker, your PC takes a few lines from the shared queue **while you are not using it**,
makes them, and sends them back. That queue never really empties: new quests arrive with every patch, players report
lines that need fixing, and whenever a better voice engine comes along, the whole library can be made again to sound
closer to the game. Every helper makes that happen sooner.

**This is the biggest help you can give the project, more than a donation.**

![The menu](docs/images/menu.svg)

## Getting started

1. [Download the Worker](https://github.com/dandwhelan/SpeakStone_Worker/releases/latest/download/SpeakStoneWorker-windows.exe)
   and run it. There is nothing to install by hand.
2. The first start asks which of the three jobs you want (add-on updates, sending WoW text, lending your graphics
   card). Lending the card is only offered with an NVIDIA card of 8 GB or more; on a 16 GB card it suggests running
   two workers, which show as one helper, under one name, on the network page (its card says "2 workers") and in the
   Hall of Fame. Then it sets up what you chose by itself: it downloads the voice engine and its files (about 18 GB of disk
   in all) and joins the queue. No account and no sign-up.
3. That's it. It runs quietly in the background from then on, and the window shows what it is doing whenever you
   open it.

**You need:** Windows 10/11 or Linux, an NVIDIA graphics card with at least 8 GB of memory, and about 20 GB free on
disk while it sets up (about 18 GB stays used). The add-on updates and the text sending work on any PC that has WoW installed.

Windows may show a "Windows protected your PC" notice the first time, because the app is not code-signed yet. See
[Is it safe?](#is-it-safe) for how to check the download is the real one before you run it.

## When it runs

The Worker is built to never get in your way.

- It starts only after the PC has been idle for a while (10 minutes by default).
- It steps aside the moment you are back, when a game or video is full screen, or when another program needs the
  graphics card's memory, and picks up again later. A job in progress is handed back to the queue, not lost.
- It never runs on battery.
- You can set a daily pause window (for example evenings), pause it from the tray icon or the window, and turn the
  add-on updates or the text sending off in Settings.

| Setting | What it does | Default |
|---|---|---|
| `[1]` Idle minutes | How long the PC must be idle before it starts | 10 |
| `[2]` Daily pause | A time window when it never works | none |
| `[G]` Lend my graphics card | Job 3 (NVIDIA only) | on |
| `[W]` Send my captured WoW text | Job 2 | on |
| `[A]` Keep my add-ons up to date | Job 1 | on |
| `[7]` Update automatically | Keeps the Worker itself up to date | on |
| `[L]` Upload log | Everything it has sent, with links | |
| `[6]` Remove from this PC | Stops it and deletes everything it downloaded | |

## Is it safe?

That's the right question to ask before running any program. Here is what the Worker does and doesn't do, and how
you can check for yourself.

**You can see every line of it.** The full source is in this repository. Each release is built from that source by
GitHub's own build machines ([build logs](https://github.com/dandwhelan/SpeakStone_Worker/actions/workflows/build.yml)),
not on someone's PC, and every download has a fingerprint file next to it (`.sha256`). To check yours, run this in
PowerShell and compare the result with the `.sha256` file on the release page:

```powershell
Get-FileHash .\SpeakStoneWorker-windows.exe -Algorithm SHA256
```

**What it reads on your PC**
- Only SpeakStone's own saved file in your WoW folder, and only the text the add-on noted for the website. It never
  runs anything it reads.
- The versions of the SpeakStone add-ons installed, to know what to update.
- How busy your graphics card is, so it can step aside.

**What it sends**
- The quest, gossip and book text the add-on noted, to the SpeakStone website. With it go the game's language and
  version, the add-on version, and the class, race, sex and faction of the character that read it (never a
  character or account name). It is credited in the Hall of Fame under the name you choose in Settings [4], and
  sent anonymously until you choose one.
- The voice lines it made, and only what the queue needs to hand out the right work: how much memory the graphics
  card has and how busy it is, whether the PC runs Windows or Linux, and the Worker's version. Not your PC's name,
  not the graphics card's model, not your Windows build. Helpers appear on the
  [network page](https://speakstone.beanw.co.uk/network) and in the
  [Hall of Fame](https://speakstone.beanw.co.uk/hall-of-fame) by number until they choose a name in Settings [4];
  the menu suggests it until then.

**The voices it works with stay private**
- Each job comes with a few short voice samples to speak with. Some may be recordings people donated of their own
  voice. The Worker downloads them through links that only work for ten minutes and only for that job, keeps them in
  memory (never on disk), asks the system to keep them out of the swap file, and wipes them as soon as the job ends.
- It never keeps a voice for later, and it never sends one anywhere. A crash does not write its memory to disk.
- When someone withdraws their donated voice, every unfinished job using it is cancelled and its copies are deleted
  from the server.
- Its own log files are kept for 14 days, and hold counts and timings only: never the text of a line.

**What it never does**
- It never edits WoW's own files or your saved games. It writes only to SpeakStone's add-on folders, its own
  folder, and a temporary folder it uses while installing an add-on update.
- It never asks for your Battle.net login, a password or any payment.
- Apart from its own first-time setup (the voice engine and its files, all kept inside its own folder), it installs
  nothing but updates to the SpeakStone add-ons you already have and to itself. Every update of itself is checked
  against its published fingerprint, and every add-on update against the release's own size and checksums, before
  anything is replaced. A failed or mismatched download is thrown
  away and the current version kept.
- It only talks to the SpeakStone website and GitHub, over encrypted connections, and refuses to be redirected
  anywhere else.

**Proof that it does what it says**
- The [network page](https://speakstone.beanw.co.uk/network) shows live how many lines the helpers are making.
- The upload log (`[L]` in Settings) links each upload to its page on the website, showing which lines arrived and
  which have been voiced since.
- More than 600 automated tests check the Worker's behaviour on every change, including the safety rules above.

**Getting rid of it** takes one key: Settings `[6]` stops it, removes the background task and deletes every file it
downloaded.

## How it works behind the scenes

```
 You play WoW ──► SpeakStone notes lines with no voice yet
                          │
                          ▼
               SpeakStone Worker sends them ──► SpeakStone website ──► the voice-line queue
                                                                             │
       helpers' PCs (and the project's own) take lines from the queue ◄──────┘
                          │
                          ▼
               finished lines go back to the website, are checked,
               and ship in the next voice-pack release ──► the Worker updates your add-ons
```

- **The website** keeps the queue: lines waiting for a voice, lines to remake, and who is working on what. Each line
  is cast to a voice for its character first, so the same character always sounds the same, whichever PC makes it.
- **A Worker** asks for a small batch, makes it on the graphics card and uploads the result. If it stops part-way
  (you came back, the PC went to sleep), the batch simply goes back to the queue for someone else.
- **Every finished line is checked** before it ships, and the voice packs are released through CurseForge, Wago and
  GitHub as usual. The Worker's add-on updates come from those same public releases.

## Questions

**Will it slow my games down?** No: it only works while the PC is idle, and steps aside as soon as you are back or
anything goes full screen.

**Does it cost anything?** No. The only cost is electricity while your PC would otherwise be idle.

**I chose two workers and now there is one?** The graphics card ran out of memory on three different jobs within six
hours, so the app went back to one by itself. Close whatever else uses the card, then turn the second one back on in
Settings.

**Something looks wrong?** Open an issue on the
[SpeakStone add-on's page](https://github.com/dandwhelan/SpeakStone_Main/issues).

---

## For developers

Everything below is for running the worker engine by hand (owner's machines, rented GPUs). Players do not need any
of it: the app above sets all of this up by itself.

All rights reserved until a licence is chosen.

### Requirements

- Python 3.10 or newer (`net_worker.py` uses only the standard library).
- An NVIDIA GPU with about 6 GB of VRAM free.
- IndexTTS-2 weights in a plain folder, and the Python environment IndexTTS-2 runs in
  (`indextts2_worker.py` needs torch, numpy, soundfile and the `indextts` package). Run the worker with that
  environment's Python, or set `INDEXTTS2_PYTHON` to it.
- ffmpeg on your PATH.
- A worker key (the app gets one by itself when it is set up).

### Setup

```
python net_worker.py init --model-dir D:\models\IndexTTS-2
```

`init` asks for your worker key (typing is hidden) and saves the settings in a per-user config file with
user-only permissions. Optional: `--machine-name`, `--work-dir`, `--api-base`, `--pair-with`.

Settings can also come from environment variables, which override the file: `SSW_WORKER_KEY`, `SSW_API_BASE`,
`SSW_WORK_DIR`, `SSW_MACHINE_NAME`, `INDEXTTS2_DIR`, `INDEXTTS2_PYTHON`, `SSW_NEED_FREE_MIB`, `SSW_YIELD_LOCK`,
`SSW_PAIR_WITH` (`"pair_with"` in the file) and `SSW_FIRST_WORKER_KEY` (environment only).

### Two workers on one card

The app links its own two workers. If you start `net_worker.py` yourself, tell the second one which is the first,
and the website shows the two as one helper, under the first's name. Each needs its own key, config file and work
folder:

```
python net_worker.py init --config first.json --work-dir work1 --model-dir D:\models\IndexTTS-2
python net_worker.py init --config second.json --work-dir work2 --model-dir D:\models\IndexTTS-2 --pair-with first.json
python net_worker.py run --config first.json
python net_worker.py run --config second.json
```

- The setting is `"pair_with"` in the second's config file, or `SSW_PAIR_WITH`: the path of the first's config file.
  Where the first has no config file with its key in it (containers, keys given in the environment), give the second
  `SSW_FIRST_WORKER_KEY`, the first's key, instead. It wins over `pair_with`.
- **Only for workers that share one card.** Do not set it for workers on different cards, even in one machine: they
  would be merged into one helper on the public pages. Nothing is guessed, and leaving the setting out later does
  not unlink a pair.
- Both keys must be the same kind. If only one has been marked as rented, the log says `code=tier_mismatch`.
- The outcome is one `pair` line in the log. A refusal does not stop the worker. Once paired, it does not ask again
  until a key changes (delete `paired_with.json` in the second's work folder to make it ask).

### Sharing the GPU with another program

If something else on your PC uses the GPU and marks it with a lock file, point the worker at it with `"yield_lock"`
in the config file (or `SSW_YIELD_LOCK`). While that lock is held by a running program the worker takes no jobs, and
if it appears mid-job the worker stops, gives the job back and waits.

### Run

```
python net_worker.py run
```

The worker waits until enough GPU memory is free, claims a job, makes the clips, uploads them and repeats.

### Stop

Press Ctrl+C, or create a file named `STOP` in the work folder. The worker finishes cleanly and exits.

### Rented cloud GPUs (container)

For a rented Linux machine with an NVIDIA card, use the container in `docker/`. Everything is put in the image
when it is built, so a new machine pulls the image and starts work: no setup, nothing downloaded at start.

```
docker build -f docker/Dockerfile -t speakstone-worker .
docker run --gpus all -e SSW_WORKER_KEY=sswk_... speakstone-worker
```

- `--build-arg BAKE_MODELS=0` builds a slim image without the model files (about 6 GB smaller). It fetches them
  once into `/data` (or `/workspace/speakstone`); mount a disk that outlives the machine there and later machines
  start without downloading.
- Optional settings: `SSW_MACHINE_NAME`, `SSW_DATA` (where work files and fetched model files go).
- Stopping the container gives the current job back to the queue.

### Engine optimizations (CUDA)

On CUDA GPUs, `indextts2_worker.py` enables these optimizations by default (same weights, no extra packages):

- **GPT SDPA attention** (`IDX2_GPT_SDPA=0` to disable): uses PyTorch's built-in fused scaled dot-product attention
  for GPT-2 instead of eager attention.
- **`s2mel` FP16 diffusion** (`IDX2_S2MEL_FP16=0` to disable): casts `s2mel`'s CFM diffusion weights directly to
  `float16` (10-bit precision, matching FP32 `>4 kHz` clarity and LUFS while halving diffusion VRAM and avoiding
  8 GB spills, with an automatic FP32 fallback if any clip produces NaN/Inf). `w2v-bert` and `BigVGAN` remain in FP32.
- **Offline-first cache load:** when all four Hugging Face helper repos are already cached locally, model reloads skip
  per-file Hub metadata checks (~17–21 s vs ~37 s), falling back to online automatically if any file is missing.
- **Less RAM and CPU:** model files are mapped from disk instead of read into memory whole, the GPT is narrowed to
  `float16` before its weights go in, and the voice encoder is built without the 7 layers the engine never reads
  (`IDX2_LEAN_LOAD=0` to disable these three). The CPU libraries use at most 2 threads, and on Windows freed memory is
  given back at once; `OPENBLAS_NUM_THREADS`, `OMP_NUM_THREADS`, `MKL_NUM_THREADS` and `MIMALLOC_PURGE_DELAY` win if you
  set them. Measured on an 8 GB RTX 3070 Ti, five lines, byte-identical audio: CPU time 153 s to 97 s, peak committed
  memory 13.4 GB to 10.3 GB, peak VRAM 6.2 GB to 5.6 GB, same speed.
- **Parallel keep-alive reference fetching:** `net_worker.py` fetches job voice references in parallel (up to 8
  threads) over pooled keep-alive HTTPS connections.

### Model hash

```
python net_worker.py --print-model-hash
```

Prints the fingerprint of your IndexTTS-2 folder. The site only gives jobs to workers whose model matches the
one it expects.

A model stored with `gpt.pth` as float16 (`indextts2_worker.py --shrink-model`, which the worker runs once at start)
hashes the same as the float32 original: `.fp16.json` in the model folder records the original's sha256, and is
used only when the file on disk is exactly the converted one. The engine halves the GPT on load anyway, so the
weights it runs on are bit-identical. `SSW_SHRINK_MODEL=0` turns the conversion off.

### What the engine sends and receives

- Receives: a job (lines of text, small voice sample clips, settings) from the site. Clips are fetched into memory
  (pinned against swap where the OS allows) and reach the engine through its stdin pipe; nothing about a clip is
  written to disk, and the buffers are wiped when the job ends. Core dumps are off for both processes.
- Sends: the finished audio clips, a result list, and machine facts for scheduling (GPU memory and load, worker
  version). A public key sends only the OS family and no machine name or GPU model; own and rented keys also send
  those, for the owner's list.
- Privacy: the worker key is never logged or printed (only `sswk_` plus the last four characters). The text of a
  line is never logged. Logs are kept 14 days. Nothing else on your machine is read or uploaded.
- Each start removes what older versions left: the `refs/` and `ref_wav_cache/` folders (clips kept on disk before
  1.2.27), a leftover `uv_cache/`, half-written model files, and triton on Linux.

Exit codes: 0 stopped, 2 config error, 3 key refused, 4 protocol refused, 5 model folder missing, 6 another worker is
already running with this key (config file) on this PC.

The app's own source is in `cli/` (see `cli/README.md`); the screenshots in `docs/images/` are drawn by the app's
own screen code with sample data.
