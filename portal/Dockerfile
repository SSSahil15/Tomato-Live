# Stage 1: Build static assets with pinned Node 22 LTS
FROM node:22.14-alpine AS builder
WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY . .
RUN npm run typecheck && npm run build

# Stage 2: Serve static bundle with unprivileged Nginx (non-root UID 101, port 8080)
FROM nginxinc/nginx-unprivileged:1.27-alpine AS runner

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /app/dist /usr/share/nginx/html

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD wget -qO- http://127.0.0.1:8080/portal-health || exit 1

CMD ["nginx", "-g", "daemon off;"]
