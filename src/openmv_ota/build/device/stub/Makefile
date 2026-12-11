# OpenMV boot stub.
#
#   make OMV_DIR=<openmv checkout> BOARD=OPENMV_N6 KEYS_DIR=<dir with stub_keys.h>
#
# Builds $(BUILD)/stub.bin: the loader the OTA tool flashes at the firmware address.
# The openmv checkout supplies the vendor HAL and CMSIS; everything else is here.
# `openmv-ota build stub` drives this with the project's keys and toolchain.

BOARD    ?= OPENMV_N6
OMV_DIR  ?= $(error OMV_DIR must point at an openmv checkout)
KEYS_DIR ?= $(error KEYS_DIR must hold the project's stub_keys.h)
BUILD    ?= $(CURDIR)/build/$(BOARD)
DEBUG    ?= 0

include boards/$(BOARD)/board.mk

PORT_DIR := ports/$(PORT)
CROSS_COMPILE ?= arm-none-eabi-
CC      := $(CROSS_COMPILE)gcc
AS      := $(CROSS_COMPILE)gcc
CPP     := $(CROSS_COMPILE)gcc -E
OBJCOPY := $(CROSS_COMPILE)objcopy
SIZE    := $(CROSS_COMPILE)size
MCU_LOWER := $(shell echo $(MCU) | tr '[:upper:]' '[:lower:]')

ifeq ($(DEBUG), 1)
CFLAGS := -Og -ggdb3 -MMD
else
CFLAGS := -O2 -DNDEBUG -MMD
endif

# A bench build: STUB_DEBUG_UART=<machine.UART id> opens that UART before the slots are read,
# so a stub that rejects both slots (and so has no trailer to take a UART from) still talks.
ifdef STUB_DEBUG_UART
CFLAGS += -DSTUB_DEBUG_UART=$(STUB_DEBUG_UART)
endif

# SECURE_BOOT_FORCE=1: the stub acts as on a chip with a secure boot key, fuses or not
# (the project's [ota].secure_boot = "always").
ifeq ($(SECURE_BOOT_FORCE), 1)
CFLAGS += -DSTUB_SECURE_BOOT_FORCE
endif

CFLAGS += $(EXTRA_CFLAGS) -Icommon \
          -I$(PORT_DIR) \
          -Iboards/$(BOARD) \
          -I$(KEYS_DIR) \
          -Ilib/lzma \
          -Ilib/p256-m \
          -Ilib/sha256

SRC_C := common/main.c \
         common/verify.c \
         common/slot_tweak.c \
         common/install.c \
         common/journal.c \
         common/log.c \
         lib/lzma/LzmaDec.c \
         lib/p256-m/p256-m.c \
         lib/sha256/sha256.c

include $(PORT_DIR)/port.mk

CPP_FLAGS := -P -E -DLINKER_SCRIPT -Iboards/$(BOARD)

OBJS := $(addprefix $(BUILD)/, $(notdir $(SRC_C:.c=.o)) $(notdir $(SRC_S:.s=.o)))
VPATH := $(sort $(dir $(SRC_C) $(SRC_S)))

all: $(BUILD)/stub.bin

$(BUILD):
	mkdir -p $@

$(BUILD)/%.o: %.c | $(BUILD)
	@echo "CC $(notdir $<)"
	@$(CC) $(CFLAGS) -c -o $@ $<

$(BUILD)/%.o: %.s | $(BUILD)
	@echo "AS $(notdir $<)"
	@$(AS) $(CFLAGS) -c -o $@ $<

$(BUILD)/stub.lds: $(LDSCRIPT) boards/$(BOARD)/stub_config.h | $(BUILD)
	$(CPP) $(CPP_FLAGS) $< > $@

$(BUILD)/stub.elf: $(OBJS) $(BUILD)/stub.lds
	$(CC) $(LDFLAGS) $(OBJS) -o $@
	$(SIZE) $@

$(BUILD)/stub.bin: $(BUILD)/stub.elf
	$(OBJCOPY) -Obinary $< $@

# The bootloader's check of this stub (common/boot_verify.c), for `build firmware` to link into
# the OpenMV bootloader: one relocatable object with the roots the stub bakes in, built with the
# stub's flags, every symbol local but its entry points so nothing in the bootloader can collide.
# A port that can read its secure boot fuses names its gate in BOOT_VERIFY_PORT_SRC, and a
# bootloader that asks other entry points than these names them in BOOT_VERIFY_ENTRY.
BOOT_VERIFY_ENTRY ?= omv_ota_boot_check tud_dfu_upload_cb
BOOT_VERIFY_SRC := common/boot_verify.c lib/p256-m/p256-m.c lib/sha256/sha256.c $(BOOT_VERIFY_PORT_SRC)
BOOT_VERIFY_OBJS := $(addprefix $(BUILD)/boot/, $(notdir $(BOOT_VERIFY_SRC:.c=.o)))

$(BUILD)/boot:
	mkdir -p $@

# BOOT_DEBUG_OPEN=1: on a closed chip the bootloader opens debug again ([ota].debug = "open").
ifeq ($(BOOT_DEBUG_OPEN), 1)
$(BOOT_VERIFY_OBJS): CFLAGS += -DSTUB_BOOT_DEBUG_OPEN
endif

$(BUILD)/boot/%.o: %.c | $(BUILD)/boot
	@echo "CC $(notdir $<) (bootloader check)"
	@$(CC) $(CFLAGS) -c -o $@ $<

$(BUILD)/boot_verify.o: $(BOOT_VERIFY_OBJS)
	$(CC) -mthumb -mcpu=$(CPU) -r -nostdlib -o $(BUILD)/boot/combined.o $^
	$(OBJCOPY) $(addprefix --keep-global-symbol=,$(BOOT_VERIFY_ENTRY)) $(BUILD)/boot/combined.o $@

boot_verify: $(BUILD)/boot_verify.o

clean:
	rm -rf $(BUILD)

.PHONY: all clean boot_verify

-include $(OBJS:%.o=%.d) $(BOOT_VERIFY_OBJS:%.o=%.d)
