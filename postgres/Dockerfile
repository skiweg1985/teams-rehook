FROM postgres:16-alpine@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93

# The official image ships gosu built with an outdated Go version.
# The entrypoint only uses it to switch to the postgres user, which su-exec does as well.
RUN apk upgrade --no-cache \
    && apk add --no-cache su-exec \
    && rm /usr/local/bin/gosu \
    && ln -s /sbin/su-exec /usr/sbin/gosu \
    && test "$(gosu postgres id -un)" = postgres
