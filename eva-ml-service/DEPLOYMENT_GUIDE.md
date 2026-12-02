# EVA — Two Platform Deployment Guide

## Architecture

```
Browser (Frontend - Vercel)
        ↓
Render (Light API - main backend)
  - Chat, Auth, Learning, Agents
  - Code Workspace
  - Billing, Security
        ↓ (forwards heavy requests)
Hugging Face Spaces (Heavy ML)
  - RAG + Vector Search
  - Sentiment Analysis
  - Document Classification
  - Toxic Detection
```

---

## Platform 1 — Render (already deployed)

### Add to your Render environment variables:
```
HF_ML_URL=https://YOUR-USERNAME-eva-ml-service.hf.space
```

### Add to app.py (one time):
```python
try:
    from ml_proxy import router as ml_proxy_router
    app.include_router(ml_proxy_router, prefix="/ml", tags=["ML"])
    print("✅ ML proxy loaded")
except Exception as e:
    print(f"ML proxy failed: {e}")
```

### Copy ml_proxy.py to your backend folder, push:
```bash
git add .
git commit -m "add ml proxy"
git push
```

---

## Platform 2 — Hugging Face Spaces (new)

### Step 1 — Create account
Go to https://huggingface.co → Sign up (free)

### Step 2 — Create new Space
- Click your profile → New Space
- Name: `eva-ml-service`
- SDK: **Docker**
- Visibility: Public (free) or Private (paid)
- Click Create Space

### Step 3 — Upload files
Upload these files to your Space:
- `huggingface/app.py`
- `huggingface/requirements.txt`
- `huggingface/Dockerfile`
- `huggingface/README.md`
- `rag/` folder (entire folder)

### Step 4 — Set environment variables
In your Space → Settings → Variables:
```
GROQ_API_KEY=gsk_...
GEMINI_API_KEY=AIza...
```

### Step 5 — Get your Space URL
Your URL will be:
```
https://YOUR-USERNAME-eva-ml-service.hf.space
```

### Step 6 — Test
```
https://YOUR-USERNAME-eva-ml-service.hf.space/health
```
Should return: `{"status": "ok"}`

### Step 7 — Add URL to Render
In Render dashboard → Environment:
```
HF_ML_URL=https://YOUR-USERNAME-eva-ml-service.hf.space
```

---

## Result

| Service | Platform | RAM | Cost |
|---|---|---|---|
| Main API | Render | 512MB | Free |
| ML + RAG | HF Spaces | 16GB | Free |
| Frontend | Vercel | — | Free |

**Total cost: $0/month**
