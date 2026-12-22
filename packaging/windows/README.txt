tandem {VERSION} for Windows

Tell Claude what you want done on your computer, then watch it happen.
tandem is an independent project. It is not made by or affiliated with
Anthropic.

YOU NEED
  - Windows 11 (64-bit, Intel or AMD processor)
  - Python 3.13: "Windows installer (64-bit)" on this page:
    https://www.python.org/downloads/release/python-31317/
    (newer 3.13 versions have no installer, and 3.14 or 3.15 won't work)
  - A Claude Console account (platform.claude.com), from which you pay
    Anthropic for what tandem uses. A Claude subscription doesn't cover that
    by itself, but Max, Ultra and Team plans include monthly API credits you
    can claim for it.
  - An internet connection and about 2 GB of free disk space
    (5 GB with the extra NVIDIA files)

INSTALL
  1. Right-click the zip file and choose "Extract All".
  2. Open the new folder and double-click "Install tandem".
  3. Windows may warn you, because these files are not signed. If it says
     it protected your PC, choose "More info", then "Run anyway". If it asks
     whether to run the file, choose "Run". Only do this if you got the
     download from a place you trust. The page you got it from shows the
     zip file's SHA-256 checksum, so you can check that it arrived intact.
  4. Follow the questions. It downloads about 200 MB from pypi.org, where
     Python packages are published, and checks each file against the list
     in "requirements.txt". That usually takes 5 to 15 minutes, longer on a
     slow connection.

You do not need to be an administrator.

START IT
  Open the Start menu and type "tandem". It sits next to the clock.
  The first time, a short setup window lets you log in with your browser (or
  paste an API key) and asks whether Claude should check with you before big
  steps. To open it again, right-click the icon next to the clock and choose
  "Setup...".
  To talk to it, it downloads a speech model (about 500 MB) the first time
  you use voice.

UPDATE
  Quit tandem, then run "Install tandem" from the newer download.

REMOVE
  Quit tandem, then double-click "Uninstall tandem". Keep this folder for
  that, or download it again later. It removes the program and its Start
  menu entry. It asks before deleting your settings, logs, login and saved
  API key. To cancel the login at Anthropic too, choose "Log out" in Setup
  before you uninstall.
  Python and downloaded speech models stay.

IF SOMETHING GOES WRONG
  The installer says what happened. Run it again once that is fixed: it
  clears up what an earlier try left behind. A version you already had
  keeps working.
  Details are saved in the file "tandem-setup.log" in your temporary folder
  (type %TEMP% into the File Explorer address bar).
