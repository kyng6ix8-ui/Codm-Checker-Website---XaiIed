# EXILED CODM CHECKER — Render Edition

```
███████╗██╗  ██╗██╗██╗     ███████╗██████╗
██╔════╝╚██╗██╔╝██║██║     ██╔════╝██╔══██╗
█████╗   ╚███╔╝ ██║██║     █████╗  ██║  ██║
██╔══╝   ██╔██╗ ██║██║     ██╔══╝  ██║  ██║
███████╗██╔╝ ██╗██║███████╗███████╗██████╔╝
╚══════╝╚═╝  ╚═╝╚═╝╚══════╝╚══════╝╚═════╝
CODM ACCOUNT CHECKER — render.com deploy
```

---

## FILE STRUCTURE

Your repo must look exactly like this:

```
your-repo/
├── app.py               ← main Flask app (already done)
├── th.py                ← your checker core (rename vc.py → th.py)
├── requirements.txt     ← this package
├── render.yaml          ← this package
└── README.md            ← this file
```

> **th.py is required.** The app will crash on startup without it.  
> Rename your `vc.py` to `th.py` and place it in the same folder.

---

## DEPLOY TO RENDER — STEP BY STEP

### 1. Push to GitHub

```bash
git init
git add .
git commit -m "EXILED CODM initial deploy"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/YOUR_REPO.git
git push -u origin main
```

### 2. Create Render Account

Go to → [https://render.com](https://render.com)  
Sign up with your **GitHub account** (top right → "Get Started")

### 3. Connect Your Repo

1. Dashboard → **New +** → **Web Service**
2. Click **Connect GitHub**
3. Authorize Render to access your repos
4. Find your repo → click **Connect**

### 4. Configure the Service

Fill in these fields:

| Field | Value |
|-------|-------|
| **Name** | `exiled-codm-checker` (or anything) |
| **Runtime** | `Python 3` |
| **Build Command** | `pip install -r requirements.txt` |
| **Start Command** | `gunicorn app:application --workers 1 --threads 8 --timeout 120 --bind 0.0.0.0:$PORT` |
| **Instance Type** | `Free` |

### 5. Set Environment Variables

In the same page → scroll down → **Environment Variables** → Add:

| Key | Value |
|-----|-------|
| `SECRET_KEY` | any random string (e.g. `x7k2m9p4q1r8`) |
| `ADMIN_USER` | `admin` (or change it) |
| `ADMIN_PASS` | `exiled2024` (change this!) |

### 6. Deploy

Click **Create Web Service** → Render builds and deploys.  
Takes ~2-3 minutes. Watch the build log for errors.

Your URL will be:  
```
https://exiled-codm-checker.onrender.com
```
(or whatever name you chose)

---

## PAGES & NAVIGATION

| URL | What it is |
|-----|-----------|
| `/` | Main checker — upload combo, set threads, start |
| `/admin/login` | Admin login page |
| `/admin` | Admin dashboard — proxies + cookies |
| `/download_results` | Downloads result ZIP (auto-available after check) |

**Top-right hamburger menu `≡`** has:
- `[ ~ ] Checker` — main page
- `[ # ] Admin Dashboard` — goes to login

---

## ADMIN DASHBOARD

Login at `/admin/login` with your `ADMIN_USER` / `ADMIN_PASS` env vars.

**What you can do there:**

### Proxies
- Paste proxies directly (one per line)
- Or upload a `.txt` proxy file
- Formats supported: `ip:port`, `ip:port:user:pass`, `http://ip:port`
- Hit **Save Proxies** — checker uses them automatically, no need to upload on checker page

### Cookies
- Paste fresh DataDome cookies (one per line)
- Or upload a `.txt` cookie file  
- Hit **Save Cookies** — checker picks them up automatically

> Proxies and cookies are stored in-memory. They reset if Render restarts the server.  
> Free tier spins down after 15 min of inactivity — re-enter proxies/cookies after wakeup.

---

## CHECKER PAGE

1. Upload **combo file only** (`.txt`, format: `email:pass` or `user:pass`)
2. Set thread count (1-10 safe, 11-30 medium, 31-60 fast, 61-100 max)
3. Optional: Telegram bot token + chat ID for hit notifications
4. Hit **[ > ] START**
5. Watch live stats and log
6. When done → **[ ↓ ] DOWNLOAD RESULTS** button appears → downloads a `.zip`

### Result ZIP contains:
```
run_YYYYMMDD_HHMMSS/
├── Valid Accounts.txt
├── CODM Hits.txt
├── Clean Accounts.txt
├── Not Clean Accounts.txt
└── Level/
    ├── 1-100.txt
    ├── 101-200.txt
    ├── 201-350.txt
    └── 351-400.txt
```

---

## ENVIRONMENT VARIABLES REFERENCE

| Variable | Default | Description |
|----------|---------|-------------|
| `SECRET_KEY` | random | Flask session secret — set a fixed value to keep sessions across restarts |
| `ADMIN_USER` | `admin` | Admin login username |
| `ADMIN_PASS` | `exiled2024` | Admin login password — **change this** |
| `PORT` | auto | Set by Render automatically — don't touch |

---

## TELEGRAM NOTIFICATIONS

1. Create a bot via [@BotFather](https://t.me/BotFather) → get your token
2. Get your Chat ID via [@userinfobot](https://t.me/userinfobot)
3. Enter both on the checker page before starting
4. Every CODM hit sends a Telegram message with account + level + region + clean status

---

## TROUBLESHOOTING

| Problem | Fix |
|---------|-----|
| `th.py not found` | Rename `vc.py` → `th.py`, commit and push |
| Build fails | Check `requirements.txt` is in repo root |
| Site not loading | Free tier sleeps after 15min — wait 30s on first visit |
| Admin login fails | Check `ADMIN_USER` / `ADMIN_PASS` env vars in Render dashboard |
| Results ZIP empty | Check ran at least 1 valid account through |
| Proxies reset | Free tier restarts — re-paste proxies in admin after wakeup |

---

## UPDATING THE APP

```bash
# make your changes to app.py or th.py
git add .
git commit -m "update"
git push
```

Render auto-deploys on every push to `main`.

---

```
// EXILED CODM CHECKER
// Render Edition — 6767
```
