# KEYSHIFT

![KEYSHIFT Desktop Console](preview.png)

## Why This Exists

Musicians, singers, and instrumentalists often want to practice, jam, or perform alongside an original recording—on Spotify, YouTube, Apple Music, or a local audio file—only to hit a common wall: **the song is in a key that doesn't fit your voice or your instrument.**

- Maybe a track sits just a couple of semitones too high or too low for your vocal range.
- Maybe you play a transposing or fixed-scale instrument (bansuri/flute, harmonica, saxophone, tuned percussion, or a guitar in standard tuning against a half-step-down recording) and don't want to re-tune or hunt for low-quality transposed backing tracks.
- Offline pitch-shifting tools interrupt your flow, and basic pitch shifters make vocals sound unnatural or smear chords.

**KEYSHIFT** solves this live on Windows. It listens to your system audio in real time, **automatically detects the song's musical key**, lets you pick your desired **Target key** (or semitone offset) using **Rubber Band R3** with **formant (voice) preservation**, and sends the shifted audio straight to your speakers or headphones—then restores your normal Windows audio settings automatically when you stop or close it.

---

## Features

- **Live Key Detection:** Pure-NumPy chromagram analyzer with tuning-offset compensation (A=440 deviation in cents), Krumhansl–Kessler 24-key correlation, relative major/minor readout (`Original: C major (A minor) -> Now: D major (B minor)`), confidence indicator (`Low` / `Medium` / `High`), anti-flicker stabilization, and automatic reset when your Windows media track changes.
- **Musician-Friendly Controls:**
  - **Target key** dropdown (automatically picks the smallest shift within `-12` to `+12` semitones).
  - **Wrong key?** manual override dropdown, **Maj ↔ Min** mode flip, and **Auto** reset.
  - **Prefer flats (`Db` vs `C#`)** toggle in **Advanced**.
  - **Voice preservation** (formant preservation) and instant click-free **Bypass** (`B` key).
- **One-Click Auto-Route + Crash-Safe Restore:** Automatically routes Windows system sound through VB-Cable on **Start** and plays shifted audio to your chosen speakers/headphones, while persisting all three Windows default roles (`eConsole`, `eMultimedia`, `eCommunications`) and running a lightweight watchdog process so your original audio output is restored even after a crash or forced termination.
- **Offline CLI:** Record, pitch-shift (`-4` to `+4` semitones), batch-export, and A/B compare WAV files directly from the terminal.

---

## What Needs to Be Installed

### 1. System Requirements
- **Windows 10 or Windows 11 (64-bit)** (uses WASAPI loopback, Windows COM routing, and Windows Media Session APIs)
- **Python 3.11+** ([python.org](https://www.python.org/downloads/))

### 2. Virtual Audio Cable Driver (**Required for Live Auto-Route**)
To capture system audio and play the pitch-shifted output to your speakers/headphones without feedback, install **VB-Audio Virtual Cable**:

1. Download **VB-CABLE Virtual Audio Device** from **[vb-audio.com/Cable](https://vb-audio.com/Cable/)**.
2. Extract the downloaded `.zip` file.
3. Right-click **`VBCABLE_Setup_x64.exe`** and choose **Run as administrator**.
4. **Restart Windows** after installation finishes.

*(KEYSHIFT never downloads or installs audio drivers automatically. If VB-Cable is not installed yet, the app will display a first-run guide with a download link and a **Re-check** button.)*

### 3. Python Dependencies
Installed via `requirements.txt` inside a virtual environment:
- `PySide6` (desktop UI)
- `pylibrb` (Rubber Band R3 pitch-shifting engine)
- `numpy`, `numba`, `llvmlite`, `soxr` (lock-free audio ring callback, resampling, key detection)
- `PyAudioWPatch`, `sounddevice`, `soundfile` (WASAPI loopback capture, playback, WAV I/O)
- `winrt-*` (read-only Windows "Now Playing" track detection)
- `pytest` (test suite)

---

## Installation & Setup

Open PowerShell in the folder where you want to place the project:

```powershell
git clone https://github.com/OlinaKundu/KeyShift.git
cd KeyShift
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

---

## How to Use It

### Desktop App (Live Pitch Shifting)

1. **Launch KEYSHIFT:**
   - Double-click **`run_keyshift.bat`**, or run from PowerShell:
     ```powershell
     cd src
     ..\.venv\Scripts\python.exe -m keyshift
     ```
2. **Verify Routing:**
   - Make sure **Auto-route** is toggled **ON** and `Cable detected · CABLE Input (VB-Audio Virtual Cable)` appears.
   - Select your speakers or headphones under **Output · playback**.
   - *(Note: While Auto-route is running, all Windows system sound is shifted and delayed by ~0.5 s.)*
3. **Play & Shift:**
   - Start playing a song in Spotify, YouTube, or any media player, then click **Start**.
   - After ~2 seconds of non-silent audio, KEYSHIFT displays the detected original key (e.g., `Original: C major (A minor) -> Now: C major (A minor)`).
   - Pick your desired **Target key** from the dropdown, or use the semitone slider / `−` `+` buttons (`-12` to `+12` semitones).
   - Keep **Voice preservation** ON when singing or shifting vocals so voices stay natural.
   - Press **`B`** anytime to toggle **Bypass** and hear the original song cleanly, or click **Reset** to return to `0` semitones.
   - If the detector picks the wrong mode or key, use **Wrong key?** (`Maj ↔ Min` flip or the 24-key dropdown), then click **Auto** when you want live detection back (it also resets automatically when the track changes).
4. **Stop:**
   - Click **Stop** or close the window when you're done. KEYSHIFT automatically restores your Windows default output to your speakers/headphones.

### Advanced Settings
Click **Advanced** in the Routing panel to:
- Adjust the audio **Buffer** (`100–1000 ms`, default `400 ms` for smooth playback without underruns).
- Toggle **Prefer flats (`Db` vs `C#`)** for note and key naming.
- Turn **Auto-route** off if you want to manually select an **Input · loopback** source and **Output · playback** device (for example, routing only one app to `CABLE Input` in Windows Volume Mixer).

---

## Offline CLI (Optional)

You can also capture, pitch-shift, and A/B compare `.wav` files from PowerShell (from the repository root):

```powershell
# List playback and WASAPI loopback devices
.\.venv\Scripts\python.exe src\keyshift\cli.py devices

# Record 10 seconds of default Windows output
.\.venv\Scripts\python.exe src\keyshift\cli.py record --seconds 10 --out recordings\clip.wav

# Pitch-shift a WAV file (-4 to +4 semitones) into processed/
.\.venv\Scripts\python.exe src\keyshift\cli.py shift --in recordings\clip.wav --semitones -2 --formant on

# Batch-export 6 variations (-2, +2, +4 st with formant on/off)
.\.venv\Scripts\python.exe src\keyshift\cli.py batch --in recordings\clip.wav

# Play original (A) then shifted (B) back-to-back
.\.venv\Scripts\python.exe src\keyshift\cli.py compare --in recordings\clip.wav --semitones 2
```

---

## Running the Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
