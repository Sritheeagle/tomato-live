#!/bin/sh
set -eu
umask 077
test ! -e .env || exit 1
password=$(openssl rand -hex 20)
sed -e "s|^DATABASE_URL=.*|DATABASE_URL=postgresql+psycopg://postgres:$password@127.0.0.1:5432/postgres|" -e 's|^REDIS_URL=.*|REDIS_URL=redis://127.0.0.1:6379/0|' -e "s/^JWT_SECRET_KEY=.*/JWT_SECRET_KEY=$(openssl rand -hex 32)/" -e "s/^PAYMENT_WEBHOOK_SECRET=.*/PAYMENT_WEBHOOK_SECRET=$(openssl rand -hex 32)/" .env.example >.env
echo POSTGRES_PASSWORD=$password >>.env
if [ "${1:-}" = evaluation ]; then cat evaluation.env >>.env; fi
