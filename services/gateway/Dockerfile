# Gateway image: builds the React dashboard, then serves it with nginx next to the API routes
# Build context is the repository root (docker-compose.yml), so services/web/ and services/gateway/ are both visible.

# Step 1: build the React app (static files only; nothing of node stays in the final image)
FROM node:22-alpine AS web
WORKDIR /web
COPY services/web/package.json services/web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY services/web/ ./
RUN npm run build

# Step 2: nginx with our config and the built files
FROM nginx:1.27-alpine
# The image's start script fills ${WEB_AGENT_KEY} into the template and writes /etc/nginx/nginx.conf
ENV NGINX_ENVSUBST_OUTPUT_DIR=/etc/nginx
COPY services/gateway/nginx.conf.template /etc/nginx/templates/nginx.conf.template
COPY --from=web /web/dist /usr/share/nginx/html
