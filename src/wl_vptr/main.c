#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>

#include "wlr-virtual-pointer-unstable-v1-client-protocol.h"

#define BTN_LEFT   0x110
#define BTN_RIGHT  0x111
#define BTN_MIDDLE 0x112

static struct zwlr_virtual_pointer_manager_v1 *g_manager = NULL;

static uint32_t now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint32_t)(ts.tv_sec * 1000u + ts.tv_nsec / 1000000u);
}

static void registry_global(void *data, struct wl_registry *reg, uint32_t name,
                            const char *interface, uint32_t version) {
    (void)data;
    if (strcmp(interface, zwlr_virtual_pointer_manager_v1_interface.name) == 0) {
        uint32_t bind_ver = version < 2 ? version : 2;
        g_manager = wl_registry_bind(reg, name, &zwlr_virtual_pointer_manager_v1_interface, bind_ver);
    }
}

static void registry_global_remove(void *data, struct wl_registry *reg, uint32_t name) {
    (void)data;
    (void)reg;
    (void)name;
}

static const struct wl_registry_listener registry_listener = {
    .global = registry_global,
    .global_remove = registry_global_remove,
};

static int parse_button(const char *s, uint32_t *out) {
    if (strcmp(s, "left") == 0) { *out = BTN_LEFT; return 0; }
    if (strcmp(s, "right") == 0) { *out = BTN_RIGHT; return 0; }
    if (strcmp(s, "middle") == 0) { *out = BTN_MIDDLE; return 0; }
    return -1;
}

static uint32_t parse_u32(const char *s) {
    long v = strtol(s, NULL, 10);
    return v < 0 ? 0u : (uint32_t)v;
}

static void move_abs(struct wl_display *dpy, struct zwlr_virtual_pointer_v1 *vp,
                     uint32_t x, uint32_t y, uint32_t ew, uint32_t eh) {
    zwlr_virtual_pointer_v1_motion_absolute(vp, now_ms(), x, y, ew, eh);
    zwlr_virtual_pointer_v1_frame(vp);
    wl_display_roundtrip(dpy);
}

static void send_btn(struct wl_display *dpy, struct zwlr_virtual_pointer_v1 *vp,
                     uint32_t btn, uint32_t state) {
    zwlr_virtual_pointer_v1_button(vp, now_ms(), btn, state);
    zwlr_virtual_pointer_v1_frame(vp);
    wl_display_roundtrip(dpy);
}

static int exec_command(struct wl_display *dpy, struct zwlr_virtual_pointer_v1 *vp,
                        int argc, char **argv) {
    if (argc < 1) return 2;
    const char *cmd = argv[0];

    if (strcmp(cmd, "move") == 0 && argc == 5) {
        move_abs(dpy, vp, parse_u32(argv[1]), parse_u32(argv[2]),
                 parse_u32(argv[3]), parse_u32(argv[4]));
        return 0;
    } else if (strcmp(cmd, "click") == 0 && (argc == 6 || (argc == 7 && strcmp(argv[6], "--double") == 0))) {
        uint32_t btn;
        if (parse_button(argv[1], &btn) != 0) return 2;
        uint32_t x = parse_u32(argv[2]), y = parse_u32(argv[3]);
        uint32_t ew = parse_u32(argv[4]), eh = parse_u32(argv[5]);
        int dbl = (argc == 7);
        move_abs(dpy, vp, x, y, ew, eh);
        usleep(10000);
        for (int i = 0; i < (dbl ? 2 : 1); i++) {
            send_btn(dpy, vp, btn, WL_POINTER_BUTTON_STATE_PRESSED);
            usleep(15000);
            send_btn(dpy, vp, btn, WL_POINTER_BUTTON_STATE_RELEASED);
            if (dbl && i == 0) usleep(35000);
        }
        return 0;
    } else if (strcmp(cmd, "down") == 0 && argc == 2) {
        uint32_t btn;
        if (parse_button(argv[1], &btn) != 0) return 2;
        send_btn(dpy, vp, btn, WL_POINTER_BUTTON_STATE_PRESSED);
        return 0;
    } else if (strcmp(cmd, "up") == 0 && argc == 2) {
        uint32_t btn;
        if (parse_button(argv[1], &btn) != 0) return 2;
        send_btn(dpy, vp, btn, WL_POINTER_BUTTON_STATE_RELEASED);
        return 0;
    } else if (strcmp(cmd, "drag") == 0 && (argc == 7 || (argc == 9 && strcmp(argv[7], "--steps") == 0))) {
        uint32_t x1 = parse_u32(argv[1]), y1 = parse_u32(argv[2]);
        uint32_t x2 = parse_u32(argv[3]), y2 = parse_u32(argv[4]);
        uint32_t ew = parse_u32(argv[5]), eh = parse_u32(argv[6]);
        int steps = (argc == 9) ? atoi(argv[8]) : 12;
        if (steps < 1) steps = 1;
        if (steps > 200) steps = 200;
        move_abs(dpy, vp, x1, y1, ew, eh);
        usleep(10000);
        send_btn(dpy, vp, BTN_LEFT, WL_POINTER_BUTTON_STATE_PRESSED);
        usleep(15000);
        for (int s = 1; s <= steps; s++) {
            uint32_t cx = (uint32_t)((int64_t)x1 + ((int64_t)x2 - (int64_t)x1) * s / steps);
            uint32_t cy = (uint32_t)((int64_t)y1 + ((int64_t)y2 - (int64_t)y1) * s / steps);
            move_abs(dpy, vp, cx, cy, ew, eh);
            usleep(8000);
        }
        send_btn(dpy, vp, BTN_LEFT, WL_POINTER_BUTTON_STATE_RELEASED);
        return 0;
    } else if (strcmp(cmd, "scroll") == 0 && argc == 7) {
        double dx = strtod(argv[1], NULL);
        double dy = strtod(argv[2], NULL);
        uint32_t x = parse_u32(argv[3]), y = parse_u32(argv[4]);
        uint32_t ew = parse_u32(argv[5]), eh = parse_u32(argv[6]);
        move_abs(dpy, vp, x, y, ew, eh);
        usleep(10000);
        uint32_t t = now_ms();
        if (dy != 0.0) {
            int32_t disc_y = (int32_t)(dy > 0.0 ? (dy < 1.0 ? 1 : dy) : (dy > -1.0 ? -1 : dy));
            zwlr_virtual_pointer_v1_axis_source(vp, WL_POINTER_AXIS_SOURCE_WHEEL);
            zwlr_virtual_pointer_v1_axis_discrete(vp, t, WL_POINTER_AXIS_VERTICAL_SCROLL,
                                                  wl_fixed_from_double(dy * 15.0), disc_y);
        }
        if (dx != 0.0) {
            int32_t disc_x = (int32_t)(dx > 0.0 ? (dx < 1.0 ? 1 : dx) : (dx > -1.0 ? -1 : dx));
            zwlr_virtual_pointer_v1_axis_source(vp, WL_POINTER_AXIS_SOURCE_WHEEL);
            zwlr_virtual_pointer_v1_axis_discrete(vp, t, WL_POINTER_AXIS_HORIZONTAL_SCROLL,
                                                  wl_fixed_from_double(dx * 15.0), disc_x);
        }
        zwlr_virtual_pointer_v1_frame(vp);
        wl_display_roundtrip(dpy);
        return 0;
    } else if (strcmp(cmd, "sleep") == 0 && argc == 2) {
        uint32_t ms = parse_u32(argv[1]);
        if (ms > 10000u) ms = 10000u;
        usleep(ms * 1000u);
        return 0;
    }
    return 2;
}

static void usage(void) {
    fprintf(stderr,
        "Usage:\n"
        "  wl-vptr move <x> <y> <extent_w> <extent_h>\n"
        "  wl-vptr click <left|right|middle> <x> <y> <extent_w> <extent_h> [--double]\n"
        "  wl-vptr down <left|right|middle>\n"
        "  wl-vptr up <left|right|middle>\n"
        "  wl-vptr drag <x1> <y1> <x2> <y2> <extent_w> <extent_h> [--steps N]\n"
        "  wl-vptr scroll <dx> <dy> <x> <y> <extent_w> <extent_h>\n"
        "  wl-vptr --batch   (reads one command per line from stdin over a single Wayland connection)\n");
}

int main(int argc, char **argv) {
    if (argc < 2 || strcmp(argv[1], "--help") == 0 || strcmp(argv[1], "-h") == 0) {
        usage();
        return argc < 2 ? 2 : 0;
    }

    struct wl_display *dpy = wl_display_connect(NULL);
    if (!dpy) {
        fprintf(stderr, "wl-vptr: failed to connect to Wayland display\n");
        return 1;
    }

    struct wl_registry *reg = wl_display_get_registry(dpy);
    wl_registry_add_listener(reg, &registry_listener, NULL);
    wl_display_roundtrip(dpy);

    if (!g_manager) {
        fprintf(stderr, "wl-vptr: compositor does not expose zwlr_virtual_pointer_manager_v1\n");
        wl_registry_destroy(reg);
        wl_display_disconnect(dpy);
        return 1;
    }

    struct zwlr_virtual_pointer_v1 *vp =
        zwlr_virtual_pointer_manager_v1_create_virtual_pointer(g_manager, NULL);
    wl_display_roundtrip(dpy);

    int rc = 0;
    if (strcmp(argv[1], "--batch") == 0) {
        char line[512];
        while (fgets(line, sizeof(line), stdin) != NULL) {
            char *toks[16];
            int n = 0;
            char *save = NULL;
            for (char *p = strtok_r(line, " \t\r\n", &save); p && n < 16;
                 p = strtok_r(NULL, " \t\r\n", &save)) {
                toks[n++] = p;
            }
            if (n == 0) continue;
            if (strcmp(toks[0], "quit") == 0) {
                fputs("ok\n", stdout);
                fflush(stdout);
                break;
            }
            int cmd_rc = exec_command(dpy, vp, n, toks);
            if (cmd_rc == 0) {
                fputs("ok\n", stdout);
            } else {
                fputs("err\n", stdout);
            }
            fflush(stdout);
        }
    } else {
        rc = exec_command(dpy, vp, argc - 1, argv + 1);
        if (rc == 2) usage();
    }

    zwlr_virtual_pointer_v1_destroy(vp);
    zwlr_virtual_pointer_manager_v1_destroy(g_manager);
    wl_registry_destroy(reg);
    wl_display_roundtrip(dpy);
    wl_display_disconnect(dpy);
    return rc;
}
