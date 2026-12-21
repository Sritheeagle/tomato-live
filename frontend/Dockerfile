FROM node:24-alpine AS build
WORKDIR /ui
COPY . .
RUN npm ci && npm run build && chmod -R a+rX dist
FROM nginxinc/nginx-unprivileged:1.28-alpine
COPY --from=build /ui/dist /usr/share/nginx/html
COPY --chmod=644 nginx.conf /etc/nginx/conf.d/default.conf
