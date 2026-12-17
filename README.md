# Xenith preview

This is a local banking-interface prototype. Registration requires a name, email, phone number, date of birth, and PIN. Profiles, PIN hashes, profile photos, and simulated activity are stored by a FastAPI service in `xenith.sqlite3`. Date of birth is fixed after registration; age is calculated from it. Simulated transfers produce a saved, printable receipt. No real deposits, transfers, or bank connections are supported.

## Run locally

On Windows, double-click `Start Xenith.bat`. It sets up the local Python environment if needed, starts the account service, and opens the website. Keep the terminal window open while using the site.

To start it manually, use Python 3.10 or newer in PowerShell from this folder:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py
```

The website opens automatically at [http://127.0.0.1:8000](http://127.0.0.1:8000). The local server listens only on this computer.

Your profiles are saved in `xenith.sqlite3`. To reopen an existing account, choose **Log in** and enter its email or phone number and PIN. If you have not created an account on this server yet, choose **Create account** first.

## Local administrator

New administrator accounts require a password of at least 12 characters. Existing shorter passwords remain usable only on the local server; remote sign-in requires at least 12 characters.

Keep the server running with `Start Xenith.bat` and open the admin page using the **xenith.bank** link in the landing-page footer. The first visit lets you create the one-time administrator password (at least 12 characters); later visits require that password. It is stored as a salted hash.

The admin page lists customer registration details and account balances. Viewing a customer's transactions requires that customer's six-digit account PIN; the PIN is checked but never returned or stored by the admin page. Admin access is read-only. The admin cannot change customer accounts or transactions.

## Free hosted preview

The Render URL is the full-stack site to use on your phone. The Netlify URL may still be gated by Netlify Team Protection.

Netlify serves static files; it does not run this project's FastAPI service, so registration, sign-in, and admin API requests cannot work from a Netlify-only deployment. `render.yaml` configures the full app as a Render web service. The hosted app needs a PostgreSQL database; the service is configured to use a Neon connection string.

1. Sync the latest project files, including `render.yaml`, to the GitHub repository you will connect to Render.
2. Create a Neon PostgreSQL database and copy its pooled connection string.
3. In Render, create a Blueprint from that repository. Set the generated service's `DATABASE_URL` to the Neon connection string in Render's environment settings. Do not put database credentials in source code.
4. Deploy the service and open the public URL Render provides. Use that URL on your phone; the Netlify site is not the API server.
5. On the admin page, enter the generated `XENITH_ADMIN_SETUP_TOKEN` from Render and create a strong password of at least 12 characters. The setup token is needed only for initial admin creation.

The Render blueprint explicitly enables remote admin access with a strong password and one-time setup token, preventing another visitor from claiming the account. Free hosting plans may sleep when idle and have usage limits. This is still a fictional preview: do not enter real customer information or use it for real financial activity. Local SQLite profiles are not copied to the hosted database.
