# Testing OmniLaunch on Windows

About 15 minutes for steps 1–4. Step 5 needs WSL and is optional.
Use **Command Prompt** or **PowerShell**. When something doesn't match "Expect", copy the output.

## 1. Get the code

1. Install the **current stable Python release** from https://www.python.org/downloads/
   (recommended), or use **Python 3.11 or newer with current security updates**.
   Make sure `python` is available on `PATH`.
2. Install **Git for Windows** from https://git-scm.com/download/win.
3. Then:

```bat
cd %USERPROFILE%
git clone https://github.com/KPSITConsultancyPtyLtd/omnilaunch
cd omnilaunch
python --version
```

Expect: Python 3.11 or newer with current security updates. (In PowerShell, use `cd $HOME`
instead of `cd %USERPROFILE%`.)

## 2. Run the automated tests

```bat
python -m unittest discover -s tests
```

Expect: `OK` at the end (about 115 tests; a few are skipped on Windows).

## 3. Health check

```bat
bin\omnilaunch doctor
```

Expect: `Windows on x86_64` (or `arm64`), then `[OK ] Windows apps`. Lines for WSL and
containers show `--` until you set them up; `Mac apps` always shows "not possible on Windows".

## 4. Windows apps (works with nothing extra installed)

```bat
bin\omnilaunch info C:\Windows\System32\notepad.exe
```
Expect: `Platform: windows`, `Arch: x86_64` (or `arm64`), `Format: PE32+ (GUI)`, `Runner: native`.

```bat
bin\omnilaunch run C:\Windows\System32\notepad.exe
```
Expect: Notepad opens.

```bat
bin\omnilaunch run C:\Windows\System32\notepad.exe --dry-run
bin\omnilaunch run C:\Windows\System32\cmd.exe /c echo hello from omnilaunch
```
Expect: the first prints the command without opening Notepad; the second prints `hello from omnilaunch`.

Error handling (no crashes, a plain explanation each time):

```bat
echo hi > %TEMP%\fake.dmg
bin\omnilaunch run %TEMP%\fake.dmg
bin\omnilaunch run C:\does-not-exist.exe
bin\omnilaunch run C:\Windows\System32\kernel32.dll
```
Expect: "is an archive (DMG)", then "no such file", then "is a Windows library (DLL)".

## 5. Linux apps through WSL (optional)

1. If `doctor` showed `--` for WSL, let OmniLaunch install it: `bin\omnilaunch setup wsl`
   (Windows asks for administrator permission). Restart, then finish the Ubuntu setup window
   (pick a username and password).
2. `bin\omnilaunch doctor` should now show `[OK ] Linux apps (WSL)` and list Ubuntu.
3. Copy a real Linux program out of WSL to test with:

```bat
mkdir %USERPROFILE%\omni-test
wsl cp /bin/ls /mnt/c/Users/%USERNAME%/omni-test/ls-linux
bin\omnilaunch info %USERPROFILE%\omni-test\ls-linux
bin\omnilaunch run %USERPROFILE%\omni-test\ls-linux -la
```

Expect: `info` says `linux`, `ELF`; `run` prints a directory listing of `omni-test`.

4. **Windows 11 only:** a graphical Linux app (opens in its own window through WSLg):

```bat
wsl sudo apt install -y x11-apps
wsl cp /usr/bin/xeyes /mnt/c/Users/%USERNAME%/omni-test/xeyes
bin\omnilaunch run %USERPROFILE%\omni-test\xeyes
```

Expect: a pair of eyes following your mouse.

5. Optional, double-click support for Linux `.AppImage` files:

```bat
bin\omnilaunch integrate
```

Expect: "Done. Double-clicking .AppImage files now opens them with OmniLaunch."
Undo it with `bin\omnilaunch integrate --remove`.

## 6. Android apps (`.apk`)

```bat
bin\omnilaunch integrate
bin\omnilaunch setup android
```

The first line makes double-clicking `.apk` files open them with OmniLaunch; the second
downloads Google's Android Emulator (about 2 GB). If the emulator later won't start, turn on
**Windows Hypervisor Platform** in *Turn Windows features on or off*, and restart.

Download an `.apk` (for example F-Droid from https://f-droid.org/F-Droid.apk) and
**double-click it**. Expect: an Android phone window starts (about a minute the first time),
then the app installs and opens in it.

And a Mac `.dmg`, to see the honest answer:

```bat
bin\omnilaunch run %USERPROFILE%\Downloads\some-app.dmg
```

Expect: "is a Mac app installer, and Mac apps can't be installed on Windows", plus a pointer
to look for the Windows version.

## What to send back

- The output of `bin\omnilaunch doctor`
- Which steps matched "Expect" and which didn't, with the output of any that didn't
