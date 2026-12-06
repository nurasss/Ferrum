# Лендинг Ferrum (vinext, Node.js 22). Сборка из корня landing/:
#     docker build -t ferrum-landing:local landing
# Зависимости ставятся строго по package-lock.json (npm ci).
FROM node:22-alpine AS builder
WORKDIR /app

COPY package.json package-lock.json ./
RUN npm ci

COPY . .
RUN npm run build

# vinext start не использует инструменты деплоя на Cloudflare, линтер и
# генератор миграций — убираем их из рантайм-слоя.
RUN rm -rf node_modules/wrangler node_modules/miniflare node_modules/@cloudflare \
        node_modules/typescript node_modules/drizzle-kit node_modules/@esbuild-kit \
        node_modules/eslint node_modules/@typescript-eslint node_modules/@types \
    && rm -rf /root/.npm

FROM node:22-alpine AS runner
WORKDIR /app

ENV NODE_ENV=production \
    PORT=3000 \
    WAITLIST_DB_PATH=/data/waitlist.sqlite

COPY --from=builder /app/package.json ./
COPY --from=builder /app/node_modules ./node_modules
COPY --from=builder /app/dist ./dist
COPY --from=builder /app/public ./public

# SQLite лежит на томе /data; запись — от непривилегированного node.
RUN mkdir -p /data && chown node:node /data
VOLUME /data
USER node

EXPOSE 3000

CMD ["node", "./node_modules/vinext/dist/cli.js", "start"]
