# Xenith preview

This is a local banking-interface prototype. Registration requires a name, email, phone number, date of birth, and PIN. Profiles, PIN hashes, profile photos, and simulated activity are stored by a FastAPI service in `xenith.sqlite3`. Date of birth is fixed after registration; age is calculated from it. Simulated transfers produce a saved, printable receipt. No real deposits, transfers, or bank connections are supported.

## Run locally

Install Python 3.10 or newer. In PowerShell, from this folder, create an environment, install dependencies, and start the server:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

Then open [http://127.0.0.1:8000](http://127.0.0.1:8000). Keep the server running while using the site. It listens only on this computer; do not expose this prototype to the public internet.

## Move old browser-only profiles

If you used the earlier `file://` version, open `index.html` in the same browser and browser profile you used before, then download the old-profile backup from the notice at the top. Start the Python server, open the local site, and import that JSON backup before creating a new account. This preserves existing account numbers, balances, activity, photos, and saved PINs. Older profiles without an account PIN will ask you to set one the first time you sign in.

Migration is only available while the SQLite database has no accounts. Keep the downloaded backup in a safe place; importing it does not erase the browser copy.
