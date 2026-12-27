FROM node:24-alpine@sha256:deb5d6677935319519001805859a80efb24b45a7e9e291f574809f3b938eba6f AS build
WORKDIR /src
COPY apps/dashboard/ ./
RUN if [ -f package-lock.json ]; then npm ci; else npm install --no-audit --no-fund; fi && npm run build

FROM nginxinc/nginx-unprivileged:stable-alpine@sha256:f5116ed4606f3eb015dd4a8e28cb9b351476dc0ad4bc6e9f93b19cec130cdf03
COPY infrastructure/docker/dashboard.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /src/dist /usr/share/nginx/html
ENV OMNIQA_API_UPSTREAM=api:8400
EXPOSE 8080
