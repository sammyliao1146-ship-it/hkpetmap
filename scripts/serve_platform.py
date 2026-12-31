"""Serve the built client and the original API on one origin for local demos."""
from pathlib import Path
from fastapi.staticfiles import StaticFiles
from main import app

dist = Path(__file__).resolve().parents[1] / 'frontend' / 'dist'
app.mount('/', StaticFiles(directory=dist, html=True), name='pet-frontend')
