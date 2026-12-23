import os

# FastAPI's TestClient calls the app as "testserver".
os.environ.setdefault("DWW_ALLOWED_HOSTS", "testserver")
