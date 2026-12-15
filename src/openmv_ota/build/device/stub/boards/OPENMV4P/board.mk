# OpenMV boot stub -- OPENMV4P (STM32H743, Cortex-M7).
PORT       := stm32
MCU        := STM32H743xx
CPU        := cortex-m7
FPU        := fpv5-sp-d16
HAL_SERIES := h7
HSE_VALUE  := 12000000
# Readout protection is the secure boot gate (ports/stm32/port.mk, secure_gate.c).
STUB_RDP_GATE := 1
