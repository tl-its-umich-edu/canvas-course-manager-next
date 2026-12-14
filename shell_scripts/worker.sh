#!/bin/bash

echo "qworker is starting..."

# Wait for backend to be ready since supervisor will spawn all the 3 processes backend, qworker, and frontend same time
while [ ! -f /tmp/backend_ready ]; do
    echo 'qworker: Waiting for backend to be ready...'
    sleep 2
done

# this is to ensure that the backend/DB is fully ready before starting the qworker
echo "qworker: Backend is ready, starting qworker..."
if [ "$RUN_QWORKER_DEV_MODE" = "true" ]; then
    echo 'qworker: Running in DEV mode'
    rm /tmp/backend_ready
    # debugpy on 5680: attach with the "CCM Django Q" VS Code launch config
    watchfiles --filter python 'python -m debugpy --listen 0.0.0.0:5680 manage.py qcluster' /code/backend
else
    echo 'qworker: Running in PROD mode'
    python manage.py qcluster
fi

