# SpotLoc Early Access / Manual Launch Edition — Deployment Guide

## Isolation Guarantee
- **NEVER** deploy `spotloc-manual-api` over your existing `spotloc-api` Render service (`https://spotloc-api.onrender.com`).
- **NEVER** connect `spotloc-manual-api` to your existing SpotLoc 2.0 database.
- **NEVER** set `APIFY_TOKEN` in `spotloc-manual-api`.

## Step 1: Create Separate Git Repository or Branch
Push `/spotloc-manual-api` to a **brand new GitHub repository** (e.g., `spotloc-manual-api`) or dedicated branch `manual-launch`.

## Step 2: Provision Separate Supabase / PostgreSQL Database
Create a dedicated database for SpotLoc Early Access and copy its PostgreSQL connection string (`postgresql://...`).

## Step 3: Create New Render Web Service (`spotloc-manual-api`)
1. In Render Dashboard → **New +** → **Web Service** → connect your `spotloc-manual-api` repo.
2. Service Name: **`spotloc-manual-api`** (gives `https://spotloc-manual-api.onrender.com`).
3. Build Command: `pip install -r requirements.txt`
4. Pre-Deploy Command: `alembic upgrade head`
5. Start Command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 2`
6. Health Check Path: `/health/ready`
7. Set Environment Variables:
   - `SPOTLOC_ENV=production`
   - `SPOTLOC_MANUAL_MODE=true`
   - `FREE_REEL_LIMIT=20`
   - `DATABASE_URL=<separate Supabase / PostgreSQL URL>`
   - `SPOTLOC_SECRET_KEY=<new random 48+ char secret>`
   - `GEMINI_API_KEY=<private Gemini key>`
   - `GEMINI_MODEL=gemini-3.1-flash-lite`
   - `SPOTLOC_ADMIN_EMAILS=<your-admin-email>`
   - `SPOTLOC_CORS_ORIGINS=https://localhost,capacitor://localhost,https://spotloc-manual-api.onrender.com`
   - *(Do NOT set `APIFY_TOKEN`)*

## Step 4: Verify Production Deployment
1. `GET https://spotloc-manual-api.onrender.com/health` → confirm `"manual_mode": true`, `"apify_enabled": false`.
2. `GET https://spotloc-manual-api.onrender.com/health/ready` → confirm `"database": "ok"`.
3. Open `https://spotloc-manual-api.onrender.com/admin` and sign in with your `SPOTLOC_ADMIN_EMAILS` account.
4. Install `SpotLoc-Manual-Launch-1.0.0-debug.apk` (`com.spotloc.manual`) side-by-side alongside SpotLoc 2.0 (`com.spotloc.app`) on your Android device!
