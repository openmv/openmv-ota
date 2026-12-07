// SPDX-License-Identifier: MIT
//
// stub_wdt -- the boot stub's watchdog, as the firmware sees it.
//
// A release whose project sets openmv_wdt.STUB_TIMEOUT_MS has the boot stub arm that watchdog
// just before it jumps to the firmware, so it times the firmware from its first instruction.
// The firmware never arms it. It only reloads one that runs, through openmv_wdt.
//
// Exposes to MicroPython:
//
//   stub_wdt.running()  True while the watchdog runs. Read from the watchdog itself, so it
//                       answers the same whatever armed it, at this boot or before it
//   stub_wdt.kick()     reload it; a watchdog that is off is left off. Allocates nothing, so
//                       a hard-IRQ callback may call it
//
// `openmv-ota build firmware` puts this file in the firmware's modules/ dir on a board with a
// boot stub. Each port's watchdog is one `#if` branch below: the one the stub's port_wdt_start
// arms (the IWDG, WDOG1, the HP core's WDT), which is the firmware's machine.WDT(0) too.

#include <stdbool.h>
#include <stdint.h>

#include "py/mphal.h"                       // the port's HAL: defines its family (STM32H7, ...)
#include "py/runtime.h"
#include "py/obj.h"

#if !defined(CORE_M55_HE)                   // the AE3's HE core runs no OTA (boot.py returns)

#if defined(STM32H7) || defined(STM32N6)

#if defined(STM32H7)
#define STUB_IWDG (IWDG1)
#else
#define STUB_IWDG (IWDG)
#endif

// The prescaler reads 0 (/4) until the watchdog is programmed. The stub always programs a
// larger one: /4 times the 12-bit reload covers 512 ms, and the build refuses a timeout under
// STUB_TIMEOUT_MIN_MS (openmv_ota.build.romfs).
static bool wdt_running(void) {
    return (STUB_IWDG->PR & IWDG_PR_PR) != 0;
}

static void wdt_kick(void) {
    STUB_IWDG->KR = 0xAAAAU;                 // an IWDG never started ignores it
}

#elif defined(CORE_M55_HP)

#include "wdt.h"

#define STUB_WDT ((WDT_CTRL_Type *) WDT_HP_CTRL_BASE)

static bool wdt_running(void) {
    return (STUB_WDT->WDT_WDOGCONTROL & WATCHDOG_CTRL_RESEN) != 0;
}

static void wdt_kick(void) {
    if (wdt_running()) {
        wdt_unlock(STUB_WDT);
        wdt_feed(STUB_WDT, STUB_WDT->WDT_WDOGLOAD);   // the count it was armed with, from the top
        wdt_lock(STUB_WDT);
    }
}

#elif defined(WDOG1)

// Its clock gate may be off on a WDOG1 nothing armed: read nothing else then.
static bool wdt_running(void) {
    return (CCM->CCGR3 & CCM_CCGR3_CG8_MASK) && (WDOG1->WCR & WDOG_WCR_WDE_MASK);
}

static void wdt_kick(void) {
    if (wdt_running()) {
        WDOG1->WSR = 0x5555;
        WDOG1->WSR = 0xAAAA;
    }
}

#else
#error "stub_wdt: no boot-stub watchdog for this port"
#endif

static mp_obj_t mod_stub_wdt_running(void) {
    return mp_obj_new_bool(wdt_running());
}
static MP_DEFINE_CONST_FUN_OBJ_0(stub_wdt_running_obj, mod_stub_wdt_running);

static mp_obj_t mod_stub_wdt_kick(void) {
    wdt_kick();
    return mp_const_none;
}
static MP_DEFINE_CONST_FUN_OBJ_0(stub_wdt_kick_obj, mod_stub_wdt_kick);

static const mp_rom_map_elem_t stub_wdt_globals_table[] = {
    { MP_ROM_QSTR(MP_QSTR___name__), MP_ROM_QSTR(MP_QSTR_stub_wdt) },
    { MP_ROM_QSTR(MP_QSTR_running),  MP_ROM_PTR(&stub_wdt_running_obj) },
    { MP_ROM_QSTR(MP_QSTR_kick),     MP_ROM_PTR(&stub_wdt_kick_obj) },
};
static MP_DEFINE_CONST_DICT(stub_wdt_globals, stub_wdt_globals_table);

const mp_obj_module_t stub_wdt_module = {
    .base = { &mp_type_module },
    .globals = (mp_obj_dict_t *)&stub_wdt_globals,
};
MP_REGISTER_MODULE(MP_QSTR_stub_wdt, stub_wdt_module);

#endif // !CORE_M55_HE
