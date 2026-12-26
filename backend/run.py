"""One-command start: python run.py  (then open http://127.0.0.1:8000)"""
import os

import uvicorn

if __name__ == "__main__":
    os.environ.setdefault("SEED_DEMO", "true")
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=False)
