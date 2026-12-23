#!/bin/sh
# 인증서가 있으면 TLS, 없으면 평문(VPN 등 신뢰하는 네트워크에서만 쓴다)
set -eu
if [ -s /tls/cert.pem ] && [ -s /tls/key.pem ]; then
  printf 'listen 8080 ssl;\nssl_certificate /tls/cert.pem;\nssl_certificate_key /tls/key.pem;\nssl_protocols TLSv1.2 TLSv1.3;\n' > /tmp/listen.conf
else
  echo 'listen 8080;' > /tmp/listen.conf
fi
