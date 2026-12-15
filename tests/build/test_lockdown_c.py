"""The device lockdown's C (``stub/common/lockdown.c``), compiled for the host against stand-ins
for the firmware's protocol headers: what a locked camera registers in place of each channel,
and that its REPL resets the board. The headers here carry what the lockdown reads of openmv's
(``protocol/omv_protocol_channel.h``): the channel's fields, the write flag, and the test for
the physical transport. Forced locked (``OMV_OTA_LOCKDOWN_FORCE``), as ``[ota].lockdown`` builds it.

Skipped without gcc.
"""
from __future__ import annotations

import shutil
import subprocess

import pytest

from openmv_ota.build import stub as stub_mod

pytestmark = pytest.mark.skipif(not shutil.which("gcc"), reason="needs gcc to compile lockdown.c")

_CHANNEL_H = r"""
#ifndef FAKE_OMV_PROTOCOL_CHANNEL_H
#define FAKE_OMV_PROTOCOL_CHANNEL_H
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
typedef struct omv_protocol_channel omv_protocol_channel_t;
enum {
    OMV_PROTOCOL_CHANNEL_FLAG_READ = (1 << 0),
    OMV_PROTOCOL_CHANNEL_FLAG_WRITE = (1 << 1),
    OMV_PROTOCOL_CHANNEL_FLAG_PHYSICAL = (1 << 6),
};
struct omv_protocol_channel {
    void *priv;
    uint8_t id;
    uint32_t flags;
    char name[14];
    int (*read) (const omv_protocol_channel_t *, uint32_t, size_t, void *);
    int (*write) (const omv_protocol_channel_t *, uint32_t, size_t, const void *);
    size_t (*size) (const omv_protocol_channel_t *);
    int (*ioctl) (const omv_protocol_channel_t *, uint32_t, size_t, void *);
    bool (*exec) (const omv_protocol_channel_t *);
    bool (*is_active) (const omv_protocol_channel_t *);
};
#define OMV_PROTOCOL_CHANNEL_IS_TRANSPORT(c) \
    (((c)->flags & OMV_PROTOCOL_CHANNEL_FLAG_PHYSICAL) && (c)->read && (c)->write && (c)->size && \
     (c)->is_active)
extern const omv_protocol_channel_t omv_stdin_channel;
#endif
"""

_HARNESS_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "omv_protocol_channel.h"

void NVIC_SystemReset(void) { printf("reset\n"); exit(0); }
int __real_pyexec_friendly_repl(void) { printf("repl\n"); return 0; }
int __real_pyexec_raw_repl(void) { printf("raw repl\n"); return 0; }
int __wrap_pyexec_friendly_repl(void);
int __wrap_pyexec_raw_repl(void);
int __wrap_omv_protocol_register_channel(const omv_protocol_channel_t *);
int __wrap_omv_protocol_init_default(void);

static const omv_protocol_channel_t *registry[64];
static int n;
int __real_omv_protocol_register_channel(const omv_protocol_channel_t *c) {
    if (c == NULL) {                    /* openmv's reads the channel first: never hand it NULL */
        printf("NULL reached register_channel\n");
        exit(1);
    }
    registry[n++] = c;
    return 0;
}

static int rd(const omv_protocol_channel_t *c, uint32_t o, size_t s, void *d) { return 0; }
static int wr(const omv_protocol_channel_t *c, uint32_t o, size_t s, const void *d) { return 0; }
static size_t sz(const omv_protocol_channel_t *c) { return 0; }
static int io(const omv_protocol_channel_t *c, uint32_t cmd, size_t l, void *a) { return 0; }
static bool ex(const omv_protocol_channel_t *c) { return true; }
static bool on(const omv_protocol_channel_t *c) { return true; }

const omv_protocol_channel_t omv_stdin_channel = {
    .id = 1, .flags = OMV_PROTOCOL_CHANNEL_FLAG_READ | OMV_PROTOCOL_CHANNEL_FLAG_WRITE,
    .name = "stdin", .read = rd, .write = wr, .size = sz, .ioctl = io, .exec = ex };
static const omv_protocol_channel_t stdout_ch = {
    .id = 2, .flags = OMV_PROTOCOL_CHANNEL_FLAG_READ, .name = "stdout", .read = rd, .size = sz };
static const omv_protocol_channel_t usb = {
    .id = 0, .flags = OMV_PROTOCOL_CHANNEL_FLAG_PHYSICAL, .name = "usb", .read = rd, .write = wr,
    .size = sz, .is_active = on };

int __real_omv_protocol_init_default(void) {      /* openmv's, intra-TU: no wrap on these */
    __real_omv_protocol_register_channel(&usb);
    __real_omv_protocol_register_channel(&omv_stdin_channel);
    __real_omv_protocol_register_channel(&stdout_ch);
    return 0;
}

static int stripped(const omv_protocol_channel_t *c) {
    return !c->write && !c->ioctl && !c->exec && !(c->flags & OMV_PROTOCOL_CHANNEL_FLAG_WRITE) &&
           c->read == rd && c->size == sz;
}

int main(int argc, char **argv) {
    if (argc > 1 && !strcmp(argv[1], "friendly")) return __wrap_pyexec_friendly_repl();
    if (argc > 1 && !strcmp(argv[1], "raw")) return __wrap_pyexec_raw_repl();

    /* the default channels: stdin registered again, sanitized, over its slot */
    printf("%d\n", __wrap_omv_protocol_init_default());
    const omv_protocol_channel_t *stdin_copy = registry[n - 1];
    printf("%d %d %d\n", n, stdin_copy != &omv_stdin_channel, stripped(stdin_copy));
    printf("%d\n", strcmp(stdin_copy->name, "stdin") == 0 && stdin_copy->id == 1);
    /* protocol.init registers them again: the same copy, nothing passes through live */
    __wrap_omv_protocol_register_channel(&omv_stdin_channel);
    printf("%d\n", registry[n - 1] == stdin_copy);
    __wrap_omv_protocol_register_channel(&stdout_ch);          /* nothing to strip: as it is */
    printf("%d\n", registry[n - 1] == &stdout_ch);
    __wrap_omv_protocol_register_channel(&usb);                /* the transport: as it is */
    printf("%d\n", registry[n - 1] == &usb);
    printf("%d\n", n);                                       /* (no NULL registered) */

    /* an app's channels, each with a write path: copies until the pool is full, then refused */
    static omv_protocol_channel_t app[12];
    const omv_protocol_channel_t *app0 = NULL;
    int ok = 0, refused = 0;
    for (int i = 0; i < 12; i++) {
        app[i] = (omv_protocol_channel_t) { .id = (uint8_t)(10 + i), .flags = 1, .read = rd,
                                             .size = sz, .ioctl = io };
        if (__wrap_omv_protocol_register_channel(&app[i]) == 0 && stripped(registry[n - 1])) ok++;
        else refused++;
        if (i == 0) app0 = registry[n - 1];
    }
    printf("%d %d\n", ok, refused);
    /* full, an app channel it already copied is still its copy (each call its own statement:
       the order a function's arguments are evaluated in is the compiler's) */
    int again = __wrap_omv_protocol_register_channel(&app[0]);
    printf("%d %d\n", again, registry[n - 1] == app0);
    return 0;
}
"""


@pytest.fixture(scope="module")
def lockdown(tmp_path_factory):
    d = tmp_path_factory.mktemp("lockdown")
    (d / "omv_protocol_channel.h").write_text(_CHANNEL_H)
    (d / "omv_protocol.h").write_text('#include "omv_protocol_channel.h"\n')
    (d / "device.h").write_text("void NVIC_SystemReset(void);\n")
    (d / "stub_config.h").write_text("#define STUB_FLASH_ORIGIN 0x08000000\n"
                                     "#define STUB_FLASH_LENGTH 0x4000\n")
    (d / "stub_keys.h").write_text("")
    (d / "harness.c").write_text(_HARNESS_C)
    exe = d / "lockdown"
    subprocess.run(["gcc", "-O1", "-Wall", "-Werror", "-Wno-unused-parameter",
                    "-DOMV_OTA_LOCKDOWN_FORCE", "-DSTUB_SECURE_BOOT_FORCE",
                    "-DOMV_OTA_DEVICE_H=\"device.h\"", "-I", str(d),
                    "-I", str(stub_mod.STUB_DIR / "common"), str(d / "harness.c"),
                    str(stub_mod.STUB_DIR / "common" / "lockdown.c"), "-o", str(exe)], check=True)
    return lambda *args: subprocess.run([str(exe), *args], check=True, capture_output=True,
                                        text=True).stdout.split("\n")[:-1]


def test_a_locked_camera_registers_only_what_the_host_cannot_write(lockdown):
    assert lockdown() == [
        "0",
        "4 1 1",            # usb, stdin, stdout, then stdin again: a copy, stripped
        "1",                # ...that is still stdin
        "1",                # registered again (protocol.init): the same copy
        "1",                # stdout has nothing to strip: registered as it is
        "1",                # the transport writes the host's answers: registered as it is
        "7",                # usb, stdin, stdout, stdin's copy; stdin's again, stdout, usb
        "7 5",              # stdin took one of the eight copies; past that, refused
        "0 1",              # full, a channel it already copied still gets that copy
    ]


@pytest.mark.parametrize("repl", ["friendly", "raw"])
def test_a_locked_camera_resets_where_it_would_open_a_repl(lockdown, repl):
    assert lockdown(repl) == ["reset"]
