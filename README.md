# tandem

Tell Claude what you want done on your Windows PC or your Mac, then watch it happen.

Type it or say it. Press the hotkey and type something like *"rename the screenshots on my
desktop by date"*. Or turn voice on and say *"Hey Claude, find last month's electricity bill
in my email and save the PDF to Documents"*. Claude takes the mouse and keyboard. A cursor of
its own glides to each thing it clicks, and a small pill at the bottom of the screen says
what it's doing. Simple commands like "open Calculator" happen instantly, without waiting for
Claude at all.

| | Hotkey | If another app already uses it | tandem's icon |
|---|---|---|---|
| Windows | **Ctrl+Alt+Space** | Ctrl+Shift+Space, Ctrl+Alt+J or Ctrl+Alt+K | in the tray, next to the clock |
| Mac | **Control+Shift+Space** | Command+Shift+Space, Control+Option+J or Control+Option+K | in the menu bar at the top |

The icon's menu shows which hotkey you got. Below, "the menu" means that one: right-click the
icon on Windows, click it on a Mac.

## Get it

Download it from [tandem-for-windows.vercel.app](https://tandem-for-windows.vercel.app) (the
Mac version is there too) or from the
[releases page](https://github.com/TanmayKallakuri/tandem/releases):

| Your computer | File |
|---|---|
| Windows 11, Intel or AMD | `tandem-0.1.3-windows-x64.msi` |
| Mac with Apple silicon (M1 or newer), macOS 14.4 or newer | `tandem-0.1.3-macos-arm64.dmg` |

Either way you also need a [Claude Console](https://platform.claude.com) account, from which you
pay Anthropic for what tandem uses. A Claude subscription doesn't cover that by itself, but
Max, Ultra and Team plans include
[monthly API credits](https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers)
you can claim for it.

### Windows

Double-click the `.msi`. It brings everything it needs, installs for you only without
administrator rights, takes about 400 MB of disk space and opens the setup window. The file is
**not code-signed**: your browser may ask whether to keep it, and Windows may say it protected
your PC. If you trust where you got it, choose **More info**, then **Run anyway**. Where Smart
App Control is on, it blocks unsigned programs it doesn't recognise.

If tandem's files ever get damaged, open the `.msi` again: it puts them back and keeps your
settings. Remove tandem under Installed apps; it asks whether to delete your settings, logs,
login and API key too.

### Mac

1. Open the `.dmg` and drag **tandem** into **Applications**. Start it from there, not from the
   disk image.
2. Open tandem. tandem is **not signed with an Apple developer account**, so macOS refuses the
   first time. Close that message, open **System Settings > Privacy & Security**, scroll down to
   the line about tandem and choose **Open Anyway**. Do this only if you trust where you got it.
   You need it once for each new version.
3. tandem lives in the menu bar, with no icon in the Dock, and opens its setup window. There
   it asks for two permissions:
   - **Screen Recording** (newer macOS calls it **Screen & System Audio Recording**), so
     Claude can see the screen while it works on something you asked for.
   - **Accessibility**, so Claude can click and type, and tandem can tell when you take over.

   Switch tandem on for both in System Settings. If tandem then says it needs to restart, let
   it. If you want to use voice, macOS also asks about the **Microphone**.

To remove tandem:

1. Turn off **Start when I log in** in its menu.
2. If you logged in with your browser, choose **Setup…** and then **Log out**.
3. If you gave it an API key, open **Keychain Access** (find it with Spotlight), search for
   *tandem* and delete **tandem: Anthropic API key**.
4. Quit tandem and drag it to the Trash.

Your settings and logs stay in `~/Library/Application Support/tandem`; delete that folder too if
you like.

### The first start

The setup window asks:

- **How it reaches Claude.** Log in to your Console account in your browser, or paste an API
  key.
- **Whether it asks before big steps**, or goes ahead while you watch.
- **Whether to talk to it.** Pick your microphone and watch it react to your voice.
- **A first small task**, so you can see how it moves and how to take over.

You can skip any of it, and open it again any time with **Setup…** in the menu. tandem starts
by itself only if you want that: turn on **Start tandem when I log in** on the last page of the
setup or in the menu.

**From the browser login to an API key.** Both use the Claude API and are paid from a Claude
Console account, so speed and price are the same. A key makes sense if someone gave you one, or
if you want to see tandem's costs apart from your others:

1. Create a key in the Console under [API keys](https://platform.claude.com/keys/api-keys).
2. Choose **Setup…** in the menu.
3. On the Claude page, choose **Use an API key**, paste it and press **Check and save**. If the
   key works, tandem logs out of the browser account and uses the key from then on.

To go back, choose **Log in with your browser** on the same page.


## You stay in charge

- **Move the mouse or press a key** and Claude stops immediately and hands you control.
  When you're ready, hit **Resume**: it looks at the screen again and carries on from
  wherever you left things.
- **Press Esc twice** within three seconds, or click **Stop**, to end the task. This also works
  while you have control.
- **You decide whether it asks first.** You choose during setup, and can switch any time
  under **Approvals** in the menu, even while Claude is working:
  - **Ask me first.** Before steps it recognises as hard to undo, Claude pauses and shows you
    what's about to happen. Sending an email, paying, buying, permanently deleting, running or
    pasting terminal commands and using the Windows Run dialog wait until you approve. Sending a chat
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
- **Known password managers and sign-in prompts are off limits.** Claude won't operate
  apps such as 1Password, Bitwarden, KeePassXC, LastPass, Dashlane or Enpass, nor Windows
  Security or your Mac's own password and security windows. It can still see whatever is open
  on any of your screens, and a password manager inside your browser looks like any other web
  page, so close or lock them while Claude works.
- **Windows security prompts, and the Mac's password prompts and lock screen, are yours.**
  tandem waits and carries on once they close.
- **On Windows, apps running as administrator** can't be controlled: Windows blocks input from
  normal programs to them, so tandem hands those steps to you. To operate them, restart
  tandem as administrator from the menu. Do that only on a PC you trust: tandem's files
  are in your own user folder, where any program you run could have changed them.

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

Press **Ctrl+Alt+V** (on a Mac **Control+Option+V**) or tick **Voice conversation** in the
menu. Then:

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

Speech is turned into text on your own computer. The first time, tandem downloads the speech
model (500 MB, or 1.6 GB for the large one).

| Your computer | Model | Per sentence |
|---|---|---|
| Windows with an NVIDIA GPU, run from the source with `[gpu]` | Large, good with accents | About 0.3 s. Each start takes about 20 s to warm up |
| Windows without that | Smaller, on the processor | About 2 s |
| Mac | Smaller, on the processor | A few seconds |

## Instant commands

These skip Claude and happen in well under a second, typed or spoken:

- **Apps**: "open Calculator", "switch to Spotify", "go to Chrome", "minimize", "maximize
  Chrome", "close Calculator". Closing is polite: an app with unsaved work still asks you to
  save it.
- **Getting around**: "scroll down", "scroll up a bit", "page up", "page down",
  "go back", "go forward", "new tab".
- **Editing**: "copy", "paste", "undo", "redo", "select all", "save".

*"Open Notepad and write a haiku about Mondays"* (on a Mac, say TextEdit) opens the app
instantly and hands only the haiku to Claude.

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

What you pick in the menu under **Speed** stays; what you pick in the box where you type holds
until you quit.

## Settings

Optional, in a file called `config.toml`. **Open settings folder** in the menu takes you to it:

| | Folder |
|---|---|
| Windows | `%APPDATA%\tandem` |
| Mac | `~/Library/Application Support/tandem` |

Every line can be left out:

```toml
speed = "auto"               # auto | fastest | balanced | careful
cursor_speed = "balanced"    # deliberate | balanced | fast
hotkey = "ctrl+alt+space"    # on a Mac the default is "ctrl+shift+space"
approvals = "ask"            # "watch" goes ahead without waiting for your approval
review_countdown_s = 4       # how long a step is shown before it runs; 0 doesn't show it
backend = "auto"             # "api" uses only an API key, also one in ANTHROPIC_API_KEY
drawn_cursor = true          # hide your pointer and draw Claude's while it works
fast_lane = true             # let simple commands skip Claude
thumbnails = true            # let Claude see small previews of your other monitors

[voice]
enabled = false              # true starts with voice on
require_wake_word = true     # new requests start with "Hey Claude"
followup_window_s = 8        # seconds after a task when you can follow up without it
speak_replies = false        # true reads results and reviews aloud, not just "Listening."
mic_name = ""                # part of your microphone's name; "" uses the computer's default
```

In a Mac's settings file, `alt` means Option and `cmd` means Command.

Your standing instructions live in `preferences.md` in the same folder. You can edit that
file directly or choose **Open preferences file** in the menu.

## Privacy

- **Screenshots** go to Claude so it can see what it's doing. tandem doesn't save them.
- **What you ask, and what tandem needs to carry it out** (your request, those screenshots,
  what tandem reports about each step, such as which window is in front, and your standing
  instructions) goes to Anthropic's API.
- **Your login** happens on Anthropic's own page, so tandem never sees your password. It uses
  [Anthropic's command-line tool](https://github.com/anthropics/anthropic-cli) for that, which
  comes with the Windows installer and is otherwise downloaded the first time (12 MB). The login
  is kept in a plain file that other programs you run could read, in `%LOCALAPPDATA%\tandem\login`
  on Windows and `~/Library/Application Support/tandem/login` on a Mac. Logging out deletes it
  and cancels it at Anthropic.
- **An API key** is kept in Windows Credential Manager or your Mac's Keychain, never in a file.
  After an update, macOS may ask whether tandem may read it; if you say no, add it again in
  **Setup…**.
- **Your voice** is turned into text on your computer. The audio never leaves it.
- **The activity log** records which steps ran and how long they took (**Open activity log**
  in the menu). It doesn't record screenshots, what was typed, or what you said, unless
  you start tandem with `-v`: then it also logs what you say and what Claude writes. If tandem
  ever freezes or crashes, `crash.log` in the same folder gets the stack trace.
- **Your clipboard** is borrowed briefly to paste longer text, because some editors drop
  characters when typing is that fast. tandem then puts back what was there, unless the app
  it pasted into stops responding. The pasted text is kept out of Windows clipboard history
  and cloud clipboard sync, and on a Mac stays off your other devices.

## On a Mac: what to know

- The Mac version is **new and has been tried on few Macs**, with macOS 15 and 26. It is made
  for macOS 14.4 and newer, but **nobody has tried it on macOS 14 yet**. Expect rough edges, and
  stay at the screen.
- It is **not signed with an Apple developer account**, hence **Open Anyway** above.
- **After an update you may have to allow the permissions again.** If a switch in System
  Settings is on but tandem says it isn't, remove tandem from that list and add it back.
- The download is for Apple silicon only.
- **Logging in with a real account has not been tried on a Mac yet.** If it doesn't work there,
  an API key does the same job, and [an issue](https://github.com/TanmayKallakuri/tandem/issues)
  helps us fix it.

## Troubleshooting

- **The hotkey does nothing.** Another app may own it. The menu shows the hotkey tandem
  actually got, or set your own with `hotkey` in the settings.
- **On a Mac, Claude can't see the screen or nothing gets clicked.** Open **Setup…** and check
  both permissions, then restart tandem if it asks.
- **Voice isn't hearing you.** Check that the right microphone is in use (set `mic_name`
  if it isn't the default). On a Mac, check that tandem may use the microphone in System
  Settings. With an NVIDIA GPU, give each start its 20 seconds to warm up.
- **"tandem isn't connected to Claude yet."** Open **Setup…** and log in or add an API key. The
  **Brain** line in the menu then says Claude API.
- **Claude didn't accept tandem's login.** A login runs out after some weeks. Log in again in
  **Setup…**.
- **No credit left.** Add some in the Claude Console under
  [Billing](https://platform.claude.com/spending/billing).
- **"Account limit reached."** New Claude Console accounts have low limits, which rise as you
  use them. If the wait is a minute or less, tandem waits and goes on by itself; otherwise it
  says when to try again. Yours are listed in the Console under
  [Rate limits](https://platform.claude.com/spending/rate-limits).
- **It feels slow.** Claude needs a second or two to think before each step. In the menu,
  check that **Speed** is on **Auto** or **Fastest**. Without an NVIDIA GPU, listening adds a
  couple of seconds or more after you speak; typing your request skips that.

## Running from the source

You need Python 3.13 and git.

On Windows 11 ([3.13.17](https://www.python.org/downloads/release/python-31317/) is the last
Python 3.13 with a Windows installer):

```powershell
git clone https://github.com/TanmayKallakuri/tandem; cd tandem
py -3.13 -m venv .venv
.venv\Scripts\pip install -e .           # with an NVIDIA GPU: .venv\Scripts\pip install -e ".[gpu]"
.venv\Scripts\tandem                     # starts in the tray
```

On a Mac with macOS 14.4 or newer:

```sh
git clone https://github.com/TanmayKallakuri/tandem && cd tandem
python3.13 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/tandem                         # starts in the menu bar
```

Run from the source, the Mac permissions belong to your terminal app, so that is what you
switch on in System Settings, and **Start when I log in** isn't offered.

`tandem login` and `tandem set-api-key` do from a terminal what the setup does, and with
`--remove` they log out or delete the key. `tandem --voice` starts with voice on.
`tandem doctor --claude` checks the screen, the front window and Claude. To try a run that
changes nothing:

```sh
tandem run "tell me what is on my screen" --dry-run
```

(Use the full path to `tandem` in `.venv`, as above.)

## Licence

[MIT](LICENSE). tandem is an independent project. It isn't made by, endorsed by or
affiliated with Anthropic.
