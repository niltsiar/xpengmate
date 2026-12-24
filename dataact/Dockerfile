# The export request service: logs in to the XPENG Data Act portal with a headless Chromium.
FROM node:22.24.0-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e

# The browser must sit outside /root so user node can start it.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund \
 && npx playwright-core install --with-deps --only-shell chromium \
 && rm -rf /root/.npm /var/lib/apt/lists/* \
 && mkdir /data && chown node:node /data

COPY *.mjs ./

USER node
EXPOSE 8300

CMD ["node", "server.mjs"]
