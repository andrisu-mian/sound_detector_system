# ─── Stage 1: Base ────────────────────────────────────────────────────────────
# Shared foundation: pnpm + dependencies
# ffmpeg is NOT here — installed only where actually needed (dev + runtime)
FROM node:22-alpine AS base

RUN corepack enable && corepack prepare pnpm@latest --activate

WORKDIR /app

COPY package.json pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile

# ─── Stage 2: Dev ─────────────────────────────────────────────────────────────
# Extends base with ffmpeg + full source mount for hot-reload
# Used by docker-compose.dev.yml via `target: dev`
FROM base AS dev

RUN apk add --no-cache ffmpeg ca-certificates

# Source is mounted at runtime by docker-compose (./backend:/app),
# so we don't COPY src here — the bind-mount takes over.
CMD ["pnpm", "run", "start:dev"]

# ─── Stage 3: Builder ─────────────────────────────────────────────────────────
# Compiles TypeScript → dist/
FROM base AS builder

COPY tsconfig*.json nest-cli.json* ./
COPY src ./src

RUN pnpm run build

# ─── Stage 4: Runtime ─────────────────────────────────────────────────────────
# Lean production image: only compiled output + prod deps + ffmpeg
FROM node:22-alpine AS runtime

RUN apk add --no-cache ffmpeg ca-certificates
RUN corepack enable && corepack prepare pnpm@latest --activate

WORKDIR /app

COPY package.json pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile --prod

COPY --from=builder /app/dist ./dist

RUN mkdir -p /app/outputs
ENV OUTPUT_DIR=/app/outputs

EXPOSE 3000

RUN addgroup -S nestjs && adduser -S nestjs -G nestjs \
  && chown -R nestjs:nestjs /app
USER nestjs

CMD ["node", "dist/main"]