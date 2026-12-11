# Stream Clipper

An add-on for the [Olympus video editor](https://github.com/OhPorty/Olympus-Video-Editor)
that turns a Twitch VOD into wide highlight clips and vertical Shorts.

It finds the best moments from chat activity, loudness, viewer clips,
stream markers and the transcript, has an AI model judge each one, cuts
them, and edits each into a 1080×1920 Short with a facecam-over-gameplay
layout, dead air trimmed and captions. Each Short comes with a `.txt`
holding a suggested title, description and hashtags.

Everything happens inside Olympus: the VOD is imported into an Olympus
project, the clips are timelines you can open and adjust by hand, and
exports go through Olympus's own export. Transcription uses Olympus's
built-in, local speech-to-text.

## The steps

Open **Add-ons › Stream Clipper** for its panel, or run the steps one by
one (an AI model connected to Olympus can run them too):

1. **Start a stream**: pick a VOD of your channel.
2. **Download**: fetches the VOD and its chat replay.
3. **Transcribe**: local transcription in Olympus.
4. **Find highlights**: candidates from chat, loudness, viewer clips,
   markers and the transcript; the model judges each one and the best are
   marked on the VOD timeline. Every candidate and its verdict is written
   to `candidates.txt`.
5. **Cut wide clips**: one clip per highlight, exported.
6. **Edit vertical Shorts**: the vertical edit with captions, exported
   with its title, description and hashtags.

You can drop or adjust clips between steps. Steps can be re-run safely,
and a VOD's progress lives on disk in
`<clips folder>/<YYYY-MM>/<VOD id>/clipper.json`, so work picks up where
it left off.

## Requirements

- **Olympus** (Windows).
- **Python 3.10 or later** on `PATH` (the add-on runs as `python main.py`).
  No extra packages are needed.
- **A Twitch app client ID** (free), for logging in to read your stream
  markers and clips list. See below.
- **An AI model** for judging highlights and writing titles, from any of:
  - OpenAI, or any OpenAI-compatible server (LM Studio, vLLM, llama.cpp…)
  - Google Gemini
  - Anthropic Claude
  - Ollama (local)

  API keys are stored by Olympus in Windows Credential Manager, never in
  files.

## Install

1. Download `stream_clipper-<version>.zip` from
   [Releases](https://github.com/OhPorty/olympus-stream-clipper/releases).
2. In Olympus, choose **Add-ons › Open Add-ons Folder** and unzip it
   there, so you have `addons/stream_clipper/addon.json`.
3. Restart Olympus, open **Add-ons › Manage Add-ons**, and approve its
   permissions: network (Twitch and your AI provider), files (the clips
   folder) and AI calls.

## Setup

Open **Add-ons › Stream Clipper › Settings**:

- **Channel**: your Twitch channel name.
- **Clips folder**: where VODs, clips and Shorts are kept (default:
  `Videos\Stream Clips` in your user folder).
- **Twitch client ID**: create an application at
  [dev.twitch.tv/console/apps](https://dev.twitch.tv/console/apps) with
  **Client Type: Public** and any OAuth redirect URL (for example
  `http://localhost`), and paste its Client ID. Then use **Log in to
  Twitch**: it shows a code to enter at twitch.tv/activate.
- **AI**: choose a provider, its address (only for your own server) and
  key, then pick a model.

## Notes

- VOD facts, video and chat replay are read the way the Twitch website
  reads them, through Twitch's unofficial web API, which needs no login.
  If Twitch changes it, those steps fail with a message saying so.
  Markers and the clips list use the official Helix API.
- Only download and clip streams you have the rights to.

## License

GNU General Public License v3.0 or later. See [LICENSE](LICENSE).
