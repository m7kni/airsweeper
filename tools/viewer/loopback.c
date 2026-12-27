/* Chromium cancels even loopback requests when a Docker bridge gains an
 * address. Keep its initial route queries, but don't subscribe to changes
 * during a check. Loaded only in the Linux test browser and its children. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <linux/rtnetlink.h>
#include <sys/socket.h>

int bind(int fd, const struct sockaddr *address, socklen_t length) {
    int (*next_bind)(int, const struct sockaddr *, socklen_t) = dlsym(RTLD_NEXT, "bind");
    if (length == sizeof(struct sockaddr_nl) && address && address->sa_family == AF_NETLINK) {
        int protocol;
        socklen_t size = sizeof(protocol);
        if (getsockopt(fd, SOL_SOCKET, SO_PROTOCOL, &protocol, &size) == 0 &&
            protocol == NETLINK_ROUTE) {
            struct sockaddr_nl local = *(const struct sockaddr_nl *)address;
            local.nl_groups = 0;
            return next_bind(fd, (const struct sockaddr *)&local, sizeof(local));
        }
    }
    return next_bind(fd, address, length);
}
