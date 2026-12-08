#!/bin/bash
set -e

echo "Running database migrations..."
alembic upgrade head

echo "Seeding demo data if database is empty..."
python backend/scripts/seed_demo_data.py || echo "Seeding script failed or skipped (may already be seeded)."

echo "Loading terrain features..."
python backend/scripts/load_zone_terrain_features.py || echo "Terrain features script failed."

echo "Refreshing XGBoost risk assessments..."
python backend/scripts/refresh_risk_assessments.py || true

echo "Starting FastAPI server..."
exec uvicorn backend.src.interfaces.http.main:app --host 0.0.0.0 --port 8000
