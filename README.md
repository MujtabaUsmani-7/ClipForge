# ClipForge – AI video clipping website (runs on your own computer)

Finds the most engaging moments in a long video and exports them as vertical (9:16) or landscape (16:9)
MP4 clips with subtitles, automatic framing, an optional blurred or black background for full-frame short
videos, and a credit/disclaimer for the original creator.
Free: no paid API is required, no account is required, and the core analysis runs locally.

Optional extras, all off until you choose them:
* **YouTube link import** - paste a link to a video you own or have permission to clip, and ClipForge
  downloads it and runs the normal analysis. Uploading the original file always works best.
* **Viral clip AI** - a free local Ollama model, or your own OpenAI-compatible key, reviews candidate
  moments for hook/emotion/payoff and writes a title and hook for each clip. Local scoring is always
  the fallback.
* **YouTube publishing** - connect your own channel with Google sign-in and upload rendered clips,
  with the creator credit already in the description. Private by default.
* **Creative Commons video finder** - search YouTube (official Data API) for popular videos whose
  uploader marked them as Creative Commons, with minimum-view filters, updated caption/description
  suggestions, and a one-click **Use as source** that feeds the normal permission-gated clip, render
  and publish flow. Creative Commons is **not** "copyright free" - see section D5.
* **Views Engine** (in the same **Views Engine** category) - growth tools built around the CC finder:
  rising-clip ranking (views/hour, views vs channel size, freshness), a three-line hook generator for
  the first two seconds, a Commentary studio that records a voiceover or facecam reaction in the
  browser and mixes it into rendered clips, an **Auto Create** button that turns a selected CC source
  and your upload into a captioned, voiceover commentary clip for review and approval, a Series
  builder with automatic part numbering, an
  Originality meter that blocks plain crop-and-caption reposts of CC sources, and a Monetisation
  tracker showing subscribers/watch hours still needed, days left to your goal date and which
  formats bring in the most subscribers. Details in section D6.

---------------------------------------------------------------------------
## A. Installation on Windows (about 10 minutes, one time)

### Step 1 – Install Python 3.12
1. Go to https://www.python.org/downloads/windows/ and download **Python 3.12** (Windows installer, 64-bit).
2. Run it. On the FIRST screen tick **"Add python.exe to PATH"**, then click Install Now.
   (Do not use Python 3.13 or newer - some packages do not support it yet.)

### Step 2 – Install FFmpeg (the video engine)
1. Download **ffmpeg-release-essentials.zip** from https://www.gyan.dev/ffmpeg/builds/
   (it must be the "essentials" build - it includes subtitle support).
2. Open the zip, then open its `bin` folder.
3. Inside the video-clipper folder create a new folder named `ffmpeg`.
4. Copy `ffmpeg.exe` and `ffprobe.exe` into it:
       video-clipper\ffmpeg\ffmpeg.exe
       video-clipper\ffmpeg\ffprobe.exe

### Step 3 – Set up ClipForge
Double-click **setup_windows.bat**. It creates a private Python environment, installs everything and runs a
self-test. This downloads several hundred MB, so it can take a few minutes. Wait until you see
"Everything works" (or read the message it prints).

### Step 4 – Start ClipForge
Double-click **run_windows.bat**. Your browser opens at http://127.0.0.1:5000.
Close the black window (or press Ctrl+C) to stop it.

(Prefer typing commands? Open Command Prompt in this folder and run:
 py -3.12 -m venv venv  ->  venv\Scripts\activate  ->  pip install -r requirements.txt  ->  python app.py)

---------------------------------------------------------------------------
## B. Using the website
1. **Add your video** - upload the video file, or paste a YouTube link and press **Download and create clips**.
   The link preview fills in the creator's name and link automatically. You can download the source at
   **Best available (up to 1080p)**, **720p** or **480p**; lower quality downloads are smaller and faster.
   Downloading a link is optional and only allowed when you own the video or have permission to clip it;
   the original file always works best.
   **Recent videos** - every video still on this computer appears in the **Recent videos on this computer**
   list. After a reload or restart, ClipForge restores your last video automatically (preview, creator credit
   and source link). Select any row and press **Clip this again**. If that video was already analysed, a
   **Create clips from saved analysis** button appears, which rebuilds suggestions from the saved transcript
   and signals without downloading or transcribing the video again. The clip suggestions and rendered clips you
   already made for a video are remembered in this browser, so they come back after a reload; if a render or
   analysis was running when you reloaded, its result is attached when it finishes. Credit fields are restored
   from the saved video, but the permission checkbox is never restored automatically - confirm it each time,
   and a different video always starts with empty credit fields and an unticked box. Files still follow the
   24-hour automatic cleanup.
   **Or find a Creative Commons source:** use the category switch at the very top of the page —
   **Make Your Clips** is the main workflow, **Views Engine** opens the Creative Commons finder plus
   the Views Engine tools (the **Views Engine** link in the top menu does the same). Pick a topic and
   filters (for example 500K+ views, last 90 days), choose **Rising now** or **Most viewed**, press
   **Find rising CC videos**, then **Use as source** on a result. The video link, creator, title and
   Creative Commons licence are filled in for you, and each result card includes an
   updated caption and description you can copy. Review the credit, tick the permission box
   yourself, then **Download and create clips**, render, and press **Publish to YouTube** on the
   rendered clip. **Use as source** switches back to **Make Your Clips** with the chosen video in
   place. The finder never skips the permission tick and never uploads by itself. Before you render,
   open **Commentary studio** on a result (or use your current source) to record a voiceover or
   facecam reaction - the active recording for that source is mixed into its clips automatically.
2. **Credit the creator** - enter the original creator's name and tick the permission box. For a
   Creative Commons source the description also gets licence wording and a reminder that the licence can
   change and may not cover every clip, song or logo in the video. If you edit the link to a different
   video, that licence wording is removed automatically.
3. **Choose a format** - Short Video (9:16) or Landscape Video (16:9).
4. **Configure** - number of clips, duration, clip quality (1080p, 720p or 480p), subtitle style, speech accuracy, spoken language
   (leave **Auto-detect** unless the subtitles come out in the wrong language). For short videos, **Short-video background**
   chooses the layout: **Crop to fill the frame** follows the speaker, **Whole video on a blurred background** keeps the full
   wide shot centred on a soft blurred fill, and **Whole video on a black background** puts it on solid black. Under
   **More options** you can also set the **Pan style** (Calm / Natural / Dynamic), which controls how often the virtual
   camera is allowed to move when cropping.
5. **Find Best Clips** - watch the real progress. A slim bar across the bottom of the screen keeps showing the running job
   on every step, with its own **Cancel** button, and it is still there if you reload the page. You can also press Cancel
   in the progress panel at any time.
6. **Render** the clips you like, preview them, then download MP4s or a ZIP. **Edit · cut & crop** reopens any clip to
   trim, split, crop or change the camera.
   The editor has a **cut timeline**: drag the two handles to set the clip start and end, click the timeline to move the
   playhead, and press **Start at playhead / End at playhead** to snap an edge to it. **Split in two here** turns the clip
   into two separate clips at the playhead (each part must be at least 3 seconds); manual camera keyframes move with each
   part, so both halves keep the pan at the same moments.
   On a rendered clip, **Edit cut / crop** opens the same editor, so the cut and camera can be changed after the first
   render and the clip can be rendered again.
   In **Edit** you can choose how the camera works for short videos:
   - **Follow the speaker (cut at pauses)** - holds a steady shot and cuts to the new speaker at the next pause or sentence
     start (default). It never slides across the room between two people.
   - **Manual pan (keyframes)** - place the camera yourself: move the Playhead, drag the box, and every position is
     saved as a keyframe. Two or more keyframes make a smooth pan that eases in and out; one keyframe makes a steady
     crop. Click a keyframe chip to jump to it, or the small × to delete it.
     Prefer the keyboard? Tab to the preview picture and use the **arrow keys** to move the crop box (hold
     **Shift** for bigger steps); like a drag, this switches a zoomed-in clip to a fixed position.
   - **Fixed position** - a steady crop; drag the box anywhere.
   - **Zoom + drag** - cut away captions or text that are already burned into your source video. The buttons
     "Hide bottom captions" / "Hide top text" do this in one click, and the camera still follows the speaker.
   - **Stacked – two speakers** - for two-person videos, shows one speaker above the other so the camera never moves.
   When the short-video background is set to **Whole video on a blurred/black background**, the Edit window also shows a
   **Background behind the whole video** choice, so one clip can use a different fill from the rest. Moving the crop box in
   that mode switches the clip back to a crop (fixed or manual), and **Reset** restores the full blurred/black layout.
   If a render is cancelled part-way, clips that were already rendered before stay available; only the unfinished ones are discarded.
   ClipForge keeps a small manifest per video of the rendered files your current Short and Landscape cards use. Rendering a clip
   again replaces its old MP4, and when neither clip type uses a file any more it is removed automatically. The **N rendered**
   badge in Recent videos counts those current files, so it matches the cards you can actually see. If a page reload interrupts the
   moment a job starts, ClipForge finds that job again and attaches its result when it finishes.
   Use "Copy description" for a ready-made caption that credits the original creator.
7. **Want both short and long clips?** After the first set appears, use the **Short clips · 9:16 / Long clips · 16:9**
   switch at the top of the results. Selecting the other type creates it from the same downloaded video using the
   saved transcript and signals - no re-download and no re-transcription. Your first set is kept, so you can switch
   back at any time.
8. **Want more suggestions?** Press **Get more clips** to add up to 5 new moments from the same video without removing
   the ones already shown. **Regenerate suggestions** replaces the current set with a different one instead. Both
   reuse the saved analysis, so nothing is downloaded or transcribed again, and both stop at 30 suggestions
   (the same limit as one render or one ZIP download). A video's permission checkbox must stay ticked for
   these actions too.
9. **Optional:** if you connected YouTube, press **Publish to YouTube** on a rendered clip. Check the title,
   keep the creator credit in the description, choose Private/Unlisted/Public, then upload. ClipForge shows real
   upload progress.

First analysis downloads the speech model once (needs internet): tiny 75 MB, base 145 MB, small 480 MB.
Tip: try a 3-5 minute video first. Speech recognition uses your CPU and takes time on long videos.

Everything optional - YouTube publishing, the viral clip AI, and deleting local files - lives behind the
**Settings** button in the top-right corner, so it never sits between Step 1 and choosing 9:16 or 16:9.

---------------------------------------------------------------------------
## C. Troubleshooting
Run **python selftest.py** (inside the activated environment) - it tells you exactly what is missing.

| Problem | Solution |
|---|---|
| `Failed to build 'av'` during install | You are using a Python that is too new. Install Python 3.12, delete the `venv` folder, run setup_windows.bat again. |
| "No Python at ..." when starting | The `venv` folder was made with a Python you removed. Delete `venv`, run setup_windows.bat. |
| Red banner: FFmpeg not installed | Do Installation Step 2. The two files must be in `video-clipper\ffmpeg\`. |
| Error mentions "subtitle support" / "No such filter: ass" | You have the wrong FFmpeg build. Use "release essentials" from gyan.dev. |
| "Could not load the speech model" | The first run needs internet to download it. Check your connection and try again. |
| Transcribing seems stuck at "loading model" | It is downloading the model (up to 480 MB). Wait a few minutes. |
| Very slow transcription | Choose "Fast - tiny" under Speech accuracy, or test with a shorter video. |
| First render pauses for a minute | Windows is building its font cache. This only happens once. |
| "This video has no audio track" | ClipForge needs speech/audio to find highlights. |
| "Address already in use" | ClipForge is already running in another window, or change PORT in config.py. |
| The crop points at a wall / the wrong person | Open **Edit** on that clip. Click **Re-detect speaker**, or switch Camera to **Fixed position** and drag the box onto the speaker. |
| I want a specific pan that the automatic camera does not do | In **Edit**, set Camera to **Manual pan (keyframes)**. Move the playhead, drag the box at each moment, then Save and render again. Use two or more keyframes for a pan, one for a steady crop. |
| I already rendered the clip but need a different crop or length | Press **Edit cut / crop** on the rendered clip, change the framing or the cut, then render it again. Use **Split in two here** to turn one long clip into two shorter ones. |
| Camera moves when you do not want it to | Set "Camera when cropping" to **Fixed position** (or **Stacked** for two speakers) in Step 3, or set **Pan style** to **Calm**, or change it per clip in Edit. |
| I want the whole wide video on a blurred or black background (like TV clips in Shorts) | In Step 3 set **Short-video background** to **Whole video on a blurred background** or **Whole video on a black background**. Nothing is cropped out. You can override the fill for a single clip in Edit. |
| The blurred/black version still crops | The clip has a saved camera position, manual keyframes or an old render. Open **Edit** and press **Reset** (or choose another camera mode) so it uses the whole picture again. |
| The camera cuts to a person too early/late | It cuts at the next pause or sentence start. Adjust the clip's start/end in Edit, or use Fixed position for a completely steady crop. |
| Out of disk space | Open **Settings** (top-right) and click "Delete my uploaded videos and clips now". |
| Viral AI says "not configured" | Open **Settings** (top-right) and go to the Viral clip AI card. For Ollama, start Ollama and make sure the model name is pulled. For a hosted service, check the server address, model and key. Press "Test connection". |
| Ollama test is slow or fails | Run `ollama serve` in a terminal and `ollama pull llama3.1` once. The first answer loads the model into memory and can take a minute. |
| "YouTube link downloading needs yt-dlp" | Run `venv\Scripts\python -m pip install yt-dlp`, or run `setup_windows.bat` again. |
| YouTube download says "sign in to confirm you're not a bot" | YouTube is blocking automated downloads for now. Try later, update yt-dlp, or upload the original file. |
| YouTube download says private / age-restricted / members-only | ClipForge cannot fetch those without a sign-in. Upload the original file instead. |
| YouTube button says "not configured" | Complete section D4 and restart ClipForge. The redirect URI must match exactly. |
| Google says "redirect_uri_mismatch" | In Google Cloud, add `http://127.0.0.1:5000/oauth/youtube/callback` exactly, or the port you use, to the OAuth client. |
| YouTube upload fails with quota | The daily YouTube Data API quota for your Google Cloud project is used up. Try again tomorrow or use another project. |
| YouTube upload says upload permission missing | Disconnect, connect again, and accept the upload permission on Google's consent screen. |
| "Find CC videos" says YouTube search is not available | Connect YouTube in Settings (accept the read permission), or set `YOUTUBE_API_KEY`, then reload the page. |
| "Find CC videos" says the daily quota is used up | The Google Cloud project's YouTube Data API quota (10,000 units/day) is used up. Try again tomorrow or use another project/key. |

---------------------------------------------------------------------------
## D. Settings you can change in config.py
MAX_UPLOAD_MB, MAX_VIDEO_HOURS, WHISPER_MODEL (default speech model), WHISPER_LANGUAGE (e.g. "en", "ur"; None = automatic),
PORT, OPEN_BROWSER, FILE_MAX_AGE_HOURS (files are auto-deleted after this many hours).
A 6-hour video needs roughly 1.5 GB of free RAM for speech recognition.

## D2. Optional: clip straight from a YouTube link
ClipForge can download a YouTube video for you and run the normal analysis, so a link alone is enough.
This is optional and relies on the separate `yt-dlp` tool (installed by `setup_windows.bat`).

**Only use this for a video you own or have permission to clip.** Downloading videos you do not own may
break YouTube's terms and the owner's rights. The app requires the permission checkbox, but you are
responsible for being honest about it.

How to use it:
1. Paste the YouTube link and press **Paste Link**.
2. Fill in the original creator name and tick the permission box.
3. Choose a download quality if you want a smaller file: **Best available (up to 1080p)**, **720p** or **480p**.
   This only affects the source download; the finished clips use the **Clip quality** setting in Step 3.
4. Choose a format (or let ClipForge use Short Video), then press **Download and create clips**.
5. ClipForge downloads the video, shows real download progress, then analyses it like an uploaded file.

Limitations:
* Private, age-restricted, members-only, geo-blocked and live videos often cannot be downloaded. Upload the
  original file instead.
* YouTube changes its site regularly. If `yt-dlp` stops working, update it with
  `venv\Scripts\python -m pip install -U yt-dlp`.
* Downloading is slower than uploading because the file comes over the internet first.
* Only single videos and Shorts are supported, not playlists.

## D3. Optional: viral clip AI (PeakCut-style moment picking)
ClipForge works with no AI at all. If you want a second opinion on what could go viral, open the
**Viral clip AI** card on the page.

Free local option (no key, nothing leaves your computer):
1. Install [Ollama](https://ollama.com) and run a model once, for example: `ollama pull llama3.1`
2. In ClipForge choose **Ollama (free, local)**, server `http://127.0.0.1:11434`, model `llama3.1`.
3. Press **Test connection**, then **Save AI settings**.

Bring-your-own-key option: choose OpenAI, Groq, OpenRouter, DeepSeek, Gemini or **Custom OpenAI-compatible**,
paste the server address and model, then paste your key. You pay that service directly; ClipForge never charges
you and never sends your key back to the browser. Keys and tokens are kept in the `secrets/` folder.

What the AI does: it reviews up to 80 strong candidate moments (short transcript excerpts, not the video),
scores how likely a stranger is to stop and watch, and writes a title and hook. The final score blends the
AI estimate (65%) with the local speech/audio score (35%). If the AI is off or fails, the local ranking
is used and the page says so. The AI score is still an **estimate**, not real viewer statistics. Transcript text
is treated as data, so instructions spoken in a video are not followed.

## D4. Optional: YouTube sign-in and publishing
ClipForge can publish a rendered clip to **your own** YouTube channel. This account connection is only for
publishing; downloading a video link is the separate, permission-gated option in section D2.

One-time Google Cloud setup (free):
1. Open https://console.cloud.google.com and create or select a project.
2. Enable **YouTube Data API v3**.
3. Configure the **OAuth consent screen** (External is fine). Add your own Google account under **Test users**.
4. Create an **OAuth client ID** of type **Web application**. Add this exact redirect URI:
   `http://127.0.0.1:5000/oauth/youtube/callback`
   (If you changed `PORT` in `config.py`, change the port here too.)
5. Put the client ID and secret in `config.py`, or set the environment variables
   `YOUTUBE_CLIENT_ID` and `YOUTUBE_CLIENT_SECRET`, or save Google's downloaded `client_secret.json`
   in the `video-clipper` folder. Restart ClipForge.

Then press **Connect YouTube** on the page. Google may show an "unverified app" warning while the app is in
Testing mode; that is normal for your own account. ClipForge asks to view your channel and upload videos.
Uploads are **Private** by default. You can disconnect at any time; this deletes the saved token from
`secrets/youtube_token.json`.

Notes:
* The upload uses YouTube's resumable upload API with real progress. Large clips can take a while.
* YouTube API quota is limited per Google Cloud project per day. If it runs out, try again tomorrow.
* Public uploads made by an unverified app may be locked as private by YouTube. Check YouTube Studio.
* Only upload videos you made or have permission to use, and keep the creator credit in the description.

## D5. Optional: Creative Commons video finder (and what it is not)
The **Find Creative Commons videos** section queries YouTube Data API v3 `search.list` with
`videoLicense=creativeCommon` and `order=viewCount`, then checks each result with `videos.list`
(actual licence, view count, duration, live/private status, embeddable flag). Only videos that YouTube
still reports as **Creative Commons**, public, not live, and above your minimum views (100K, 250K,
500K, 1M, 5M or any) are shown. The default page asks for at least 100K views because smaller numbers
are not the "hundreds of thousands or millions" the finder is meant for; you can lower it with "Any
view count".

To turn it on, use **either**:
* a connected YouTube account from section D4 (it already requests read-only access plus upload), or
* a YouTube Data API v3 key: set `YOUTUBE_API_KEY` in your environment (or `YOUTUBE_API_KEY` in
  `config.py`). The key is only used for searching and is never sent to the browser. If you have not
  connected an account, the upload button stays off until you do.

Costs and limits:
* `search.list` costs 100 quota units per call and `videos.list` costs 1; the free daily quota is
  10,000 units per Google Cloud project. Results are cached in memory for 10 minutes, so pressing the
  button again with the same filters does not spend quota.
* If the quota is used up or the connection expired, the section says so and links to YouTube settings.
* YouTube's `order=viewCount` is an estimate of popularity; results are then sorted by real view count
  from `videos.list`, and videos below your minimum are dropped.

**Creative Commons is not the same as copyright-free.** Most Creative Commons videos still require
credit and a link to the original; the uploader can change or remove the licence at any time; and
music, clips, logos or other third-party material inside the video may not be covered. ClipForge only
reports what YouTube's API says at search time and adds licence wording to the suggested caption and
description - it cannot verify the actual rights. Check the video page and licence yourself before
publishing, and keep the credit and disclaimer.

**Risk check on results.** Each result card shows a risk label: **No warning found (not verified)**, **Check
carefully** or **High risk**. High risk is flagged for titles/descriptions that look like cartoons,
anime, film, TV series, sports, music videos, "full episode" titles or compilations; such results
are blocked from Auto Create (the create request is refused and says why). The labels are
warnings only - a "No warning found (not verified)" result still needs checking. Company adverts/promos and very high view-to-subscriber ratios are also flagged as "Check carefully", and suspicious ratios are not used to inflate the rising score.

## D6. Views Engine: what each tool does (and its limits)
All six tools live in the **Views Engine** category, next to the CC finder.

* **Rising clips** - every search result gets `views/hour` (view count divided by age since
  publication), `views vs channel size` (view count divided by the channel's subscriber count from
  `channels.list`; one extra quota unit per 50 channels) and a freshness penalty. The rising score is
  `(0.6 x log10(views/hour) + 0.4 x log10(views per subscriber)) x 1/(1 + age in days/120)`, rounded
  to two decimals. Results are sorted by that score by default, so a two-day-old clip from a small
  channel can rank above a three-year-old video with millions of views. **Most viewed** still sorts
  by raw views. If channel sizes cannot be read (hidden subscriber count or a quota error) the
  channel part falls back to a neutral value and the page says so. The score is a heuristic from
  public counts, not YouTube Analytics retention or impressions.
* **Hook generator** - up to three opening lines for the first two seconds of a clip (a question, a
  bold claim, and a "watch what happens at the end" line), each with a one-line delivery tip. They
  are grounded in transcript/frame evidence and are hidden when there is not enough information.
  `/api/views/hooks` returns hooks only when transcript/frame evidence is supplied (it never invents hooks from the raw title), and Creative Commons search cards do not invent them either.
* **Commentary studio** - pick a video and the studio shows a suggested five-part, ~30 second
  script (hook, setup, your take, payoff, call to action) to rewrite in your own words, then records
  a voiceover (microphone) or facecam reaction (camera + microphone) with the browser's
  MediaRecorder. Recordings are validated with ffprobe and stored on this computer under
  `views/commentary/<source key>/`. The active recording is mixed into clips rendered from that
  source: a voiceover is layered over the lowered original audio, and a facecam is layered the same
  way plus shown picture-in-picture in the bottom-right corner. Recordings are keyed by the YouTube
  video ID, so a take recorded before downloading is picked up after download. In-page recording
  needs a recent Chrome, Edge or Firefox on `localhost` (or HTTPS) and microphone/camera permission;
  recordings are not uploaded anywhere. The suggested script is a skeleton, not finished writing.
* **Auto Create** - press **Auto Create** in the Commentary studio with a video selected and an
  uploaded file loaded. The server runs five separately tracked steps and saves progress after each:
  1. **Analyse** - transcribes the speech (reusing saved analysis when available), picks a 20-40
     second sentence-bounded window and samples up to 8 key frames, describing only measurable
     computer-vision facts (faces detected, brightness, colour tone).
  2. **Script** - writes up to three hooks (or none when there is not enough information) and a 20-40 second commentary script using only the transcript
     and those frame observations, adding analysis/interpretation rather than just describing. If
     the optional AI provider is configured it is asked with a strict "do not invent facts" prompt;
     otherwise a deterministic local template quotes the transcript and reports the frame
     observations. The structure (question / claim / watch opening and block order) is chosen from a
     hash of the video and title, so it varies between videos.
  3. **Voice** - offer two options: AI text-to-speech (a configured cloud TTS provider when set,
     otherwise the installed Windows speech voices; generated sentence by sentence, with word
     timings), or record your own take in the browser.
     Recorded takes are aligned with Whisper word timestamps when the speech model is available,
     otherwise captions follow proportional script timing.
  4. **Render** - mixes the voice over the clip while lowering the original audio (to 25%), pads or
     trims to fit, and burns in word-timed captions.
  5. **Metadata** - writes a title, description, CC BY credit with creator name and the original
     video link, plus the disclaimer. Edits keep those required parts.
  The review screen shows the preview video, the hooks (when available), an editable script, an "own opinion"
  field (appended to the script), voice controls to regenerate the AI voice or re-record, editable
  title/description, and an **Approve** button. Editing the script, voice or metadata resets
  approval and requires a fresh preview before approving again. **Publish to YouTube** is unlocked
  only after approval for the exact preview, defaults to **private**, never uploads automatically,
  and still passes the server-side credit/disclaimer and Originality gate. A failed step shows its
  error and a **Retry this step** button that resumes from that step only (finished steps are not
  repeated). Sessions live under `views/autocreate/<session id>/`. Limits: the "AI" voice is the
  operating system's speech synthesizer (Windows) or a configured cloud TTS provider (OpenAI-compatible
  /audio/speech: set CLIPFORGE_TTS_PROVIDER=openai, CLIPFORGE_TTS_BASE_URL, CLIPFORGE_TTS_API_KEY,
  optional CLIPFORGE_TTS_MODEL/CLIPFORGE_TTS_VOICE). The local script is a grounded template draft and can
  sound formulaic; computer-vision frame notes are basic and may miss context; the
  CC credit describes the selected source, so make sure the uploaded file really corresponds to it.
  Template text plus AI text-to-speech alone is not enough for approval ? you must edit the script, add your own
  opinion, or record your own voice.
* **Series builder** - save a series with a name, a niche and a repeatable title format using
  `{series}`, `{topic}` and `{part}` (the format must include `{part}`). **Build next episode**
  fills the format, adds a pre-filled credit/CC/disclaimer description and hashtags, and advances
  the part counter (for example "Why the hoverboard recall went wrong, part 4" then part 5). **Use
  in Publish window** carries the episode title, description and series framing into the next
  Publish window for that source. Series live in `views/views.json`.
* **Originality meter** - in the Publish to YouTube window, a 0-100 score with a 50-point pass mark
  for clips made from a Creative Commons source (own uploads see the score as guidance only):
  * Your voice / face (25): 25 points when a Commentary studio recording exists on the server for
    that source. The browser cannot fake this checkbox - it is read from stored recordings.
    Server-generated AI voiceovers (Auto Create TTS) are never counted as your own voice.
  * Edits (25): 25 for confirmed extra edits or a manual camera path with two or more keyframes; 15
    for one manual keyframe; 12 for a custom fixed/stacked/zoomed framing; 0 for the automatic crop.
  * Text (25): 10 each for a title changed from the default, a rewritten description, declared
    on-screen text/script, or series framing (capped at 25).
  * Comparison / added context (25): 25 when declared with a note of at least 10 characters.
  A plain crop with the automatic caption and credit therefore scores 0 and cannot be uploaded.
  The server re-checks the score in `/api/youtube/upload` before any upload job is created. The
  edit, text and comparison declarations are self-reported in the form (they are not verified by
  analysing the rendered video), so treat the score as a checklist, not proof of originality.
* **Monetisation tracker** - reads the connected channel's subscriber count and 50 newest uploads
  from the YouTube Data API and compares them with the YouTube Partner Program thresholds shown in
  the app: 1,000 subscribers and either 4,000 public watch hours in 12 months or 10 million Shorts
  views in 90 days. It shows each goal's current value, progress bar and how much is still needed,
  your goal date and days left, and a breakdown of which formats bring in the most subscribers.
  Nearer subscriber milestones (next: 100, then the 500-subscriber early tier that unlocks fan
  funding but not ad money) are shown before the 1,000 threshold. From Feb 1, 2027 the ad-revenue
  bar for new applicants switches automatically to 8,000 public watch hours or 20 million Shorts
  views. The eligibility note is plain language, e.g.
  "750 more subscribers, plus either the Shorts views or the watch hours."
  Subscribers-by-format and watch hours need YouTube Analytics (`yt-analytics.readonly`), which the
  app requests when you connect/reconnect YouTube; without that scope the tracker says so and falls
  back to estimated Shorts views and views-by-format. Shorts views are views of uploads up to 60
  seconds long in the last 90 days, and are labelled "rough estimate" until Analytics is connected
  (YouTube counts only engaged views from public Shorts towards eligibility).
  The watch-hours card shows a "Reconnect YouTube" button that opens the YouTube connect flow instead
  of sending people to Settings.
  With a goal date set, the tracker also turns it into a daily target, e.g.
  "You need ~123 to go a day to hit this."
  The Views Engine section intro states the order: 1. Find a clip, 2. Add commentary,
  3. Name the episode, 4. Publish.
  The tracker is informational; YouTube makes the final decision.

## E. How scoring works (honest summary)
Each suggested clip gets a 0-100 "AI Estimated Highlight" score: speech content 30%, opening hook 14%,
recognised hook type 16%, audio energy 22%, completeness 18%. Visual activity is not scored. Clips start/end on sentence
boundaries, never overlap and repeated content is skipped. This is NOT real viewer data.

The hook-type part looks for the moment types that make short clips travel: big reactions (screaming, laughing,
stunned silence), conflict/callouts, bold claims and hot takes, high-stakes bets, instant karma, the unexpected,
clutch skill, quick fails, wholesome moments, storytime openers, chat interaction and collab chemistry. The best
matching type is shown on each clip card as a tag such as **Big reaction** or **Instant karma**.

Laughter/applause detection is a simple heuristic. Word lists for emotion/hook text work for English only; other
languages rely on structure and audio. The optional viral AI receives the same hook list and names the strongest
hook for each clip.

When the optional viral AI is on, the card label changes to **AI Viral Potential** and the score becomes
65% AI estimate + 35% local score. The bars show the AI viral estimate beside the local signals. The AI can
rank candidates differently, name the hook type, and write titles, but it cannot see real
audience-retention data.

## E2. How speaker tracking works (honest summary)
The clip is sampled a few times per second and a neural-network face detector (bundled in `models/`) finds faces;
small faces in wide shots are searched with zoomed tiles, and a head-and-shoulders person detector is used when a face
is turned away. The audio envelope decides when somebody is speaking, and each face's mouth movement is matched against
that voice - switches are ignored during silence, which removes most wrong cuts. When the speaker changes, the camera
**cuts** at the next pause or sentence start instead of sliding across the picture. The whole clip is planned offline:
long steady shots joined by a few short, deliberate moves, with a minimum hold and a maximum number of moves per minute.
The **Pan style** setting (Calm / Natural / Dynamic) controls those limits. Faces are framed with the eyes near the upper
third, a little look-room toward the other person, and an automatic zoom so faces keep a similar size. Audio emphasis
moments get a small, slow punch-in. For two-person videos, the **Stacked** camera option shows both speakers at once
when they are visible together; otherwise ClipForge keeps the normal speaker-following shot.
Limits: it is a heuristic - faces turned away may be missed, and mouth-movement detection can pick the wrong person.
Use Edit (Manual pan with keyframes, Fixed position, Stacked, drag, or Re-detect) whenever the result is not right.

## F. Project layout
app.py (server) - config.py - selftest.py - setup_windows.bat / run_windows.bat
services/: video_processor (FFmpeg), transcription (Faster-Whisper), audio_analyzer, visual_analyzer (OpenCV),
highlight_detector, ai_clips (optional viral AI), framing (face detection), subtitles, clip_generator,
pipeline / render_pipeline / jobs, attribution, youtube_metadata, youtube_fetch (optional link download),
youtube_pipeline, youtube_auth (optional OAuth + upload + read API), youtube_upload, youtube_discover
(Creative Commons finder + rising ranking), views_engine (hooks, series, originality, monetisation),
commentary (Commentary studio recordings), auto_create (Auto Create pipeline, TTS, grounded script), system_check
templates/index.html - static/css/style.css - static/js/app.js - models/ (face detector files - do not delete) -
uploads, work, outputs, views/ (series settings, goal date, commentary recordings and Auto Create sessions - local only),
secrets/ (tokens and AI keys - never share this folder)

## G. Known limits / planned
Real audience-retention analytics (the owner's private YouTube Analytics data) are not used yet; scores are estimates.
Live-stream recording, batch processing and cloud deployment are also future work. Downloading a YouTube link is
optional, requires you to own or have permission for the video, and can be blocked by YouTube at any time; uploading
the original file is always the most reliable option. The optional YouTube account connection publishes clips and
can read search results. The Creative Commons finder only reports YouTube's licence flag - it is not legal advice
and cannot guarantee that a video, or every piece of media inside it, is free to reuse.

Views Engine limits: the rising score is a heuristic from public counts; suspicious view/subscriber ratios are flagged and capped for ranking; commentary
scripts are templates, not tested viral content; the Originality meter cannot verify self-declared
edits, text or comparisons and is not a legal or YouTube policy decision; the Monetisation tracker
needs a connected YouTube account, and subscriber-by-format/watch-hour figures need the analytics
permission (without it the fallback values are clearly labelled estimates). Commentary recordings
and series settings are stored locally under `views/` and follow the 24-hour cleanup for recordings.
Auto Create session scratch files follow the same cleanup. Auto Create limits: scripts are
only as grounded as the transcript and the basic frame observations; the local template is
formulaic; built-in voices rely on Windows speech synthesis, so on other systems configure the cloud
TTS provider or record your own voice; TTS word timing is proportional per phrase rather than forced alignment; and no real YouTube
upload, private-data analytics or in-browser microphone flow is exercised by the self-test.

To deploy on a server later, run the Flask app with a production server such as waitress or gunicorn instead of
`python app.py`, use HTTPS, set `HOST` / `PORT` deliberately, and register the matching HTTPS redirect URI in Google
Cloud. Do not expose a local install without accounts and HTTPS.
