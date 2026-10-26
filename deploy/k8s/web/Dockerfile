# Dev-mode web image for Docker Desktop Kubernetes. Compose bind-mounts web/ into node:22-alpine;
# Kubernetes has no access to the Mac filesystem, so bake the same vite dev server into `nexus/web:dev`.
# Build from the repository root:
#   docker build -f deploy/k8s/web/Dockerfile -t nexus/web:dev .
FROM node:22-alpine

WORKDIR /app/web

COPY web/package.json web/package-lock.json ./
RUN npm ci --silent --no-audit --no-fund

# vite.config.ts aliases @contracts to ../contracts/ts
COPY contracts /app/contracts
COPY web /app/web

EXPOSE 5173
CMD ["npx", "vite", "--host", "0.0.0.0", "--port", "5173"]
