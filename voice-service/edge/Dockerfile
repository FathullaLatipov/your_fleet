# YourFleet voice edge (Node): RingCentral SIP softphone <-> voice-service WS bridge.
# Exposes POST /dial (bearer-auth). Do not publish the port to the host.
FROM node:22-slim

ENV NODE_ENV=production \
    EDGE_HOST=0.0.0.0 \
    EDGE_PORT=8787

WORKDIR /app
COPY package.json package-lock.json ./
# tsx (a devDependency) runs the TypeScript sources directly.
RUN npm ci --include=dev
COPY tsconfig.json ./
COPY src ./src

USER node
EXPOSE 8787
CMD ["node_modules/.bin/tsx", "src/index.ts"]
