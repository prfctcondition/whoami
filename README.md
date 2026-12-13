```text
$~: whoami
```

minimalist oled account manager & automated checker for league of legends / riot games on windows.

unlike basic login switchers, **whoami** lets you bulk-add as many accounts as you want, automatically scans all of them, and safely checks every detail — currency, skins, elo, and ban status — using strictly read-only `get` requests.

---

### preview

![whoami](ui/preview.png)

---

### features

- **bulk import & auto-scan (`scan new`)**: add dozens of accounts at once — automatically scans each one to pull riot id, server, level, rank / lp (elo), be / rp, skin count, and owned skin names (excluding system/classic placeholders).
- **instant ban checker**: queries local riot client api to separate real `temp ban` (with unban date) and `perm ban` from non-blocking chat or honor restrictions.
- **zero ban risk (read-only `get`)**: no forbidden, write, or client-modifying requests are ever sent — all checks run strictly via passive local `get` requests.
- **account vault & auto-login**: store credentials encrypted with windows dpapi (no master password), edit saved passwords inline, separate `wrong pass` from `2fa`, and sign in via saved session or rpa (`pywinauto`).
- **smart search, tier filter & sorting**: filter by riot id, login, rank, tier, status, or skin name; sort by rank, level, be, rp, or skins count.
- **tray & autostart**: optional windows startup and minimize-to-tray support in a resizable frameless oled interface.

---

### stack

- **runtime**: python, `pywebview` (frameless resizable window), `pystray` + `pillow`
- **automation**: `pywinauto`, local read-only riot client & lcu apis
- **storage**: sqlite + windows dpapi (`%localappdata%\whoami`)

---

### installation

download the latest **`whoami-setup.exe`** from [github releases](https://github.com/prfctcondition/whoami/releases/latest) and run the installer.

- no console window, no python installation required.
- user data (`accounts.db`, `sessions/`, `skins_cache.json`) is stored safely in `%localappdata%\whoami`.

---

### build from source

```powershell
git clone https://github.com/prfctcondition/whoami.git
cd whoami
pip install -r requirements.txt
python main.py
```

to build the standalone executable:

```powershell
pip install pyinstaller
pyinstaller --noconfirm --clean --onedir --noconsole --name whoami --icon="ui\whoami.ico" --add-data "ui;ui" main.py
```
