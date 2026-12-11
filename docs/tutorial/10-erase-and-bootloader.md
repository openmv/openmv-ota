# Erase & bootloader

*[← 9 · Flashing](09-flashing.md) · [Index](00-introduction.md) · [11 · Boot and rollback →](11-boot-and-rollback.md)*

---

Three maintenance verbs ride the same `flash` tool: **erasing** the onboard
filesystem, **reading** a partition back, and writing the **bootloader** itself.
All are occasional operations — nothing here is part of a normal
build-flash-iterate loop.

## flash erase

`flash erase` wipes the board's onboard filesystem — the writable disk at
`/flash`, the same "Erase Onboard Data Flash" the IDE does. In an OTA product
the app ships read-only in the romfs, so what lives here is runtime data:
config, logs, whatever your app wrote. The erase invalidates the partition and
the firmware reformats a clean disk on the next boot, entering and leaving the
bootloader the same way the flash verbs do; the filesystem is its own
partition, so firmware and romfs are untouched:

| Board | erase target |
| --- | --- |
| OPENMV2 / 3 / 4 | alt 1 |
| OPENMV4P / OPENMVPT | alt 3 |
| OPENMV_N6 | alt 2 |
| OPENMV_AE3 | alt 5 (its RWFS) |
| ARDUINO_PORTENTA_H7 / GIGA / NICLA_VISION | QSPI filesystem at `0x90000000` |
| OPENMV_RT1060 | the disk's MBR sector at `0x60400000`, via blhost |

```
$ openmv-ota flash erase -b OPENMV4 --dry-run
would run: dfu-util -d ,37c5:9204 -a 1 --reset -D <zeros>

$ openmv-ota flash erase -b OPENMV_RT1060 --dry-run
would run: blhost -u 0x15A2,0x0073 -t 120000 -- flash-erase-region 0x60400000 0x1000
would run: blhost -u 0x15A2,0x0073 -- reset
```

| Flag | Effect |
|---|---|
| `--romfs` | OPENMV_RT1060 only: erase the whole OTA romfs region (both slots) instead of the filesystem, so no slot is bootable and the firmware's recovery runs. |

## flash read

`flash read` copies a partition out of the flash part into a file, through the
board's resident bootloader, and writes nothing. The bootloader runs before
anything that switches the chip's flash cipher on, so on a camera that keeps
its flash encrypted the file holds the bytes as they are stored — what someone
reading the flash part would get — and not what the running firmware sees.
`--part firmware` is the whole firmware area, `--part romfs` both app slots.
The camera is reset into the bootloader and runs again afterwards.

It is for the OPENMV_RT1060, which has no DFU bootloader; on a DFU board
`dfu-util -U` uploads a partition the same way. A camera whose secure boot is
closed (`flash lockdown`) gives nothing back over USB: `flash read` fails, and
`dfu-util -U` writes an empty file.

```
$ openmv-ota flash read -b OPENMV_RT1060 --part firmware --to rt-read-firmware.bin
Reading memory
Response status = 0 (0x0) Success.
Response word 1 = 3932160 (0x3c0000)
Read 3932160 of 3932160 bytes.
Response status = 0 (0x0) Success.
read firmware 0x60040000 (0x3C0000) -> rt-read-firmware.bin (OPENMV_RT1060)
reset (OPENMV_RT1060)
```

The firmware area takes about 17 s to read, the two slots (8 MiB) about 44 s.

| Flag | Effect |
|---|---|
| `--part {firmware,romfs}` | The partition to read: the firmware area, or both app slots. |
| `--to FILE` | The file to write the bytes to. |

## flash bootloader

`flash bootloader` writes the board's `<board>-bootloader.bin` (collected by
`build firmware`). It's a different path from firmware/romfs: those reach the
board *through* the OpenMV bootloader, but the bootloader itself can only be
written from the board's ROM **recovery mode**, which you enter by hand — the
tool prints the board's instructions and waits:

```
$ openmv-ota flash bootloader -b OPENMV4
BOOT0 is sampled at power-on. On an already-programmed camera, force it into system DFU:
unplug the camera, jumper BOOT0 to 3.3V (VCC), plug it back in with the jumper held, then
remove the jumper after flashing. A virgin (unprogrammed) camera comes up in system DFU on
its own -- no jumper needed. Wait for the system DFU bootloader to enumerate.
```

| Board | recovery entry | written via |
| --- | --- | --- |
| OPENMV2 / 3 / 4 / 4P / PT | BOOT0 jumpered to 3.3V, replug (virgin boards come up in recovery on their own) | system DFU |
| OPENMV_N6 | BOOT0 jumpered to 3.3V, replug (virgin boards come up in recovery on their own) | STM32CubeProgrammer (the layout + loader files it needs are bundled in the tool) |
| OPENMV_RT1060 | SBL jumper — keep it on until flashing finishes | SDP/blhost: the flash-config block + the secure bootloader (an OTA project's `<board>-bootloader.bin`, else the bundled one) |
| OPENMV_AE3 | SE-UART maintenance mode, over the board's USB-serial bridge (not the OpenMV USB port) | Alif Security Toolkit |
| Arduino boards | — | no OpenMV bootloader to flash |

### An N6 with boot ROM keys

In a project with a boot ROM key table (`project keys rom create -b OPENMV_N6`), `flash
bootloader` sends the N6's ROM the project's own signed bootloader, which then writes itself to
the flash: a locked N6 runs nothing else. It takes `dfu-util` alone, without STM32CubeProgrammer.
A locked N6 whose bootloader no longer starts comes up in system DFU on its own, with no jumper.

Once a camera has a bootloader built this way, `--resident` replaces it over USB with no jumper
at all. Either way the camera starts over: it makes new keys, and has to be registered again.

### The RT1062's bootloader, without the jumper

On the RT1062 the bootloader the ROM boots runs from a copy in RAM, so it can rewrite its own
sector in flash. In an OTA project, whose `build firmware` links that bootloader with the
project's check of the boot stub, `--resident` writes it the way firmware is written: the
camera is put in its bootloader over USB, the bootloader's sector is erased and written, and
the camera resets into the new one. Nothing else changes, and no jumper is needed.

| Flag | Effect |
|---|---|
| `--resident` | i.MX RT, and an N6 with boot ROM keys: write the project's `<board>-bootloader.bin` through the running bootloader. |

### The AE3's Security Toolkit flow

The AE3's bootloader lives in MRAM and is written with Alif's tools, vendored
in the openmv firmware tree (`tools/alif/toolkit` — run `git submodule update
--init` once). `flash bootloader` finds the SE-UART port and picks the matching
part automatically, then:

1. updates the **system package** (the SE firmware is coupled to the bootloader);
2. asks you to **unplug and replug** the board, and re-finds the port;
3. writes the bootloader and TOC to MRAM.

Afterwards the AE3 re-enumerates as the OpenMV DFU bootloader — run
`flash firmware` to write the application. If the bootloader flash fails,
recover the board with the OpenMV IDE instead.

A locked AE3 starts no app after this: the write erases the camera's keys, so the app it holds
can no longer be read. Unplug it, start `flash factory -b OPENMV_AE3 --in-bootloader`, and plug it
in: the flash catches the bootloader as the camera powers on.


---

*[← 9 · Flashing](09-flashing.md) · [Index](00-introduction.md) · [11 · Boot and rollback →](11-boot-and-rollback.md)*
