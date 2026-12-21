# Named version of Debian to use
ARG DEBIAN_VERSION=trixie
# Version of Node.js
ARG NODE_VERSION=26
# Version of Python
ARG PYTHON_VERSION=3.13
# MariaDB repository release series
ARG MARIADB_VERSION=11.8

FROM node:${NODE_VERSION}-${DEBIAN_VERSION}-slim AS node-build
WORKDIR /build/

COPY ccm_web .
RUN npm install

RUN npm run build:ccm_web

FROM python:${PYTHON_VERSION}-slim-${DEBIAN_VERSION}
ARG MARIADB_VERSION

COPY requirements.txt .
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
    build-essential \
    netcat-openbsd \
    vim-tiny \
    jq \
    python3-dev \
    git \
    supervisor \
    curl \
    pkg-config && \
    apt-get upgrade -y && \
    apt-get clean -y && \
    rm -rf /var/lib/apt/lists/*

RUN curl -fsSL https://r.mariadb.com/downloads/mariadb_repo_setup -o /tmp/mariadb_repo_setup && \
    bash /tmp/mariadb_repo_setup --mariadb-server-version="mariadb-${MARIADB_VERSION}" && \
    rm /tmp/mariadb_repo_setup && \
    apt-get install -y --no-install-recommends libmariadb-dev && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir -r requirements.txt
WORKDIR /code/ccm_web

# Reuse the node-build stage's Node so dev watch runs the same version that built the bundles
COPY --from=node-build /usr/local/bin/node /usr/local/bin/
COPY --from=node-build /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && \
    ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

WORKDIR /code

COPY backend ./backend
COPY templates ./templates
COPY manage.py  ./

COPY --from=node-build /build/bundles ./ccm_web/bundles 
COPY --from=node-build /build/webpack-stats.json ./ccm_web/
COPY --from=node-build /build/node_modules ./ccm_web/node_modules

ARG RUN_FRONTEND
ENV RUN_FRONTEND=${RUN_FRONTEND:-false}

# Run collectstatic *only* if RUN_FRONTEND is not true
RUN if [ "$RUN_FRONTEND" != "true" ]; then \
      echo "Running collectstatic during build..."; \
      python manage.py collectstatic --noinput; \
    else \
      echo "Skipping collectstatic (RUN_FRONTEND=$RUN_FRONTEND)"; \
    fi

# Sets the local timezone of the docker image
ARG TZ
ENV TZ=${TZ:-America/Detroit}
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

# EXPOSE port 4001 to allow communication to/from server
EXPOSE 4001

# NOTE: project files likely to change between dev builds
COPY . .

CMD ["/usr/bin/supervisord", "-c", "/code/supervisor_docker.conf"]
# done!
