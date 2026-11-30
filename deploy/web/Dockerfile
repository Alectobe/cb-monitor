# Веб-шлюз: nginx отдаёт интерфейс (статические файлы) и проксирует /api в сервис api.
# Сборка из корня проекта: docker build -f deploy/web/Dockerfile .
FROM nginxinc/nginx-unprivileged:1.27-alpine

ENV NGINX_ENTRYPOINT_QUIET_LOGS=1

COPY deploy/web/nginx.conf /etc/nginx/conf.d/default.conf
COPY deploy/web/security-headers.conf /etc/nginx/snippets/security-headers.conf
COPY cbmonitor/web /usr/share/nginx/html/static
COPY cbmonitor/web/index.html /usr/share/nginx/html/index.html

EXPOSE 8080
