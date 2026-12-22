// SPDX-License-Identifier: MIT
//
// lockdown -- the device lockdown's answer, as the firmware's Python sees it.
//
// Exposes to MicroPython:
//
//   lockdown.closed()  True on a locked camera: the question the lockdown's REPL and IDE
//                      protocol gates ask (stub/common/lockdown.c), read from the chip's
//                      fuses, and True on a chip they cannot read. True on a bench camera
//                      whose project forces the lockdown ([ota].lockdown)
//
// `openmv-ota build firmware` puts this file in the firmware's modules/ dir on a board whose
// firmware links the lockdown. A firmware without it has no lockdown, and nothing on it is
// locked. A built-in module, so no file on a volume can stand in for it.

#include <stdbool.h>

#include "py/runtime.h"
#include "py/obj.h"

#if !defined(CORE_M55_HE)                   // the AE3's HE core runs no OTA (boot.py returns)

bool omv_ota_lockdown_closed(void);         // lockdown.o, in the firmware's link

static mp_obj_t mod_lockdown_closed(void) {
    return mp_obj_new_bool(omv_ota_lockdown_closed());
}
static MP_DEFINE_CONST_FUN_OBJ_0(lockdown_closed_obj, mod_lockdown_closed);

static const mp_rom_map_elem_t lockdown_globals_table[] = {
    { MP_ROM_QSTR(MP_QSTR___name__), MP_ROM_QSTR(MP_QSTR_lockdown) },
    { MP_ROM_QSTR(MP_QSTR_closed),   MP_ROM_PTR(&lockdown_closed_obj) },
};
static MP_DEFINE_CONST_DICT(lockdown_globals, lockdown_globals_table);

const mp_obj_module_t lockdown_module = {
    .base = { &mp_type_module },
    .globals = (mp_obj_dict_t *)&lockdown_globals,
};
MP_REGISTER_MODULE(MP_QSTR_lockdown, lockdown_module);

#endif // !CORE_M55_HE
