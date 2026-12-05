`tft_panel.ino` v2.0. Flash it from the Arduino IDE (board Arduino Uno) with Adafruit GFX and MCUFRIEND_kbv; the
Adafruit TouchScreen library is no longer needed. Its serial protocol, defined in its header, is the contract for
`../../panel_bridge.py`, which also still serves the v1.3 sketch.

Uno build `[measured]` (arduino-cli 1.5.1): flash 31080 B (96%), SRAM 1059 B (51%, 989 B free). v1.3 was 29864 B and
976 B. The panel is resistive. The touch thresholds are estimates `[est]`, not yet tried on the hardware.
