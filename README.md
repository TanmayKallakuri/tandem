# tandem

Tell Claude what you want done on your Windows desktop, then watch it happen.

Type it or say it. Press **Ctrl+Alt+Space** and type something like *"rename the
screenshots on my desktop by date"*. Or turn voice on and say *"Hey Claude, find last
month's electricity bill in Outlook and save the PDF to Documents"*. Claude takes the
mouse and keyboard. A
cursor of its own glides to each thing it clicks, and a small pill at the bottom of the
screen says what it's doing. Simple commands like "open Calculator" happen instantly,
without waiting for Claude at all.

If another app already uses Ctrl+Alt+Space, tandem takes Ctrl+Shift+Space or Ctrl+Alt+J
instead. The tray menu shows which one you got.

## You stay in charge

- **Move the mouse or press a key** and Claude stops immediately and hands you control.
  When you're ready, hit **Resume**: it looks at the screen again and carries on from
  wherever you left things.
- **Press Esc twice** within three seconds, or click **Stop**, to end the task. This also works
  while you have control.
- **You decide whether it asks first.** You choose during setup, and can switch any time
  under **Approvals** in the tray menu, even while Claude is working:
  - **Ask me first.** Before steps it recognises as hard to undo, Claude pauses and shows you
    what's about to happen. Sending an email, paying, buying, permanently deleting, running or
    pasting terminal commands and using the Run dialog wait until you approve. Sending a chat
    message, submitting a form or deleting something runs after a few seconds unless you stop
    it.
  - **Go ahead, I'm watching.** Nothing waits for your approval. Ordinary steps just happen,
    and so does sending, emails included. Before a payment, a permanent delete or a command
    you see a card for a few seconds, and then it happens too unless you stop it: touch the
    mouse, press a key such as Esc, or say "stop" or "no". If you're speaking when the time
    runs out, Claude holds on for a few seconds more to hear you out.

  The card always says what is really there, such as the button's own name, and then what
  Claude says about it.
- **Passwords, PINs and card numbers are yours.** Claude gets you to the field and hands
  over, then continues once you've typed it.
- **Known password managers, Windows Security and sign-in prompts are off limits.** Claude
  won't operate 1Password, Bitwarden, KeePass, KeePassXC, LastPass, Dashlane or Enpass. It
  can still see whatever is open on any of your screens, and a password manager inside your
  browser looks like any other web page, so close or lock them while Claude works.
- **Apps running as administrator** can't be controlled: Windows blocks input from
  normal programs to them, so tandem hands those steps to you. To operate them, restart
  tandem as administrator from the tray menu. Do that only on a PC you trust: tandem's files
  are in your own user folder, where any program you run could have changed them. While a
  Windows security prompt is open, tandem waits and carries on once it closes.

## What it can't promise

These checks catch mistakes and web pages that try to steer Claude. They don't catch
everything. Claude can misread a screen, a button without a name can look harmless, button
words in some languages aren't recognised, and neither is every app, mailbox, terminal or
password manager. Pressing Enter in a web form can submit it without a pause. Stay at the screen
while it works, above all if you told it to go ahead without asking, and don't let it loose
on accounts you can't afford a mistake in.

## While it works

- **Claude gets its own cursor.** Your pointer hides while a drawn Claude cursor moves to
  each target. Touch the mouse and yours is back at once. If tandem ever crashes, your
  pointer comes back too.
- **The pill** at the bottom of the screen says what's happening right now.
- **The marks it draws stay out of its way.** Circles and labels on screen don't show
  up in Claude's own screenshots.
- **More than one monitor?** Claude works on one at a time, sees small previews of the
  others, and switches when the task needs it.

## Show me, follow-ups, preferences

Ask it to *show* you instead of doing it ("where do I turn on dark mode in Teams?") and
it draws on the screen: it circles the button, labels it, waits while you click, and
guides you through the next step.

Follow-ups keep their context, so you can say *"now attach it to a reply to my
landlord"* afterwards. Tell it how you like things done ("always use my work account")
and it shows you the note, then remembers it once you approve (or, if you told it to go
ahead without asking, unless you stop it).

## Talk to it

Start with `tandem --voice`, press **Ctrl+Alt+V**, or tick **Voice conversation** in the
tray menu. Then:

- **Say "Hey Claude", then your request**, in one breath. Or say just "Hey Claude": it
  answers "Listening.", the pill pops up to show it's listening, and your next sentence
  doesn't need the wake word.
- **Follow up without it.** For a few seconds after a task finishes, just keep talking:
  *"now make the title bold"*.
- **Outside those few seconds, the rest of the room is ignored**: people talking, music, a
  video playing.
- **Some words work any time**, no wake word needed: "stop", "hold on" or "pause",
  "continue". When a review card is showing, anything that sounds like a no cancels it ("no",
  "wait, wait", "don't send that"), and "yes" or "go ahead" lets an ordinary step run. A card that waits for your approval, like an email or a payment, needs a
  click or *"Hey Claude, yes"*, so a stray "yes" in the room doesn't count. A recording that
  says the whole phrase would, so turn voice off if that worries you.
- **It stays quiet.** "Listening." is the only thing it says out loud. Results, questions and
  reviews show on the pill. To hear them too, set `speak_replies = true` under
  `[voice]` in your settings.

Speech is turned into text on your own computer:

| Your PC | Model | Per sentence |
|---|---|---|
| NVIDIA GPU, installed with `[gpu]` | Large, good with accents | About 0.3 s. The first start takes about 20 s to warm up |
| No GPU | Smaller, on the CPU | About 2 s |

## Instant commands

These skip Claude and happen in well under a second, typed or spoken:

- **Apps**: "open Calculator", "launch Paint", "switch to File Explorer", "go to
  Notepad", "minimize", "maximize Notepad", "close Paint". Closing is polite: an app
  with unsaved work still asks you to save it.
- **Getting around**: "scroll down", "scroll up a bit", "page up", "page down",
  "go back", "go forward", "new tab".
- **Editing**: "copy", "paste", "undo", "redo", "select all", "save".

*"Open Notepad and write a haiku about Mondays"* opens Notepad instantly and hands only
the haiku to Claude.

## Speed

Claude starts acting while it's still writing its answer, so a simple task takes a couple
of seconds. On **Auto**, where everyone starts, tandem picks the Claude for you by what you say:

- *"Open my downloads folder"* goes to Claude Haiku, the quickest.
- *"Compare these two offers and fill in the form"* goes to Claude Sonnet.
- *"Take your time with this one"* or *"use Opus"* goes to Claude Opus, the most careful.

If a job turns out harder than it sounded, a stronger Claude takes over halfway and knows
everything said so far. *"That's wrong, try again"* brings one in too. Stronger ones take
longer and cost more.

To always use the same one, pick a speed:

| | Model |
|---|---|
| **Fastest** | Claude Haiku |
| **Balanced** | Claude Sonnet |
| **Careful** | Claude Opus |

What you pick in the tray menu under **Speed** stays; what you pick in the composer holds until
you quit.

## Set up

### With the installer (.msi)

It brings its own Python and everything else, so you need Windows 11 (Intel or AMD), about
400 MB of disk space and a [Claude Console](https://platform.claude.com) account. Double-click
the `.msi`: it installs for you only, without administrator rights, and opens the setup window.
The file is **not code-signed**, so Windows may warn you about it, and Smart App Control, where
it is on, blocks unsigned programs it doesn't recognise.

tandem starts by itself only if you want that: turn on **Start when I log in to Windows** on the
last page of the setup or in the tray menu.

If tandem's files ever get damaged, open the `.msi` again: it puts them back and keeps your
settings. Remove tandem under Installed apps; it asks whether to delete your settings, logs,
login and API key too.

It is built with `py -3.13 packaging/windows/build_msi.py`, which needs the .NET SDK.

### From the source

You need Windows 11, Python 3.13 ([3.13.17](https://www.python.org/downloads/release/python-31317/)
is the last one with a Windows installer) and a [Claude Console](https://platform.claude.com)
account, from which you pay Anthropic for what tandem uses. A Claude subscription doesn't cover
that by itself, but Max, Ultra and Team plans include
[monthly API credits](https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers)
you can claim for it.

```powershell
git clone https://github.com/TanmayKallakuri/tandem; cd tandem
py -3.13 -m venv .venv
.venv\Scripts\pip install -e .           # with an NVIDIA GPU: .venv\Scripts\pip install -e ".[gpu]"
.venv\Scripts\tandem                     # starts in the tray
```

The first start opens a short setup window. You choose there:

- **How it reaches Claude.** Log in to your Console account in your browser, or paste an API
  key. From a terminal, `.venv\Scripts\tandem login` and `.venv\Scripts\tandem set-api-key`
  do the same, and with `--remove` they log out or delete the key.
- **Whether it asks before big steps**, or goes ahead while you watch.
- **Whether to talk to it.** Pick your microphone, watch it react to your voice, and see
  whether your processor or your graphics card will do the listening.
- **A first small task**, so you can see how it moves and how to take over.

You can skip any of it, and open it again any time with **Setup…** in the tray menu.

**From the browser login to an API key.** Both use the Claude API and are paid from a Claude
Console account, so speed and price are the same. A key makes sense if someone gave you one, or if
you want to see tandem's costs apart from your others:

1. Create a key in the Console under [API keys](https://platform.claude.com/keys/api-keys).
2. Right-click tandem's icon next to the clock and choose **Setup…**.
3. On the Claude page, choose **Use an API key**, paste it and press **Check and save**. If the
   key works, tandem logs out of the browser account and uses the key from then on. You can close
   the window.

To go back, choose **Log in with your browser** on the same page.

If something seems off, `.venv\Scripts\tandem doctor --claude` checks the screen, UI
Automation and Claude.

Try a run that changes nothing first:

```powershell
.venv\Scripts\tandem run "open Notepad and write a haiku about Mondays" --dry-run
```

## Settings

Optional, in `%APPDATA%\tandem\config.toml`. Every line can be left out:

```toml
speed = "auto"               # auto | fastest | balanced | careful
cursor_speed = "balanced"    # deliberate | balanced | fast
hotkey = "ctrl+alt+space"
approvals = "ask"            # "watch" goes ahead without waiting for your approval
review_countdown_s = 4       # how long a step is shown before it runs; 0 doesn't show it
backend = "auto"             # "api" uses only an API key, also one in ANTHROPIC_API_KEY
drawn_cursor = true          # hide your pointer and draw Claude's while it works
fast_lane = true             # let simple commands skip Claude
thumbnails = true            # let Claude see small previews of your other monitors

[voice]
enabled = false              # true starts with voice on, like --voice
require_wake_word = true     # new requests start with "Hey Claude"
followup_window_s = 8        # seconds after a task when you can follow up without it
speak_replies = false        # true reads results and reviews aloud, not just "Listening."
mic_name = ""                # part of your microphone's name; "" uses the Windows default
```

Your standing instructions live in `%APPDATA%\tandem\preferences.md`. You can edit that
file directly or open it from the tray menu.

## Privacy

- **Screenshots** go to Claude so it can see what it's doing. tandem doesn't save them.
- **Your login** happens on Anthropic's own page, so tandem never sees your password. It uses
  [Anthropic's command-line tool](https://github.com/anthropics/anthropic-cli) for that, which
  it downloads the first time (12 MB). The login is kept in `%LOCALAPPDATA%\tandem\login`, in a
  plain file that other programs you run could read. Logging out deletes it and cancels it at
  Anthropic. An API key is kept in Windows Credential Manager instead, never in a file.
- **Your voice** is turned into text on your computer. The audio never leaves it.
- **The activity log** in `%LOCALAPPDATA%\tandem\logs` records which steps ran and how
  long they took. It doesn't record screenshots, what was typed, or what you said, unless
  you start tandem with `-v`: then it also logs what you say and what Claude writes. If tandem
  ever freezes or crashes, `crash.log` in the same folder gets the stack trace.
- **Your clipboard** is borrowed briefly to paste longer text, because some editors drop
  characters when typing is that fast. tandem then puts back what was there, unless the app
  it pasted into stops responding. The pasted text is kept out of Windows clipboard history
  and cloud clipboard sync.

## Troubleshooting

- **The hotkey does nothing.** Another app may own it. The tray menu shows the hotkey
  tandem actually got, or set your own with `hotkey` in the settings.
- **Voice isn't hearing you.** Check that the right microphone is in use (set `mic_name`
  if it isn't the Windows default), and with a GPU, give the first start its 20 seconds
  to warm up.
- **"tandem isn't connected to Claude yet."** Open **Setup…** from the tray menu and log in or
  add an API key. The **Brain** line in the tray menu then says Claude API.
- **Claude didn't accept tandem's login.** A login runs out after some weeks. Log in again in
  **Setup…**.
- **No credit left.** Add some in the Claude Console under
  [Billing](https://platform.claude.com/spending/billing).
- **"Account limit reached."** New Claude Console accounts have low
  limits, which rise as you use them. If the wait is a minute or less, tandem waits and goes on by
  itself; otherwise it says when to try again. Yours are listed in the Console under [Rate limits](https://platform.claude.com/spending/rate-limits).
- **It feels slow.** Claude needs a second or two to think before each step. In the tray menu,
  check that **Speed** is on **Auto** or **Fastest**. Without an NVIDIA GPU, listening adds about two more seconds after
  you speak; typing your request skips that.

## Licence

[MIT](LICENSE). tandem is an independent project. It isn't made by, endorsed by or
affiliated with Anthropic.
