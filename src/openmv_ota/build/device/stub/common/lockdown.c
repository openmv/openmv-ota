/*
 * OpenMV device lockdown -- the firmware's gate on a locked (secure-boot-closed) camera.
 *
 * Secure boot closed the bootloader: a locked camera flashes only signed images and gives out
 * nothing over USB. This closes the RUNNING FIRMWARE's remaining USB surfaces, so a locked
 * (production) camera cannot be backdoored over USB while its app runs:
 *
 *   - The REPL (friendly / raw / raw-paste): full Python over USB serial -- run anything,
 *     read/write any memory. A locked camera never drops to it; the app runs, and if it exits
 *     the camera resets instead of opening a prompt.
 *   - The IDE protocol (omv_protocol) channels: the host injects and runs scripts by WRITING
 *     the stdin channel (CHANNEL_WRITE, or the STDIN_EXEC/STOP/RESET ioctls), and an app may
 *     register its own channels. A locked camera strips write/ioctl/exec from every channel but
 *     the physical transport, so the host's behavior-changing ops answer STATUS_INVALID while
 *     read-only monitoring (framebuffer preview, stdout, stats) keeps working. SYS_BOOT is left
 *     to secure boot: it lands in the signed-only bootloader, not a read/write path.
 *
 * Built into the firmware link by openmv-ota (firmware.py: the overlay's board_config.h pulls
 * this object in with INPUT() on the firmware link only, and OMV_OTA_EXTRA_LDFLAGS carries the
 * -Wl,--wrap flags). Every wrapper below is a no-op on an open camera -- it calls straight
 * through to __real_ -- so dev and unlocked cameras, and all cloud features (csi/logs run over
 * the network relay, not USB), are unchanged.
 *
 * "Am I locked?" is port_secure_closed() -- the fuse/SE read the boot stub's own gate is built
 * on (ports/<port>/secure_gate.c), asking for the chip CLOSED: its ROM runs only a bootloader
 * the project's keys sign (the N6's life cycle bits, the RT1062's SEC_CONFIG[1], the AE3's SE
 * life cycle). Not the key hash alone, which the stub's gate also takes: with the hash burned
 * and the ROM open whoever holds the camera reflashes it with firmware of their own, so a
 * lockdown there would protect nothing -- and `flash lockdown` burns its last fuses over the
 * REPL this takes away. It reads the ground truth (the fuses), enables its own clocks, and
 * fails CLOSED: a chip this cannot read is treated as locked. OMV_OTA_LOCKDOWN_FORCE (from
 * [ota].lockdown) forces the locked behavior on an unlocked bench camera so it can be tested
 * without burning fuses.
 *
 * RAM BUDGET: the only allocation here is one fixed array of OMV_OTA_LOCKDOWN_CHANNELS (8)
 * channel descriptors, ~90 bytes each, sized by a constant we control -- never by anything off
 * the wire. Each is a copy of a channel the firmware registered with something to strip; a
 * channel with nothing to strip is registered as it is, and one registered again shares its
 * copy. The registry's own size (32) was ~2.8 KB of copies, which the H7 Plus's SRAM1 has not.
 */
#include <stdbool.h>
#include <stddef.h>
#include <string.h>

#include "stub.h"
#include "port.h"                       // port_secure_closed(): the stub's own fuse/SE read
#include OMV_OTA_DEVICE_H                // the port's device header: NVIC_SystemReset (Makefile names it)
#include "omv_protocol.h"               // the firmware's; pulls board_config.h (OMV_BOARD_RESET)
#include "omv_protocol_channel.h"

static inline bool omv_lockdown_active(void) {
#if defined(OMV_OTA_LOCKDOWN_FORCE)
    return true;                        // [ota].lockdown: forced on for a bench test
#else
    return port_secure_closed();        // the fuses/SE: the ground truth, failing closed
#endif
}

// For the firmware's `lockdown` module (lockdown_mod.c), so Python asks the same question.
bool omv_ota_lockdown_closed(void) {
    return omv_lockdown_active();
}

static void omv_lockdown_reset(void) {
#if defined(OMV_BOARD_RESET)
    OMV_BOARD_RESET();
#else
    NVIC_SystemReset();
#endif
    for (;;) {                          // NVIC_SystemReset does not return; satisfy -Wreturn
    }
}

/* ---- The REPL: a locked camera never drops to a prompt. ------------------------------- */

int __real_pyexec_friendly_repl(void);
int __real_pyexec_raw_repl(void);

int __wrap_pyexec_friendly_repl(void) {
    if (omv_lockdown_active()) {
        omv_lockdown_reset();           // the app has exited: start over, do not open a REPL
    }
    return __real_pyexec_friendly_repl();
}

int __wrap_pyexec_raw_repl(void) {
    if (omv_lockdown_active()) {
        omv_lockdown_reset();
    }
    return __real_pyexec_raw_repl();
}

/* ---- The IDE protocol: strip behavior-changing ops from channels when locked. ---------- */

// The sanitized copies: the registry keeps the POINTER we pass it, so they live for the program.
// The firmware's own channels need three (stdin, stream, profile: stdout has nothing to strip),
// the rest are for an app's.
#ifndef OMV_OTA_LOCKDOWN_CHANNELS
#define OMV_OTA_LOCKDOWN_CHANNELS (8)
#endif
static omv_protocol_channel_t omv_lockdown_channels[OMV_OTA_LOCKDOWN_CHANNELS];
static size_t omv_lockdown_channels_n;

// The channel to register in place of ``channel``: the channel itself when it has no host write,
// ioctl or exec path, else a copy with those removed -- CHANNEL_WRITE and CHANNEL_IOCTL then answer
// STATUS_INVALID (a NULL handler), and omv_protocol_exec_script() returns false (NULL exec).
// Read-only monitoring (read/readp/poll/size/shape/lock/unlock) is kept. A copy already made of
// the same channel is shared (protocol.init registers the default channels again). With the pool
// full it returns NULL, and the caller refuses the channel itself -- failing closed, not passing a
// live channel through. (Not to the real register_channel: that reads the channel it is given.)
static const omv_protocol_channel_t *omv_lockdown_sanitize(const omv_protocol_channel_t *channel) {
    if (channel->write == NULL && channel->ioctl == NULL && channel->exec == NULL &&
        !(channel->flags & (uint32_t) OMV_PROTOCOL_CHANNEL_FLAG_WRITE)) {
        return channel;
    }
    omv_protocol_channel_t s;
    memcpy(&s, channel, sizeof(s));     // padding too: memcmp below compares every byte
    s.write = NULL;
    s.ioctl = NULL;
    s.exec = NULL;
    s.flags &= ~(uint32_t) OMV_PROTOCOL_CHANNEL_FLAG_WRITE;
    for (size_t i = 0; i < omv_lockdown_channels_n; i++) {
        if (memcmp(&omv_lockdown_channels[i], &s, sizeof(s)) == 0) {
            return &omv_lockdown_channels[i];
        }
    }
    if (omv_lockdown_channels_n >= OMV_OTA_LOCKDOWN_CHANNELS) {
        return NULL;
    }
    memcpy(&omv_lockdown_channels[omv_lockdown_channels_n], &s, sizeof(s));
    return &omv_lockdown_channels[omv_lockdown_channels_n++];
}

int __real_omv_protocol_register_channel(const omv_protocol_channel_t *channel);
int __real_omv_protocol_init_default(void);

// App-registered (and any other cross-TU) channels: sanitize all but the physical transport,
// whose write is how responses go back to the host.
int __wrap_omv_protocol_register_channel(const omv_protocol_channel_t *channel) {
    if (omv_lockdown_active() && channel != NULL && !OMV_PROTOCOL_CHANNEL_IS_TRANSPORT(channel)) {
        channel = omv_lockdown_sanitize(channel);
        if (channel == NULL) {
            return -1;                  // the pool is full: refused
        }
    }
    return __real_omv_protocol_register_channel(channel);
}

// The default channels are registered from inside omv_protocol.c (init_default), an intra-TU
// path --wrap does not intercept, so the stdin injection channel comes through un-sanitized.
// Re-register a sanitized stdin over its slot: register_channel stores a static channel at its
// own id, so a second register with the same id overwrites the registry entry.
int __wrap_omv_protocol_init_default(void) {
    int r = __real_omv_protocol_init_default();
    if (r == 0 && omv_lockdown_active()) {
        const omv_protocol_channel_t *s = omv_lockdown_sanitize(&omv_stdin_channel);
        if (s != NULL) {
            __real_omv_protocol_register_channel(s);
        }
    }
    return r;
}
