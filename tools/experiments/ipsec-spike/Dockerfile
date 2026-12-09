FROM fnl/frr:6
RUN apk add --no-cache strongswan tcpdump \
 && printf 'bypass-lan {\n  load = no\n}\n' > /etc/strongswan.d/charon/bypass-lan.conf
