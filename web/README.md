# eventdriven console

A small browser console for the lab's API: create, list, find and cancel orders, capture payments, and check `/health` and `/ready`. Every call lands in the **Requests** trail with its status code, timing and JSON.

Vite + React + TypeScript, static build.

## Run locally

```bash
cd web
cp .env.example .env.local   # set VITE_API_KEY
npm install
npm run dev                  # http://localhost:5173
```

## Configuration

| Variable | Default | What it does |
|---|---|---|
| `VITE_API_BASE_URL` | `https://eventdriven-api.sura.work` | API the console calls |
| `VITE_API_KEY` | empty | Sent as `X-API-Key`. Without it, order and payment calls get 401 |

`VITE_*` values are compiled into the JavaScript bundle, so **anyone who opens the site can read the key**. Keep the deployment private, or rotate the key in `eventdriven/api` if the URL leaks.

## The API must allow this origin

The browser calls the API directly, so the API has to list the console's origin in `CORS_ORIGINS` (comma-separated, in `config/deploy.yml`). For example:

```yaml
CORS_ORIGINS: http://localhost:5173,https://your-console.vercel.app
```

Deploy the API after changing it. If the origin is missing, every request shows `ERR` with "No response", because the browser blocks it.

## Deploy to Vercel

1. **New Project** → import the repo → **Root Directory** `web`. Vercel detects Vite. `vercel.json` sets the build command (`npm run build`) and the output folder (`dist`).
2. **Settings → Environment Variables**: `VITE_API_BASE_URL` and `VITE_API_KEY`.
3. Deploy, then add the Vercel URL to `CORS_ORIGINS` as above.

## Layout

```
src/
  api.ts               fetch wrapper, request trail store, API types
  App.tsx              header, pill tabs, two-column layout
  components/
    Tabs.tsx           pill tabs (arrow keys move between them)
    Orders.tsx         new order form, orders table (find, cancel, pay, load more)
    Payments.tsx       capture payment, check the order became paid
    Health.tsx         /health, /ready checks, base URL and key state
    Trail.tsx          the request trail
    ui.tsx             Field, Button, StatusPill, Outcome
```
