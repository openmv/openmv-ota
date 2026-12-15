# OpenMV boot stub tree -- OPENMV2 (STM32F427, Cortex-M4). No boot stub: the firmware is in the
# chip's flash where the bootloader jumps, and nothing installs it. Only the bootloader's DFU gate
# (common/boot_gate.c) and the firmware's device lockdown (common/lockdown.c) are built for it.
PORT       := stm32
MCU        := STM32F427xx
CPU        := cortex-m4
FPU        := fpv4-sp-d16
HAL_SERIES := f4
HSE_VALUE  := 12000000
# Readout protection is the secure boot gate (ports/stm32/port.mk, secure_gate.c).
STUB_RDP_GATE := 1
# The lockdown's channel copies: its CCM holds the data, the stack and the heap, ~370 bytes free.
# The firmware's own channels take two (stdin, stream), so an app gets one.
LOCKDOWN_CHANNELS := 3
