# Live Subtitles (Spanish → English, runs on your Mac)

Translates Spanish videos into English subtitles live on your Mac's Apple
Silicon chip, with nothing uploaded anywhere.

- **Automatic mode switching (Chrome):**
  1. **Instant subtitle translation (~0.1s):** if the video has Spanish subtitles turned on (Disney+, Netflix, Prime Video, Max, YouTube CC, or standard HTML5 `<track>`s), the extension reads them—including inside Disney+'s closed Shadow DOM—hides the Spanish text, translates it locally with MarianMT (`Helsinki-NLP/opus-mt-es-en`), and shows the English subtitle in exact sync. Audio listening pauses automatically while subtitles are active.
  2. **YouTube look-ahead (perfectly timed):** on YouTube without subtitles, the translator fetches the video's audio itself and translates it *ahead* of where you're watching with the Large model. Each line appears exactly when the person starts speaking. See [YouTube look-ahead](#youtube-look-ahead).
  3. **Voice listening fallback (Whisper):** anywhere else with no subtitles on screen, it listens to the Spanish audio as it plays and translates what people say, colouring each speaker's lines. Lines arrive a moment after they're spoken.
- **Safari or any other app:** captures the app's audio and shows subtitles in a floating bar above everything.

> Requires an **Apple Silicon Mac** (M1/M2/M3/M4).

---

## 1. Install on a Mac

Open **Terminal** and run:

```bash
git clone https://github.com/XerxesBamji/live-subtitles.git ~/Documents/translatoryoutube
cd ~/Documents/translatoryoutube && ./setup.sh
```

- **Sign-in:** the repository is private, so `git clone` asks you to sign in to
  GitHub. If it asks for a password, use a **personal access token**, not your
  account password. Create one on GitHub under Settings → Developer settings →
  Personal access tokens.
- **Apple's developer tools:** if they aren't installed, `setup.sh` opens their
  installer. Click **Install**, wait for it to finish, then run `./setup.sh` again.
- **What `setup.sh` does:**
  - installs everything (about 1 GB)
  - downloads the Medium speech model (about 1.4 GB)
  - builds the **Live Subtitles** app in `~/Applications`

## 2. Open the app

Open **Live Subtitles** from Spotlight (Cmd+Space). A small window opens and
the translator starts in the background.

| Status | Meaning |
|---|---|
| 🟠 Loading | The speech model is loading (a few seconds) |
| 🟢 Ready | Waiting for audio from Chrome or Safari |
| 🔴 Translating | Subtitles are being produced |

**Using the window:**
- **Close button (×):** hides the window. The translator keeps running.
- **Dock icon:** click it to bring the window back.
- **Quit (or Cmd+Q):** stops everything.

## 3a. Watching in Chrome (subtitles on the video)

One-time setup:
1. Go to `chrome://extensions` and turn on **Developer mode** (top right).
2. Click **Load unpacked** and choose the `extension` folder inside this project.
3. Click the puzzle-piece icon in Chrome's toolbar and **pin** "Live English Subtitles".

Each time:
1. Make sure the Live Subtitles app is open.
2. On the YouTube tab, click the extension button. It shows a red **ON** badge.
3. Click it again to stop.

## 3b. Watching in Safari or any app (floating subtitles)

1. In the app window, choose **Listen to: Safari** (or Google Chrome, or All system audio).
2. Press **Start**.
3. **First time only:** macOS asks for **Screen Recording** permission.
   1. Allow the app in System Settings → Privacy & Security → *Screen & System Audio Recording*. It may be listed as "Python".
   2. Quit the app (Cmd+Q), reopen it, and press **Start** again.
4. **Position the subtitle bar:**
   1. Untick **Lock subtitle position**.
   2. Drag the bar over the bottom of your video. Resize it from the edges.
   3. Tick **Lock** again. Once locked, it's click-through and remembers its position.

The floating bar also shows over fullscreen video.

## YouTube look-ahead

On a YouTube video, after you click the extension button:

- **Normal videos:** the video pauses for a few seconds while it shows
  *Translating ahead… 0/8s*, then plays on its own. From then on the
  translator stays a minute or more ahead. Jumping somewhere new pauses
  briefly again. Press play yourself at any time to skip the wait.
- **Live streams:** the video jumps back to about 25 seconds behind live,
  so the translator can read ahead of you. You'll see *Lining up with the
  stream…* for a few seconds, then timed subtitles. You can rewind anywhere
  in the stream, even hours back. It lines up again from there.
- **Live streams that can't be rewound:** it says so and uses voice
  listening instead.

It needs the internet to fetch the audio from YouTube (with
[yt-dlp](https://github.com/yt-dlp/yt-dlp), which `setup.sh` installs and the
translator updates each time it starts). The audio is only kept in memory and
only used for your own viewing, but fetching it this way isn't allowed by
YouTube's terms.

If YouTube on-screen subtitles (CC) are on, those are translated instead.

## 4. Settings in the app window

- **Chrome:** how the extension gets subtitles. It changes straight away, with no restart:
  - *Automatic – best available:* uses on-screen subtitles if there are any, otherwise YouTube look-ahead, otherwise listening
  - *On-screen subtitles only:* only translates subtitles shown on the page
  - *Look-ahead only (YouTube):* never switches to listening. If look-ahead can't start, it says why and tries again
  - *Listening only:* always translates the tab's audio as it plays
- **Model:**
  - *Small:* fastest, rougher translation
  - *Medium:* balanced (recommended)
  - *Large:* most accurate, about 2× slower
  - YouTube look-ahead uses Large (it has time to), whatever you choose here, unless Battery saver is on
- **Battery saver (runs cooler):** for laptops that get hot. YouTube look-ahead uses Medium instead of Large, which is about half the work and slightly less accurate. Listening only shows each line once it's complete, without the in-progress text. Ticking it restarts the translator.
- **Open at login:** starts the app automatically when you log in.
- **Restart / Open Log:** use these if something seems stuck.

---

## Updating

**It updates itself.** The app checks GitHub a few seconds after it opens and then every 3 hours. When there's a new version, it downloads it and installs it once you're not using the subtitles. If needed, it restarts the translator or reopens itself. The Chrome extension notices the new files within a minute (while it's switched off) and reloads itself. The version, and whether it's up to date, is shown in the app window. To check straight away, use **Check for Updates** in the menu bar icon's menu.

It skips updating (and says why in the window) when:
- the project folder has your own edits, or is on a branch other than `main`;
- GitHub needs you to sign in again: run `git pull` once in Terminal.

Details are in `update.log` in the project folder.

**Updating by hand** (or if self-updating says it can't), run this in the project folder:

```bash
cd ~/Documents/translatoryoutube
git pull && ./setup.sh
```

Then reopen the app, click **↻** on the extension at `chrome://extensions`, and refresh the YouTube tab.

## Troubleshooting

| Problem | Fix |
|---|---|
| Subtitles are several seconds behind | Switch the model to **Medium** or **Small** |
| Nothing appears in Chrome | Make sure the app shows 🟢/🔴. Click ↻ on the extension at `chrome://extensions`, refresh the tab, then click the extension button again |
| Nothing appears for Safari | Check Screen Recording permission (step 3b), then quit and reopen the app. Make sure the subtitle position is **locked** |
| "Port in use" | Something else is running the translator (e.g. `./live.sh` in Terminal). Close it, then press **Restart** |
| Two people get the same colour, or one person switches colours | Voices that sound alike can merge. Adjust `--speaker-threshold` in `live_server.py` (default 0.72; higher means more speakers are told apart) |
| Moved the project folder | Run `./build_app.sh` again |
| YouTube shows *Couldn't read ahead – listening instead* | YouTube changed something and yt-dlp needs an update: press **Restart** in the app (it updates yt-dlp on start). Details are in `live.log` (lines starting `LOOKAHEAD`) |
| YouTube video keeps pausing at the start | That's the head start being built (a few seconds). Press play to skip it |

**Logs (in the project folder):**
- `server_output.log`: what the translator heard and translated
- `live.log`: timing for each line
- `desktop_errors.log`: problems with the floating subtitles

---

## How it works

```
YouTube video (look-ahead) ─(yt-dlp, ahead of you)─┐
Chrome tab audio ─(extension)─┐                    │
                              ├─► live_server.py (Whisper + speaker detection) ─► English captions
Safari / app audio ─(app)─────┘         on localhost:8765                          │
                                                                                   ├─► overlay on the video (Chrome)
                                                                                   └─► floating bar (Safari / any app)
```

## Files

| File | What it is |
|---|---|
| `app.py` | The desktop app (control window, Dock icon). Starts the translator |
| `live_server.py` | The translator: Whisper translation, pause detection, speaker colours |
| `lookahead.py` | YouTube look-ahead: fetches the audio ahead, translates it, lines live streams up with what you're watching |
| `bin/yt-dlp` | YouTube downloader used by look-ahead (installed by `setup.sh`, not in git) |
| `desktop_capture.py` | Safari/app audio capture and the floating subtitle bar |
| `extension/` | Chrome extension: tab audio capture and the overlay on the video |
| `setup.sh` | One-command install on a new Mac |
| `build_app.sh` | Builds `~/Applications/Live Subtitles.app` |
| `live.sh` | Runs the translator in Terminal instead of the app (for debugging) |
| `translate.py` / `run.sh` | Offline mode: download a video and make an `.srt` file (needs `brew install ffmpeg`) |

Advanced translator options: `.venv/bin/python live_server.py --help`
