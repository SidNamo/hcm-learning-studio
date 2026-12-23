ARG NGINX_IMAGE=nginx:1.28-alpine
FROM ${NGINX_IMAGE}
COPY services/web/nginx.conf /etc/nginx/nginx.conf
COPY services/web/20-tls.sh /docker-entrypoint.d/20-tls.sh
COPY services/web/static /usr/share/nginx/html
RUN rm -f /etc/nginx/conf.d/default.conf /docker-entrypoint.d/10-listen-on-ipv6-by-default.sh && chmod -R a+rX /usr/share/nginx/html
USER 101
EXPOSE 8080
