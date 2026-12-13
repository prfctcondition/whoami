```text
$~: whoami
```

minimalist oled account manager for league of legends / riot games on windows.

---

### preview

```text
[ add screenshot here: ui/preview.png ]
```

---

### features

- **account vault & auto-login**: store credentials encrypted with windows dpapi (no master password) and sign in via saved session or rpa (`pywinauto`).
- **auto-sync & batch scanner (`scan new`)**: automatically fetch riot id, server, rank / lp, level, be / rp, and skins after login or across all accounts.
- **instant ban checker**: queries local riot client api to separate real `temp ban` / `perm ban` (with unban date) from non-blocking chat or honor restrictions.
- **smart search**: filter instantly by riot id, server, status, or skin name in a strict monochrome lowercase oled interface.

---

### stack

- **runtime**: python, `pywebview` (frameless window, custom titlebar)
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
