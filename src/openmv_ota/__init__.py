"""openmv-ota — secure OTA update tooling for OpenMV cameras.

Subsystems live under this package. The first is :mod:`openmv_ota.romfs`
(ROMFS OTA). Whole-firmware and bootloader OTA are intended as future siblings.

The authoritative design walkthrough is ``docs/tutorial/`` (the slot model lives
on its boot-and-rollback and device-library pages).
"""

# pyproject.toml's [project].version; tests/test_cli_top.py holds the two together.
__version__ = "1.0.11"
