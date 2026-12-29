// Case 2: Intentional pin drift — Bluetooth-edition firmware paired with Wired-edition schematic.
// Swapped pairs:
//   - OLED_SDA (22) <-> OLED_SCL (21)  [schematic: SDA=21, SCL=22]
//   - SD_MOSI  (19) <-> SD_MISO  (23)  [schematic: MOSI=23, MISO=19]
#pragma once
#include <stdint.h>

constexpr uint8_t SD_CS = 5;
constexpr uint8_t SD_SCK = 18;
constexpr uint8_t SD_MOSI = 19;
constexpr uint8_t SD_MISO = 23;

constexpr uint8_t OLED_SDA = 22;
constexpr uint8_t OLED_SCL = 21;

#define ENC_A    32
#define ENC_B    33
#define ENC_SW   25
