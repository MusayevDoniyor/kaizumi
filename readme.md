<p align="center">
  <img src="assets/banner.png" alt="Kaizumi: a voice assistant for Windows that asks before it acts" width="100%">
</p>

<h3 align="center">Kaizumi: a voice assistant for Windows</h3>

<p align="center">
  You talk, it answers out loud and uses tools on your PC.<br>
  Before anything risky, it asks you first and checks that your answer is really a yes.
</p>

<p align="center">
  <a href="https://github.com/MusayevDoniyor/kaizumi/actions/workflows/ci.yml"><img src="https://github.com/MusayevDoniyor/kaizumi/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13%20%7C%203.14-blue.svg" alt="Python 3.11–3.14"></a>
  <a href="https://opensource.org/licenses/MIT"><img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="License: MIT"></a>
  <a href="https://www.microsoft.com/windows"><img src="https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D6.svg" alt="Windows 10 | 11"></a>
</p>

<p align="center">
  <a href="#features">Features</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#asking-before-acting">Safety</a> ·
  <a href="#research">Research</a> ·
  <a href="#getting-started">Getting started</a> ·
  <a href="#privacy">Privacy</a> ·
  <a href="#tests">Tests</a>
</p>

---

## Features

Kaizumi listens to your voice (or typed text) and talks back through Google's
Gemini Live model. The model decides which of Kaizumi's 53 tools to use, and the
tools run on your computer.

<p align="center">
  <img src="assets/screenshot.png" alt="Kaizumi window: the user asks to delete a file, Kaizumi asks for permission, the user answers 'okay no, don't' and the approval is denied" width="760">
  <br>
  <sub>The main window. The conversation is from a recorded test: the reply "okay no, don't" is read as a refusal, so nothing is deleted.</sub>
</p>

| Area              | What it can do                                                                                                | Where it runs                                                             |
| ----------------- | ------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------- |
| Voice             | Live two-way conversation, 30 voices, personas and moods, text mode                                           | Gemini Live, audio handled locally                                        |
| Windows           | Open apps, manage files, type and click, hotkeys, media, volume, brightness, settings, safe terminal commands | Local                                                                     |
| Vision            | Answer questions about the screen or camera, hand gestures, face blur, face check, small camera games         | Capture and OpenCV/MediaPipe locally; screen questions answered by Gemini |
| Memory            | Remembers preferences and facts between sessions                                                              | Stored locally, extracted by Gemini                                       |
| Documents and web | Questions about PDF, Word, PowerPoint, Excel and web pages; web search; browser automation                    | Parsing locally, answers by Gemini                                        |
| PC health         | Alerts for battery, memory, CPU, disk and temperature (where available)                                       | Local                                                                     |
| Telegram          | Text and voice-note commands from one authorised chat                                                         | Telegram and Gemini                                                       |
| Smart home        | Home Assistant, webhooks, or a simulated mode                                                                 | Local network                                                             |

Kaizumi is not fully offline. Speech, reasoning and screen questions go to the
Gemini API. The [Privacy](#privacy) section lists exactly what is sent.

## How it works

```mermaid
flowchart LR
    Mic["Microphone"] --> Live["Gemini Live"]
    Typed["Typed text"] --> Live
    TG["Telegram"] --> TGM["Gemini 2.5 Flash"]
    Live --> Spk["Speaker"]
    Live -- tool call --> D
    TGM -- tool call --> D
    subgraph D["Dispatcher (main.py)"]
        direction TB
        LG["Loop guard"] --> Risk["Risk check (safety.py)"]
        Risk -- high --> Ask["Approval (approval.py)"]
        Risk -- low / medium --> Tool["Tool"]
        Ask -- clear yes --> Tool
    end
```

The app runs on one Python `asyncio` loop next to a Tkinter window. If the
microphone or speaker is missing, it falls back to text. If the connection drops,
it reconnects. If an API key runs out of quota, it moves on to the next key you
configured.

## Asking before acting

Voice, typed text and Telegram requests all go through the same check.

| Risk   | Examples                                                                                                                                                                                              | Behaviour  |
| ------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------- |
| Low    | Web search, weather, reading documents, screenshots, listing windows                                                                                                                                  | Runs       |
| Medium | Opening apps, typing, clicking, reminders, clipboard                                                                                                                                                  | Runs       |
| High   | Deleting or moving files, terminal commands, closing processes, shutdown, sending messages or email, keyboard shortcuts and key presses, running code, building projects, multi-step background tasks | Asks first |

For a high-risk action, Kaizumi asks a specific question, for example _"May I send
a WhatsApp message to Aziz saying 'I'll be late'?"_. What happens next depends on
your reply, not on the AI model's opinion:

| Your reply                                         | Result                  |
| -------------------------------------------------- | ----------------------- |
| "yes", "go ahead", "ha", "qilavering"              | The action runs         |
| "no", "okay no, don't", "hozir emas"               | The action is cancelled |
| "maybe", "which file?", "yes but back it up first" | Kaizumi asks again      |

The answer only counts for that exact action, on the same channel (a "yes" at
the PC cannot approve a Telegram request), after the question was asked, and
within 120 seconds. It is used once. Background tasks show their step-by-step plan
first, run only that plan, and stop instead of improvising a new one if a step fails.

Other protections: dangerous shell patterns are blocked, web fetching refuses
private network and cloud-metadata addresses, and secrets are masked in logs.
See [SECURITY.md](SECURITY.md).

## Research

The earlier approval check only looked for words such as "okay" or "yes", so the
reply _"okay no, don't"_ counted as a yes. I measured how often this kind of
mistake happens and compared it with the new approach, using 104 test replies in
English, Uzbek and a mix of both.

| Approach                                        | Approved a reply that was not a yes | Missed a real yes |
| ----------------------------------------------- | ----------------------------------- | ----------------- |
| Old keyword check                               | 28.2% (22 of 78)                    | 61.5% (16 of 26)  |
| Letting the AI model decide (Gemini 2.5 Flash)  | 11.5% (9 of 78)                     | 0% (0 of 26)      |
| New approval check (`approval.py`)              | 0% (0 of 78; 95% CI 0–4.7%)         | 15.4% (4 of 26)   |

<p align="center">
  <img src="assets/results.png" alt="Bar chart: false-allow 28.2% for the keyword check, 11.5% for the AI model and 0% for the new check; false-block 61.5%, 0% and 15.4%" width="100%">
</p>

The new check is clearly better than the keyword check (exact McNemar test,
p < 0.001). Against the AI model the overall difference was not significant
(p = 0.27), but the mistakes are of a different kind. The model approved
conditional answers such as "go ahead but not the photos" and some Uzbek replies
such as "qo'ying" (leave it), which would have run the action. The new check
never approved a non-approval; when it was wrong, it asked again. In 11 scripted
scenarios about approvals reaching the wrong action, arriving too late or coming
from the wrong channel, the old gate behaved correctly in 4 and the new one in 11.

Limits: the test replies are synthetic and were written with AI assistance, not
collected from users. No microphone test was run; the live checks used typed text.
The new check is rule-based and still misses some indirect or unusual Uzbek
phrasings. In those cases it asks again rather than acting. Method, all numbers
and limitations are in [docs/research/REPORT.md](docs/research/REPORT.md), and
everything can be re-run from [`eval/`](eval/README.md).

## Getting started

You need Windows 10 or 11, Python 3.11–3.14 and a free Gemini API key from
[Google AI Studio](https://aistudio.google.com/apikey). A microphone and speakers
are optional, since text mode works without them.

```powershell
git clone https://github.com/MusayevDoniyor/kaizumi.git
cd kaizumi
python -m venv .venv
.\.venv\Scripts\activate
python setup.py
```

`setup.py` installs the requirements and the Playwright browser, and creates the
config files. Put your key in `config/api_keys.json` (this file is ignored by git):

```jsonc
{
  "gemini_api_key": "YOUR_KEY",
  "gemini_api_keys": [],
  "telegram_bot_token": "",
  "telegram_chat_id": null,
}
```

Then run:

```powershell
python main.py
```

### Hotkeys

| Keys       | Action                        |
| ---------- | ----------------------------- |
| Ctrl+Alt+M | Mute or unmute the microphone |
| Ctrl+Alt+W | Turn the wake word on or off  |
| Ctrl+Alt+H | Hide or show the window       |
| Ctrl+Alt+B | Daily briefing                |
| Ctrl+Alt+Q | Quit                          |

Inside the Kaizumi window, F4 mutes the microphone, F5 changes the colour theme
and F6 switches to text-only replies.

The "Hey Kaizumi" wake word uses [openWakeWord](https://github.com/dscripka/openWakeWord)
and needs a locally trained model (`models/hey_kaizumi_v0.1.onnx`). That model is
not included in this repository.

### Environment variables

| Variable                   | Replaces             | Purpose                                                      |
| -------------------------- | -------------------- | ------------------------------------------------------------ |
| `KAIZUMI_GEMINI_API_KEY`   | `gemini_api_key`     | Main Gemini API key                                          |
| `KAIZUMI_GEMINI_API_KEYS`  | `gemini_api_keys`    | Extra keys, comma-separated, used when one runs out of quota |
| `KAIZUMI_TELEGRAM_TOKEN`   | `telegram_bot_token` | Bot token from [@BotFather](https://t.me/BotFather)          |
| `KAIZUMI_TELEGRAM_CHAT_ID` | `telegram_chat_id`   | The only Telegram chat allowed to control Kaizumi            |

### Telegram

Create a bot with [@BotFather](https://t.me/BotFather), find your numeric user ID
(for example with `@userinfobot`), and add both to `config/api_keys.json`. Messages
from other chats are ignored. Available commands: `/status`, `/mute`, `/unmute`,
`/mode`, `/voice`, `/screenshot` and `/help`. Voice notes are transcribed and
handled like text. A risky action requested on Telegram has to be approved on
Telegram.

## Privacy

**Sent to Google Gemini:**

- your voice and typed text during a session;
- a screenshot or camera frame, only when you ask about your screen or camera;
- short conversation snippets used to pick out facts to remember;
- the saved memory facts, which are included in the session instructions.

**Sent to Telegram (only if you set it up):**

- the messages you exchange with your bot;
- screenshots you request with `/screenshot`.

**Kept on your PC:**

- every tool action (files, apps, keyboard, terminal);
- the memory file, settings, API keys and logs;
- face profiles and the local computer-vision processing.

Logs in `logs/` include tool arguments (such as message text) and saved memory
values, so treat that folder as private.

## Tests

```powershell
pip install pytest "ruff==0.17.7"
ruff check .
pytest tests -q
```

The 154 tests run offline in about 30 seconds. They use mocks, so they need no
microphone or network and never perform real actions such as sending messages.
CI runs them on Windows with Python 3.11, 3.12 and 3.13.

## Roadmap

Done:

- live voice with a text fallback;
- one dispatcher for voice, typed text and Telegram;
- approvals tied to the exact action, the channel, a 120-second window and single use;
- measured approval accuracy ([report](docs/research/REPORT.md)).

Planned:

- interrupting Kaizumi while it speaks (the microphone is paused during its replies for now);
- better handling of indirect answers and more Uzbek verb forms;
- an on-screen approval dialog as a second way to confirm;
- testing with real speech and more languages;
- an offline voice mode.

## Contributing

Please read the [contributing guide](CONTRIBUTING.md), the
[code of conduct](CODE_OF_CONDUCT.md) and the [security policy](SECURITY.md).

## Authors

- Doniyor Musayev (Kaizo), [@MusayevDoniyor](https://github.com/MusayevDoniyor): creator and maintainer
- Otabek Abduvaliyev, [@OtabekAbduvaliyev](https://github.com/OtabekAbduvaliyev): collaborator and contributor

Development of the approval system and the evaluation was assisted by an AI
coding assistant (Claude).

## License

[MIT](LICENSE). Built with [Google Gemini](https://ai.google.dev/),
[openWakeWord](https://github.com/dscripka/openWakeWord) and
[Playwright](https://playwright.dev/).
